"""Integration tests for the museum ticketing protocol.

Runs the real Center + three Window HTTP services in-process on ephemeral
ports (the demo script additionally covers real process kill/restart).
Run: python3 tests/test_flow.py
"""

import json
import os
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from museum.center_server import Center  # noqa: E402
from museum.window_server import Window  # noqa: E402
from museum.common import serve, http_json  # noqa: E402

ZONES = [("Z1", "青铜展区"), ("Z2", "陶瓷展区"), ("Z3", "书画展区")]


class Stack:
    def __init__(self):
        self.tmp = tempfile.mkdtemp(prefix="museum-test-")
        self.secret = "unit-secret"
        self.center = Center(os.path.join(self.tmp, "center"), self.secret)
        self.cs = serve(self.center.app, "127.0.0.1", 0)
        threading.Thread(target=self.cs.serve_forever, daemon=True).start()
        self.center.start_background()
        self.curl = f"http://127.0.0.1:{self.cs.server_address[1]}"
        self.windows = {}
        for zid, name in ZONES:
            w = Window(os.path.join(self.tmp, zid), f"W-{zid}", zid, self.curl, self.secret)
            srv = serve(w.app, "127.0.0.1", 0)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            w.start_background()
            self.windows[zid] = (w, srv, f"http://127.0.0.1:{srv.server_address[1]}")
        for zid, name in ZONES:
            self.post(self.curl, "/admin/zones", {"zone_id": zid, "name": name})
            self.post(self.curl, "/windows/register",
                      {"window_id": f"W-{zid}", "zone_id": zid,
                       "base_url": self.windows[zid][2]})

    def post(self, url, path, body, timeout=10):
        return http_json("POST", url.rstrip("/") + path, body=body, timeout=timeout)

    def get(self, url, path):
        return http_json("GET", url.rstrip("/") + path, timeout=10)

    def create_session(self, zid, sid, capacity, title=None):
        _, _, url = self.windows[zid]
        st, obj = self.post(url, "/window/sessions",
                            {"session_id": sid, "capacity": capacity, "title": title or sid})
        assert st == 200, (st, obj)
        return obj["session"]

    def wait_synced(self, ids, timeout=6):
        deadline = time.time() + timeout
        while time.time() < deadline:
            _, obj = self.get(self.curl, "/sessions")
            have = {s["session_id"] for s in obj["sessions"]}
            if set(ids) <= have:
                return
            time.sleep(0.05)
        raise AssertionError(f"sessions not synced: missing {set(ids) - have}")

    def book(self, rid, size, items, name="测试团体"):
        return self.post(self.curl, "/group-bookings",
                         {"request_id": rid, "group_name": name, "size": size, "items": items})

    def reschedule(self, rid, old_tid, items, size=None):
        body = {"request_id": rid, "old_ticket_id": old_tid, "items": items}
        if size is not None:
            body["size"] = size
        return self.post(self.curl, "/group-reschedules", body)

    def request(self, rid):
        _, obj = self.get(self.curl, f"/group-requests/{rid}")
        return obj["request"]

    def wait_terminal(self, rid, timeout=10):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            last = self.request(rid)
            if last["status"] in ("ISSUED", "SUCCEEDED", "REJECTED"):
                return last
            time.sleep(0.05)
        raise AssertionError(f"request {rid} not terminal: {json.dumps(last, ensure_ascii=False)}")

    def checkin(self, zid, token, sid, rid=None):
        _, _, url = self.windows[zid]
        body = {"session_id": sid, "ticket_token": token}
        if rid:
            body["request_id"] = rid
        return self.post(url, "/window/checkins", body)

    def ordinary(self, zid, rid, sid, qty, buyer="散客"):
        _, _, url = self.windows[zid]
        return self.post(url, "/window/ordinary-tickets",
                         {"request_id": rid, "session_id": sid, "qty": qty, "buyer": buyer})

    def reconcile(self, zid):
        _, _, url = self.windows[zid]
        return self.get(url, "/admin/reconcile")[1]

    def ticket(self, tid):
        _, obj = self.get(self.curl, f"/tickets/{tid}")
        return obj["ticket"]

    def stop(self):
        for _, srv, _ in self.windows.values():
            srv.shutdown()
        self.cs.shutdown()


