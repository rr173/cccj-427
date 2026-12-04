"""Tests for the cash shift / voucher / settlement subsystem.

Runs the real Center + one cash-capable Window as in-process HTTP services on
ephemeral ports with a fresh temp data dir per test.

Run:  python3 -I -m unittest tests.test_cash -v
"""

import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from museum.center_server import Center  # noqa: E402
from museum.window_server import Window  # noqa: E402
from museum.common import serve, http_json  # noqa: E402

WID = "W-ZC"
ZID = "ZC"


class CashStack:
    def __init__(self):
        self.tmp = tempfile.mkdtemp(prefix="museum-cash-test-")
        self.secret = "cash-unit-secret"
        self.center = Center(os.path.join(self.tmp, "center"), self.secret)
        self.cs = serve(self.center.app, "127.0.0.1", 0)
        threading.Thread(target=self.cs.serve_forever, daemon=True).start()
        self.center.start_background()
        self.curl = f"http://127.0.0.1:{self.cs.server_address[1]}"

        self.w = Window(os.path.join(self.tmp, WID), WID, ZID, self.curl, self.secret)
        self.ws = serve(self.w.app, "127.0.0.1", 0)
        threading.Thread(target=self.ws.serve_forever, daemon=True).start()
        self.w.start_background()
        self.wurl = f"http://127.0.0.1:{self.ws.server_address[1]}"

        self.post_c("/admin/zones", {"zone_id": ZID, "name": "现金测试厅"})
        self.post_c("/windows/register",
                    {"window_id": WID, "zone_id": ZID, "base_url": self.wurl})

    # -- http helpers -----------------------------------------------------
    def post_w(self, path, body, timeout=10):
        return http_json("POST", self.wurl + path, body=body, timeout=timeout)

    def get_w(self, path):
        return http_json("GET", self.wurl + path, timeout=10)

    def post_c(self, path, body, timeout=10):
        return http_json("POST", self.curl + path, body=body, timeout=timeout)

    def get_c(self, path):
        return http_json("GET", self.curl + path, timeout=10)

    # -- domain helpers ---------------------------------------------------
    def session(self, sid, capacity=20):
        st, obj = self.post_w("/window/sessions",
                               {"session_id": sid, "capacity": capacity, "title": sid})
        assert st == 200, (st, obj)
        return obj["session"]

    def open_shift(self, rid=None, operator="出纳甲"):
        body = {"operator": operator}
        if rid:
            body["request_id"] = rid
        st, obj = self.post_w("/cash/shifts/open", body)
        assert st == 200, (st, obj)
        return obj["shift"]

    def close_shift(self, sid, counted, rid=None):
        body = {"counted_net_cents": counted}
        if rid:
            body["request_id"] = rid
        st, obj = self.post_w(f"/cash/shifts/{sid}/close", body)
        assert st == 200, (st, obj)
        return obj["voucher"]

    def cash_sale(self, rid, sid, shift, qty, unit, **kw):
        body = {"request_id": rid, "shift_id": shift, "session_id": sid,
                "qty": qty, "unit_price_cents": unit}
        body.update(kw)
        return self.post_w("/cash/sales", body)

    def cash_refund(self, rid, shift, ticket, qty, **kw):
        body = {"request_id": rid, "shift_id": shift,
                "ticket_id": ticket, "qty": qty}
        body.update(kw)
        return self.post_w("/cash/refunds", body)

    def plain_sale(self, rid, sid, qty):
        return self.post_w("/window/ordinary-tickets",
                           {"request_id": rid, "session_id": sid, "qty": qty})

    def submit_voucher(self, voucher):
        return self.post_c("/cash/vouchers", voucher)

    def shift_status(self, refs):
        return self.post_c("/cash/shift-status", {"shifts": refs})

    def settlement(self, sid, seqs, create=True):
        return self.post_c("/cash/settlements",
                           {"settlement_id": sid,
                            "shifts": [{"window_id": WID, "shift_seq": s} for s in seqs]})

    def reconcile(self):
        st, obj = self.get_w("/admin/reconcile")
        assert st == 200, (st, obj)
        return obj

    def stop(self):
        try:
            self.w.stop()
            self.ws.shutdown()
            self.ws.server_close()
        except Exception:
            pass
        try:
            self.center.stop()
            self.cs.shutdown()
            self.cs.server_close()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)


