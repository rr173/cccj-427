"""售票中心 (ticket center).

Owns the registry of exhibition zones/windows, the session index reported by
windows, group tickets and the idempotent booking / reschedule workflows.

The orchestration is a persisted phase machine.  Every call to a window uses a
deterministic operation id, so retries (same request id, reconnect, center
restart recovery) are idempotent and never double-allocate seats.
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
    EndpointUnreachable,
    Store,
    content_hash,
    http_json,
    new_id,
    now_ms,
    run_forever,
    sign_token,
)

# Request phases
P_CREATED = "CREATED"
P_VALIDATING = "VALIDATING"
P_RESERVING = "RESERVING"
P_CONFIRMING = "CONFIRMING"
P_CLAIMING = "CLAIMING"
P_RESERVE_NEW = "RESERVE_NEW"
P_COMMITTING = "COMMITTING"
P_FINALIZING = "FINALIZING"
P_ABORTING = "ABORTING"
P_DONE = "DONE"

STATUS_PROCESSING = "PROCESSING"
STATUS_ISSUED = "ISSUED"
STATUS_SUCCEEDED = "SUCCEEDED"
STATUS_REJECTED = "REJECTED"


def default_center_state():
    return {
        "zones": {},       # zone_id -> {zone_id, name, created_at}
        "windows": {},     # window_id -> {window_id, zone_id, base_url, registered_at}
        "sessions": {},    # session_id -> {session_id, zone_id, title, start_at, capacity, window_id, updated_at}
        "tickets": {},     # ticket_id -> ticket document
        "requests": {},    # request_id -> workflow record
        "checkin_events": {},  # event_id -> event
        # 现金交班：凭单收件箱 / 班次索引 / 结算单 / 班次占用
        "cash": cash_domain.default_center_cash_state(),
    }


class Center:
    def __init__(self, data_dir: str, secret: str):
        self.data_dir = data_dir
        self.secret = secret
        os.makedirs(data_dir, exist_ok=True)
        self.store = Store(os.path.join(data_dir, "state.json"), default_center_state)
        self.app = App("center")
        self._inflight = set()
        self._inflight_lock = threading.Lock()
        self._stop = threading.Event()
        self._register_routes()

    # ------------------------------------------------------------------ utils
    def log(self, msg: str):
        self.app.log(msg)

    def _get_req(self, rid: str) -> dict:
        st = self.store.read()
        req = st["requests"].get(rid)
        if req is None:
            raise ApiError(404, "REQUEST_NOT_FOUND", f"no request {rid}")
        return req

    def _persist_req(self, rid: str, mutator):
        def fn(state):
            req = state["requests"][rid]
            mutator(req)
            req["updated_at"] = now_ms()
            return req
        return self.store.mutate(fn)

    def _window_base(self, state: dict, zone_id: str, session_id: str | None = None):
        """Resolve the window base URL that owns a zone (and optional session)."""
        if session_id is not None:
            sess = state["sessions"].get(session_id)
            if sess is None:
                raise ApiError(404, "SESSION_NOT_INDEXED", f"session {session_id} unknown to center")
            wid = sess.get("window_id")
            win = state["windows"].get(wid) if wid else None
            if win is None:
                # fall back to any window registered for the zone
                win = next((w for w in state["windows"].values() if w["zone_id"] == zone_id), None)
        else:
            win = next((w for w in state["windows"].values() if w["zone_id"] == zone_id), None)
        if win is None:
            raise ApiError(503, "WINDOW_UNREGISTERED", f"no window for zone {zone_id}")
        return win["base_url"].rstrip("/"), win

    def _call_window(self, base: str, path: str, payload: dict, timeout: float = 10.0) -> dict:
        status, obj = http_json("POST", base + path, body=payload, timeout=timeout)
        if status >= 500:
            raise EndpointUnreachable(f"window {path} status {status}")
        return obj if isinstance(obj, dict) else {"ok": False, "reason": "BAD_RESPONSE"}

    # ------------------------------------------------------------- idempotency
    def _idempotent_request(self, kind: str, rid: str, business_body: dict) -> dict:
        """Get-or-create the workflow record, enforcing request-id semantics."""
        chash = content_hash(business_body)

        def fn(state):
            existing = state["requests"].get(rid)
            if existing is not None:
                if existing["kind"] != kind:
                    raise ApiError(409, "REQUEST_KIND_MISMATCH",
                                   f"request id {rid} was used for {existing['kind']}")
                if existing["content_hash"] != chash:
                    raise ApiError(409, "IDEMPOTENCY_CONTENT_MISMATCH",
                                   "same request id with different content")
                return existing
            rec = {
                "request_id": rid,
                "kind": kind,
                "status": STATUS_PROCESSING,
                "phase": P_CREATED,
                "content_hash": chash,
                "body": business_body,
                "response": None,
                "reason": None,
                "detail": None,
                "created_at": now_ms(),
                "updated_at": now_ms(),
            }
            state["requests"][rid] = rec
            return rec

        return self.store.mutate(fn)

    def run_async(self, rid: str):
        """Run the state machine unless another runner in this process owns it."""
        with self._inflight_lock:
            if rid in self._inflight:
                return
            self._inflight.add(rid)
        try:
            req = self.store.read()["requests"].get(rid)
            if req is None or req["status"] != STATUS_PROCESSING:
                return
            if req["kind"] == "BOOK":
                self.run_booking(rid)
            else:
                self.run_reschedule(rid)
        except EndpointUnreachable as exc:
            self.log(f"request {rid}: endpoint unreachable, will retry: {exc}")
        except ApiError as exc:
            # Business validation that escaped the create path: terminal reject.
            self.log(f"request {rid}: rejected ({exc.code}: {exc.message})")
            self._terminal_reject(rid, exc.code, {"message": exc.message})
        except Exception:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            self.log(f"request {rid}: runner error, will retry")
        finally:
            with self._inflight_lock:
                self._inflight.discard(rid)

    def recovery_sweep(self):
        st = self.store.read()
        for rid, req in st["requests"].items():
            if req["status"] == STATUS_PROCESSING:
                self.log(f"recovery: resuming {req['kind']} request {rid} phase={req['phase']}")
                self.run_async(rid)

    def start_background(self):
        def loop():
            while not self._stop.wait(0.8):
                try:
                    self.recovery_sweep()
                except Exception:  # noqa: BLE001
                    import traceback
                    traceback.print_exc()
                try:
                    self._cash_recovery()
                except Exception:  # noqa: BLE001
                    import traceback
                    traceback.print_exc()
        t = threading.Thread(target=loop, name="center-recovery", daemon=True)
        t.start()

    def _cash_recovery(self):
        """Re-run voucher chain verification and issue any ready settlements.

        Cheap no-op when no cash vouchers / pending settlements exist.
        """
        st = self.store.read()
        cash = st.get("cash")
        if not isinstance(cash, dict):
            return
        # Chain verify states are persisted at voucher acceptance; the only
        # recovery work after a restart is issuing PENDING settlements whose
        # evidence has since become complete.
        pending = [r for r in cash.get("settlements", {}).values()
                   if r.get("status") == "PENDING"]
        if not pending:
            return
        issued = self.store.mutate(lambda state: cash_domain.cash_recovery(state))
        if issued:
            self.log(f"cash recovery: settlements issued {issued}")

    def stop(self):
        self._stop.set()

    # --------------------------------------------------------------- booking
    def run_booking(self, rid: str):
        req = self._get_req(rid)
        if req.get("phase") == P_ABORTING:
            self._run_abort(rid)
            return
        body = req["body"]
        group_name = str(body.get("group_name") or "团体")
        size = int(body["size"])
        items = body["items"]

        if not req.get("ticket_id"):
            tid = new_id("T")
            self._persist_req(rid, lambda r: r.update(ticket_id=tid, phase=P_VALIDATING))
        else:
            tid = req["ticket_id"]
        steps = req.get("steps") or {}

        # phase: reserve every zone's session
        self._persist_req(rid, lambda r: r.update(phase=P_RESERVING))
        for it in items:
            zid = it["zone_id"]
            sid = it["session_id"]
            step = steps.get(zid)
            if step and step.get("reserved"):
                continue
            st = self.store.read()
            base, _win = self._window_base(st, zid, sid)
            op = f"{rid}:reserve:{zid}"
            resp = self._call_window(base, "/internal/allocations/reserve", {
                "op_id": op,
                "ticket_id": tid,
                "session_id": sid,
                "zone_id": zid,
                "size": size,
                "kind": "BOOK",
                "request_id": rid,
            })
            if not resp.get("ok"):
                self._begin_abort(rid, f"SESSION_{resp.get('reason', 'FAILED')}",
                                  {"zone_id": zid, "session_id": sid, "window": resp})
                self._run_abort(rid)
                return
            steps[zid] = {
                "reserved": True, "confirmed": False,
                "alloc_id": resp["alloc_id"], "session_id": sid,
                "window_base": base,
            }
            self._persist_req(rid, lambda r: r.__setitem__("steps", steps))
            self.log(f"booking {rid}: reserved {size} seats @ {sid} ({zid}) alloc={resp['alloc_id']}")

        # phase: confirm all holds
        self._persist_req(rid, lambda r: r.update(phase=P_CONFIRMING))
        for zid, step in steps.items():
            if step.get("confirmed"):
                continue
            op = f"{rid}:confirm:{zid}"
            resp = self._call_window(step["window_base"], "/internal/allocations/confirm",
                                     {"op_id": op, "alloc_id": step["alloc_id"]})
            if not resp.get("ok"):
                raise ApiError(502, "CONFIRM_FAILED", str(resp))
            step["confirmed"] = True
            self._persist_req(rid, lambda r: r.__setitem__("steps", steps))

        # phase: finalize center-side ticket (single durable commit)
        self._persist_req(rid, lambda r: r.update(phase=P_FINALIZING))
        token_payload = {
            "ticket_id": tid,
            "kind": "GROUP",
            "group_name": group_name,
            "size": size,
            "request_id": rid,
            "items": [
                {"zone_id": z, "session_id": s["session_id"], "alloc_id": s["alloc_id"]}
                for z, s in steps.items()
            ],
        }
        token = sign_token(token_payload, self.secret)
        ticket = {
            "ticket_id": tid,
            "kind": "GROUP",
            "group_name": group_name,
            "size": size,
            "status": STATUS_ISSUED,
            "request_id": rid,
            "version": 1,
            "items": token_payload["items"],
            "token": token,
            "replaced_by": None,
            "checkins": [],
            "created_at": now_ms(),
        }
        response = {"status": STATUS_ISSUED, "request_id": rid, "ticket": self._public_ticket(ticket)}

        def finalize(state):
            state["tickets"][tid] = ticket
            r = state["requests"][rid]
            r["status"] = STATUS_ISSUED
            r["phase"] = P_DONE
            r["response"] = response
            r["reason"] = None
            return r
        self.store.mutate(finalize)
        self.log(f"booking {rid}: ticket {tid} issued for {group_name} x{size}")

    def _begin_abort(self, rid: str, reason: str, detail: dict):
        self._persist_req(rid, lambda r: (
            r.update(phase=P_ABORTING, reason=reason, detail=detail)))
        self.log(f"request {rid}: aborting: {reason}")

    def _run_abort(self, rid: str):
        """Release every temporary hold/claim created by this workflow, then
        mark the request REJECTED.  Transport failures leave it ABORTING so
        the recovery sweep retries cleanup."""
        req = self._get_req(rid)
        kind = req["kind"]

        if kind == "BOOK":
            steps = req.get("steps") or {}
            for zid, step in steps.items():
                if not step.get("reserved") or step.get("released"):
                    continue
                op = f"{rid}:release:{zid}"
                resp = self._call_window(step["window_base"], "/internal/allocations/release",
                                         {"op_id": op, "alloc_id": step["alloc_id"]})
                if not resp.get("ok"):
                    raise EndpointUnreachable(f"release {step['alloc_id']}: {resp}")
                step["released"] = True
                self._persist_req(rid, lambda r: r.__setitem__("steps", steps))
        else:
            plan = req.get("plan") or {}
            # release new holds first, then old-ticket claims
            for zid, p in plan.items():
                if p.get("mode") == "replace" and p.get("new_alloc") and not p.get("new_released"):
                    op = f"{rid}:release-new:{zid}"
                    resp = self._call_window(p["window_base"], "/internal/allocations/release",
                                             {"op_id": op, "alloc_id": p["new_alloc"]})
                    if not resp.get("ok"):
                        raise EndpointUnreachable(f"release new {p['new_alloc']}: {resp}")
                    p["new_released"] = True
                    self._persist_req(rid, lambda r: r.__setitem__("plan", plan))
            for zid, p in plan.items():
                if p.get("claim") == "CLAIMED" and not p.get("claim_released"):
                    op = f"{rid}:unclaim:{zid}"
                    resp = self._call_window(p["window_base"],
                                             "/internal/reschedule/release-claim",
                                             {"op_id": op, "reschedule_id": rid,
                                              "alloc_id": p["old_alloc"]})
                    if not resp.get("ok"):
                        raise EndpointUnreachable(f"unclaim {p['old_alloc']}: {resp}")
                    p["claim_released"] = True
                    self._persist_req(rid, lambda r: r.__setitem__("plan", plan))

        reason = req.get("reason") or "REJECTED"
        detail = req.get("detail")
        response = {"status": STATUS_REJECTED, "request_id": rid,
                    "reason": reason, "detail": detail}

        def finish(state):
            r = state["requests"][rid]
            r["status"] = STATUS_REJECTED
            r["phase"] = P_DONE
            r["response"] = response
            return r
        self.store.mutate(finish)
        self.log(f"request {rid}: rejected ({reason}); temporary seats released")

    def _terminal_reject(self, rid: str, code: str, detail=None):
        response = {"status": STATUS_REJECTED, "request_id": rid, "reason": code, "detail": detail}
        self.store.mutate(lambda state: state["requests"][rid].update(
            status=STATUS_REJECTED, phase=P_DONE, response=response, reason=code))

    # ------------------------------------------------------------ reschedule
    def run_reschedule(self, rid: str):
        req = self._get_req(rid)
        if req.get("phase") == P_ABORTING:
            self._run_abort(rid)
            return
        body = req["body"]
        old_tid = body["old_ticket_id"]
        new_items = body["items"]

        st = self.store.read()
        old_ticket = st["tickets"].get(old_tid)
        if old_ticket is None:
            self._terminal_reject(rid, "OLD_TICKET_NOT_FOUND")
            return
        if old_ticket["status"] != STATUS_ISSUED:
            self._terminal_reject(rid, "OLD_TICKET_VOID",
                                 {"replaced_by": old_ticket.get("replaced_by")})
            return

        size = int(body.get("size") or old_ticket["size"])
        if size != int(old_ticket["size"]):
            self._terminal_reject(rid, "SIZE_CHANGED_NOT_ALLOWED")
            return

        old_by_zone = {it["zone_id"]: it for it in old_ticket["items"]}
        new_by_zone = {it["zone_id"]: it for it in new_items}
        if set(old_by_zone) != set(new_by_zone):
            self._terminal_reject(rid, "ZONE_SET_CHANGED",
                                  {"old_zones": sorted(old_by_zone), "new_zones": sorted(new_by_zone)})
            return
        changed = [z for z in old_by_zone if old_by_zone[z]["session_id"] != new_by_zone[z]["session_id"]]
        if not changed:
            self._terminal_reject(rid, "NO_SESSION_CHANGED")
            return

        if req.get("new_ticket_id"):
            ntid = req["new_ticket_id"]
        else:
            ntid = new_id("T")
            self._persist_req(rid, lambda r: r.update(new_ticket_id=ntid))

        # Build the per-zone plan (stable across retries).
        if req.get("plan"):
            plan = req["plan"]
        else:
            plan = {}
            for zid, old_it in old_by_zone.items():
                new_it = new_by_zone[zid]
                base, _win = self._window_base(st, zid, new_it["session_id"])
                plan[zid] = {
                    "zone_id": zid,
                    "window_base": base,
                    "old_session": old_it["session_id"],
                    "old_alloc": old_it["alloc_id"],
                    "new_session": new_it["session_id"],
                    "new_alloc": None,
                    "mode": "replace" if zid in changed else "carry",
                    "claim": None,
                    "claim_released": False,
                    "new_released": False,
                    "committed": False,
                }
            self._persist_req(rid, lambda r: r.update(plan=plan, phase=P_CLAIMING))

        phase = req["phase"]

        if phase in (P_CREATED, P_VALIDATING, P_CLAIMING):
            self._persist_req(rid, lambda r: r.update(phase=P_CLAIMING))
            for zid, p in plan.items():
                if p.get("claim") == "CLAIMED":
                    continue
                op = f"{rid}:claim:{zid}"
                resp = self._call_window(p["window_base"], "/internal/reschedule/claim", {
                    "op_id": op,
                    "reschedule_id": rid,
                    "ticket_id": old_tid,
                    "session_id": p["old_session"],
                    "alloc_id": p["old_alloc"],
                })
                if not resp.get("ok"):
                    reason = f"OLD_{resp.get('reason', 'CLAIM_FAILED')}"
                    self._begin_abort(rid, reason, {"zone_id": zid, "window": resp})
                    self._run_abort(rid)
                    return
                p["claim"] = "CLAIMED"
                self._persist_req(rid, lambda r: r.__setitem__("plan", plan))
                self.log(f"reschedule {rid}: claim granted on old {p['old_session']} @ {zid}")
            self._persist_req(rid, lambda r: r.update(phase=P_RESERVE_NEW))
            phase = P_RESERVE_NEW

        if phase == P_RESERVE_NEW:
            for zid, p in plan.items():
                if p["mode"] != "replace" or p.get("new_alloc"):
                    continue
                op = f"{rid}:reserve:{zid}"
                resp = self._call_window(p["window_base"], "/internal/allocations/reserve", {
                    "op_id": op,
                    "ticket_id": ntid,
                    "session_id": p["new_session"],
                    "zone_id": zid,
                    "size": size,
                    "kind": "RESCHEDULE_NEW",
                    "reschedule_id": rid,
                    "request_id": rid,
                })
                if not resp.get("ok"):
                    self._begin_abort(rid, f"NEW_{resp.get('reason', 'RESERVE_FAILED')}",
                                     {"zone_id": zid, "session_id": p["new_session"], "window": resp})
                    self._run_abort(rid)
                    return
                p["new_alloc"] = resp["alloc_id"]
                self._persist_req(rid, lambda r: r.__setitem__("plan", plan))
                self.log(f"reschedule {rid}: new hold {size} @ {p['new_session']} alloc={p['new_alloc']}")
            self._persist_req(rid, lambda r: r.update(phase=P_COMMITTING))
            phase = P_COMMITTING

        if phase == P_COMMITTING:
            for zid, p in plan.items():
                if p.get("committed"):
                    continue
                op = f"{rid}:commit:{zid}"
                resp = self._call_window(p["window_base"], "/internal/reschedule/commit", {
                    "op_id": op,
                    "reschedule_id": rid,
                    "old_ticket_id": old_tid,
                    "new_ticket_id": ntid,
                    "zone_id": zid,
                    "mode": p["mode"],
                    "old_alloc_id": p["old_alloc"],
                    "new_alloc_id": p.get("new_alloc"),
                })
                if not resp.get("ok"):
                    raise ApiError(502, "COMMIT_FAILED", str(resp))
                p["committed"] = True
                self._persist_req(rid, lambda r: r.__setitem__("plan", plan))
                self.log(f"reschedule {rid}: window {zid} committed ({p['mode']})")
            self._persist_req(rid, lambda r: r.update(phase=P_FINALIZING))
            phase = P_FINALIZING

        if phase == P_FINALIZING:
            new_items_doc = []
            for zid, p in plan.items():
                alloc_id = p["old_alloc"] if p["mode"] == "carry" else p["new_alloc"]
                new_items_doc.append({
                    "zone_id": zid,
                    "session_id": p["new_session"],
                    "alloc_id": alloc_id,
                })
            token_payload = {
                "ticket_id": ntid,
                "kind": "GROUP",
                "group_name": old_ticket.get("group_name"),
                "size": size,
                "request_id": rid,
                "reschedule_of": old_tid,
                "items": new_items_doc,
            }
            token = sign_token(token_payload, self.secret)
            new_ticket = {
                "ticket_id": ntid,
                "kind": "GROUP",
                "group_name": old_ticket.get("group_name"),
                "size": size,
                "status": STATUS_ISSUED,
                "request_id": rid,
                "version": int(old_ticket.get("version", 1)) + 1,
                "reschedule_of": old_tid,
                "items": new_items_doc,
                "token": token,
                "replaced_by": None,
                "checkins": [],
                "created_at": now_ms(),
            }
            response = {
                "status": STATUS_SUCCEEDED,
                "request_id": rid,
                "old_ticket_id": old_tid,
                "ticket": self._public_ticket(new_ticket),
            }

            def finalize(state):
                state["tickets"][ntid] = new_ticket
                old = state["tickets"][old_tid]
                old["status"] = "REPLACED"
                old["replaced_by"] = ntid
                old["updated_at"] = now_ms()
                r = state["requests"][rid]
                r["status"] = STATUS_SUCCEEDED
                r["phase"] = P_DONE
                r["response"] = response
                r["reason"] = None
                return r
            self.store.mutate(finalize)
            self.log(f"reschedule {rid}: {old_tid} -> {ntid} succeeded")

    # -------------------------------------------------------------- views
    @staticmethod
    def _public_ticket(ticket: dict) -> dict:
        return {
            "ticket_id": ticket["ticket_id"],
            "group_name": ticket.get("group_name"),
            "size": ticket["size"],
            "status": ticket["status"],
            "version": ticket.get("version", 1),
            "request_id": ticket.get("request_id"),
            "reschedule_of": ticket.get("reschedule_of"),
            "replaced_by": ticket.get("replaced_by"),
            "items": ticket["items"],
            "token": ticket["token"],
            "created_at": ticket.get("created_at"),
        }

    def _public_request(self, req: dict) -> dict:
        out = {
            "request_id": req["request_id"],
            "kind": req["kind"],
            "status": req["status"],
            "phase": req["phase"],
            "reason": req.get("reason"),
            "detail": req.get("detail"),
            "response": req.get("response"),
            "created_at": req.get("created_at"),
            "updated_at": req.get("updated_at"),
        }
        if req["kind"] == "RESCHEDULE":
            out["old_ticket_id"] = req["body"].get("old_ticket_id")
            out["new_ticket_id"] = req.get("new_ticket_id")
        elif req["kind"] == "BOOK":
            out["ticket_id"] = req.get("ticket_id")
        return out

    # --------------------------------------------------------------- routes
    def _register_routes(self):
        app = self.app

        @app.route("GET", "/health")
        def health(_req):
            return {"ok": True, "node": "center", "pid": os.getpid(), "ts": now_ms()}

        @app.route("POST", "/admin/zones")
        def create_zone(req):
            zid = req.body.get("zone_id") or new_id("Z")
            name = req.body.get("name") or zid
            zone = {"zone_id": zid, "name": name, "created_at": now_ms()}
            self.store.mutate(lambda s: s["zones"].setdefault(zid, zone))
            self.log(f"zone registered: {zid} {name}")
            return {"ok": True, "zone": zone}

        @app.route("GET", "/zones")
        def list_zones(_req):
            st = self.store.read()
            return {"ok": True, "zones": list(st["zones"].values())}

        @app.route("POST", "/windows/register")
        def register_window(req):
            wid = req.body["window_id"]
            zid = req.body["zone_id"]
            base = req.body["base_url"].rstrip("/")
            st = self.store.read()
            if zid not in st["zones"]:
                raise ApiError(400, "UNKNOWN_ZONE", f"zone {zid} is not registered")
            win = {"window_id": wid, "zone_id": zid, "base_url": base, "registered_at": now_ms()}
            self.store.mutate(lambda s: s["windows"].__setitem__(wid, win))
            self.log(f"window registered: {wid} for zone {zid} at {base}")
            return {"ok": True, "window": win}

        @app.route("GET", "/windows")
        def list_windows(_req):
            st = self.store.read()
            return {"ok": True, "windows": list(st["windows"].values())}

        @app.route("POST", "/sessions/upsert")
        def upsert_session(req):
            sid = req.body["session_id"]
            zid = req.body["zone_id"]
            wid = req.body.get("window_id")
            st = self.store.read()
            if zid not in st["zones"]:
                raise ApiError(400, "UNKNOWN_ZONE", f"zone {zid} not registered")
            sess = {
                "session_id": sid,
                "zone_id": zid,
                "title": req.body.get("title", sid),
                "start_at": req.body.get("start_at"),
                "capacity": int(req.body["capacity"]),
                "window_id": wid,
                "updated_at": now_ms(),
            }
            self.store.mutate(lambda s: s["sessions"].__setitem__(sid, sess))
            return {"ok": True, "session": sess}

        @app.route("GET", "/sessions")
        def list_sessions(_req):
            st = self.store.read()
            return {"ok": True, "sessions": list(st["sessions"].values())}

        @app.route("POST", "/group-bookings")
        def create_booking(req):
            rid = req.body.get("request_id") or req.header("Idempotency-Key")
            if not rid:
                raise ApiError(400, "REQUEST_ID_REQUIRED", "provide request_id or Idempotency-Key")
            body = {
                "group_name": req.body.get("group_name", "团体"),
                "size": int(req.body.get("size", 0)),
                "items": req.body.get("items", []),
            }
            if body["size"] <= 0:
                raise ApiError(400, "BAD_SIZE", "group size must be positive")
            if not body["items"]:
                raise ApiError(400, "EMPTY_ITEMS", "session list required")
            zones_seen = set()
            for it in body["items"]:
                if not it.get("zone_id") or not it.get("session_id"):
                    raise ApiError(400, "BAD_ITEM", "each item needs zone_id and session_id")
                if it["zone_id"] in zones_seen:
                    raise ApiError(400, "DUPLICATE_ZONE", "each zone appears exactly once")
                zones_seen.add(it["zone_id"])
            self._idempotent_request("BOOK", rid, body)
            self.run_async(rid)
            rec = self._public_request(self._get_req(rid))
            if rec["status"] == STATUS_PROCESSING:
                return 202, {"ok": True, **rec}
            return 200, {"ok": rec["status"] == STATUS_ISSUED, **rec}

        @app.route("POST", "/group-reschedules")
        def create_reschedule(req):
            rid = req.body.get("request_id") or req.header("Idempotency-Key")
            if not rid:
                raise ApiError(400, "REQUEST_ID_REQUIRED", "provide request_id or Idempotency-Key")
            body = {
                "old_ticket_id": req.body.get("old_ticket_id"),
                "size": req.body.get("size"),
                "items": req.body.get("items", []),
            }
            if not body["old_ticket_id"]:
                raise ApiError(400, "MISSING_OLD_TICKET")
            if not body["items"]:
                raise ApiError(400, "EMPTY_ITEMS")
            zones_seen = set()
            for it in body["items"]:
                if not it.get("zone_id") or not it.get("session_id"):
                    raise ApiError(400, "BAD_ITEM")
                if it["zone_id"] in zones_seen:
                    raise ApiError(400, "DUPLICATE_ZONE")
                zones_seen.add(it["zone_id"])
            self._idempotent_request("RESCHEDULE", rid, body)
            self.run_async(rid)
            rec = self._public_request(self._get_req(rid))
            if rec["status"] == STATUS_PROCESSING:
                return 202, {"ok": True, **rec}
            return 200, {"ok": rec["status"] == STATUS_SUCCEEDED, **rec}

        @app.route("GET", "/group-requests/{rid}")
        def get_request(req):
            return {"ok": True, "request": self._public_request(self._get_req(req.params["rid"]))}

        @app.route("GET", "/tickets/{tid}")
        def get_ticket(req):
            st = self.store.read()
            t = st["tickets"].get(req.params["tid"])
            if t is None:
                raise ApiError(404, "TICKET_NOT_FOUND")
            return {"ok": True, "ticket": self._public_ticket(t),
                    "checkin_events": [e for e in st["checkin_events"].values()
                                       if e.get("ticket_id") == t["ticket_id"]]}

        @app.route("POST", "/checkin-events")
        def checkin_event(req):
            eid = req.body.get("event_id") or f"{req.body.get('ticket_id')}:{req.body.get('session_id')}"
            event = {
                "event_id": eid,
                "ticket_id": req.body.get("ticket_id"),
                "session_id": req.body.get("session_id"),
                "zone_id": req.body.get("zone_id"),
                "checkin_id": req.body.get("checkin_id"),
                "at": req.body.get("at") or now_ms(),
            }

            def fn(state):
                dup = eid in state["checkin_events"]
                state["checkin_events"][eid] = event
                t = state["tickets"].get(event["ticket_id"])
                if t is not None and not any(
                        c.get("session_id") == event["session_id"] for c in t["checkins"]):
                    t["checkins"].append({"session_id": event["session_id"],
                                           "zone_id": event["zone_id"], "at": event["at"],
                                           "checkin_id": event["checkin_id"]})
                return {"duplicate": dup}
            info = self.store.mutate(fn)
            return {"ok": True, **info}

        @app.route("POST", "/admin/delay")
        def set_delay(req):
            self.app.internal_delay_ms = int(req.body.get("ms", 0))
            return {"ok": True, "internal_delay_ms": self.app.internal_delay_ms}

        @app.route("GET", "/admin/state")
        def admin_state(_req):
            return {"ok": True, "state": self.store.read()}

        self._register_cash_routes()

    # ------------------------------------------------------- cash finance API
    def _register_cash_routes(self):
        import copy as _copy

        app = self.app

        def commit(fn):
            result = self.store.mutate(fn)
            return _copy.deepcopy(result)

        @app.route("POST", "/cash/vouchers")
        def cash_submit_voucher(req):
            result = commit(lambda state: cash_domain.accept_voucher(state, req.body))
            self.log(f"cash voucher received: {result['voucher_id']} "
                     f"W={result['window_id']} seq={result['shift_seq']} "
                     f"verify={result.get('verify_state')} "
                     f"dup={result.get('duplicate')} prefix={result.get('chain_verified_prefix')} "
                     f"issued={result.get('settlements_issued')}")
            return result

        @app.route("GET", "/cash/vouchers")
        def cash_list_vouchers(_req):
            st = self.store.read()
            cash = cash_domain.ensure_center_cash(st)
            return {"ok": True,
                    "vouchers": [cash_domain.voucher_view(r)
                                 for r in sorted(cash["vouchers"].values(),
                                                 key=lambda r: (r["voucher"]["window_id"],
                                                                r["voucher"]["shift_seq"]))]}

        @app.route("GET", "/cash/vouchers/{voucher_id}")
        def cash_get_voucher(req):
            st = self.store.read()
            cash = cash_domain.ensure_center_cash(st)
            rec = cash["vouchers"].get(req.params["voucher_id"])
            if rec is None:
                raise ApiError(404, "VOUCHER_NOT_FOUND", req.params["voucher_id"])
            return {"ok": True, "voucher": cash_domain.voucher_view(rec),
                    "document": rec["voucher"]}

        @app.route("POST", "/cash/shift-status")
        def cash_shift_status_post(req):
            refs = req.body.get("shifts")
            if not isinstance(refs, list) or not refs:
                raise ApiError(400, "EMPTY_SHIFTS",
                               "body 需含 shifts: [{window_id, shift_seq}]")
            result = commit(lambda state: {
                "ok": True,
                "shifts": cash_domain.build_shift_statuses(state, refs, refresh=True)})
            return result

        @app.route("GET", "/cash/shift-status")
        def cash_shift_status_get(req):
            q = req.query
            wid = q.get("window_id")
            seqs_raw = q.get("seqs", "")
            if not wid or not seqs_raw:
                raise ApiError(400, "BAD_QUERY",
                               "需要 ?window_id=W-Z1&seqs=1,2")
            refs = []
            for part in seqs_raw.split(","):
                part = part.strip()
                if part:
                    try:
                        refs.append({"window_id": wid, "shift_seq": int(part)})
                    except ValueError:
                        raise ApiError(400, "BAD_QUERY", f"seqs 中的 {part!r} 不是正整数")
            if not refs:
                raise ApiError(400, "BAD_QUERY", "seqs 不能为空")
            st = self.store.read()
            return {"ok": True,
                    "shifts": cash_domain.build_shift_statuses(st, refs)}

        @app.route("GET", "/cash/windows/{window_id}/shifts")
        def cash_window_shifts(req):
            return cash_domain.list_window_shifts(self.store.read(),
                                                 req.params["window_id"])

        @app.route("POST", "/cash/settlements")
        def cash_create_settlement(req):
            result = commit(lambda state: cash_domain.register_settlement(state, req.body))
            s = result["settlement"]
            self.log(f"cash settlement {s['settlement_id']}: {s['status']} "
                     f"shifts={len(s['shifts'])} dup={result.get('duplicate')} "
                     f"blockers={[b.get('code') for b in s.get('blockers', [])]}")
            return result

        @app.route("GET", "/cash/settlements")
        def cash_list_settlements(_req):
            return cash_domain.list_settlements(self.store.read())

        @app.route("GET", "/cash/settlements/{settlement_id}")
        def cash_get_settlement(req):
            return cash_domain.get_settlement(self.store.read(),
                                              req.params["settlement_id"])

        @app.route("POST", "/cash/settlements/{settlement_id}/issue")
        def cash_issue_settlement(req):
            sid = req.params["settlement_id"]
            result = commit(lambda state: cash_domain.reissue_settlement(state, sid))
            self.log(f"cash settlement {sid} recheck: "
                     f"issued_now={result.get('issued_now')} "
                     f"status={result['settlement']['status']}")
            return result


def main(argv=None):
    p = argparse.ArgumentParser(description="Museum ticket center")
    p.add_argument("--data-dir", required=True)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--secret", required=True)
    args = p.parse_args(argv)

    center = Center(args.data_dir, args.secret)
    center.start_background()
    try:
        run_forever(center.app, args.host, args.port)
    finally:
        center.stop()


if __name__ == "__main__":
    main()
