"""补发跟踪（re-issue tracking）领域逻辑，纯标准库，SQLite 持久化。

业务规则（与需求逐条对应）
==========================

1. 从试排结果选一笔合成付款纳入跟踪（``track_payment``）。登记该笔原交易的
   哈希，也可登记同 nonce 的替代交易哈希（``register_tx``）。
2. 每个 (付款, nonce) 只认一条当前链回执：可为同号的一笔已入块交易标记
   执行成功或失败，也可清除回执（``set_receipt`` / ``clear_receipt``）。
3. 每个已广播的 nonce 都有失败回执时，才可用「未广播过的 nonce」开补发单。
   同一付款同时只能有一张待发单（``open_order``）。
4. 回执更正使条件不成立时，自动撤回待发单；已广播的单留档不动
   （``_withdraw_ineligible_pending``）。
5. 填交易哈希模拟广播时按当前回执再核对一次（``broadcast_order``）；
   已撤回的单即使恢复补发资格也不能广播，一张单只能广播一次。
6. 一个 nonce 已有成功回执，另一已广播的 nonce 也有成功回执或仍无回执时，
   提示重复付款风险（``duplicate_risk``）。
7. 回执与补发单全部落在 SQLite，重启后续办（``snapshot`` 输出可重建视图）。

术语
----
* 已广播 nonce：存在注册交易哈希的 nonce（原交易 / 替代交易 / 补发广播都算）。
* 待发单 ``pending``：已开单、尚未广播；``broadcast`` 已广播留档；
  ``withdrawn``：因回执更正条件不成立而撤回，永久不可再广播。
"""

from __future__ import annotations

import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

MAX_UINT256 = (1 << 256) - 1

TX_ORIGINAL = "original"
TX_REPLACEMENT = "replacement"
TX_REISSUE = "reissue"
TX_TYPES = (TX_ORIGINAL, TX_REPLACEMENT, TX_REISSUE)

RECEIPT_SUCCESS = "success"
RECEIPT_FAILURE = "failure"

ORDER_PENDING = "pending"
ORDER_BROADCAST = "broadcast"
ORDER_WITHDRAWN = "withdrawn"

SCHEMA = """
CREATE TABLE IF NOT EXISTS payments (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    label         TEXT NOT NULL,
    sender        TEXT NOT NULL,
    nonce         TEXT NOT NULL,
    gas           TEXT NOT NULL,
    fee_cap       TEXT NOT NULL,
    deadline      INTEGER NOT NULL,
    created_at    TEXT NOT NULL,
    UNIQUE (sender, nonce)
);

CREATE TABLE IF NOT EXISTS transactions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    payment_id    INTEGER NOT NULL REFERENCES payments(id) ON DELETE CASCADE,
    tx_hash       TEXT NOT NULL UNIQUE,
    nonce         TEXT NOT NULL,
    tx_type       TEXT NOT NULL CHECK (tx_type IN ('original', 'replacement', 'reissue')),
    order_id      INTEGER REFERENCES reissue_orders(id) ON DELETE SET NULL,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS receipts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    payment_id    INTEGER NOT NULL REFERENCES payments(id) ON DELETE CASCADE,
    nonce         TEXT NOT NULL,
    tx_hash       TEXT NOT NULL REFERENCES transactions(tx_hash),
    status        TEXT NOT NULL CHECK (status IN ('success', 'failure')),
    updated_at    TEXT NOT NULL,
    UNIQUE (payment_id, nonce)
);

CREATE TABLE IF NOT EXISTS reissue_orders (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    payment_id        INTEGER NOT NULL REFERENCES payments(id) ON DELETE CASCADE,
    nonce             TEXT NOT NULL,
    status            TEXT NOT NULL
                          CHECK (status IN ('pending', 'broadcast', 'withdrawn')),
    tx_hash           TEXT UNIQUE,
    withdraw_reason   TEXT,
    created_at        TEXT NOT NULL,
    broadcast_at      TEXT
);
"""


