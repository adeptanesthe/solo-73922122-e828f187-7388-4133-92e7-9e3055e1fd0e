"""Tests for the planner.  Stdlib unittest only, no extra dependencies.

Run:  python3 -m unittest discover -s tests -v
"""

import itertools
import json
import os
import random
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import planner  # noqa: E402


def make(rows):
    return [planner.Payment(i, s, n, g, f, d) for i, (s, n, g, f, d) in enumerate(rows)]


# ---------------------------------------------------------------------------
# Reference solver: exhaustive over all ordered block sequences, no pruning.
# Deliberately written differently from the planner's memoised search.
# ---------------------------------------------------------------------------

def reference_on_time(base_fee, target_gas, rows):
    pays = make(rows)
    gas_limit = 2 * target_gas
    senders = sorted({p.sender for p in pays})
    chains = {}
    for s in senders:
        txs = sorted([p for p in pays if p.sender == s], key=lambda p: p.nonce)
        run, expect = [], None
        for p in txs:
            if expect is None:
                expect = p.nonce
            if p.nonce != expect:
                break
            run.append(p)
            expect += 1
        chains[s] = run

    def opts(s, pos, fee):
        out = [()]
        seq, gas = [], 0
        for p in chains[s][pos:]:
            if p.fee_cap < fee:
                break
            gas += p.gas
            if gas > gas_limit:
                break
            seq.append(p.index)
            out.append(tuple(seq))
        return out

    def rec(step, pos, fee):
        if step > 4:
            return 0
        best = 0
        for combo in itertools.product(*[opts(s, pos[s], fee) for s in senders]):
            gas = sum(pays[i].gas for part in combo for i in part)
            if gas > gas_limit:
                continue
            here = sum(1 for part in combo for i in part if step <= pays[i].deadline)
            npos = {s: pos[s] + len(combo[k]) for k, s in enumerate(senders)}
            best = max(best, here + rec(step + 1, npos, planner.next_base_fee(fee, gas, target_gas)))
        return best

    return rec(1, {s: 0 for s in senders}, base_fee)


