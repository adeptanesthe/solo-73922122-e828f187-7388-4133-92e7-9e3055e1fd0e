"""Tests for tracker.py — 补发跟踪的全部业务规则。

纯 stdlib unittest；每个用例使用独立临时 SQLite 文件，验证重启可续办。
运行： PYTHONPATH=/tmp/pylibs python3 -m unittest discover -s tests -v
"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tracker  # noqa: E402


def payment_payload(**over):
    base = {
        "label": "P1",
        "sender": "alice",
        "nonce": 7,
        "gas": 21000,
        "fee_cap": 30000000000,
        "deadline": 2,
    }
    base.update(over)
    return base


class TrackerTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "track.sqlite3")
        self.store = tracker.TrackingStore(self.db_path)
        self.pid = self.store.track_payment(payment_payload())["id"]

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def reg(self, tx_hash, nonce, tx_type=tracker.TX_REPLACEMENT, **kw):
        return self.store.register_tx(self.pid, tx_hash, nonce, tx_type, **kw)

    def receipt(self, tx_hash, status):
        return self.store.set_receipt(self.pid, tx_hash, status)

    def clear(self, nonce):
        return self.store.clear_receipt(self.pid, nonce)

    def snap(self):
        return self.store.snapshot()["payments"][0]


class TrackingAndHashTests(TrackerTestBase):
    def test_track_payment_persists_fields(self):
        p = self.snap()
        self.assertEqual(p["sender"], "alice")
        self.assertEqual(p["nonce"], "7")
        self.assertEqual(p["gas"], "21000")
        self.assertEqual(p["orders"], [])
        self.assertEqual(p["broadcast_nonces"], [])

    def test_duplicate_sender_nonce_rejected(self):
        with self.assertRaises(tracker.TrackError):
            self.store.track_payment(payment_payload(label="P1-again"))
        # 同发送方不同 nonce / 不同发送方同 nonce 均可。
        self.store.track_payment(payment_payload(nonce=8, label="P2"))
        self.store.track_payment(payment_payload(sender="bob", label="P3"))

    def test_register_original_and_replacement(self):
        self.reg("0xAA", 7, tracker.TX_ORIGINAL)
        self.reg("0xBB", 7, tracker.TX_REPLACEMENT)
        txs = self.snap()["transactions"]
        self.assertEqual([t["tx_hash"] for t in txs], ["0xaa", "0xbb"])
        self.assertEqual(sorted(set(t["nonce"] for t in txs)), ["7"])

    def test_hash_normalised_and_unique(self):
        self.reg("0xAbC123", 7, tracker.TX_ORIGINAL)
        with self.assertRaises(tracker.TrackError):
            self.reg("0xabc123", 7)  # 规范化后撞哈希
        with self.assertRaises(tracker.TrackError):
            self.reg("   ", 7)

    def test_receipt_requires_registered_hash(self):
        with self.assertRaises(tracker.TrackError):
            self.receipt("0xdead", tracker.RECEIPT_SUCCESS)

    def test_one_receipt_per_nonce_overwrite(self):
        self.reg("0xAA", 7, tracker.TX_ORIGINAL)
        self.receipt("0xAA", tracker.RECEIPT_FAILURE)
        self.reg("0xBB", 7, tracker.TX_REPLACEMENT)
        out = self.receipt("0xBB", tracker.RECEIPT_SUCCESS)  # 同 nonce 更正
        self.assertEqual(out["receipt"]["tx_hash"], "0xbb")
        self.assertEqual(len(self.snap()["receipts"]), 1)
        self.assertEqual(self.snap()["receipts"][0]["status"], "success")

    def test_clear_receipt(self):
        self.reg("0xAA", 7, tracker.TX_ORIGINAL)
        self.receipt("0xAA", tracker.RECEIPT_FAILURE)
        out = self.clear(7)
        self.assertEqual(out["cleared_nonce"], "7")
        self.assertEqual(self.snap()["receipts"], [])
        with self.assertRaises(tracker.TrackError):
            self.clear(7)  # 无回执可清


class EligibilityTests(TrackerTestBase):
    def _fail_everything(self):
        # nonce 7：原交易 + 替代交易均广播，最终失败回执。
        self.reg("0xAA", 7, tracker.TX_ORIGINAL)
        self.reg("0xBB", 7, tracker.TX_REPLACEMENT)
        self.receipt("0xBB", tracker.RECEIPT_FAILURE)

    def test_no_receipt_blocks_order(self):
        self.reg("0xAA", 7, tracker.TX_ORIGINAL)  # 已广播但无回执
        with self.assertRaises(tracker.TrackError) as ctx:
            self.store.open_order(self.pid, 8)
        self.assertIn("尚无链上回执", str(ctx.exception))

    def test_success_receipt_blocks_order(self):
        self.reg("0xAA", 7, tracker.TX_ORIGINAL)
        self.receipt("0xAA", tracker.RECEIPT_SUCCESS)
        with self.assertRaises(tracker.TrackError):
            self.store.open_order(self.pid, 8)

    def test_all_failure_allows_order_with_fresh_nonce(self):
        self._fail_everything()
        order = self.store.open_order(self.pid, 8)
        self.assertEqual(order["status"], tracker.ORDER_PENDING)
        self.assertEqual(order["nonce"], "8")
        self.assertTrue(self.snap()["has_pending_order"])

    def test_reused_nonce_rejected(self):
        self._fail_everything()
        with self.assertRaises(tracker.TrackError) as ctx:
            self.store.open_order(self.pid, 7)  # 7 已广播
        self.assertIn("已广播过", str(ctx.exception))

    def test_only_one_pending_order(self):
        self._fail_everything()
        self.store.open_order(self.pid, 8)
        with self.assertRaises(tracker.TrackError) as ctx:
            self.store.open_order(self.pid, 9)
        self.assertIn("只能有一张待发单", str(ctx.exception))


class WithdrawalTests(TrackerTestBase):
    def _setup_pending(self):
        self.reg("0xAA", 7, tracker.TX_ORIGINAL)
        self.receipt("0xAA", tracker.RECEIPT_FAILURE)
        return self.store.open_order(self.pid, 8)

    def test_receipt_correction_to_success_withdraws_pending(self):
        order = self._setup_pending()
        out = self.receipt("0xAA", tracker.RECEIPT_SUCCESS)
        self.assertEqual(out["withdrawn_order_ids"], [order["id"]])
        refreshed = self.snap()["orders"][0]
        self.assertEqual(refreshed["status"], tracker.ORDER_WITHDRAWN)
        self.assertIn("成功", refreshed["withdraw_reason"])
        self.assertFalse(self.snap()["has_pending_order"])

    def test_receipt_cleared_withdraws_pending(self):
        order = self._setup_pending()
        out = self.clear(7)
        self.assertEqual(out["withdrawn_order_ids"], [order["id"]])
        self.assertEqual(
            self.snap()["orders"][0]["status"], tracker.ORDER_WITHDRAWN
        )

    def test_withdrawn_order_can_never_broadcast_even_after_re_eligibility(self):
        order = self._setup_pending()
        self.clear(7)  # 条件不成立 -> 撤回
        # 重新补回失败回执，资格恢复……
        self.receipt("0xAA", tracker.RECEIPT_FAILURE)
        self.assertTrue(self.snap()["all_broadcast_failed"])
        # ……但已撤回的单仍不可广播。
        with self.assertRaises(tracker.TrackError) as ctx:
            self.store.broadcast_order(order["id"], "0xCC")
        self.assertIn("已撤回", str(ctx.exception))

    def test_broadcast_order_survives_later_correction(self):
        order = self._setup_pending()
        self.store.broadcast_order(order["id"], "0xCC")
        # 广播后再把旧 nonce 改成成功：已广播的单留档，不动。
        self.receipt("0xAA", tracker.RECEIPT_SUCCESS)
        refreshed = self.snap()["orders"][0]
        self.assertEqual(refreshed["status"], tracker.ORDER_BROADCAST)
        self.assertEqual(refreshed["tx_hash"], "0xcc")


class BroadcastTests(TrackerTestBase):
    def _pending_order(self):
        self.reg("0xAA", 7, tracker.TX_ORIGINAL)
        self.receipt("0xAA", tracker.RECEIPT_FAILURE)
        return self.store.open_order(self.pid, 8)

    def test_broadcast_rechecks_current_receipts(self):
        order = self._pending_order()
        # 开单后、广播前把回执改成成功：待发单先被自动撤回（规则4），
        # 因此广播请求落到「已撤回不可广播」分支。
        out = self.receipt("0xAA", tracker.RECEIPT_SUCCESS)
        self.assertEqual(out["withdrawn_order_ids"], [order["id"]])
        with self.assertRaises(tracker.TrackError) as ctx:
            self.store.broadcast_order(order["id"], "0xCC")
        self.assertIn("已撤回", str(ctx.exception))
        self.assertEqual(
            self.snap()["orders"][0]["status"], tracker.ORDER_WITHDRAWN
        )

    def test_broadcast_rechecks_without_auto_withdraw_path(self):
        # 直接构造一个不经过自动撤回的不一致状态：先开单，再以另一笔同 nonce
        # 交易登记失败回执（仍是失败，不会触发撤回），随后把该 nonce 改成功
        # 的路径必然撤回；这里改为清除回执后立刻广播——清除同样会撤回。
        # 因此「广播前再核对」的独立价值体现在：资格判定函数本身可被直接调用。
        self.reg("0xAA", 7, tracker.TX_ORIGINAL)
        self.receipt("0xAA", tracker.RECEIPT_FAILURE)
        self.store.open_order(self.pid, 8)
        ok, reason = self.store._reissue_eligible(self.pid, "8")
        self.assertTrue(ok)
        # 模拟开单后 nonce 7 的回执被外部清掉：再核对即不通过。
        self.clear(7)
        ok, reason = self.store._reissue_eligible(self.pid, "8")
        self.assertFalse(ok)
        self.assertIn("尚无链上回执", reason)

    def test_broadcast_rejects_stale_pending_via_internal_recheck(self):
        # 直接改库制造「待发单仍在、但资格已不成立」的不一致状态，
        # 验证 broadcast_order 自身的再核对（不依赖自动撤回钩子）。
        order = self._pending_order()
        with self.store._lock:
            self.store._conn.execute(
                "UPDATE receipts SET status = ? WHERE payment_id = ?",
                (tracker.RECEIPT_SUCCESS, self.pid),
            )
            self.store._conn.commit()
        # 状态仍是 pending（绕过了业务钩子），但广播必须被再核对拦下。
        self.assertEqual(self.snap()["orders"][0]["status"], tracker.ORDER_PENDING)
        with self.assertRaises(tracker.TrackError) as ctx:
            self.store.broadcast_order(order["id"], "0xCC")
        self.assertIn("广播被拒", str(ctx.exception))
        # 被拒后单仍是待发（广播是原子拒绝，不附带状态迁移），可由回执更正钩子撤回。
        self.assertEqual(self.snap()["orders"][0]["status"], tracker.ORDER_PENDING)

    def test_successful_broadcast_registers_reissue_tx(self):
        order = self._pending_order()
        out = self.store.broadcast_order(order["id"], "0xCC")
        self.assertEqual(out["status"], tracker.ORDER_BROADCAST)
        self.assertIsNotNone(out["broadcast_at"])
        txs = self.snap()["transactions"]
        reissue = [t for t in txs if t["tx_type"] == tracker.TX_REISSUE]
        self.assertEqual(len(reissue), 1)
        self.assertEqual(reissue[0]["nonce"], "8")
        self.assertIn("8", self.snap()["broadcast_nonces"])

    def test_order_can_broadcast_only_once(self):
        order = self._pending_order()
        self.store.broadcast_order(order["id"], "0xCC")
        with self.assertRaises(tracker.TrackError) as ctx:
            self.store.broadcast_order(order["id"], "0xDD")
        self.assertIn("只能广播一次", str(ctx.exception))

    def test_broadcast_rejects_duplicate_hash(self):
        order = self._pending_order()
        with self.assertRaises(tracker.TrackError):
            self.store.broadcast_order(order["id"], "0xAA")  # 已登记的哈希

    def test_full_reissue_cycle_after_first_broadcast_fails(self):
        # 第一轮回补：nonce 7 失败 -> nonce 8 补发并广播，nonce 8 也失败；
        # 此时所有已广播 nonce 均失败，可用 nonce 9 再开一张单。
        self.reg("0xAA", 7, tracker.TX_ORIGINAL)
        self.receipt("0xAA", tracker.RECEIPT_FAILURE)
        o1 = self.store.open_order(self.pid, 8)
        self.store.broadcast_order(o1["id"], "0xBB")
        self.receipt("0xBB", tracker.RECEIPT_FAILURE)
        self.assertTrue(self.snap()["all_broadcast_failed"])
        o2 = self.store.open_order(self.pid, 9)
        self.assertEqual(o2["status"], tracker.ORDER_PENDING)
        self.store.broadcast_order(o2["id"], "0xCC")

    def test_pending_order_blocks_new_order_until_broadcast_or_withdrawn(self):
        self.reg("0xAA", 7, tracker.TX_ORIGINAL)
        self.receipt("0xAA", tracker.RECEIPT_FAILURE)
        self.store.open_order(self.pid, 8)
        # 广播后不再是待发单，且新 nonce 8 无回执 -> 不能立即开第二张；
        # 给 8 失败回执后才能开下一张。
        order = self.snap()["orders"][0]
        self.store.broadcast_order(order["id"], "0xBB")
        with self.assertRaises(tracker.TrackError):
            self.store.open_order(self.pid, 9)
        self.receipt("0xBB", tracker.RECEIPT_FAILURE)
        self.store.open_order(self.pid, 9)  # 不再抛异常


class DuplicateRiskTests(TrackerTestBase):
    def test_success_plus_pending_broadcast_warns(self):
        self.reg("0xAA", 7, tracker.TX_ORIGINAL)
        self.receipt("0xAA", tracker.RECEIPT_SUCCESS)
        self.reg("0xBB", 8, tracker.TX_REPLACEMENT)  # 已广播、无回执
        risks = self.store.duplicate_risk(self.pid)
        self.assertEqual(len(risks), 1)
        self.assertEqual(risks[0]["success_nonce"], "7")
        self.assertEqual(risks[0]["other_nonce"], "8")
        self.assertEqual(risks[0]["other_state"], "尚无回执")
        self.assertIn("重复付款风险", risks[0]["message"])

    def test_two_success_nonces_warn(self):
        self.reg("0xAA", 7, tracker.TX_ORIGINAL)
        self.receipt("0xAA", tracker.RECEIPT_SUCCESS)
        self.reg("0xBB", 8, tracker.TX_REPLACEMENT)
        self.receipt("0xBB", tracker.RECEIPT_SUCCESS)
        risks = self.store.duplicate_risk(self.pid)
        self.assertEqual(len(risks), 2)  # 双向各一条
        self.assertTrue(all(r["other_state"] == "成功回执" for r in risks))

    def test_success_plus_failure_no_warning(self):
        self.reg("0xAA", 7, tracker.TX_ORIGINAL)
        self.receipt("0xAA", tracker.RECEIPT_SUCCESS)
        self.reg("0xBB", 8, tracker.TX_REPLACEMENT)
        self.receipt("0xBB", tracker.RECEIPT_FAILURE)
        self.assertEqual(self.store.duplicate_risk(self.pid), [])

    def test_no_success_no_warning(self):
        self.reg("0xAA", 7, tracker.TX_ORIGINAL)
        self.receipt("0xAA", tracker.RECEIPT_FAILURE)
        self.assertEqual(self.store.duplicate_risk(self.pid), [])

    def test_risk_reflected_in_snapshot(self):
        self.reg("0xAA", 7, tracker.TX_ORIGINAL)
        self.receipt("0xAA", tracker.RECEIPT_SUCCESS)
        self.reg("0xBB", 8, tracker.TX_REPLACEMENT)
        self.assertTrue(self.snap()["duplicate_risks"])


class PersistenceTests(TrackerTestBase):
    def test_state_survives_reopen(self):
        self.reg("0xAA", 7, tracker.TX_ORIGINAL)
        self.receipt("0xAA", tracker.RECEIPT_FAILURE)
        order = self.store.open_order(self.pid, 8)
        self.store.broadcast_order(order["id"], "0xBB")
        self.store.close()

        reopened = tracker.TrackingStore(self.db_path)
        try:
            p = reopened.snapshot()["payments"][0]
            self.assertEqual(p["sender"], "alice")
            self.assertEqual(p["broadcast_nonces"], ["7", "8"])
            self.assertEqual(p["receipts"][0]["status"], "failure")
            self.assertEqual(p["orders"][0]["status"], tracker.ORDER_BROADCAST)
            self.assertEqual(p["orders"][0]["tx_hash"], "0xbb")
        finally:
            reopened.close()

    def test_withdrawn_order_persists_and_stays_blocked(self):
        self.reg("0xAA", 7, tracker.TX_ORIGINAL)
        self.receipt("0xAA", tracker.RECEIPT_FAILURE)
        order = self.store.open_order(self.pid, 8)
        self.clear(7)  # 撤回
        self.store.close()

        reopened = tracker.TrackingStore(self.db_path)
        try:
            self.assertEqual(
                reopened.snapshot()["payments"][0]["orders"][0]["status"],
                tracker.ORDER_WITHDRAWN,
            )
            with self.assertRaises(tracker.TrackError):
                reopened.broadcast_order(order["id"], "0xCC")
        finally:
            reopened.close()


class ValidationTests(TrackerTestBase):
    def test_nonce_parsing(self):
        self.assertEqual(tracker.parse_nonce("1_000"), 1000)
        self.assertEqual(tracker.parse_nonce(" 7 "), 7)
        for bad in ("", "  ", "abc", "-1", 1.5, None, True):
            with self.assertRaises(tracker.TrackError):
                tracker.parse_nonce(bad)

    def test_track_validation(self):
        for bad in (
            payment_payload(sender="  "),
            payment_payload(gas=0),
            payment_payload(deadline=0),
            payment_payload(deadline=5),
            payment_payload(nonce="x"),
        ):
            with self.assertRaises(tracker.TrackError):
                self.store.track_payment(bad)

    def test_unknown_payment_operations(self):
        with self.assertRaises(tracker.TrackError):
            self.store.register_tx(999, "0xAA", 1)
        with self.assertRaises(tracker.TrackError):
            self.store.set_receipt(999, "0xAA", "success")
        with self.assertRaises(tracker.TrackError):
            self.store.open_order(999, 1)


class InterleavingScenarioTests(TrackerTestBase):
    """端到端：回执更正与广播交错的完整剧本。"""

    def test_interleaved_receipt_and_broadcast_story(self):
        # 1) 登记原交易（nonce 7），先无回执：开单被拒。
        self.reg("0xAA", 7, tracker.TX_ORIGINAL)
        with self.assertRaises(tracker.TrackError):
            self.store.open_order(self.pid, 8)

        # 2) 原交易失败 -> 可用新 nonce 8 开待发单。
        self.receipt("0xAA", tracker.RECEIPT_FAILURE)
        order = self.store.open_order(self.pid, 8)

        # 3) 广播前来了同 nonce 7 的替代交易，标记成功 -> 待发单自动撤回。
        self.reg("0xBB", 7, tracker.TX_REPLACEMENT)
        out = self.receipt("0xBB", tracker.RECEIPT_SUCCESS)
        self.assertEqual(out["withdrawn_order_ids"], [order["id"]])

        # 4) 重复付款风险提示：7 成功，在途……这里 7 自己成功，没有第二个已广播
        #    nonce，故无风险；再登记一个在途 nonce 9 后出现风险。
        self.reg("0xCC", 9, tracker.TX_REPLACEMENT)
        risks = self.store.duplicate_risk(self.pid)
        self.assertTrue(any(r["other_nonce"] == "9" for r in risks))
        # 在途 nonce 9 失败落定，风险解除。
        self.receipt("0xCC", tracker.RECEIPT_FAILURE)
        self.assertEqual(self.store.duplicate_risk(self.pid), [])

        # 5) 撤回单不可广播（哪怕之后 7 又被更正回失败、资格恢复）。
        self.receipt("0xBB", tracker.RECEIPT_FAILURE)
        with self.assertRaises(tracker.TrackError):
            self.store.broadcast_order(order["id"], "0xDD")

        # 6) 重新开一张单（新 nonce 10）并成功广播；广播只允许一次。
        order2 = self.store.open_order(self.pid, 10)
        self.store.broadcast_order(order2["id"], "0xEE")
        with self.assertRaises(tracker.TrackError):
            self.store.broadcast_order(order2["id"], "0xFF")

        # 7) 广播后 nonce 10 无回执：再开单被拒；登记失败回执后可开下一张。
        with self.assertRaises(tracker.TrackError):
            self.store.open_order(self.pid, 11)
        self.receipt("0xEE", tracker.RECEIPT_FAILURE)
        order3 = self.store.open_order(self.pid, 11)
        self.assertEqual(order3["status"], tracker.ORDER_PENDING)

        # 8) 清除 nonce 10 的回执 -> 待发单再次被自动撤回。
        out = self.clear(10)
        self.assertEqual(out["withdrawn_order_ids"], [order3["id"]])
        statuses = [o["status"] for o in self.snap()["orders"]]
        self.assertEqual(
            statuses,
            [tracker.ORDER_WITHDRAWN, tracker.ORDER_BROADCAST, tracker.ORDER_WITHDRAWN],
        )


class CrossPaymentTests(unittest.TestCase):
    """不同付款（不同发送方）之间状态隔离。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = tracker.TrackingStore(
            os.path.join(self.tmp.name, "cross.sqlite3")
        )
        self.a = self.store.track_payment(
            payment_payload(sender="alice", nonce=0, label="A")
        )["id"]
        self.b = self.store.track_payment(
            payment_payload(sender="bob", nonce=0, label="B")
        )["id"]

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_receipts_and_orders_scoped_per_payment(self):
        # alice 的 nonce 0 广播失败；bob 完全没动。
        self.store.register_tx(self.a, "0xA0", 0, tracker.TX_ORIGINAL)
        self.store.set_receipt(self.a, "0xA0", tracker.RECEIPT_FAILURE)
        order = self.store.open_order(self.a, 1)
        self.assertEqual(order["status"], tracker.ORDER_PENDING)
        # bob 不受 alice 回执影响：他没有任何已广播 nonce。
        snap_b = next(p for p in self.store.snapshot()["payments"] if p["id"] == self.b)
        self.assertEqual(snap_b["broadcast_nonces"], [])
        self.assertEqual(snap_b["duplicate_risks"], [])

    def test_same_nonce_independent_across_payments(self):
        # 两个付款都用 nonce 0，互不干扰；哈希全局唯一仍生效。
        self.store.register_tx(self.a, "0xA0", 0, tracker.TX_ORIGINAL)
        self.store.register_tx(self.b, "0xB0", 0, tracker.TX_ORIGINAL)
        self.store.set_receipt(self.a, "0xA0", tracker.RECEIPT_SUCCESS)
        self.store.set_receipt(self.b, "0xB0", tracker.RECEIPT_FAILURE)
        snaps = {p["id"]: p for p in self.store.snapshot()["payments"]}
        self.assertEqual(snaps[self.a]["receipts"][0]["status"], "success")
        self.assertEqual(snaps[self.b]["receipts"][0]["status"], "failure")
        with self.assertRaises(tracker.TrackError):
            self.store.register_tx(self.b, "0xA0", 0)  # 全局哈希唯一

    def test_withdrawal_of_one_payment_keeps_other_intact(self):
        self.store.register_tx(self.a, "0xA0", 0, tracker.TX_ORIGINAL)
        self.store.set_receipt(self.a, "0xA0", tracker.RECEIPT_FAILURE)
        order_a = self.store.open_order(self.a, 1)
        self.store.register_tx(self.b, "0xB0", 0, tracker.TX_ORIGINAL)
        self.store.set_receipt(self.b, "0xB0", tracker.RECEIPT_FAILURE)
        order_b = self.store.open_order(self.b, 1)
        # alice 回执更正成功：只撤回 alice 的单。
        out = self.store.set_receipt(self.a, "0xA0", tracker.RECEIPT_SUCCESS)
        self.assertEqual(out["withdrawn_order_ids"], [order_a["id"]])
        snaps = {p["id"]: p for p in self.store.snapshot()["payments"]}
        self.assertEqual(
            snaps[self.a]["orders"][0]["status"], tracker.ORDER_WITHDRAWN
        )
        self.assertEqual(
            snaps[self.b]["orders"][0]["id"], order_b["id"]
        )
        self.assertEqual(
            snaps[self.b]["orders"][0]["status"], tracker.ORDER_PENDING
        )


class NoBroadcastEdgeTests(TrackerTestBase):
    def test_vacuous_all_failed_when_nothing_broadcast(self):
        # 字面规则：没有已广播 nonce 时，「每个已广播 nonce 都失败」为空真；
        # 但快照的 all_broadcast_failed 要求至少一个已广播 nonce，避免误导 UI。
        self.assertFalse(self.snap()["all_broadcast_failed"])
        order = self.store.open_order(self.pid, 8)  # 空真：允许开单
        self.assertEqual(order["status"], tracker.ORDER_PENDING)

    def test_suggested_fresh_nonce(self):
        self.assertEqual(self.snap()["suggested_fresh_nonce"], "0")
        self.reg("0xAA", 7, tracker.TX_ORIGINAL)
        self.assertEqual(self.snap()["suggested_fresh_nonce"], "8")
        self.reg("0xBB", 12, tracker.TX_REPLACEMENT)
        self.assertEqual(self.snap()["suggested_fresh_nonce"], "13")


if __name__ == "__main__":
    unittest.main()