class TrackError(ValueError):
    """输入或状态不满足业务规则；消息直接展示给操作员。"""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_nonce(raw: Any, name: str = "nonce") -> int:
    """接受整数或十进制字符串，拒绝布尔/空值/越界。"""
    if isinstance(raw, bool):
        raise TrackError(f"{name} 必须是整数")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str):
        text = raw.strip().replace("_", "").replace(",", "")
        if text == "":
            raise TrackError(f"{name} 不能为空")
        if not re.fullmatch(r"\d+", text):
            raise TrackError(f"{name} 必须是十进制整数（收到 {raw!r}）")
        value = int(text, 10)
    else:
        raise TrackError(f"{name} 必须是整数")
    if value < 0 or value > MAX_UINT256:
        raise TrackError(f"{name} 必须在 0 到 {MAX_UINT256} 之间")
    return value


def normalize_hash(raw: Any, name: str = "交易哈希") -> str:
    """0x 开头哈希按小写规范化；其他非空字符串原样保留（不绑死链格式）。"""
    if not isinstance(raw, str):
        raise TrackError(f"{name} 必须是字符串")
    h = raw.strip()
    if not h:
        raise TrackError(f"{name} 不能为空")
    if len(h) > 132:
        raise TrackError(f"{name} 过长（最多 132 字符）")
    if re.fullmatch(r"0[xX][0-9a-fA-F]+", h):
        return h.lower()
    return h


