#!/usr/bin/env python3
"""Flask web front-end for the EIP-1559 payment scheduler and re-issue tracker.

Self-contained (no CDN, no external assets) so it can run on an offline host.
Scheduling logic lives in planner.py; payment re-issue tracking (transaction
hashes, one receipt per nonce, re-issue orders, simulated broadcast) lives in
tracker.py with SQLite persistence.  This module only validates HTTP input,
serialises results and serves the page.

Wei amounts can exceed JavaScript's safe integer range, so the wire format sends
every wei/gas quantity as a decimal string.  Counts and block numbers stay ints.
"""

from __future__ import annotations

import json
import os

from flask import Flask, jsonify, render_template, request

import planner
import tracker

app = Flask(__name__)
app.json.ensure_ascii = False

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SAMPLE_DIR = os.path.join(BASE_DIR, "samples")
# SQLite 位置可由环境变量覆盖；默认放在工作目录下的 data/ （compose 挂载卷）。
TRACKING_DB = os.environ.get(
    "TRACKING_DB", os.path.join(BASE_DIR, "data", "tracking.sqlite3")
)

_store: tracker.TrackingStore | None = None


def get_store() -> tracker.TrackingStore:
    """惰性单例：测试可通过 TRACKING_DB 环境变量指向临时库。"""
    global _store
    if _store is None:
        _store = tracker.TrackingStore(TRACKING_DB)
    return _store


# Fields that must be passed to the browser as exact decimal strings are encoded
# inside planner.result_to_dict; this module just serves the already-encoded dict.


def _sample_list():
    samples = []
    if os.path.isdir(SAMPLE_DIR):
        for name in sorted(os.listdir(SAMPLE_DIR)):
            if name.endswith(".json") and not name.startswith("."):
                samples.append({"file": name, "label": name[:-5]})
    return samples


def _load_sample(name: str):
    # Only plain file names inside the sample directory; no traversal.
    if (
        not name
        or "/" in name
        or "\\" in name
        or name.startswith(".")
        or not name.endswith(".json")
    ):
        raise FileNotFoundError(name)
    path = os.path.join(SAMPLE_DIR, name)
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


@app.get("/")
def index():
    return render_template("index.html", samples=_sample_list())


@app.get("/api/samples/<name>")
def get_sample(name: str):
    try:
        data = _load_sample(name)
    except (FileNotFoundError, ValueError):
        return jsonify({"error": "未找到该样例"}), 404
    return jsonify(data)


@app.post("/api/plan")
def api_plan():
    payload = request.get_json(silent=True)
    if payload is None:
        raw = request.form.get("payload")
        if raw:
            try:
                payload = json.loads(raw)
            except ValueError:
                return jsonify({"error": "请求体不是合法 JSON"}), 400
    if payload is None:
        return jsonify({"error": "请求体必须是 JSON"}), 400
    try:
        base_fee, target_gas, payments = planner.parse_inputs(payload)
        result = planner.plan(base_fee, target_gas, payments)
        out = planner.result_to_dict(result, payments, target_gas, wire=True)
        return jsonify(out)
    except planner.PlanError as exc:
        return jsonify({"error": str(exc)}), 400


# --------------------------------------------------------------------------
# 补发跟踪 API（tracker.py + SQLite）
# --------------------------------------------------------------------------

def _json_body() -> dict:
    payload = request.get_json(silent=True)
    if payload is None:
        raise tracker.TrackError("请求体必须是 JSON")
    if not isinstance(payload, dict):
        raise tracker.TrackError("请求体必须是 JSON 对象")
    return payload


@app.get("/api/tracking")
def tracking_snapshot():
    return jsonify(get_store().snapshot())


@app.post("/api/tracking/payments")
def tracking_track():
    try:
        payment = get_store().track_payment(_json_body())
        return jsonify({"payment": payment})
    except tracker.TrackError as exc:
        return jsonify({"error": str(exc)}), 400


@app.post("/api/tracking/payments/<int:payment_id>/transactions")
def tracking_register_tx(payment_id: int):
    try:
        body = _json_body()
        tx_hash = tracker.normalize_hash(body.get("tx_hash"))
        nonce = tracker.parse_nonce(body.get("nonce"), "nonce")
        tx_type = body.get("tx_type", tracker.TX_REPLACEMENT)
        if tx_type not in tracker.TX_TYPES:
            raise tracker.TrackError("tx_type 只能是 original / replacement / reissue")
        tx = get_store().register_tx(payment_id, tx_hash, nonce, tx_type)
        return jsonify({"transaction": tx, "snapshot": get_store().snapshot()})
    except tracker.TrackError as exc:
        return jsonify({"error": str(exc)}), 400


@app.post("/api/tracking/payments/<int:payment_id>/receipts")
def tracking_set_receipt(payment_id: int):
    try:
        body = _json_body()
        tx_hash = tracker.normalize_hash(body.get("tx_hash"))
        status = body.get("status")
        if status not in (tracker.RECEIPT_SUCCESS, tracker.RECEIPT_FAILURE):
            raise tracker.TrackError("status 只能是 success 或 failure")
        out = get_store().set_receipt(payment_id, tx_hash, status)
        return jsonify({**out, "snapshot": get_store().snapshot()})
    except tracker.TrackError as exc:
        return jsonify({"error": str(exc)}), 400


@app.delete("/api/tracking/payments/<int:payment_id>/receipts/<int:nonce>")
def tracking_clear_receipt(payment_id: int, nonce: int):
    try:
        out = get_store().clear_receipt(payment_id, nonce)
        return jsonify({**out, "snapshot": get_store().snapshot()})
    except tracker.TrackError as exc:
        return jsonify({"error": str(exc)}), 400


@app.post("/api/tracking/payments/<int:payment_id>/orders")
def tracking_open_order(payment_id: int):
    try:
        body = _json_body()
        nonce = tracker.parse_nonce(body.get("nonce"), "补发 nonce")
        order = get_store().open_order(payment_id, nonce)
        return jsonify({"order": order, "snapshot": get_store().snapshot()})
    except tracker.TrackError as exc:
        return jsonify({"error": str(exc)}), 400


@app.post("/api/tracking/orders/<int:order_id>/broadcast")
def tracking_broadcast(order_id: int):
    try:
        body = _json_body()
        tx_hash = tracker.normalize_hash(body.get("tx_hash"))
        order = get_store().broadcast_order(order_id, tx_hash)
        return jsonify({"order": order, "snapshot": get_store().snapshot()})
    except tracker.TrackError as exc:
        return jsonify({"error": str(exc)}), 400


@app.get("/healthz")
def healthz():
    return jsonify({"ok": True})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    app.run(host="0.0.0.0", port=port, debug=False)