class FlowTests(unittest.TestCase):
    stack = None

    @classmethod
    def setUpClass(cls):
        cls.stack = Stack()

    @classmethod
    def tearDownClass(cls):
        cls.stack.stop()

    def setUp(self):
        self.s = self.stack

    # ------------------------------------------------------------------
    def test_01_booking_idempotency_and_content_conflict(self):
        s = self.s
        s.create_session("Z1", "T1A", 10)
        s.create_session("Z2", "T1B", 10)
        s.create_session("Z3", "T1C", 10)
        s.wait_synced(["T1A", "T1B", "T1C"])
        items = [{"zone_id": "Z1", "session_id": "T1A"},
                 {"zone_id": "Z2", "session_id": "T1B"},
                 {"zone_id": "Z3", "session_id": "T1C"}]
        st, obj = s.book("B-T1", 4, items)
        self.assertEqual(st, 200, obj)
        rec = s.wait_terminal("B-T1")
        self.assertEqual(rec["status"], "ISSUED")
        tid = rec["response"]["ticket"]["ticket_id"]
        token = rec["response"]["ticket"]["token"]
        self.assertTrue(token.count(".") == 1)

        # same request id + same content -> same ticket (POST body is the
        # flattened public request record: status/response at top level)
        st2, obj2 = s.book("B-T1", 4, items)
        self.assertEqual(st2, 200)
        self.assertEqual(obj2["response"]["ticket"]["ticket_id"], tid)

        # same request id + changed content -> rejected conflict
        st3, obj3 = s.book("B-T1", 5, items)
        self.assertEqual(st3, 409)
        self.assertEqual(obj3["code"], "IDEMPOTENCY_CONTENT_MISMATCH")

        # duplicate check-in returns the original result
        st, c1 = s.checkin("Z1", token, "T1A", "CI-T1-1")
        self.assertEqual(st, 200, c1)
        self.assertFalse(c1["duplicate"])
        st, c2 = s.checkin("Z1", token, "T1A", "CI-T1-1")
        self.assertEqual(st, 200)
        self.assertTrue(c2["duplicate"])
        self.assertEqual(c2["checkin_id"], c1["checkin_id"])

    def test_02_reschedule_keeps_full_carry_session(self):
        s = self.s
        s.create_session("Z1", "F-A1", 12)   # will be filled by ordinary + group
        s.create_session("Z2", "F-B1", 10)
        s.create_session("Z2", "F-B2", 20)
        s.create_session("Z3", "F-C1", 8)
        s.create_session("Z3", "F-C2", 20)
        s.wait_synced(["F-A1", "F-B1", "F-B2", "F-C1", "F-C2"])
        old_items = [{"zone_id": "Z1", "session_id": "F-A1"},
                      {"zone_id": "Z2", "session_id": "F-B1"},
                      {"zone_id": "Z3", "session_id": "F-C1"}]
        _, obj = s.book("B-F1", 6, old_items, name="满场保留班")
        rec = s.wait_terminal("B-F1")
        old_tid = rec["response"]["ticket"]["ticket_id"]
        old_token = rec["response"]["ticket"]["token"]

        # fill the carried session to capacity with ordinary tickets: 6 group + 6 ordinary
        st, o = s.ordinary("Z1", "O-F1-1", "F-A1", 6)
        self.assertEqual(st, 200, o)
        rec_z1 = s.reconcile("Z1")
        a1 = next(x for x in rec_z1["sessions"] if x["session_id"] == "F-A1")
        self.assertEqual((a1["occupied"], a1["capacity"]), (12, 12))

        # reschedule: Z1 unchanged (full!), Z2/Z3 move to new sessions
        new_items = [{"zone_id": "Z1", "session_id": "F-A1"},
                     {"zone_id": "Z2", "session_id": "F-B2"},
                     {"zone_id": "Z3", "session_id": "F-C2"}]
        st, obj = s.reschedule("RS-F1", old_tid, new_items)
        self.assertEqual(st, 200, obj)
        r = s.wait_terminal("RS-F1")
        self.assertEqual(r["status"], "SUCCEEDED", r)
        new_ticket = r["response"]["ticket"]
        new_tid = new_ticket["ticket_id"]
        new_token = new_ticket["token"]

        # carried session still full and still counts the group
        a1 = next(x for x in s.reconcile("Z1")["sessions"] if x["session_id"] == "F-A1")
        self.assertEqual((a1["ordinary_seats"], a1["confirmed_group_seats"], a1["occupied"]),
                         (6, 6, 12))
        # ordinary sale on the full retained session is refused
        st, o2 = s.ordinary("Z1", "O-F1-2", "F-A1", 1)
        self.assertEqual(st, 409)
        self.assertEqual(o2["code"], "SESSION_FULL")

        # new ticket checks in at carried + changed sessions
        st, c = s.checkin("Z1", new_token, "F-A1", "CI-F1-Z1")
        self.assertEqual(st, 200, c)
        self.assertEqual(c["group_size"], 6)
        st, c = s.checkin("Z2", new_token, "F-B2", "CI-F1-Z2")
        self.assertEqual(st, 200, c)
        st, c = s.checkin("Z3", new_token, "F-C2", "CI-F1-Z3")
        self.assertEqual(st, 200, c)
        # duplicate per session
        st, c = s.checkin("Z2", new_token, "F-B2", "CI-F1-Z2")
        self.assertTrue(c["duplicate"])

        # old ticket now definitively void at every window
        st, vo = s.checkin("Z1", old_token, "F-A1")
        self.assertEqual(st, 410)
        self.assertEqual(vo["code"], "TICKET_VOID")
        st, vo = s.checkin("Z2", old_token, "F-B1")
        self.assertEqual(st, 410)
        self.assertEqual(vo["code"], "TICKET_VOID")

        # released old changed sessions are empty again
        b1 = next(x for x in s.reconcile("Z2")["sessions"] if x["session_id"] == "F-B1")
        c1s = next(x for x in s.reconcile("Z3")["sessions"] if x["session_id"] == "F-C1")
        self.assertEqual(b1["occupied"], 0)
        self.assertEqual(c1s["occupied"], 0)

        # center marks old ticket replaced
        old = s.ticket(old_tid)
        self.assertEqual(old["status"], "REPLACED")
        self.assertEqual(old["replaced_by"], new_tid)

        # replay of the reschedule returns the same new ticket
        st, obj2 = s.reschedule("RS-F1", old_tid, new_items)
        self.assertEqual(obj2["response"]["ticket"]["ticket_id"], new_tid)

        # no residual claims / violations anywhere
        for zid, _ in ZONES:
            rec_z = s.reconcile(zid)
            self.assertEqual(rec_z["violations"], [])
            self.assertEqual(rec_z["active_claims"], [])

    def test_03_checkin_first_wins_and_blocks_reschedule(self):
        s = self.s
        for zid, sid in [("Z1", "R-A1"), ("Z2", "R-B1"), ("Z3", "R-C1")]:
            s.create_session(zid, sid, 30)
        s.create_session("Z2", "R-B2", 30)
        s.create_session("Z3", "R-C2", 30)
        s.wait_synced(["R-A1", "R-B1", "R-C1", "R-B2", "R-C2"])
        items = [{"zone_id": "Z1", "session_id": "R-A1"},
                 {"zone_id": "Z2", "session_id": "R-B1"},
                 {"zone_id": "Z3", "session_id": "R-C1"}]
        _, obj = s.book("B-R1", 4, items)
        rec = s.wait_terminal("B-R1")
        tid = rec["response"]["ticket"]["ticket_id"]
        token = rec["response"]["ticket"]["token"]

        st, ci = s.checkin("Z1", token, "R-A1", "CI-R1")
        self.assertEqual(st, 200, ci)
        self.assertFalse(ci["duplicate"])

        new_items = [{"zone_id": "Z1", "session_id": "R-A1"},
                      {"zone_id": "Z2", "session_id": "R-B2"},
                      {"zone_id": "Z3", "session_id": "R-C2"}]
        _, obj = s.reschedule("RS-R1", tid, new_items)
        r = s.wait_terminal("RS-R1")
        self.assertEqual(r["status"], "REJECTED")
        self.assertEqual(r["reason"], "OLD_CHECKED_IN")

        # old ticket still valid and the check-in stays the original result
        self.assertEqual(s.ticket(tid)["status"], "ISSUED")
        st, dup = s.checkin("Z1", token, "R-A1", "CI-R1-AGAIN")
        self.assertEqual(st, 200)
        self.assertTrue(dup["duplicate"])
        self.assertEqual(dup["checkin_id"], ci["checkin_id"])
        for zid, _ in ZONES:
            self.assertEqual(s.reconcile(zid)["active_claims"], [])

    def test_04_claim_first_makes_checkin_wait_then_reschedule_succeeds(self):
        s = self.s
        for zid, sid in [("Z1", "P-A1"), ("Z2", "P-B1"), ("Z3", "P-C1")]:
            s.create_session(zid, sid, 30)
        s.create_session("Z2", "P-B2", 30)
        s.create_session("Z3", "P-C2", 30)
        s.wait_synced(["P-A1", "P-B1", "P-C1", "P-B2", "P-C2"])
        items = [{"zone_id": "Z1", "session_id": "P-A1"},
                 {"zone_id": "Z2", "session_id": "P-B1"},
                 {"zone_id": "Z3", "session_id": "P-C1"}]
        _, obj = s.book("B-P1", 3, items)
        rec = s.wait_terminal("B-P1")
        tid = rec["response"]["ticket"]["ticket_id"]
        token = rec["response"]["ticket"]["token"]
        old_alloc = rec["response"]["ticket"]["items"][0]["alloc_id"]
        _, _, w1 = s.windows["Z1"]

        # Simulate the center's claim landing first (same reschedule id the
        # client will later submit with).
        st, claim = s.post(w1, "/internal/reschedule/claim", {
            "op_id": "manual-preclaim-P1", "reschedule_id": "RS-P1",
            "ticket_id": tid, "session_id": "P-A1", "alloc_id": old_alloc})
        self.assertEqual(st, 200, claim)
        self.assertTrue(claim["ok"])

        # Window cannot decide yet -> ask caller to verify later
        st, ci = s.checkin("Z1", token, "P-A1", "CI-P1-WAIT")
        self.assertEqual(st, 409)
        self.assertEqual(ci["code"], "RETRY_LATER")
        self.assertTrue(ci.get("retryable"))

        new_items = [{"zone_id": "Z1", "session_id": "P-A1"},
                     {"zone_id": "Z2", "session_id": "P-B2"},
                     {"zone_id": "Z3", "session_id": "P-C2"}]
        _, obj = s.reschedule("RS-P1", tid, new_items)
        r = s.wait_terminal("RS-P1")
        self.assertEqual(r["status"], "SUCCEEDED", r)
        new_token = r["response"]["ticket"]["token"]

        # The deferred old check-in is now definitively void...
        st, vo = s.checkin("Z1", token, "P-A1")
        self.assertEqual(st, 410)
        self.assertEqual(vo["code"], "TICKET_VOID")
        # ...and the new ticket checks in fine on the carried session
        st, ci2 = s.checkin("Z1", new_token, "P-A1", "CI-P1-NEW")
        self.assertEqual(st, 200, ci2)
        self.assertFalse(ci2["duplicate"])
        for zid, _ in ZONES:
            rec_z = s.reconcile(zid)
            self.assertEqual(rec_z["violations"], [])
            self.assertEqual(rec_z["active_claims"], [])

    def test_05_new_session_full_aborts_and_restores_inventory(self):
        s = self.s
        for zid, sid in [("Z1", "Q-A1"), ("Z2", "Q-B1"), ("Z3", "Q-C1")]:
            s.create_session(zid, sid, 10)
        s.create_session("Z2", "Q-B2", 3)   # tiny new session, fill it
        s.wait_synced(["Q-A1", "Q-B1", "Q-C1", "Q-B2"])
        items = [{"zone_id": "Z1", "session_id": "Q-A1"},
                 {"zone_id": "Z2", "session_id": "Q-B1"},
                 {"zone_id": "Z3", "session_id": "Q-C1"}]
        _, obj = s.book("B-Q1", 6, items)
        rec = s.wait_terminal("B-Q1")
        tid = rec["response"]["ticket"]["ticket_id"]
        token = rec["response"]["ticket"]["token"]

        st, o = s.ordinary("Z2", "O-Q1", "Q-B2", 3)  # fill Q-B2 completely
        self.assertEqual(st, 200, o)

        new_items = [{"zone_id": "Z1", "session_id": "Q-A1"},
                     {"zone_id": "Z2", "session_id": "Q-B2"},
                     {"zone_id": "Z3", "session_id": "Q-C1"}]
        _, obj = s.reschedule("RS-Q1", tid, new_items)
        r = s.wait_terminal("RS-Q1")
        self.assertEqual(r["status"], "REJECTED")
        self.assertEqual(r["reason"], "NEW_FULL")

        # old ticket alive, old allocations intact
        self.assertEqual(s.ticket(tid)["status"], "ISSUED")
        b1 = next(x for x in s.reconcile("Z2")["sessions"] if x["session_id"] == "Q-B1")
        b2 = next(x for x in s.reconcile("Z2")["sessions"] if x["session_id"] == "Q-B2")
        self.assertEqual(b1["confirmed_group_seats"], 6)
        self.assertEqual(b2["occupied"], 3)  # only the ordinary sale
        self.assertEqual(b2["held_group_seats"], 0)
        for zid, _ in ZONES:
            self.assertEqual(s.reconcile(zid)["active_claims"], [])
            self.assertEqual(s.reconcile(zid)["violations"], [])

        # old ticket check-in still works after abort cleanup
        st, ci = s.checkin("Z1", token, "Q-A1", "CI-Q1")
        self.assertEqual(st, 200, ci)

    def test_06_concurrent_checkin_vs_reschedule(self):
        s = self.s
        for zid, sid in [("Z1", "U-A1"), ("Z2", "U-B1"), ("Z3", "U-C1")]:
            s.create_session(zid, sid, 40)
        s.create_session("Z2", "U-B2", 40)
        s.create_session("Z3", "U-C2", 40)
        s.wait_synced(["U-A1", "U-B1", "U-C1", "U-B2", "U-C2"])
        items = [{"zone_id": "Z1", "session_id": "U-A1"},
                 {"zone_id": "Z2", "session_id": "U-B1"},
                 {"zone_id": "Z3", "session_id": "U-C1"}]
        _, obj = s.book("B-U1", 2, items)
        rec = s.wait_terminal("B-U1")
        tid = rec["response"]["ticket"]["ticket_id"]
        token = rec["response"]["ticket"]["token"]
        new_items = [{"zone_id": "Z1", "session_id": "U-A1"},
                     {"zone_id": "Z2", "session_id": "U-B2"},
                     {"zone_id": "Z3", "session_id": "U-C2"}]

        barrier = threading.Barrier(2)
        outcomes = {}

        def do_checkin():
            barrier.wait()
            time.sleep(0.005)
            outcomes["checkin"] = s.checkin("Z1", token, "U-A1", "CI-U-RACE")

        def do_reschedule():
            barrier.wait()
            time.sleep(0.005)
            outcomes["reschedule"] = s.reschedule("RS-U1", tid, new_items)

        t1 = threading.Thread(target=do_checkin)
        t2 = threading.Thread(target=do_reschedule)
        t1.start(); t2.start(); t1.join(); t2.join()

        r = s.wait_terminal("RS-U1")
        cst, cobj = outcomes["checkin"]
        if cst == 200 and cobj.get("status") == "CHECKED_IN" and not cobj.get("duplicate"):
            # check-in committed first -> reschedule must lose
            self.assertEqual(r["status"], "REJECTED")
            self.assertEqual(r["reason"], "OLD_CHECKED_IN")
            self.assertEqual(s.ticket(tid)["status"], "ISSUED")
        else:
            # claim/commit won -> check-in got retry-later or definitive void
            self.assertEqual(r["status"], "SUCCEEDED", r)
            self.assertIn(cst, (409, 410))
            self.assertIn(cobj.get("code"), ("RETRY_LATER", "TICKET_VOID"))
            new_token = r["response"]["ticket"]["token"]
            st, ci = s.checkin("Z1", new_token, "U-A1", "CI-U-AFTER")
            self.assertEqual(st, 200, ci)

        # settle outbox / recovery and check global invariants
        deadline = time.time() + 5
        while time.time() < deadline:
            if all(not s.reconcile(z)["active_claims"] for z, _ in ZONES):
                break
            time.sleep(0.1)
        for zid, _ in ZONES:
            rec_z = s.reconcile(zid)
            self.assertEqual(rec_z["violations"], [])
            self.assertEqual(rec_z["active_claims"], [])

    def test_07_validation_rules(self):
        s = self.s
        # size change rejected
        _, obj = s.book("B-V1", 2, [{"zone_id": "Z1", "session_id": "T1A"}])
        r = s.wait_terminal("B-V1")
        # B-V1 reuses request id? no, fresh; T1A exists from test 1 but stack
        # is shared and tests run alphabetically; T1A cap 10 has B-T1 group 4
        # + checkin but capacity fine.
        self.assertEqual(r["status"], "ISSUED")
        tid = r["response"]["ticket"]["ticket_id"]
        _, obj = s.reschedule("RS-V1", tid,
                              [{"zone_id": "Z1", "session_id": "T1A"}], size=3)
        r = s.wait_terminal("RS-V1")
        self.assertEqual(r["status"], "REJECTED")
        self.assertEqual(r["reason"], "SIZE_CHANGED_NOT_ALLOWED")

        # no change -> rejected
        _, obj = s.reschedule("RS-V2", tid, [{"zone_id": "Z1", "session_id": "T1A"}])
        r = s.wait_terminal("RS-V2")
        self.assertEqual(r["reason"], "NO_SESSION_CHANGED")

        # zone set change -> rejected
        s.create_session("Z2", "V-Z2", 5)
        s.wait_synced(["V-Z2"])
        _, obj = s.reschedule("RS-V3", tid, [{"zone_id": "Z2", "session_id": "V-Z2"}])
        r = s.wait_terminal("RS-V3")
        self.assertEqual(r["reason"], "ZONE_SET_CHANGED")


    def test_08_window_outage_returns_processing_then_recovers(self):
        s = self.s
        s.create_session("Z2", "W-OUT", 10)
        s.wait_synced(["W-OUT"])
        _w_old, srv_old, url = s.windows["Z2"]
        srv_old.shutdown()
        srv_old.server_close()
        time.sleep(0.3)

        # Center stays up but the Z2 window is gone: booking is persisted and
        # the caller gets 202 PROCESSING instead of a fake failure.
        st, obj = s.book("B-OUT1", 3, [{"zone_id": "Z2", "session_id": "W-OUT"}])
        self.assertEqual(st, 202, obj)
        self.assertEqual(obj["status"], "PROCESSING")
        self.assertEqual(s.request("B-OUT1")["status"], "PROCESSING")

        # Restart the window from its durable data dir on the same entry port.
        port = int(url.rsplit(":", 1)[1])
        w_new = Window(os.path.join(s.tmp, "Z2"), "W-Z2", "Z2", s.curl, s.secret,
                       own_base_url=url)
        srv_new = serve(w_new.app, "127.0.0.1", port)
        threading.Thread(target=srv_new.serve_forever, daemon=True).start()
        w_new.start_background()
        s.windows["Z2"] = (w_new, srv_new, url)

        r = s.wait_terminal("B-OUT1", timeout=15)
        self.assertEqual(r["status"], "ISSUED", r)
        rec = s.reconcile("Z2")
        a = next(x for x in rec["sessions"] if x["session_id"] == "W-OUT")
        self.assertEqual(a["confirmed_group_seats"], 3)
        self.assertEqual(rec["violations"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
