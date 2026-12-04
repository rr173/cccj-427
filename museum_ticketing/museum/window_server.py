"""馆内模拟窗口 (one process per exhibition zone).

A window owns the sessions of its registered zone and the shared capacity:
ordinary tickets + confirmed/held group allocations all count against it.

It is fully functional while the center is down:
- ordinary ticket sales are committed locally against the durable inventory;
- group check-in verifies the HMAC ticket token and the local allocation that
  the center's reserve/commit protocol persisted before the ticket was issued;
- the reschedule claim / check-in arbitration happens here atomically, so the
  first durable transition (check-in accepted vs claim granted) decides the
  race.

Messages bound for the center go through a persisted outbox with a background
sender, so restarts and center outages only delay delivery.
"""

from __future__ import annotations

import argparse
import os
import threading
import time

from . import cash as cash_domain
from .common import (
    ApiError,
    App,
    Store,
    http_json,
    new_id,
    now_ms,
    run_forever,
    verify_token,
)

# allocation states that occupy capacity
ACTIVE_ALLOC_STATES = ("HELD", "CONFIRMED")


def default_window_state(window_id: str, zone_id: str):
    return {
        "window_id": window_id,
        "zone_id": zone_id,
        "sessions": {},          # session_id -> session
        "ordinary_tickets": {},  # ticket_id -> {ticket_id, request_id, session_id, qty, buyer, at}
                                 #   kind=="CASH" rows additionally carry unit_price_cents /
                                 #   shift_id / refunded_qty; refunded qty releases seats.
        "allocations": {},       # alloc_id -> allocation
        "commands": {},          # op_id -> stored internal response (idempotency)
        "sales": {},             # sale request_id -> ordinary ticket_id (legacy no-amount)
        "checkin_keys": {},      # checkin request_id -> result summary
        "tombstones": {},        # old ticket_id -> void record
        "outbox": {},            # message_id -> {id,url,payload,attempts,created_at}
        "cash": cash_domain.default_cash_state(),  # 现金班次/凭单/交易回执
    }


