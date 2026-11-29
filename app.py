#!/usr/bin/env python3
"""Flask web front-end for the EIP-1559 payment scheduler.

Self-contained (no CDN, no external assets) so it can run on an offline host.
All scheduling logic lives in planner.py; this module only validates HTTP input,
serialises results and serves the page.

Wei amounts can exceed JavaScript's safe integer range, so the wire format sends
every wei/gas quantity as a decimal string.  Counts and block numbers stay ints.
"""

from __future__ import annotations

import json
import os

from flask import Flask, jsonify, render_template, request

import planner

app = Flask(__name__)
app.json.ensure_ascii = False

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SAMPLE_DIR = os.path.join(BASE_DIR, "samples")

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


@app.get("/healthz")
def healthz():
    return jsonify({"ok": True})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    app.run(host="0.0.0.0", port=port, debug=False)