class BaseFeeTests(unittest.TestCase):
    def test_at_target_is_unchanged(self):
        self.assertEqual(planner.next_base_fee(1000, 100, 100), 1000)

    def test_increase_floored(self):
        # 1000 * (200-100) // 100 // 8 = 125
        self.assertEqual(planner.next_base_fee(1000, 200, 100), 1125)

    def test_decrease_floored(self):
        # 1000 * (100-50) // 100 // 8 = 62
        self.assertEqual(planner.next_base_fee(1000, 50, 100), 938)

    def test_tiny_increase_still_plus_one(self):
        # 1 * 1 // 100 // 8 == 0 -> spec floor keeps +1
        self.assertEqual(planner.next_base_fee(1, 101, 100), 2)

    def test_decrease_never_negative(self):
        # 5 - 5*(10-0)//10//8 = 5, still positive; a huge base with zero usage
        # only ever shrinks by 1/8, so the floor is a guard, not a usual path.
        self.assertEqual(planner.next_base_fee(5, 0, 10), 5)
        self.assertGreaterEqual(planner.next_base_fee(1, 0, 10), 0)

    def test_huge_values_exact(self):
        big = 10**30
        self.assertEqual(
            planner.next_base_fee(big, 200, 100), big + (big * 100 // 100 // 8)
        )


class ValidationTests(unittest.TestCase):
    def test_rejects_more_than_ten(self):
        payload = {
            "base_fee": 1,
            "target_gas": 1,
            "payments": [
                {"sender": "a", "nonce": i, "gas": 1, "fee_cap": 1, "deadline": 1}
                for i in range(11)
            ],
        }
        with self.assertRaises(planner.PlanError):
            planner.parse_inputs(payload)

    def test_rejects_duplicate_nonce_same_sender(self):
        payload = {
            "base_fee": 1,
            "target_gas": 1,
            "payments": [
                {"sender": "a", "nonce": 1, "gas": 1, "fee_cap": 1, "deadline": 1},
                {"sender": "a", "nonce": 1, "gas": 1, "fee_cap": 1, "deadline": 2},
            ],
        }
        with self.assertRaises(planner.PlanError):
            planner.parse_inputs(payload)

    def test_same_nonce_different_sender_ok(self):
        payload = {
            "base_fee": 1,
            "target_gas": 1,
            "payments": [
                {"sender": "a", "nonce": 1, "gas": 1, "fee_cap": 1, "deadline": 1},
                {"sender": "b", "nonce": 1, "gas": 1, "fee_cap": 1, "deadline": 1},
            ],
        }
        base, target, pays = planner.parse_inputs(payload)
        self.assertEqual(len(pays), 2)

    def test_deadline_range(self):
        for bad in (0, 5):
            payload = {
                "base_fee": 1,
                "target_gas": 1,
                "payments": [
                    {"sender": "a", "nonce": 0, "gas": 1, "fee_cap": 1, "deadline": bad}
                ],
            }
            with self.assertRaises(planner.PlanError):
                planner.parse_inputs(payload)

    def test_string_numbers_accepted(self):
        payload = {
            "base_fee": "1_000",
            "target_gas": " 100 ",
            "payments": [
                {"sender": "a", "nonce": "0", "gas": "1", "fee_cap": "2000", "deadline": "4"}
            ],
        }
        base, target, pays = planner.parse_inputs(payload)
        self.assertEqual((base, target, pays[0].nonce, pays[0].deadline), (1000, 100, 0, 4))


class MechanicsTests(unittest.TestCase):
    def test_nonce_order_within_block(self):
        # Same block order must be (sender, nonce); submissions are reversed.
        res = planner.plan(
            10, 100,
            make([("a", 1, 10, 100, 4), ("a", 0, 10, 100, 4), ("b", 0, 10, 100, 4)]),
        )
        pays = make([("a", 1, 10, 100, 4), ("a", 0, 10, 100, 4), ("b", 0, 10, 100, 4)])
        idxs = res.blocks[0].tx_indices
        keys = [(pays[i].sender, pays[i].nonce) for i in idxs]
        self.assertEqual(keys, sorted(keys))

    def test_nonce_gap_blocks_later_nonces(self):
        res = planner.plan(10, 100, make([("a", 0, 10, 100, 1), ("a", 2, 10, 100, 1)]))
        self.assertEqual(res.unplaced, [1])
        reasons = planner.result_to_dict(res, make([("a", 0, 10, 100, 1), ("a", 2, 10, 100, 1)]), 100)
        self.assertIn("nonce", reasons["not_on_time"][0]["reason"])

    def test_oversize_gas_unplaced(self):
        res = planner.plan(10, 100, make([("a", 0, 300, 100, 1)]))
        self.assertEqual(res.unplaced, [0])

    def test_fee_cap_below_every_base_fee(self):
        res = planner.plan(100, 100, make([("a", 0, 10, 50, 1)]))
        self.assertEqual(res.on_time_count, 0)
        self.assertEqual(res.unplaced, [0])

    def test_empty_blocks_allowed_then_cheaper_block(self):
        # Base 100 too high for cap 90; when block 1 is empty the base drops and
        # the payment fits in block 2.
        res = planner.plan(100, 100, make([("a", 0, 10, 90, 2)]))
        self.assertEqual(res.on_time, [0])
        self.assertEqual(res.blocks[0].gas_used, 0)
        self.assertIn(0, res.blocks[1].tx_indices)

    def test_gas_limit_two_times_target(self):
        rows = [(s, 0, 100, 10, 1) for s in "abc"]
        res = planner.plan(10, 100, make(rows))
        self.assertEqual(res.blocks[0].gas_used, 200)
        self.assertEqual(len(res.blocks[0].tx_indices), 2)
        self.assertLessEqual(max(b.gas_used for b in res.blocks), 200)

    def test_late_inclusion_keeps_nonce_chain(self):
        rows = [("a", 0, 10, 10, 1), ("a", 1, 10, 10, 1)]
        res = planner.plan(10, 100, make(rows))
        # both overdue after block 1? no: both can go in block 1 -> on time
        self.assertEqual(res.on_time_count, 2)

    def test_deterministic(self):
        rows = [("a", n, 30, 100, (n % 4) + 1) for n in range(5)]
        rows += [("b", n, 30, 100, (n % 3) + 1) for n in range(3)]
        first = planner.plan(10, 100, make(rows))
        for _ in range(5):
            other = planner.plan(10, 100, make(rows))
            self.assertEqual(
                [b.tx_indices for b in first.blocks], [b.tx_indices for b in other.blocks]
            )

    def test_base_fee_chain_matches_blocks(self):
        rows = [("a", n, 60, 100, 4) for n in range(4)]
        res = planner.plan(10, 100, make(rows))
        fee = 10
        for b in res.blocks:
            self.assertEqual(b.base_fee, fee)
            fee = planner.next_base_fee(b.base_fee, b.gas_used, 100)
            self.assertEqual(b.base_fee_next, fee)

    def test_deadline_semantics(self):
        # deadline 1 tx must appear in block 1 to be on time
        res = planner.plan(10, 100, make([("a", 0, 10, 10, 1)]))
        self.assertEqual(res.on_time, [0])
        # Target gas 10 -> block limit 20, each tx uses 10: two fit in block 1,
        # the third must use block 2.  Only two can ever be on time.
        rows = [("a", 0, 10, 10, 1), ("b", 0, 10, 10, 1), ("c", 0, 10, 10, 1)]
        res = planner.plan(10, 10, make(rows))
        self.assertEqual(res.on_time_count, 2)
        self.assertEqual(len(res.blocks[0].tx_indices), 2)


class OptimalityTests(unittest.TestCase):
    """Compare against an independent exhaustive solver on random inputs."""

    def test_random_against_reference(self):
        rng = random.Random(20261129)
        for _ in range(250):
            senders = rng.sample(["A", "B", "C"], rng.randint(1, 3))
            rows = []
            for s in senders:
                k = rng.randint(1, 3)
                start = rng.randint(0, 2)
                for n in range(start, start + k):
                    if len(rows) >= 7:
                        break
                    rows.append(
                        (s, n, rng.randint(1, 5), rng.randint(0, 12), rng.randint(1, 4))
                    )
            if not rows:
                continue
            base = rng.randint(0, 12)
            target = rng.choice([2, 3, 5, 8])
            got = planner.plan(base, target, make(rows)).on_time_count
            want = reference_on_time(base, target, rows)
            self.assertEqual(
                got, want, msg=f"base={base} target={target} rows={rows}"
            )

    def test_reference_agrees_on_samples(self):
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        sdir = os.path.join(here, "samples")
        for name in sorted(os.listdir(sdir)):
            if not name.endswith(".json"):
                continue
            with open(os.path.join(sdir, name), encoding="utf-8") as fh:
                data = json.load(fh)
            base, target, pays = planner.parse_inputs(data)
            rows = [(p.sender, p.nonce, p.gas, p.fee_cap, p.deadline) for p in pays]
            res = planner.plan(base, target, pays)
            self.assertEqual(
                res.on_time_count, reference_on_time(base, target, rows), msg=name
            )


class SampleExpectations(unittest.TestCase):
    """Lock down the documented outcomes of the bundled samples."""

    def _run(self, name):
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(here, "samples", name), encoding="utf-8") as fh:
            data = json.load(fh)
        base, target, pays = planner.parse_inputs(data)
        return planner.result_to_dict(planner.plan(base, target, pays), pays, target)

    def test_standard(self):
        out = self._run("01-standard.json")
        self.assertEqual(out["on_time_count"], 5)
        self.assertEqual([b["number"] for b in out["blocks"]], [1, 2, 3, 4])
        self.assertEqual([len(b["txs"]) for b in out["blocks"]], [1, 2, 1, 2])
        self.assertEqual(out["not_on_time"][0]["label"], "P6")

    def test_capacity(self):
        out = self._run("02-capacity.json")
        self.assertEqual(out["on_time_count"], 5)
        self.assertEqual([len(b["txs"]) for b in out["blocks"]], [2, 2, 1, 1])

    def test_empty_first_block(self):
        out = self._run("03-empty-first-block.json")
        self.assertEqual(out["on_time_count"], 2)
        self.assertEqual(out["blocks"][0]["txs"], [])
        self.assertEqual(out["blocks"][1]["base_fee"], "43750000000")
        self.assertEqual(out["blocks"][0]["base_fee"], "50000000000")
        self.assertEqual(out["not_on_time"][0]["status"], "late")

    def test_gap_and_oversize(self):
        out = self._run("04-gap-and-oversize.json")
        self.assertEqual(out["on_time_count"], 3)
        labels = {x["label"]: x["status"] for x in out["not_on_time"]}
        self.assertEqual(labels, {"P3": "unplaced", "P4": "unplaced"})


