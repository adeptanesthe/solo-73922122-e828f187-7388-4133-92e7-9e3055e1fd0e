"""HTTP 层测试：补发跟踪 API 的端到端路径与错误码。

每个用例把 TRACKING_DB 指到独立临时库，并重置 app 的惰性单例。
运行： PYTHONPATH=/tmp/pylibs python3 -m unittest tests.test_app_tracking -v
"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app  # noqa: E402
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


class AppTrackingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        app.TRACKING_DB = os.path.join(self.tmp.name, "http.sqlite3")
        app._store = None
        app.app.config.update(TESTING=True)
        self.client = app.app.test_client()

    def tearDown(self):
        if app._store is not None:
            app._store.close()
        app._store = None
        self.tmp.cleanup()

    def test_empty_snapshot(self):
        r = self.client.get("/api/tracking")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json(), {"payments": []})

    def test_full_happy_path_over_http(self):
        # 1) 纳入跟踪
        r = self.client.post("/api/tracking/payments", json=payment_payload())
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        pid = r.get_json()["payment"]["id"]

        # 2) 登记原交易哈希
        r = self.client.post(
            f"/api/tracking/payments/{pid}/transactions",
            json={"tx_hash": "0xAA", "nonce": 7, "tx_type": "original"},
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["transaction"]["tx_hash"], "0xaa")

        # 3) 无回执时开单 -> 400
        r = self.client.post(
            f"/api/tracking/payments/{pid}/orders", json={"nonce": 8}
        )
        self.assertEqual(r.status_code, 400)
        self.assertIn("回执", r.get_json()["error"])

        # 4) 标记失败 -> 开单成功
        r = self.client.post(
            f"/api/tracking/payments/{pid}/receipts",
            json={"tx_hash": "0xAA", "status": "failure"},
        )
        self.assertEqual(r.status_code, 200)
        r = self.client.post(
            f"/api/tracking/payments/{pid}/orders", json={"nonce": 8}
        )
        self.assertEqual(r.status_code, 200)
        order_id = r.get_json()["order"]["id"]

        # 5) 广播
        r = self.client.post(
            f"/api/tracking/orders/{order_id}/broadcast", json={"tx_hash": "0xBB"}
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["order"]["status"], "broadcast")

        # 6) 重复广播 -> 400
        r = self.client.post(
            f"/api/tracking/orders/{order_id}/broadcast", json={"tx_hash": "0xCC"}
        )
        self.assertEqual(r.status_code, 400)
        self.assertIn("只能广播一次", r.get_json()["error"])

        # 7) 快照包含全部实体
        snap = self.client.get("/api/tracking").get_json()["payments"][0]
        self.assertEqual(snap["broadcast_nonces"], ["7", "8"])
        self.assertEqual(len(snap["transactions"]), 2)
        self.assertEqual(snap["orders"][0]["tx_hash"], "0xbb")

    def test_auto_withdrawal_over_http(self):
        pid = self.client.post(
            "/api/tracking/payments", json=payment_payload()
        ).get_json()["payment"]["id"]
        self.client.post(
            f"/api/tracking/payments/{pid}/transactions",
            json={"tx_hash": "0xAA", "nonce": 7, "tx_type": "original"},
        )
        self.client.post(
            f"/api/tracking/payments/{pid}/receipts",
            json={"tx_hash": "0xAA", "status": "failure"},
        )
        order_id = self.client.post(
            f"/api/tracking/payments/{pid}/orders", json={"nonce": 8}
        ).get_json()["order"]["id"]

        # 回执更正为成功 -> 响应里带撤回单号
        r = self.client.post(
            f"/api/tracking/payments/{pid}/receipts",
            json={"tx_hash": "0xAA", "status": "success"},
        )
        self.assertEqual(r.get_json()["withdrawn_order_ids"], [order_id])

        # 撤回单广播 -> 400
        r = self.client.post(
            f"/api/tracking/orders/{order_id}/broadcast", json={"tx_hash": "0xDD"}
        )
        self.assertEqual(r.status_code, 400)
        self.assertIn("已撤回", r.get_json()["error"])

    def test_clear_receipt_endpoint(self):
        pid = self.client.post(
            "/api/tracking/payments", json=payment_payload()
        ).get_json()["payment"]["id"]
        self.client.post(
            f"/api/tracking/payments/{pid}/transactions",
            json={"tx_hash": "0xAA", "nonce": 7, "tx_type": "original"},
        )
        self.client.post(
            f"/api/tracking/payments/{pid}/receipts",
            json={"tx_hash": "0xAA", "status": "success"},
        )
        r = self.client.delete(f"/api/tracking/payments/{pid}/receipts/7")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["cleared_nonce"], "7")
        # 再删一次 -> 404 语义用 400 表达（业务错误统一 400）
        r = self.client.delete(f"/api/tracking/payments/{pid}/receipts/7")
        self.assertEqual(r.status_code, 400)

    def test_duplicate_risk_in_snapshot(self):
        pid = self.client.post(
            "/api/tracking/payments", json=payment_payload()
        ).get_json()["payment"]["id"]
        for h, n, st in (("0xAA", 7, "success"), ("0xBB", 8, None)):
            self.client.post(
                f"/api/tracking/payments/{pid}/transactions",
                json={"tx_hash": h, "nonce": n, "tx_type": "replacement"},
            )
            if st:
                self.client.post(
                    f"/api/tracking/payments/{pid}/receipts",
                    json={"tx_hash": h, "status": st},
                )
        snap = self.client.get("/api/tracking").get_json()["payments"][0]
        self.assertTrue(snap["duplicate_risks"])

    def test_validation_errors(self):
        # 坏 JSON
        r = self.client.post(
            "/api/tracking/payments", data="nope", content_type="application/json"
        )
        self.assertEqual(r.status_code, 400)
        # 字段缺失
        r = self.client.post("/api/tracking/payments", json={"sender": ""})
        self.assertEqual(r.status_code, 400)
        # 未知付款
        r = self.client.post(
            "/api/tracking/payments/999/transactions",
            json={"tx_hash": "0xAA", "nonce": 1},
        )
        self.assertEqual(r.status_code, 400)
        # 坏回执状态
        r = self.client.post(
            "/api/tracking/payments/999/receipts",
            json={"tx_hash": "0xAA", "status": "maybe"},
        )
        self.assertEqual(r.status_code, 400)

    def test_reopen_keeps_state(self):
        pid = self.client.post(
            "/api/tracking/payments", json=payment_payload()
        ).get_json()["payment"]["id"]
        self.client.post(
            f"/api/tracking/payments/{pid}/transactions",
            json={"tx_hash": "0xAA", "nonce": 7, "tx_type": "original"},
        )
        self.client.post(
            f"/api/tracking/payments/{pid}/receipts",
            json={"tx_hash": "0xAA", "status": "failure"},
        )
        order_id = self.client.post(
            f"/api/tracking/payments/{pid}/orders", json={"nonce": 8}
        ).get_json()["order"]["id"]
        self.client.post(
            f"/api/tracking/orders/{order_id}/broadcast",
            json={"tx_hash": "0xBB"},
        )
        app._store.close()
        app._store = None
        snap = self.client.get("/api/tracking").get_json()["payments"][0]
        self.assertEqual(snap["orders"][0]["status"], "broadcast")
        self.assertEqual(snap["broadcast_nonces"], ["7", "8"])


if __name__ == "__main__":
    unittest.main()