class TrackingStore:
    """线程安全的 SQLite 封装；所有写操作在同一把锁 + 单个连接内完成。"""

    def __init__(self, path: str):
        self.path = path
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        # check_same_thread=False：访问由 self._lock 串行化。
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._lock = threading.RLock()
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------
    # 内部小工具
    # ------------------------------------------------------------------

    def _get_payment(self, payment_id: int) -> sqlite3.Row:
        row = self._conn.execute(
            "SELECT * FROM payments WHERE id = ?", (payment_id,)
        ).fetchone()
        if row is None:
            raise TrackError(f"付款 #{payment_id} 不存在")
        return row

    def _broadcast_nonces(self, payment_id: int) -> List[str]:
        rows = self._conn.execute(
            "SELECT DISTINCT nonce FROM transactions WHERE payment_id = ? ORDER BY nonce",
            (payment_id,),
        ).fetchall()
        return [r["nonce"] for r in rows]

    def _receipts_by_nonce(self, payment_id: int) -> Dict[str, sqlite3.Row]:
        return {
            r["nonce"]: r
            for r in self._conn.execute(
                "SELECT * FROM receipts WHERE payment_id = ?", (payment_id,)
            ).fetchall()
        }

    def _nonce_broadcast(self, payment_id: int, nonce: str) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM transactions WHERE payment_id = ? AND nonce = ? LIMIT 1",
            (payment_id, nonce),
        ).fetchone() is not None

    def _withdraw_ineligible_pending(self, payment_id: int) -> List[int]:
        """回执更正后重算：条件不成立的待发单撤回；返回被撤回的单号。"""
        withdrawn: List[int] = []
        pending = self._conn.execute(
            "SELECT * FROM reissue_orders WHERE payment_id = ? AND status = ?",
            (payment_id, ORDER_PENDING),
        ).fetchall()
        for order in pending:
            ok, reason = self._reissue_eligible(payment_id, order["nonce"])
            if not ok:
                self._conn.execute(
                    "UPDATE reissue_orders SET status = ?, withdraw_reason = ? WHERE id = ?",
                    (ORDER_WITHDRAWN, reason, order["id"]),
                )
                withdrawn.append(order["id"])
        return withdrawn

    def _reissue_eligible(self, payment_id: int, nonce: str):
        """补发开单/广播前的资格判定。返回 (是否可办, 不可办原因)。"""
        if self._nonce_broadcast(payment_id, nonce):
            return False, f"nonce {nonce} 已广播过（必须使用从未广播的新 nonce）"
        receipts = self._receipts_by_nonce(payment_id)
        for n in self._broadcast_nonces(payment_id):
            rcpt = receipts.get(n)
            if rcpt is None:
                return False, f"已广播 nonce {n} 尚无链上回执，不能开补发单"
            if rcpt["status"] != RECEIPT_FAILURE:
                return False, f"已广播 nonce {n} 回执为成功，无需补发"
        return True, ""

    # ------------------------------------------------------------------
    # 1. 跟踪付款
    # ------------------------------------------------------------------

    def track_payment(self, payload: dict) -> Dict[str, Any]:
        label = payload.get("label")
        if not isinstance(label, str) or not label.strip():
            label = ""
        label = label.strip()
        if len(label) > 40:
            raise TrackError("标签过长（最多 40 字符）")
        sender = payload.get("sender")
        if not isinstance(sender, str) or not sender.strip():
            raise TrackError("发送方不能为空")
        sender = sender.strip()
        if len(sender) > 80:
            raise TrackError("发送方名称过长（最多 80 字符）")
        nonce = parse_nonce(payload.get("nonce"), "nonce")
        gas = parse_nonce(payload.get("gas"), "Gas 用量")
        if gas <= 0:
            raise TrackError("Gas 用量必须 ≥ 1")
        fee_cap = parse_nonce(payload.get("fee_cap"), "费率上限")
        deadline_raw = payload.get("deadline")
        if isinstance(deadline_raw, bool) or not isinstance(deadline_raw, int):
            raise TrackError("截止块必须是 1 到 4 的整数")
        if deadline_raw < 1 or deadline_raw > 4:
            raise TrackError("截止块必须在 1 到 4 之间")

        with self._lock:
            dup = self._conn.execute(
                "SELECT id FROM payments WHERE sender = ? AND nonce = ?",
                (sender, str(nonce)),
            ).fetchone()
            if dup is not None:
                raise TrackError(
                    f"该付款已在跟踪中（付款 #{dup['id']}：{sender} nonce {nonce}）"
                )
            cur = self._conn.execute(
                "INSERT INTO payments (label, sender, nonce, gas, fee_cap, deadline, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    label or f"P-{nonce}",
                    sender,
                    str(nonce),
                    str(gas),
                    str(fee_cap),
                    deadline_raw,
                    _now(),
                ),
            )
            self._conn.commit()
            return self.snapshot()["payments"][-1]

    # ------------------------------------------------------------------
    # 2. 登记交易哈希（原交易 / 同 nonce 替代交易 / 补发广播）
    # ------------------------------------------------------------------

    def register_tx(
        self,
        payment_id: int,
        tx_hash: str,
        nonce: int,
        tx_type: str = TX_REPLACEMENT,
        order_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        h = normalize_hash(tx_hash)
        if tx_type not in TX_TYPES:
            raise TrackError(f"未知交易类型 {tx_type!r}")
        with self._lock:
            self._get_payment(payment_id)
            if self._conn.execute(
                "SELECT 1 FROM transactions WHERE tx_hash = ?", (h,)
            ).fetchone():
                raise TrackError(f"交易哈希 {h} 已登记，不能重复登记")
            cur = self._conn.execute(
                "INSERT INTO transactions (payment_id, tx_hash, nonce, tx_type, order_id, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (payment_id, h, str(nonce), tx_type, order_id, _now()),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM transactions WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            return dict(row)

    # ------------------------------------------------------------------
    # 3. 回执：标记成功/失败、清除
    # ------------------------------------------------------------------

    def set_receipt(self, payment_id: int, tx_hash: str, status: str) -> Dict[str, Any]:
        h = normalize_hash(tx_hash)
        if status not in (RECEIPT_SUCCESS, RECEIPT_FAILURE):
            raise TrackError("回执状态只能是 success 或 failure")
        with self._lock:
            self._get_payment(payment_id)
            tx = self._conn.execute(
                "SELECT * FROM transactions WHERE payment_id = ? AND tx_hash = ?",
                (payment_id, h),
            ).fetchone()
            if tx is None:
                raise TrackError(
                    f"交易哈希 {h} 未在付款 #{payment_id} 下登记，不能登记回执"
                )
            existing = self._conn.execute(
                "SELECT id FROM receipts WHERE payment_id = ? AND nonce = ?",
                (payment_id, tx["nonce"]),
            ).fetchone()
            if existing is None:
                self._conn.execute(
                    "INSERT INTO receipts (payment_id, nonce, tx_hash, status, updated_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (payment_id, tx["nonce"], h, status, _now()),
                )
            else:
                # 每个 nonce 只认一条当前回执：更正即覆盖，并指向最新哈希。
                self._conn.execute(
                    "UPDATE receipts SET tx_hash = ?, status = ?, updated_at = ? WHERE id = ?",
                    (h, status, _now(), existing["id"]),
                )
            withdrawn = self._withdraw_ineligible_pending(payment_id)
            self._conn.commit()
            return {
                "receipt": dict(
                    self._conn.execute(
                        "SELECT * FROM receipts WHERE payment_id = ? AND nonce = ?",
                        (payment_id, tx["nonce"]),
                    ).fetchone()
                ),
                "withdrawn_order_ids": withdrawn,
            }

    def clear_receipt(self, payment_id: int, nonce: int) -> Dict[str, Any]:
        n = str(parse_nonce(nonce, "nonce"))
        with self._lock:
            self._get_payment(payment_id)
            row = self._conn.execute(
                "SELECT * FROM receipts WHERE payment_id = ? AND nonce = ?",
                (payment_id, n),
            ).fetchone()
            if row is None:
                raise TrackError(f"nonce {n} 当前没有回执，无需清除")
            self._conn.execute(
                "DELETE FROM receipts WHERE id = ?", (row["id"],)
            )
            withdrawn = self._withdraw_ineligible_pending(payment_id)
            self._conn.commit()
            return {"cleared_nonce": n, "withdrawn_order_ids": withdrawn}

    # ------------------------------------------------------------------
    # 4. 开补发单
    # ------------------------------------------------------------------

    def open_order(self, payment_id: int, nonce: int) -> Dict[str, Any]:
        n = str(parse_nonce(nonce, "补发 nonce"))
        with self._lock:
            self._get_payment(payment_id)
            active = self._conn.execute(
                "SELECT id FROM reissue_orders WHERE payment_id = ? AND status = ?",
                (payment_id, ORDER_PENDING),
            ).fetchone()
            if active is not None:
                raise TrackError(
                    f"该付款已有待发单 #{active['id']}，同一付款同时只能有一张待发单"
                )
            ok, reason = self._reissue_eligible(payment_id, n)
            if not ok:
                raise TrackError(f"不能开补发单：{reason}")
            cur = self._conn.execute(
                "INSERT INTO reissue_orders (payment_id, nonce, status, created_at)"
                " VALUES (?, ?, ?, ?)",
                (payment_id, n, ORDER_PENDING, _now()),
            )
            self._conn.commit()
            return dict(
                self._conn.execute(
                    "SELECT * FROM reissue_orders WHERE id = ?", (cur.lastrowid,)
                ).fetchone()
            )

    # ------------------------------------------------------------------
    # 5. 模拟广播
    # ------------------------------------------------------------------

    def broadcast_order(self, order_id: int, tx_hash: str) -> Dict[str, Any]:
        h = normalize_hash(tx_hash)
        with self._lock:
            order = self._conn.execute(
                "SELECT * FROM reissue_orders WHERE id = ?", (order_id,)
            ).fetchone()
            if order is None:
                raise TrackError(f"补发单 #{order_id} 不存在")
            if order["status"] == ORDER_WITHDRAWN:
                raise TrackError("该补发单已撤回，即使恢复补发资格也不能广播")
            if order["status"] == ORDER_BROADCAST:
                raise TrackError("该补发单已广播，一张单只能广播一次")
            if self._conn.execute(
                "SELECT 1 FROM transactions WHERE tx_hash = ?", (h,)
            ).fetchone():
                raise TrackError(f"交易哈希 {h} 已登记，不能重复广播")
            # 广播前按当前回执再核对一次（防止开单后回执被改）。
            ok, reason = self._reissue_eligible(order["payment_id"], order["nonce"])
            if not ok:
                raise TrackError(f"广播被拒：{reason}")
            self._conn.execute(
                "UPDATE reissue_orders SET status = ?, tx_hash = ?, broadcast_at = ?"
                " WHERE id = ?",
                (ORDER_BROADCAST, h, _now(), order_id),
            )
            self._conn.execute(
                "INSERT INTO transactions (payment_id, tx_hash, nonce, tx_type, order_id, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    order["payment_id"],
                    h,
                    order["nonce"],
                    TX_REISSUE,
                    order_id,
                    _now(),
                ),
            )
            self._conn.commit()
            return dict(
                self._conn.execute(
                    "SELECT * FROM reissue_orders WHERE id = ?", (order_id,)
                ).fetchone()
            )

    # ------------------------------------------------------------------
    # 6. 重复付款风险
    # ------------------------------------------------------------------

    def duplicate_risk(self, payment_id: int) -> List[Dict[str, str]]:
        """成功 nonce 之外，仍有已广播 nonce 成功或无回执 -> 可能重复付款。"""
        with self._lock:
            self._get_payment(payment_id)
            receipts = self._receipts_by_nonce(payment_id)
            success_nonces = [
                n for n, r in receipts.items() if r["status"] == RECEIPT_SUCCESS
            ]
            risks: List[Dict[str, str]] = []
            if success_nonces:
                for n in self._broadcast_nonces(payment_id):
                    r = receipts.get(n)
                    if r is not None and r["status"] == RECEIPT_SUCCESS:
                        state = "成功回执"
                    elif r is None:
                        state = "尚无回执"
                    else:
                        continue
                    for s in success_nonces:
                        if n == s:
                            continue
                        risks.append(
                            {
                                "success_nonce": s,
                                "other_nonce": n,
                                "other_state": state,
                                "message": (
                                    f"重复付款风险：nonce {s} 已有成功回执，而另一已广播 "
                                    f"nonce {n}{state}，原付款可能与在途/成功交易重复"
                                ),
                            }
                        )
            return risks

    # ------------------------------------------------------------------
    # 7. 快照（API/页面统一视图，重启后从 SQLite 重建）
    # ------------------------------------------------------------------

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            payments = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM payments ORDER BY id"
                ).fetchall()
            ]
            out_payments: List[Dict[str, Any]] = []
            for p in payments:
                pid = p["id"]
                txs = [
                    dict(r)
                    for r in self._conn.execute(
                        "SELECT * FROM transactions WHERE payment_id = ? ORDER BY id",
                        (pid,),
                    ).fetchall()
                ]
                receipts = [
                    dict(r)
                    for r in self._conn.execute(
                        "SELECT * FROM receipts WHERE payment_id = ? ORDER BY nonce",
                        (pid,),
                    ).fetchall()
                ]
                orders = [
                    dict(r)
                    for r in self._conn.execute(
                        "SELECT * FROM reissue_orders WHERE payment_id = ? ORDER BY id",
                        (pid,),
                    ).fetchall()
                ]
                broadcast_nonces = self._broadcast_nonces(pid)
                rcpt_map = self._receipts_by_nonce(pid)
                all_failed = bool(broadcast_nonces) and all(
                    rcpt_map.get(n) is not None
                    and rcpt_map[n]["status"] == RECEIPT_FAILURE
                    for n in broadcast_nonces
                )
                pending = next(
                    (o for o in orders if o["status"] == ORDER_PENDING), None
                )
                # 下一张补发单可用的新 nonce 提示：仅做信息展示，不自动开单。
                fresh_nonce = str(max((int(n) for n in broadcast_nonces), default=-1) + 1)
                out_payments.append(
                    {
                        **p,
                        "transactions": txs,
                        "receipts": receipts,
                        "orders": orders,
                        "broadcast_nonces": broadcast_nonces,
                        "all_broadcast_failed": all_failed,
                        "has_pending_order": pending is not None,
                        "suggested_fresh_nonce": fresh_nonce,
                        "duplicate_risks": self.duplicate_risk(pid),
                    }
                )
            return {"payments": out_payments}