class CashShiftTests(unittest.TestCase):
    def setUp(self):
        self.s = CashStack()

    def tearDown(self):
        self.s.stop()

    # ------------------------------------------------------------------
    def test_01_open_sequential_single_open_and_fixed_voucher(self):
        s = self.s
        s.session("S1", 10)
        sh1 = s.open_shift("OPEN-1")
        self.assertEqual(sh1["seq"], 1)
        self.assertEqual(sh1["state"], "OPEN")
        self.assertEqual(sh1["window_id"], WID)

        # same request id + same content replays the same shift
        st, again = s.post_w("/cash/shifts/open",
                             {"request_id": "OPEN-1", "operator": "出纳甲"})
        self.assertEqual(st, 200)
        self.assertTrue(again["duplicate"])
        self.assertEqual(again["shift"]["shift_id"], sh1["shift_id"])

        # a second concurrent-ish open while one is open is rejected
        st, obj = s.post_w("/cash/shifts/open", {"operator": "出纳乙"})
        self.assertEqual(st, 409)
        self.assertEqual(obj["code"], "SHIFT_ALREADY_OPEN")
        self.assertEqual(obj["current_shift"]["shift_id"], sh1["shift_id"])

        # close with zero transactions: expected 0; counted may be any int
        v1 = s.close_shift(sh1["shift_id"], 1000, "CLOSE-1")
        self.assertEqual(v1["voucher_id"], f"VCH-{WID}-0001")
        self.assertEqual(v1["shift_seq"], 1)
        self.assertEqual(v1["expected_net_cents"], 0)
        self.assertEqual(v1["counted_net_cents"], 1000)
        self.assertEqual(v1["difference_cents"], 1000)
        self.assertEqual(v1["entries"], [])
        self.assertTrue(v1["voucher_hash"])

        # closing again (even with a different counted figure) returns the
        # fixed voucher and never rewrites it.
        st, closed_again = s.post_w(f"/cash/shifts/{sh1['shift_id']}/close",
                                    {"counted_net_cents": 999,
                                     "request_id": "CLOSE-RETRY"})
        self.assertEqual(st, 200)
        self.assertTrue(closed_again["duplicate"])
        self.assertEqual(closed_again["voucher"]["counted_net_cents"], 1000)
        self.assertEqual(closed_again["voucher"]["voucher_hash"], v1["voucher_hash"])

        st, got = s.get_w(f"/cash/shifts/{sh1['shift_id']}")
        self.assertEqual(st, 200)
        self.assertEqual(got["shift"]["state"], "CLOSED")
        self.assertEqual(got["voucher"]["voucher_id"], v1["voucher_id"])

        st, cur = s.get_w("/cash/current-shift")
        self.assertEqual(cur["current_shift"], None)

        sh2 = s.open_shift("OPEN-2", operator="出纳乙")
        self.assertEqual(sh2["seq"], 2)
        v2 = s.close_shift(sh2["shift_id"], 0)
        self.assertEqual(v2["voucher_id"], f"VCH-{WID}-0002")

        st, listed = s.get_w("/cash/shifts")
        self.assertEqual([x["seq"] for x in listed["shifts"]], [1, 2])
        self.assertEqual(listed["next_seq"], 2)

    # ------------------------------------------------------------------
    def test_02_cash_sale_shares_capacity_idempotent_plain_excluded(self):
        s = self.s
        s.session("CS1", 5)
        sh = s.open_shift("OPEN-CS1")

        st, sale = s.cash_sale("SALE-1", "CS1", sh["shift_id"], 3, 100)
        self.assertEqual(st, 200, sale)
        self.assertFalse(sale["duplicate"])
        self.assertEqual(sale["amount_cents"], 300)
        self.assertEqual(sale["unit_price_cents"], 100)
        tid = sale["ticket_id"]
        self.assertTrue(tid.startswith("CT-"))

        # same request id + same content -> original receipt, no re-account
        st, replay = s.cash_sale("SALE-1", "CS1", sh["shift_id"], 3, 100)
        self.assertEqual(st, 200)
        self.assertTrue(replay["duplicate"])
        self.assertEqual(replay["ticket_id"], tid)
        self.assertEqual(replay["entry_id"], sale["entry_id"])

        # same request id + changed content -> 409
        st, conflict = s.cash_sale("SALE-1", "CS1", sh["shift_id"], 4, 100)
        self.assertEqual(st, 409)
        self.assertEqual(conflict["code"], "IDEMPOTENCY_CONTENT_MISMATCH")

        # legacy no-amount ordinary ticket still occupies seats but is not cash
        st, plain = s.plain_sale("PLAIN-1", "CS1", 2)
        self.assertEqual(st, 200, plain)

        acct = next(x for x in s.reconcile()["sessions"] if x["session_id"] == "CS1")
        self.assertEqual(acct["occupied"], 5)       # 3 cash + 2 plain
        self.assertEqual(acct["ordinary_seats"], 5)
        self.assertEqual(acct["cash_seats"], 3)
        self.assertEqual(acct["refunded_seats"], 0)

        # capacity shared -> one more cash ticket overflows
        st, full = s.cash_sale("SALE-OVER", "CS1", sh["shift_id"], 1, 100)
        self.assertEqual(st, 409)
        self.assertEqual(full["code"], "SESSION_FULL")

        v = s.close_shift(sh["shift_id"], 300, "CLOSE-CS1")
        self.assertEqual(len(v["entries"]), 1)       # plain ticket excluded
        self.assertEqual(v["entries"][0]["kind"], "SALE")
        self.assertEqual(v["summary"]["sale_qty"], 3)
        self.assertEqual(v["expected_net_cents"], 300)
        self.assertEqual(v["difference_cents"], 0)

        # replay after shift switch returns the original receipt
        st, receipt = s.get_w("/cash/receipts/SALE-1")
        self.assertEqual(st, 200)
        self.assertEqual(receipt["receipt"]["ticket_id"], tid)
        st, replay2 = s.cash_sale("SALE-1", "CS1", sh["shift_id"], 3, 100)
        self.assertTrue(replay2["duplicate"])
        self.assertEqual(replay2["ticket_id"], tid)

        # selling against the closed shift is rejected; no new entry
        st, late = s.cash_sale("SALE-LATE", "CS1", sh["shift_id"], 1, 100)
        self.assertEqual(st, 409)
        self.assertEqual(late["code"], "SHIFT_NOT_OPEN")
        st, vgot = s.get_w(f"/cash/vouchers/{v['voucher_id']}")
        self.assertEqual(len(vgot["voucher"]["entries"]), 1)

        # bad money fields rejected
        sh2 = s.open_shift("OPEN-CS1-2")
        st, bad = s.cash_sale("SALE-BAD", "CS1", sh2["shift_id"], 1, -5)
        self.assertEqual(st, 400)
        self.assertEqual(bad["code"], "BAD_POSITIVE_INTEGER")

    # ------------------------------------------------------------------
    def test_03_partial_refund_crosses_shifts_releases_seats_and_caps(self):
        s = self.s
        s.session("RF1", 20)
        sh1 = s.open_shift("OPEN-RF1-1")
        st, sale = s.cash_sale("SALE-RF1", "RF1", sh1["shift_id"], 3, 500)
        self.assertEqual(st, 200, sale)
        tid = sale["ticket_id"]
        v1 = s.close_shift(sh1["shift_id"], 1500, "CLOSE-RF1-1")

        sh2 = s.open_shift("OPEN-RF1-2")
        # refund 1 of 3 in the NEW shift: cash expense lands in sh2
        st, r1 = s.cash_refund("REF-RF1-1", sh2["shift_id"], tid, 1)
        self.assertEqual(st, 200, r1)
        self.assertEqual(r1["amount_cents"], -500)
        self.assertEqual(r1["unit_price_cents"], 500)   # original price
        self.assertEqual(r1["cumulative_refunded_qty"], 1)
        self.assertEqual(r1["remaining_qty"], 2)
        self.assertEqual(r1["handling_shift_id"], sh2["shift_id"])
        self.assertEqual(r1["original_shift_id"], sh1["shift_id"])

        acct = next(x for x in s.reconcile()["sessions"] if x["session_id"] == "RF1")
        self.assertEqual(acct["occupied"], 2)          # 3 - 1 released
        self.assertEqual(acct["refunded_seats"], 1)
        self.assertEqual(acct["cash_seats"], 2)

        # over-refund (want 3 more when only 2 remain) fails atomically
        st, over = s.cash_refund("REF-RF1-OVER", sh2["shift_id"], tid, 3)
        self.assertEqual(st, 409)
        self.assertEqual(over["code"], "REFUND_QTY_EXCEEDED")
        self.assertEqual(over["remaining"], 2)
        acct = next(x for x in s.reconcile()["sessions"] if x["session_id"] == "RF1")
        self.assertEqual(acct["occupied"], 2)         # unchanged
        st, sh2got = s.get_w(f"/cash/shifts/{sh2['shift_id']}")
        self.assertEqual(len(sh2got["entries"]), 1)    # failed refund not booked

        # refund the remaining 2
        st, r2 = s.cash_refund("REF-RF1-2", sh2["shift_id"], tid, 2)
        self.assertEqual(st, 200, r2)
        self.assertEqual(r2["amount_cents"], -1000)
        self.assertEqual(r2["cumulative_refunded_qty"], 3)
        self.assertEqual(r2["remaining_qty"], 0)
        acct = next(x for x in s.reconcile()["sessions"] if x["session_id"] == "RF1")
        self.assertEqual(acct["occupied"], 0)

        # nothing left to refund
        st, r3 = s.cash_refund("REF-RF1-3", sh2["shift_id"], tid, 1)
        self.assertEqual(st, 409)
        self.assertEqual(r3["code"], "REFUND_QTY_EXCEEDED")

        # refund request idempotency + content conflict
        st, replay = s.cash_refund("REF-RF1-1", sh2["shift_id"], tid, 1)
        self.assertEqual(st, 200)
        self.assertTrue(replay["duplicate"])
        self.assertEqual(replay["refund_id"], r1["refund_id"])
        st, mismatch = s.cash_refund("REF-RF1-1", sh2["shift_id"], tid, 2)
        self.assertEqual(st, 409)
        self.assertEqual(mismatch["code"], "IDEMPOTENCY_CONTENT_MISMATCH")

        # close sh2: two refund entries trace to the original ticket/shift
        v2 = s.close_shift(sh2["shift_id"], -1500, "CLOSE-RF1-2")
        self.assertEqual(len(v2["entries"]), 2)
        self.assertEqual(v2["summary"]["refund_qty"], 3)
        self.assertEqual(v2["summary"]["gross_refund_payout_cents"], 1500)
        self.assertEqual(v2["expected_net_cents"], -1500)
        self.assertEqual(v2["counted_net_cents"], -1500)
        self.assertEqual(v2["difference_cents"], 0)
        for e in v2["entries"]:
            self.assertEqual(e["kind"], "REFUND")
            self.assertEqual(e["original_ticket_id"], tid)
            self.assertEqual(e["original_shift_id"], sh1["shift_id"])
            self.assertEqual(e["unit_price_cents"], 500)
            self.assertLess(e["amount_cents"], 0)
        # the original sale voucher stays clean: no refund entries in sh1
        self.assertEqual([e["kind"] for e in v1["entries"]], ["SALE"])

        # refund request replay AFTER its handling shift closed still returns
        # the original receipt and never books again (no third refund entry).
        st, replay_after_close = s.cash_refund("REF-RF1-1", sh2["shift_id"], tid, 1)
        self.assertEqual(st, 200)
        self.assertTrue(replay_after_close["duplicate"])
        self.assertEqual(replay_after_close["refund_id"], r1["refund_id"])
        st, sh2closed = s.get_w(f"/cash/shifts/{sh2['shift_id']}")
        self.assertEqual(len(sh2closed["entries"]), 2)

        # refunds against a legacy no-amount ordinary ticket are rejected
        st, plain = s.plain_sale("PLAIN-RF", "RF1", 1)
        self.assertEqual(st, 200)
        plain_tid = plain["ticket"]["ticket_id"]
        sh3 = s.open_shift("OPEN-RF1-3")
        st, bad = s.cash_refund("REF-PLAIN", sh3["shift_id"], plain_tid, 1)
        self.assertEqual(st, 409)
        self.assertEqual(bad["code"], "NOT_CASH_TICKET")
        st, missing = s.cash_refund("REF-MISSING", sh3["shift_id"], "CT-NOPE", 1)
        self.assertEqual(st, 404)
        self.assertEqual(missing["code"], "CASH_TICKET_NOT_FOUND")

        st, ticket_view = s.get_w(f"/cash/tickets/{tid}")
        self.assertEqual(ticket_view["ticket"]["refunded_qty"], 3)
        self.assertEqual(len(ticket_view["ticket"]["refunds"]), 2)

    # ------------------------------------------------------------------
    def test_04_concurrent_close_and_sales_linearize(self):
        s = self.s
        s.session("CC1", 100)
        sh = s.open_shift("OPEN-CC1")
        sid = sh["shift_id"]
        n = 16
        # Parties = the 16 seller threads + 1 closer; the test thread only
        # starts and joins, it must NOT wait on this barrier.
        barrier = threading.Barrier(n + 1)
        outcomes = {}
        lock = threading.Lock()

        def sell(i):
            barrier.wait()
            try:
                st, obj = s.cash_sale(f"CONC-SALE-{i}", "CC1", sid, 1, 100)
                with lock:
                    outcomes[f"sale-{i}"] = (st, obj)
            except Exception as exc:  # noqa: BLE001 - record worker failure
                with lock:
                    outcomes[f"sale-{i}"] = ("__error__", repr(exc))

        def close():
            barrier.wait()
            time.sleep(0.002)
            try:
                st, obj = s.post_w(f"/cash/shifts/{sid}/close",
                                   {"counted_net_cents": 0, "request_id": "CONC-CLOSE"})
                with lock:
                    outcomes["close"] = (st, obj)
            except Exception as exc:  # noqa: BLE001
                with lock:
                    outcomes["close"] = ("__error__", repr(exc))

        threads = [threading.Thread(target=sell, args=(i,), daemon=True) for i in range(n)]
        closer = threading.Thread(target=close, daemon=True)
        for t in threads:
            t.start()
        closer.start()
        for t in threads:
            t.join(timeout=30)
        closer.join(timeout=30)
        self.assertFalse(any(t.is_alive() for t in threads), "seller threads hung")
        self.assertFalse(closer.is_alive(), "close thread hung")
        self.assertEqual({k for k in outcomes if k.startswith("sale-")},
                         {f"sale-{i}" for i in range(n)})

        cst, cobj = outcomes["close"]
        self.assertNotEqual(cst, "__error__", cobj)
        self.assertEqual(cst, 200, cobj)
        voucher = cobj["voucher"]
        booked = {e["request_id"]: e for e in voucher["entries"]}
        success = 0
        for i in range(n):
            st, obj = outcomes[f"sale-{i}"]
            self.assertNotEqual(st, "__error__", (i, obj))
            if st == 200 and not obj.get("duplicate"):
                success += 1
                self.assertIn(f"CONC-SALE-{i}", booked)
                self.assertEqual(booked[f"CONC-SALE-{i}"]["amount_cents"], 100)
            else:
                # close won the race: the caller must redo in the new shift
                self.assertEqual(st, 409, (i, st, obj))
                self.assertEqual(obj["code"], "SHIFT_NOT_OPEN")
        self.assertEqual(len(voucher["entries"]), success)
        self.assertEqual(voucher["expected_net_cents"], success * 100)
        acct = next(x for x in s.reconcile()["sessions"] if x["session_id"] == "CC1")
        self.assertEqual(acct["occupied"], success)

        # duplicate close returns the very same fixed voucher
        st, again = s.post_w(f"/cash/shifts/{sid}/close", {"counted_net_cents": 1})
        self.assertEqual(st, 200)
        self.assertTrue(again["duplicate"])
        self.assertEqual(again["voucher"]["voucher_hash"], voucher["voucher_hash"])

    # ------------------------------------------------------------------
    def _build_two_shifts_with_cross_refund(self, s, tag="CHAIN",
                                            s2_counted_delta=0):
        """Build V1 (sale 2@1000) and V2 (refund 1 of that ticket + sale 2@500).

        Returns (v1, v2, tid, sh1, sh2).
        """
        s.session(f"{tag}-S", 20)
        sh1 = s.open_shift(f"OPEN-{tag}-1")
        st, sale = s.cash_sale(f"SALE-{tag}-1", f"{tag}-S", sh1["shift_id"], 2, 1000)
        assert st == 200, sale
        tid = sale["ticket_id"]
        v1 = s.close_shift(sh1["shift_id"], 2000, f"CLOSE-{tag}-1")

        sh2 = s.open_shift(f"OPEN-{tag}-2")
        st, rf = s.cash_refund(f"REF-{tag}-1", sh2["shift_id"], tid, 1)
        assert st == 200, rf
        st, sale2 = s.cash_sale(f"SALE-{tag}-2", f"{tag}-S", sh2["shift_id"], 2, 500)
        assert st == 200, sale2
        expected2 = -1000 + 1000  # refund -1000, sale 2*500=+1000 -> 0
        counted2 = expected2 + s2_counted_delta
        v2 = s.close_shift(sh2["shift_id"], counted2, f"CLOSE-{tag}-2")
        return v1, v2, tid, sh1, sh2

    def test_05_center_out_of_order_duplicate_conflict_and_chain(self):
        s = self.s
        v1, v2, tid, _, _ = self._build_two_shifts_with_cross_refund(s, "OOO")

        # later shift voucher arrives first: stored but blocked on seq 1
        st, acc2 = s.submit_voucher(v2)
        self.assertEqual(st, 200, acc2)
        self.assertFalse(acc2["duplicate"])
        self.assertEqual(acc2["verify_state"], "BLOCKED")
        self.assertEqual(acc2["chain_verified_prefix"], 0)
        self.assertTrue(any("ORIGINAL_SALE_VOUCHER_MISSING" in r
                             for r in acc2["verify_reasons"]))

        st, status = s.shift_status([{"window_id": WID, "shift_seq": 1},
                                    {"window_id": WID, "shift_seq": 2}])
        self.assertEqual(st, 200)
        by_seq = {x["shift_seq"]: x for x in status["shifts"]}
        self.assertEqual(by_seq[1]["status"], "MISSING")
        self.assertEqual(by_seq[1]["status_label"], "缺交")
        self.assertEqual(by_seq[2]["status"], "PENDING")
        self.assertEqual(by_seq[2]["status_label"], "待核")

        st, win = s.get_c(f"/cash/windows/{WID}/shifts")
        # the window overview lists only vouchers the center has received;
        # the explicit shift-status query is what reports the missing seq 1.
        self.assertEqual([(x["shift_seq"], x["status"]) for x in win["shifts"]],
                         [(2, "PENDING")])

        # identical resubmission counts once
        st, dup = s.submit_voucher(v2)
        self.assertEqual(st, 200)
        self.assertTrue(dup["duplicate"])
        st, lst = s.get_c("/cash/vouchers")
        self.assertEqual(len([v for v in lst["vouchers"] if v["window_id"] == WID]), 1)

        # same voucher id with tampered content -> 409, stored unchanged
        tampered = dict(v2)
        tampered["counted_net_cents"] = 999999
        st, conflict = s.submit_voucher(tampered)
        self.assertEqual(st, 409)
        self.assertEqual(conflict["code"], "VOUCHER_CONTENT_CONFLICT")
        st, got = s.get_c(f"/cash/vouchers/{v2['voucher_id']}")
        self.assertEqual(got["document"]["counted_net_cents"], v2["counted_net_cents"])

        # same window+seq occupied by a different voucher id -> conflict
        fake = dict(v2)
        fake["voucher_id"] = f"VCH-{WID}-9999"
        fake["voucher_hash"] = "deadbeef"
        st, conflict2 = s.submit_voucher(fake)
        self.assertEqual(st, 409)
        self.assertEqual(conflict2["code"], "SHIFT_VOUCHER_CONFLICT")

        # first shift arrives -> chain verifies both, refund traces to V1
        st, acc1 = s.submit_voucher(v1)
        self.assertEqual(st, 200, acc1)
        self.assertEqual(acc1["verify_state"], "VERIFIED")
        self.assertEqual(acc1["chain_verified_prefix"], 2)
        st, status = s.shift_status([{"window_id": WID, "shift_seq": 1},
                                    {"window_id": WID, "shift_seq": 2}])
        by_seq = {x["shift_seq"]: x for x in status["shifts"]}
        self.assertEqual(by_seq[1]["status"], "VERIFIED")
        self.assertEqual(by_seq[2]["status"], "VERIFIED")
        self.assertEqual(by_seq[2]["verify_reasons"], [])

        # late duplicate of V1 is harmless
        st, dup1 = s.submit_voucher(v1)
        self.assertTrue(dup1["duplicate"])

    # ------------------------------------------------------------------
    def test_06_center_rejects_tampered_amounts_and_cumulative_overrefund(self):
        s = self.s
        # internally inconsistent amounts on a fresh window
        bad1 = {
            "voucher_id": "VCH-W-BAD-0001", "currency": "CNY-CENT",
            "window_id": "W-BAD", "zone_id": "ZB", "shift_id": "CS-B1",
            "shift_seq": 1, "operator": "x", "opened_at": 1, "closed_at": 2,
            "entries": [{"entry_id": "E1", "kind": "SALE", "at": 2,
                         "request_id": "R1", "ticket_id": "T-BAD-1",
                         "session_id": "S", "qty": 1, "unit_price_cents": 100,
                         "amount_cents": 100}],
            "expected_net_cents": 100, "counted_net_cents": 100,
            "difference_cents": 0,
        }
        st, a1 = s.submit_voucher(bad1)
        self.assertEqual(st, 200)
        self.assertEqual(a1["verify_state"], "VERIFIED")

        bad2 = {
            "voucher_id": "VCH-W-BAD-0002", "currency": "CNY-CENT",
            "window_id": "W-BAD", "zone_id": "ZB", "shift_id": "CS-B2",
            "shift_seq": 2, "operator": "x", "opened_at": 3, "closed_at": 4,
            "entries": [{"entry_id": "E2", "kind": "SALE", "at": 4,
                         "request_id": "R2", "ticket_id": "T-BAD-2",
                         "session_id": "S", "qty": 1, "unit_price_cents": 100,
                         "amount_cents": 100}],
            "expected_net_cents": 999, "counted_net_cents": 999,
            "difference_cents": 0,
        }
        st, a2 = s.submit_voucher(bad2)
        self.assertEqual(st, 200)
        self.assertEqual(a2["verify_state"], "INVALID")
        self.assertTrue(any("EXPECTED_NET_MISMATCH" in r for r in a2["verify_reasons"]))
        st, status = s.shift_status([{"window_id": "W-BAD", "shift_seq": 2}])
        self.assertEqual(status["shifts"][0]["status"], "PENDING")
        self.assertEqual(status["shifts"][0]["verify_state"], "INVALID")

        # cumulative refunds exceeding original qty on another window
        over1 = {
            "voucher_id": "VCH-W-OVER-0001", "currency": "CNY-CENT",
            "window_id": "W-OVER", "zone_id": "ZO", "shift_id": "CS-O1",
            "shift_seq": 1, "entries": [{"entry_id": "OE1", "kind": "SALE",
                "request_id": "OR1", "ticket_id": "T-O", "session_id": "SO",
                "qty": 1, "unit_price_cents": 100, "amount_cents": 100}],
            "expected_net_cents": 100, "counted_net_cents": 100,
            "difference_cents": 0,
        }
        over2 = {
            "voucher_id": "VCH-W-OVER-0002", "currency": "CNY-CENT",
            "window_id": "W-OVER", "zone_id": "ZO", "shift_id": "CS-O2",
            "shift_seq": 2, "entries": [{"entry_id": "OE2", "kind": "REFUND",
                "request_id": "OR2", "refund_id": "RF-O",
                "original_ticket_id": "T-O", "original_sale_request_id": "OR1",
                "original_shift_id": "CS-O1", "session_id": "SO",
                "qty": 2, "unit_price_cents": 100, "amount_cents": -200}],
            "expected_net_cents": -200, "counted_net_cents": -200,
            "difference_cents": 0,
        }
        s.submit_voucher(over1)
        st, ao2 = s.submit_voucher(over2)
        self.assertEqual(ao2["verify_state"], "INVALID")
        self.assertTrue(any("REFUND_QTY_EXCEEDED" in r for r in ao2["verify_reasons"]))

        # a settlement on the invalid chain cannot be issued
        st, settle = s.post_c("/cash/settlements",
                              {"settlement_id": "ST-BAD",
                               "shifts": [{"window_id": "W-OVER", "shift_seq": 1},
                                          {"window_id": "W-OVER", "shift_seq": 2}]})
        self.assertEqual(st, 200)
        self.assertEqual(settle["settlement"]["status"], "PENDING")
        codes = {b["code"] for b in settle["settlement"]["blockers"]}
        self.assertIn("SHIFT_NOT_VERIFIED", codes)

    # ------------------------------------------------------------------
    def test_07_settlement_issues_after_gap_fills_and_freezes(self):
        s = self.s
        v1, v2, _, _, _ = self._build_two_shifts_with_cross_refund(s, "SET",
                                                                   s2_counted_delta=-20)
        # finance registers the settlement before any voucher arrives
        st, reg = s.settlement("ST-SET-1", [1, 2])
        self.assertEqual(st, 200)
        self.assertFalse(reg["duplicate"])
        self.assertEqual(reg["settlement"]["status"], "PENDING")
        self.assertEqual({b["code"] for b in reg["settlement"]["blockers"]},
                         {"MISSING_VOUCHER"})

        st, got = s.get_c("/cash/settlements/ST-SET-1")
        self.assertEqual(got["settlement"]["status"], "PENDING")

        # later voucher first: still not issuable (seq 1 missing)
        s.submit_voucher(v2)
        st, got = s.get_c("/cash/settlements/ST-SET-1")
        self.assertEqual(got["settlement"]["status"], "PENDING")

        #补齐 first voucher -> chain verifies -> settlement auto-issued
        st, acc1 = s.submit_voucher(v1)
        self.assertIn("ST-SET-1", acc1["settlements_issued"])
        st, got = s.get_c("/cash/settlements/ST-SET-1")
        doc = got["settlement"]["settlement"]
        self.assertEqual(got["settlement"]["status"], "ISSUED")
        self.assertIsNotNone(doc)
        self.assertEqual(doc["settlement_id"], "ST-SET-1")
        self.assertEqual(len(doc["windows"]), 1)
        w = doc["windows"][0]
        self.assertEqual(w["window_id"], WID)
        self.assertEqual(w["voucher_ids"], [v1["voucher_id"], v2["voucher_id"]])
        # V1: 2000/2000/0 ; V2: expected 0, counted -20 -> diff -20
        self.assertEqual(w["expected_net_cents"], 2000)
        self.assertEqual(w["counted_net_cents"], 1980)
        self.assertEqual(w["difference_cents"], -20)
        self.assertEqual(doc["totals"],
                         {"expected_net_cents": 2000,
                          "counted_net_cents": 1980,
                          "difference_cents": -20})
        self.assertEqual([(l["shift_seq"], l["difference_cents"]) for l in doc["shifts"]],
                         [(1, 0), (2, -20)])
        doc_hash = doc["hash"]
        issued_at = doc["issued_at"]

        # same id + same list re-fetches the frozen result
        st, replay = s.settlement("ST-SET-1", [1, 2])
        self.assertEqual(st, 200)
        self.assertTrue(replay["duplicate"])
        self.assertEqual(replay["settlement"]["status"], "ISSUED")
        self.assertEqual(replay["settlement"]["settlement"]["hash"], doc_hash)
        self.assertEqual(replay["settlement"]["settlement"]["issued_at"], issued_at)

        # same id + changed list -> rejected
        st, mismatch = s.settlement("ST-SET-1", [1])
        self.assertEqual(st, 409)
        self.assertEqual(mismatch["code"], "SETTLEMENT_LIST_MISMATCH")

        # already-settled shift cannot enter another settlement
        st, st2 = s.settlement("ST-SET-2", [1])
        self.assertEqual(st, 200)
        self.assertEqual(st2["settlement"]["status"], "PENDING")
        self.assertEqual(st2["settlement"]["blockers"][0]["code"], "ALREADY_SETTLED")
        self.assertEqual(st2["settlement"]["blockers"][0]["settled_by"], "ST-SET-1")

        # explicit recheck on issued settlement is a no-op success
        st, reissue = s.post_c("/cash/settlements/ST-SET-1/issue", {})
        self.assertEqual(st, 200)
        self.assertFalse(reissue["issued_now"])
        self.assertEqual(reissue["settlement"]["status"], "ISSUED")

        st, lst = s.get_c("/cash/settlements")
        self.assertEqual({x["settlement_id"] for x in lst["settlements"]},
                         {"ST-SET-1", "ST-SET-2"})

        # shift status now reports settled_by
        st, status = s.shift_status([{"window_id": WID, "shift_seq": 1}])
        self.assertEqual(status["shifts"][0]["settled_by"], "ST-SET-1")

    # ------------------------------------------------------------------
    def test_08_center_restart_keeps_settlement_and_vouchers(self):
        s = self.s
        s.session("RS-C", 10)
        sh = s.open_shift("OPEN-RS-C")
        st, sale = s.cash_sale("SALE-RS-C", "RS-C", sh["shift_id"], 1, 777)
        self.assertEqual(st, 200, sale)
        v1 = s.close_shift(sh["shift_id"], 777, "CLOSE-RS-C")
        s.submit_voucher(v1)
        st, reg = s.settlement("ST-RESTART", [1])
        self.assertEqual(reg["settlement"]["status"], "ISSUED", reg)
        doc_hash = reg["settlement"]["settlement"]["hash"]

        # a pending settlement survives too
        st, pend = s.settlement("ST-PENDING", [2])
        self.assertEqual(pend["settlement"]["status"], "PENDING")

        # kill the in-process center and restart from the same data dir/port
        port = self._center_port(s)
        s.center.stop()
        s.cs.shutdown()
        s.cs.server_close()
        time.sleep(0.2)
        s.center = Center(os.path.join(s.tmp, "center"), s.secret)
        s.cs = serve(s.center.app, "127.0.0.1", port)
        threading.Thread(target=s.cs.serve_forever, daemon=True).start()
        s.center.start_background()
        s.curl = f"http://127.0.0.1:{port}"

        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                st, obj = http_json("GET", s.curl + "/health", timeout=2)
                if st == 200 and obj.get("ok"):
                    break
            except Exception:
                pass
            time.sleep(0.1)

        st, got = s.get_c("/cash/settlements/ST-RESTART")
        self.assertEqual(st, 200)
        self.assertEqual(got["settlement"]["status"], "ISSUED")
        self.assertEqual(got["settlement"]["settlement"]["hash"], doc_hash)

        st, vgot = s.get_c(f"/cash/vouchers/{v1['voucher_id']}")
        self.assertEqual(st, 200)
        self.assertEqual(vgot["voucher"]["verify_state"], "VERIFIED")

        st, dup = s.submit_voucher(v1)
        self.assertEqual(st, 200)
        self.assertTrue(dup["duplicate"])

        st, pgot = s.get_c("/cash/settlements/ST-PENDING")
        self.assertEqual(pgot["settlement"]["status"], "PENDING")

        st, status = s.shift_status([{"window_id": WID, "shift_seq": 1}])
        self.assertEqual(status["shifts"][0]["status"], "VERIFIED")

    @staticmethod
    def _center_port(s):
        return int(s.curl.rsplit(":", 1)[1])

    # ------------------------------------------------------------------
    def test_09_window_restart_recovers_voucher_and_receipt(self):
        s = self.s
        s.session("WR1", 10)
        sh = s.open_shift("OPEN-WR1")
        st, sale = s.cash_sale("SALE-WR1", "WR1", sh["shift_id"], 2, 250)
        self.assertEqual(st, 200, sale)
        tid = sale["ticket_id"]
        v = s.close_shift(sh["shift_id"], 500, "CLOSE-WR1")

        # restart the window from the same data dir and port
        port = int(s.wurl.rsplit(":", 1)[1])
        s.w.stop()
        s.ws.shutdown()
        s.ws.server_close()
        time.sleep(0.2)
        s.w = Window(os.path.join(s.tmp, WID), WID, ZID, s.curl, s.secret,
                     own_base_url=s.wurl)
        s.ws = serve(s.w.app, "127.0.0.1", port)
        threading.Thread(target=s.ws.serve_forever, daemon=True).start()
        s.w.start_background()

        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                st, obj = http_json("GET", s.wurl + "/health", timeout=2)
                if st == 200 and obj.get("ok"):
                    break
            except Exception:
                pass
            time.sleep(0.1)

        st, vgot = s.get_w(f"/cash/vouchers/{v['voucher_id']}")
        self.assertEqual(st, 200)
        self.assertEqual(vgot["voucher"]["expected_net_cents"], 500)
        self.assertEqual(vgot["voucher"]["voucher_hash"], v["voucher_hash"])

        st, rgot = s.get_w("/cash/receipts/SALE-WR1")
        self.assertEqual(st, 200)
        self.assertEqual(rgot["receipt"]["ticket_id"], tid)
        self.assertEqual(rgot["receipt"]["amount_cents"], 500)

        st, shifts = s.get_w("/cash/shifts")
        self.assertEqual(shifts["next_seq"], 1)
        self.assertEqual(shifts["shifts"][0]["state"], "CLOSED")
        self.assertIsNone(shifts["current_shift"])

        # sequence continues after restart
        sh2 = s.open_shift("OPEN-WR1-2")
        self.assertEqual(sh2["seq"], 2)

        acct = next(x for x in s.reconcile()["sessions"] if x["session_id"] == "WR1")
        self.assertEqual(acct["cash_seats"], 2)

    # ------------------------------------------------------------------
    def test_10_validation_errors(self):
        s = self.s
        s.session("VAL1", 5)
        # missing request id on sale is rejected by the idempotency layer? The
        # domain only enforces when rid key present; route passes body through.
        # Here exercise selector / settlement validation on center.
        st, obj = s.post_c("/cash/settlements", {"settlement_id": "ST-X", "shifts": []})
        self.assertEqual(st, 400)
        self.assertEqual(obj["code"], "EMPTY_SHIFTS")
        st, obj = s.post_c("/cash/settlements", {"shifts": [{"window_id": WID, "shift_seq": 1}]})
        self.assertEqual(st, 400)
        self.assertEqual(obj["code"], "SETTLEMENT_ID_REQUIRED")
        st, obj = s.post_c("/cash/shift-status", {"shifts": []})
        self.assertEqual(st, 400)
        # GET query form + malformed seqs
        st, obj = s.get_c(f"/cash/shift-status?window_id={WID}&seqs=1,2")
        self.assertEqual(st, 200, obj)
        self.assertEqual([x["status"] for x in obj["shifts"]], ["MISSING", "MISSING"])
        st, obj = s.get_c(f"/cash/shift-status?window_id={WID}&seqs=abc")
        self.assertEqual(st, 400)
        self.assertEqual(obj["code"], "BAD_QUERY")
        # unknown settlement
        st, obj = s.get_c("/cash/settlements/NOPE")
        self.assertEqual(st, 404)
        # unknown window voucher
        st, obj = s.get_c("/cash/vouchers/NOPE")
        self.assertEqual(st, 404)
        # close unknown shift
        st, obj = s.post_w("/cash/shifts/CS-NOPE/close", {"counted_net_cents": 0})
        self.assertEqual(st, 404)
        # bad counted (float/string)
        sh = s.open_shift("OPEN-VAL")
        st, obj = s.post_w(f"/cash/shifts/{sh['shift_id']}/close",
                           {"counted_net_cents": 1.5})
        self.assertEqual(st, 400)
        self.assertEqual(obj["code"], "BAD_INTEGER")


if __name__ == "__main__":
    unittest.main(verbosity=2)