class AppTests(unittest.TestCase):
    def setUp(self):
        import app

        app.app.config.update(TESTING=True)
        self.client = app.app.test_client()

    def test_index_ok(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("付款入块试排", r.get_data(as_text=True))

    def test_sample_listing_and_fetch(self):
        r = self.client.get("/api/samples/01-standard.json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["target_gas"], 300000)

    def test_sample_traversal_rejected(self):
        r = self.client.get("/api/samples/..%2Fapp.py")
        self.assertEqual(r.status_code, 404)

    def test_plan_endpoint(self):
        payload = {
            "base_fee": "20000000000",
            "target_gas": "300000",
            "payments": [
                {"sender": "a", "nonce": 0, "gas": 21000, "fee_cap": 30000000000, "deadline": 1}
            ],
        }
        r = self.client.post("/api/plan", json=payload)
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertEqual(body["on_time_count"], 1)
        # Big integers must be exact strings on the wire.
        self.assertEqual(body["blocks"][0]["base_fee"], "20000000000")

    def test_plan_endpoint_validation(self):
        r = self.client.post("/api/plan", json={"base_fee": 1, "target_gas": 1, "payments": []})
        self.assertEqual(r.status_code, 400)
        self.assertIn("error", r.get_json())

    def test_plan_endpoint_bad_json(self):
        r = self.client.post("/api/plan", data="not json", content_type="application/json")
        self.assertEqual(r.status_code, 400)

    def test_healthz(self):
        self.assertEqual(self.client.get("/healthz").get_json(), {"ok": True})


if __name__ == "__main__":
    unittest.main()