class Window:
    def __init__(self, data_dir: str, window_id: str, zone_id: str,
                 center_url: str, secret: str, own_base_url: str | None = None):
        self.data_dir = data_dir
        self.window_id = window_id
        self.zone_id = zone_id
        self.center_url = center_url.rstrip("/")
        self.secret = secret
        self.own_base_url = own_base_url.rstrip("/") if own_base_url else None
        os.makedirs(data_dir, exist_ok=True)
        self.store = Store(
            os.path.join(data_dir, "state.json"),
            lambda: default_window_state(window_id, zone_id),
        )
        self.app = App(f"window:{zone_id}")
        self._stop = threading.Event()
        self._register_routes()

    def _register_with_center(self) -> bool:
        if not self.own_base_url:
            return False
        try:
            status, obj = http_json("POST", self.center_url + "/windows/register", body={
                "window_id": self.window_id,
                "zone_id": self.zone_id,
                "base_url": self.own_base_url,
            }, timeout=3.0)
            return status == 200 and isinstance(obj, dict) and bool(obj.get("ok"))
        except Exception:
            return False

    def log(self, msg: str):
        self.app.log(msg)

    # ------------------------------------------------------------- inventory
    @staticmethod
    def _occupied(state: dict, session_id: str) -> int:
        occ = 0
        for t in state["ordinary_tickets"].values():
            if t["session_id"] == session_id:
                # 现金票部分退票后 refunded_qty 立即释放席位；无金额普通票
                # 没有退票字段，按原张数占座。
                occ += int(t["qty"]) - int(t.get("refunded_qty", 0))
        for a in state["allocations"].values():
            if a["session_id"] == session_id and a["state"] in ACTIVE_ALLOC_STATES:
                occ += int(a["size"])
        return occ

    def _find_allocation(self, state: dict, ticket_id: str, session_id: str):
        matches = [
            a for a in state["allocations"].values()
            if a["ticket_id"] == ticket_id and a["session_id"] == session_id
            and a["state"] in ACTIVE_ALLOC_STATES
        ]
        if matches:
            return matches[0]
        # A replaced old allocation is RELEASED; look it up too for the void
        # path so we can give a precise answer.
        return next(
            (a for a in state["allocations"].values()
             if a["ticket_id"] == ticket_id and a["session_id"] == session_id),
            None,
        )

    # --------------------------------------------------------------- outbox
    def enqueue_center(self, message_id: str, path: str, payload: dict):
        """Persist a center-bound message (dedup by message id)."""
        url = self.center_url + path

        def fn(state):
            if message_id not in state["outbox"]:
                state["outbox"][message_id] = {
                    "id": message_id, "url": url, "payload": payload,
                    "attempts": 0, "created_at": now_ms(),
                }
            return True
        self.store.mutate(fn)

    def _send_outbox_once(self):
        entries = list(self.store.read()["outbox"].values())
        for entry in entries:
            try:
                status, _obj = http_json("POST", entry["url"], body=entry["payload"], timeout=4.0)
            except Exception:  # noqa: BLE001 - keep in outbox, retry later
                self.store.mutate(lambda s, eid=entry["id"]: s["outbox"].get(eid, {}).update(
                    attempts=s["outbox"][eid]["attempts"] + 1) if eid in s["outbox"] else None)
                continue
            if status < 500:
                self.store.mutate(lambda s, eid=entry["id"]: s["outbox"].pop(eid, None))
            else:
                self.store.mutate(lambda s, eid=entry["id"]: s["outbox"].get(eid, {}).update(
                    attempts=s["outbox"][eid]["attempts"] + 1) if eid in s["outbox"] else None)

    def start_background(self):
        def loop():
            # Register (and re-register after restarts) with the center; retry
            # until the center is reachable.
            if self.own_base_url:
                while not self._stop.is_set():
                    if self._register_with_center():
                        self.log(f"registered with center at {self.center_url}")
                        break
                    self._stop.wait(1.0)
            # On (re)start, re-publish every session this window owns so the
            # center index survives its own restarts.
            st = self.store.read()
            for sid, sess in st["sessions"].items():
                self.enqueue_center(f"resync-session:{sid}", "/sessions/upsert", {
                    "session_id": sid, "zone_id": self.zone_id,
                    "title": sess.get("title"), "start_at": sess.get("start_at"),
                    "capacity": sess["capacity"], "window_id": self.window_id,
                })
            while not self._stop.wait(0.6):
                try:
                    self._send_outbox_once()
                except Exception:  # noqa: BLE001
                    import traceback
                    traceback.print_exc()
        t = threading.Thread(target=loop, name=f"window-outbox-{self.zone_id}", daemon=True)
        t.start()

    def stop(self):
        self._stop.set()

    def _sync_session_now(self, sess: dict) -> bool:
        try:
            status, _ = http_json("POST", self.center_url + "/sessions/upsert", body={
                "session_id": sess["session_id"], "zone_id": self.zone_id,
                "title": sess.get("title"), "start_at": sess.get("start_at"),
                "capacity": sess["capacity"], "window_id": self.window_id,
            }, timeout=3.0)
            return status < 500
        except Exception:
            return False

    # --------------------------------------------------------------- routes
    def _register_routes(self):
        app = self.app

        @app.route("GET", "/health")
        def health(_req):
            return {"ok": True, "node": "window", "window_id": self.window_id,
                    "zone_id": self.zone_id, "pid": os.getpid(), "ts": now_ms()}

        # ---- sessions (window opens sessions for its registered zone) ----
        @app.route("POST", "/window/sessions")
        def create_session(req):
            sid = req.body.get("session_id") or new_id("S")
            capacity = int(req.body.get("capacity", 0))
            if capacity <= 0:
                raise ApiError(400, "BAD_CAPACITY")
            zone = req.body.get("zone_id", self.zone_id)
            if zone != self.zone_id:
                raise ApiError(403, "ZONE_MISMATCH",
                               f"window {self.zone_id} cannot open sessions for {zone}")
            sess = {
                "session_id": sid,
                "zone_id": self.zone_id,
                "title": req.body.get("title", sid),
                "start_at": req.body.get("start_at"),
                "capacity": capacity,
                "created_at": now_ms(),
            }

            def fn(state):
                if sid in state["sessions"]:
                    raise ApiError(409, "SESSION_EXISTS", sid)
                state["sessions"][sid] = sess
                return sess
            self.store.mutate(fn)
            self.log(f"session opened: {sid} '{sess['title']}' capacity={capacity}")

            synced = self._sync_session_now(sess)
            if not synced:
                self.enqueue_center(f"sync-session:{sid}:{now_ms()}", "/sessions/upsert", {
                    "session_id": sid, "zone_id": self.zone_id,
                    "title": sess["title"], "start_at": sess["start_at"],
                    "capacity": capacity, "window_id": self.window_id,
                })
            return {"ok": True, "session": sess, "center_synced": synced}

        @app.route("GET", "/window/sessions")
        def list_sessions(_req):
            st = self.store.read()
            return {"ok": True, "window_id": self.window_id,
                    "zone_id": self.zone_id, "sessions": list(st["sessions"].values())}

        @app.route("GET", "/window/sessions/{sid}")
        def get_session(req):
            st = self.store.read()
            sess = st["sessions"].get(req.params["sid"])
            if sess is None:
                raise ApiError(404, "SESSION_NOT_FOUND")
            return {"ok": True, "session": sess,
                    "occupied": self._occupied(st, sess["session_id"]),
                    "available": sess["capacity"] - self._occupied(st, sess["session_id"])}

        # ---- ordinary tickets (local sales, share capacity) --------------
        @app.route("POST", "/window/ordinary-tickets")
        def sell_ordinary(req):
            rid = req.body.get("request_id") or new_id("ORDREQ")
            sid = req.body.get("session_id")
            qty = int(req.body.get("qty", 1))
            buyer = req.body.get("buyer", "散客")
            if qty <= 0:
                raise ApiError(400, "BAD_QTY")

            def fn(state):
                existing_tid = state["sales"].get(rid)
                if existing_tid:
                    t = state["ordinary_tickets"][existing_tid]
                    return {"ok": True, "duplicate": True, "ticket": t}
                sess = state["sessions"].get(sid)
                if sess is None:
                    raise ApiError(404, "SESSION_NOT_FOUND", sid)
                occupied = self._occupied(state, sid)
                if occupied + qty > sess["capacity"]:
                    raise ApiError(409, "SESSION_FULL",
                                   f"session {sid}: {occupied}/{sess['capacity']} occupied",
                                   capacity=sess["capacity"], occupied=occupied,
                                   available=max(0, sess["capacity"] - occupied))
                tid = new_id("O")
                ticket = {
                    "ticket_id": tid, "request_id": rid, "session_id": sid,
                    "zone_id": self.zone_id, "qty": qty, "buyer": buyer, "at": now_ms(),
                }
                state["ordinary_tickets"][tid] = ticket
                state["sales"][rid] = tid
                return {"ok": True, "duplicate": False, "ticket": ticket,
                        "occupied_after": occupied + qty}
            result = self.store.mutate(fn)
            self.log(f"ordinary sale: {result['ticket']['ticket_id']} x{qty} @ {sid} "
                     f"(req={rid}, dup={result['duplicate']})")
            return result

        # ---- group check-in (whole group per session, once) --------------
        @app.route("POST", "/window/checkins")
        def checkin(req):
            body = req.body
            rid = body.get("request_id")
            sid = body.get("session_id")
            token = body.get("ticket_token")
            ticket_id = body.get("ticket_id")

            if token:
                try:
                    payload = verify_token(token, self.secret)
                except Exception as exc:
                    raise ApiError(401, "BAD_TICKET_TOKEN", str(exc))
                ticket_id = payload["ticket_id"]
                token_sessions = {it["session_id"] for it in payload.get("items", [])}
                if sid not in token_sessions:
                    raise ApiError(403, "SESSION_NOT_ON_TICKET",
                                   f"session {sid} not covered by ticket {ticket_id}")
                token_size = int(payload.get("size", 0))
            else:
                if not ticket_id or not sid:
                    raise ApiError(400, "MISSING_TICKET_OR_SESSION")
                token_size = int(body.get("group_size") or 0)

            if rid and rid in self.store.read()["checkin_keys"]:
                stored = self.store.read()["checkin_keys"][rid]
                if stored["ticket_id"] != ticket_id or stored["session_id"] != sid:
                    raise ApiError(409, "CHECKIN_KEY_CONTENT_MISMATCH")
                return {**stored["result"], "ok": True, "duplicate": True, "replayed": True}

            def fn(state):
                # A request-id replay whose first outcome was stored.
                if rid and rid in state["checkin_keys"]:
                    stored = state["checkin_keys"][rid]
                    return {**stored["result"], "ok": True, "duplicate": True, "replayed": True}

                tomb = state["tombstones"].get(ticket_id)
                if tomb is not None:
                    raise ApiError(410, "TICKET_VOID",
                                   f"old ticket {ticket_id} was replaced by {tomb.get('replaced_by')}",
                                   replaced_by=tomb.get("replaced_by"),
                                   reschedule_id=tomb.get("reschedule_id"))

                alloc = self._find_allocation(state, ticket_id, sid)
                if alloc is None:
                    raise ApiError(404, "TICKET_NOT_ON_HAND",
                                   "this window has no allocation for the ticket/session; "
                                   "the window may need to verify later",
                                   retryable=True)

                claim = alloc.get("claim")
                if claim and claim.get("state") == "CLAIMED":
                    # A reschedule is in flight and this window cannot yet know
                    # the final outcome: ask the caller to verify later.
                    raise ApiError(409, "RETRY_LATER",
                                   "reschedule in progress for this ticket; verify later",
                                   reschedule_id=claim.get("reschedule_id"), retryable=True)

                if alloc["state"] == "RELEASED":
                    raise ApiError(410, "TICKET_VOID",
                                   f"allocation for {ticket_id} @ {sid} was released by a reschedule",
                                   retryable=False)

                if alloc.get("checkin"):
                    ci = alloc["checkin"]
                    result = {
                        "status": "CHECKED_IN", "duplicate": True,
                        "ticket_id": ticket_id, "session_id": sid,
                        "zone_id": self.zone_id, "group_size": alloc["size"],
                        "checkin_id": ci["checkin_id"], "checked_at": ci["at"],
                    }
                    if rid:
                        state["checkin_keys"][rid] = {"ticket_id": ticket_id, "session_id": sid,
                                                      "result": result}
                    return {"ok": True, **result}

                ci = {"checkin_id": new_id("CI"), "at": now_ms(), "request_id": rid}
                alloc["checkin"] = ci
                result = {
                    "status": "CHECKED_IN", "duplicate": False,
                    "ticket_id": ticket_id, "session_id": sid,
                    "zone_id": self.zone_id, "group_size": alloc["size"],
                    "checkin_id": ci["checkin_id"], "checked_at": ci["at"],
                    "token_verified": bool(token),
                }
                if rid:
                    state["checkin_keys"][rid] = {"ticket_id": ticket_id, "session_id": sid,
                                                  "result": result}
                # Durable, deduplicated event for the center (late delivery ok).
                state["outbox"][f"checkin:{ticket_id}:{sid}"] = {
                    "id": f"checkin:{ticket_id}:{sid}",
                    "url": self.center_url + "/checkin-events",
                    "payload": {
                        "event_id": f"checkin:{ticket_id}:{sid}",
                        "ticket_id": ticket_id, "session_id": sid,
                        "zone_id": self.zone_id, "checkin_id": ci["checkin_id"],
                        "at": ci["at"], "request_id": rid,
                    },
                    "attempts": 0, "created_at": now_ms(),
                }
                return {"ok": True, **result}

            result = self.store.mutate(fn)
            self.log(f"check-in {result['status']} ticket={ticket_id} session={sid} "
                     f"group={result.get('group_size')} dup={result['duplicate']}")
            return result

        # ===================== internal service-to-service endpoints =======
        def _commanded(fn):
            """Idempotent internal mutation: op_id replays the stored response."""
            op_id = None

            def wrapper(req):
                nonlocal op_id
                op_id = req.body.get("op_id")
                if not op_id:
                    raise ApiError(400, "OP_ID_REQUIRED")

                def mutate(state):
                    if op_id in state["commands"]:
                        return state["commands"][op_id]["response"]
                    response = fn(state, req.body)
                    state["commands"][op_id] = {"response": response, "at": now_ms()}
                    return response

                return self.store.mutate(mutate)
            return wrapper

        @app.route("POST", "/internal/allocations/reserve", internal=True)
        @_commanded
        def reserve(state, body):
            sid = body["session_id"]
            size = int(body["size"])
            sess = state["sessions"].get(sid)
            if sess is None:
                return {"ok": False, "reason": "SESSION_NOT_FOUND", "session_id": sid}
            occupied = self._occupied(state, sid)
            if occupied + size > int(sess["capacity"]):
                return {"ok": False, "reason": "FULL", "session_id": sid,
                        "capacity": sess["capacity"], "occupied": occupied,
                        "available": max(0, sess["capacity"] - occupied)}
            alloc = {
                "alloc_id": new_id("A"),
                "key": body["op_id"],
                "ticket_id": body["ticket_id"],
                "session_id": sid,
                "zone_id": self.zone_id,
                "size": size,
                "state": "HELD",
                "kind": body.get("kind", "BOOK"),
                "reschedule_id": body.get("reschedule_id"),
                "request_id": body.get("request_id"),
                "created_at": now_ms(),
            }
            state["allocations"][alloc["alloc_id"]] = alloc
            self.log(f"reserve HELD alloc={alloc['alloc_id']} ticket={alloc['ticket_id']} "
                     f"session={sid} size={size} kind={alloc['kind']}")
            return {"ok": True, "alloc_id": alloc["alloc_id"], "allocation": alloc}

        @app.route("POST", "/internal/allocations/confirm", internal=True)
        @_commanded
        def confirm_alloc(state, body):
            alloc = self._get_alloc(state, body)
            if alloc is None:
                return {"ok": False, "reason": "ALLOC_NOT_FOUND"}
            if alloc["state"] == "HELD":
                alloc["state"] = "CONFIRMED"
            return {"ok": True, "alloc_id": alloc["alloc_id"], "state": alloc["state"]}

        @app.route("POST", "/internal/allocations/release", internal=True)
        @_commanded
        def release_alloc(state, body):
            alloc = self._get_alloc(state, body)
            if alloc is None:
                return {"ok": False, "reason": "ALLOC_NOT_FOUND"}
            if alloc["state"] in ACTIVE_ALLOC_STATES:
                alloc["state"] = "RELEASED"
            return {"ok": True, "alloc_id": alloc["alloc_id"], "state": alloc["state"]}

        @app.route("POST", "/internal/reschedule/claim", internal=True)
        @_commanded
        def claim_reschedule(state, body):
            rid = body["reschedule_id"]
            alloc = self._get_alloc(state, body)
            if alloc is None:
                return {"ok": False, "reason": "ALLOCATION_NOT_FOUND",
                        "ticket_id": body.get("ticket_id"), "session_id": body.get("session_id")}
            if alloc.get("checkin"):
                return {"ok": False, "reason": "CHECKED_IN",
                        "checkin": alloc["checkin"], "alloc_id": alloc["alloc_id"]}
            claim = alloc.get("claim")
            if claim and claim.get("state") == "CLAIMED":
                if claim.get("reschedule_id") == rid:
                    return {"ok": True, "already": True, "alloc_id": alloc["alloc_id"], "claim": claim}
                return {"ok": False, "reason": "TICKET_BUSY", "claim": claim}
            if alloc["state"] == "RELEASED":
                return {"ok": False, "reason": "ALLOCATION_RELEASED", "alloc_id": alloc["alloc_id"]}
            alloc["claim"] = {"reschedule_id": rid, "state": "CLAIMED", "at": now_ms()}
            self.log(f"claim R={rid} alloc={alloc['alloc_id']} ticket={alloc['ticket_id']} "
                     f"session={alloc['session_id']}")
            return {"ok": True, "alloc_id": alloc["alloc_id"], "claim": alloc["claim"]}

        @app.route("POST", "/internal/reschedule/release-claim", internal=True)
        @_commanded
        def release_claim(state, body):
            rid = body["reschedule_id"]
            alloc = self._get_alloc(state, body)
            if alloc is None:
                return {"ok": False, "reason": "ALLOCATION_NOT_FOUND"}
            claim = alloc.get("claim")
            if claim and claim.get("reschedule_id") == rid:
                alloc["claim"] = None
            return {"ok": True, "alloc_id": alloc["alloc_id"]}

        @app.route("POST", "/internal/reschedule/commit", internal=True)
        @_commanded
        def commit_reschedule(state, body):
            rid = body["reschedule_id"]
            old_tid = body["old_ticket_id"]
            new_tid = body["new_ticket_id"]
            mode = body["mode"]
            old_alloc = state["allocations"].get(body["old_alloc_id"])
            if old_alloc is None:
                return {"ok": False, "reason": "OLD_ALLOC_NOT_FOUND"}

            # The old ticket is now void at THIS window; tombstone makes a late
            # old-ticket check-in get a definitive TICKET_VOID answer.
            state["tombstones"][old_tid] = {
                "status": "VOID", "replaced_by": new_tid,
                "reschedule_id": rid, "at": now_ms(),
            }

            if mode == "carry":
                # Same seats, same allocation record: re-key it to the new
                # ticket.  Capacity is untouched, so a full session stays full.
                old_alloc["ticket_id"] = new_tid
                old_alloc["state"] = "CONFIRMED"
                old_alloc["claim"] = None
                old_alloc["carried_from"] = old_tid
                old_alloc["reschedule_id"] = rid
                new_alloc_id = old_alloc["alloc_id"]
            else:
                new_alloc = state["allocations"].get(body["new_alloc_id"])
                if new_alloc is None:
                    return {"ok": False, "reason": "NEW_ALLOC_NOT_FOUND"}
                new_alloc["state"] = "CONFIRMED"
                new_alloc["reschedule_id"] = rid
                old_alloc["state"] = "RELEASED"
                old_alloc["claim"] = None
                old_alloc["released_for"] = rid
                new_alloc_id = new_alloc["alloc_id"]

            self.log(f"commit R={rid} mode={mode} old={old_tid}->{new_tid} "
                     f"old_alloc={old_alloc['alloc_id']} new_alloc={new_alloc_id}")
            return {"ok": True, "mode": mode, "old_ticket_id": old_tid,
                    "new_ticket_id": new_tid, "alloc_id": new_alloc_id}

        # ---- operations / verification -----------------------------------
        @app.route("POST", "/admin/delay")
        def set_delay(req):
            self.app.internal_delay_ms = int(req.body.get("ms", 0))
            return {"ok": True, "internal_delay_ms": self.app.internal_delay_ms}

        @app.route("GET", "/admin/reconcile")
        def reconcile(_req):
            st = self.store.read()
            sessions = []
            violations = []
            for sid, sess in st["sessions"].items():
                ordinary = sum(int(t["qty"]) - int(t.get("refunded_qty", 0))
                               for t in st["ordinary_tickets"].values()
                               if t["session_id"] == sid)
                refunded = sum(int(t.get("refunded_qty", 0))
                               for t in st["ordinary_tickets"].values()
                               if t["session_id"] == sid)
                cash_seats = sum(int(t["qty"]) - int(t.get("refunded_qty", 0))
                                 for t in st["ordinary_tickets"].values()
                                 if t["session_id"] == sid and t.get("kind") == "CASH")
                held = sum(int(a["size"]) for a in st["allocations"].values()
                           if a["session_id"] == sid and a["state"] == "HELD")
                confirmed = sum(int(a["size"]) for a in st["allocations"].values()
                                if a["session_id"] == sid and a["state"] == "CONFIRMED")
                occupied = ordinary + held + confirmed
                sessions.append({
                    "session_id": sid, "title": sess.get("title"),
                    "capacity": sess["capacity"], "ordinary_seats": ordinary,
                    "cash_seats": cash_seats, "refunded_seats": refunded,
                    "held_group_seats": held, "confirmed_group_seats": confirmed,
                    "occupied": occupied,
                    "available": sess["capacity"] - occupied,
                    "checked_in_groups": sum(
                        1 for a in st["allocations"].values()
                        if a["session_id"] == sid and a.get("checkin")),
                })
                if occupied > sess["capacity"]:
                    violations.append({"session_id": sid, "occupied": occupied,
                                        "capacity": sess["capacity"]})
            active_claims = [
                {"alloc_id": a["alloc_id"], "reschedule_id": a["claim"]["reschedule_id"]}
                for a in st["allocations"].values()
                if a.get("claim") and a["claim"].get("state") == "CLAIMED"
            ]
            pending_outbox = list(st["outbox"].keys())
            cash = st.get("cash") or cash_domain.default_cash_state()
            cash_shifts = sorted(cash.get("shifts", {}).values(), key=lambda s: s["seq"])
            cash_summary = {
                "next_seq": cash.get("next_seq", 0),
                "open_shift_id": next((s["shift_id"] for s in cash_shifts
                                       if s["state"] == "OPEN"), None),
                "shifts": [cash_domain.shift_view(s) for s in cash_shifts],
                "cash_tickets": sum(1 for t in st["ordinary_tickets"].values()
                                    if t.get("kind") == "CASH"),
                "cash_vouchers": list(cash.get("vouchers", {}).keys()),
            }
            return {"ok": not violations, "zone_id": self.zone_id,
                    "sessions": sessions, "violations": violations,
                    "active_claims": active_claims, "pending_outbox": pending_outbox,
                    "cash": cash_summary}

        @app.route("GET", "/admin/state")
        def admin_state(_req):
            return {"ok": True, "state": self.store.read()}

        self._register_cash_routes()

    # ------------------------------------------------------- cash shift API
    def _register_cash_routes(self):
        """现金交班 / 现金售票 / 散客退票 / 凭单与回执查询（全部本地持久化）。"""
        import copy as _copy

        app = self.app
        wsum = self.window_id
        zid = self.zone_id

        def commit(fn):
            # 现金领域函数在 Store 锁内对同一 state 做校验+提交；路由边界
            # 深拷贝返回，避免序列化期间与后续事务共享可变引用。
            result = self.store.mutate(fn)
            return _copy.deepcopy(result)

        @app.route("POST", "/cash/shifts/open")
        def cash_open_shift(req):
            result = commit(lambda state: cash_domain.open_shift(
                state, wsum, zid, req.body))
            self.log(f"cash shift open: seq={result['shift']['seq']} "
                     f"{result['shift']['shift_id']} dup={result.get('duplicate')}")
            return result

        @app.route("GET", "/cash/current-shift")
        def cash_current_shift(_req):
            return cash_domain.current_shift(self.store.read())

        @app.route("GET", "/cash/shifts")
        def cash_list_shifts(_req):
            return cash_domain.list_shifts(self.store.read())

        @app.route("GET", "/cash/shifts/{shift_id}")
        def cash_get_shift(req):
            return cash_domain.get_shift(self.store.read(), req.params["shift_id"])

        @app.route("POST", "/cash/shifts/{shift_id}/close")
        def cash_close_shift(req):
            sid = req.params["shift_id"]
            result = commit(lambda state: cash_domain.close_shift(state, sid, req.body))
            v = result["voucher"]
            self.log(f"cash shift close: {v['voucher_id']} seq={v['shift_seq']} "
                     f"expected={v['expected_net_cents']} "
                     f"counted={v['counted_net_cents']} diff={v['difference_cents']} "
                     f"entries={len(v['entries'])} dup={result.get('duplicate')}")
            return result

        @app.route("GET", "/cash/vouchers/{voucher_id}")
        def cash_get_voucher(req):
            return cash_domain.get_voucher_window(self.store.read(),
                                                  req.params["voucher_id"])

        @app.route("POST", "/cash/sales")
        def cash_sell(req):
            result = commit(lambda state: cash_domain.cash_sale(
                state, wsum, req.body, self._occupied))
            t = result["ticket"]
            self.log(f"cash sale: {result['ticket_id']} x{result['qty']} "
                     f"@{result['unit_price_cents']} cents amount={result['amount_cents']} "
                     f"shift={result['shift_id']} req={result['request_id']} "
                     f"dup={result.get('duplicate')}")
            return result

        @app.route("POST", "/cash/refunds")
        def cash_refund(req):
            result = commit(lambda state: cash_domain.cash_refund(
                state, wsum, req.body))
            self.log(f"cash refund: ticket={result['original_ticket_id']} "
                     f"qty={result['qty']} amount={result['amount_cents']} "
                     f"-> handling shift {result['handling_shift_id']} "
                     f"cumrefund={result['cumulative_refunded_qty']} "
                     f"req={result['request_id']} dup={result.get('duplicate')}")
            return result

        @app.route("GET", "/cash/receipts/{request_id}")
        def cash_get_receipt(req):
            return cash_domain.get_receipt(self.store.read(), req.params["request_id"])

        @app.route("GET", "/cash/tickets/{ticket_id}")
        def cash_get_ticket(req):
            return cash_domain.get_cash_ticket(self.store.read(),
                                               req.params["ticket_id"])

    @staticmethod
    def _get_alloc(state: dict, body: dict):
        if body.get("alloc_id"):
            return state["allocations"].get(body["alloc_id"])
        if body.get("key"):
            return next((a for a in state["allocations"].values() if a.get("key") == body["key"]), None)
        if body.get("ticket_id") and body.get("session_id"):
            return next((a for a in state["allocations"].values()
                          if a["ticket_id"] == body["ticket_id"]
                          and a["session_id"] == body["session_id"]), None)
        return None


def main(argv=None):
    p = argparse.ArgumentParser(description="Museum window (one zone)")
    p.add_argument("--data-dir", required=True)
    p.add_argument("--window-id", required=True)
    p.add_argument("--zone", required=True)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--center-url", required=True)
    p.add_argument("--secret", required=True)
    args = p.parse_args(argv)

    window = Window(args.data_dir, args.window_id, args.zone, args.center_url,
                     args.secret, own_base_url=f"http://{args.host}:{args.port}")
    window.start_background()
    try:
        run_forever(window.app, args.host, args.port)
    finally:
        window.stop()


if __name__ == "__main__":
    main()
