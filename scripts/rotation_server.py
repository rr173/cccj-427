#!/usr/bin/env python3
"""Local HTTP entry point for the exhibit re-signage scheduler.

Start (data persists in --workdir between runs)::

    python3 -I scripts/rotation_server.py --workdir /tmp/museum --port 8765

The process also exposes one independently persisted simulator endpoint per
controller under ``/sim/<controller>/...``; each simulator writes its own
state/outbox file and can be restarted on its own.

Endpoints
=========

Scheduler (duty operator / registry)
  POST /manuscripts                     {manuscript_id, version?, text}
  POST /exhibits                        register an exhibit (see below)
  POST /exhibits/<id>/target            publish a target
  POST /exhibits/<id>/issue             {request_id, capacity}
  GET  /exhibits/<id>                   registration + entrances + screens
  GET  /exhibits/<id>/display           confirmed on-site display
  GET  /exhibits/<id>/orders[?state=pending]
  GET  /exhibits/<id>/target
  POST /acks                            receive a terminal controller ack

Simulator (independent controller process / identity)
  GET  /sim/<controller>/orders         pending orders addressed to it
  POST /sim/<controller>/execute        {order_id, outcome: swapped|voided}
  GET  /sim/<controller>/outbox         local display + acks (delivered flag)
  POST /sim/<controller>/deliver        push undelivered acks to the scheduler

All bodies are JSON; responses are JSON.  Errors map to 400/404/409/500.
"""

from __future__ import annotations

import argparse
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from signage.controller_sim import ControllerSimulator  # noqa: E402
from signage.errors import (  # noqa: E402
    AnnotationUnavailable,
    CryptoError,
    IntegrityError,
    InvalidInput,
    InvalidState,
    NotFound,
)
from signage.rotation import RotationScheduler  # noqa: E402
from signage.service import SignageService  # noqa: E402

_STATUS = {
    InvalidInput: 400,
    NotFound: 404,
    InvalidState: 409,
    IntegrityError: 409,
    CryptoError: 400,
    AnnotationUnavailable: 409,
}


def _status_for(exc: Exception) -> int:
    for cls, code in _STATUS.items():
        if isinstance(exc, cls):
            return code
    return 500


class App:
    def __init__(self, workdir: Path) -> None:
        self.workdir = workdir
        self.service = SignageService(workdir / "registry")
        self.scheduler = RotationScheduler(workdir / "scheduler",
                                           manuscripts=self.service.editing)

    def simulator(self, controller_id: str) -> ControllerSimulator:
        return ControllerSimulator(
            self.scheduler.store.path, controller_id,
            state_dir=self.workdir / "controllers",
        )


class Handler(BaseHTTPRequestHandler):
    app: App

    def log_message(self, fmt: str, *args) -> None:  # quieter default
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    # -- plumbing ------------------------------------------------------
    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length == 0:
            return {}
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise InvalidInput(f"invalid JSON body: {exc}") from exc
        if not isinstance(data, dict):
            raise InvalidInput("request body must be a JSON object")
        return data

    def _send(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _dispatch(self, method: str) -> None:
        try:
            status, payload = self._route(method)
        except Exception as exc:  # noqa: BLE001 - becomes an HTTP error
            status = _status_for(exc)
            payload = {"error": type(exc).__name__, "message": str(exc)}
        self._send(status, payload)

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    # -- routes --------------------------------------------------------
    def _route(self, method: str) -> tuple[int, dict]:
        url = urlparse(self.path)
        parts = [part for part in url.path.split("/") if part]
        query = parse_qs(url.query)
        body = self._body() if method == "POST" else {}

        if method == "GET" and parts == ["health"]:
            return 200, {"ok": True}

        # registry
        if method == "POST" and parts == ["manuscripts"]:
            result = self.app.service.register_manuscript(
                author=body.get("author", "curator"),
                manuscript_id=body["manuscript_id"],
                appearance_no=int(body.get("appearance_no", 0)),
                public_text=body["text"],
                version=int(body.get("version", 1)),
            )
            return 201, result

        # exhibits
        if method == "POST" and parts == ["exhibits"]:
            return 201, self.app.scheduler.register_exhibit(
                exhibit_id=body["exhibit_id"],
                entrances=body["entrances"],
                screens=body["screens"],
                exit_token=body.get("exit_token", "EXIT"),
                actor=body.get("actor", "curator"),
            )
        if len(parts) >= 2 and parts[0] == "exhibits":
            exhibit_id = parts[1]
            tail = parts[2:]
            sched = self.app.scheduler
            if method == "GET" and tail == []:
                return 200, sched.get_exhibit(exhibit_id)
            if method == "GET" and tail == ["display"]:
                return 200, sched.get_display(exhibit_id)
            if method == "GET" and tail == ["target"]:
                return 200, sched.get_target(exhibit_id) or {}
            if method == "GET" and tail == ["orders"]:
                state = (query.get("state") or [None])[0]
                return 200, {"orders": sched.list_orders(exhibit_id, state=state)}
            if method == "POST" and tail == ["target"]:
                return 200, sched.set_target(
                    exhibit_id=exhibit_id,
                    entries=body["entries"],
                    actor=body.get("actor", "curator"),
                )
            if method == "POST" and tail == ["issue"]:
                return 200, sched.issue_batch(
                    exhibit_id=exhibit_id,
                    request_id=body["request_id"],
                    capacity=int(body["capacity"]),
                    actor=body.get("actor", "duty-operator"),
                )
            raise NotFound(f"unknown exhibit endpoint: {url.path}")

        if method == "POST" and parts == ["acks"]:
            return 200, self.app.scheduler.receive_ack(body)

        # controller simulators
        if len(parts) >= 3 and parts[0] == "sim":
            controller_id = parts[1]
            action = parts[2]
            sim = self.app.simulator(controller_id)
            try:
                if method == "GET" and action == "orders":
                    return 200, {"orders": sim.pending_orders()}
                if method == "GET" and action == "outbox":
                    return 200, {"controller_id": controller_id,
                                 "outbox": sim.outbox(),
                                 "local_display": sim.local_display()}
                if method == "POST" and action == "execute":
                    return 200, sim.execute(
                        body["order_id"], body.get("outcome", "swapped")
                    )
                if method == "POST" and action == "deliver":
                    return 200, sim.deliver_to(self.app.scheduler)
            finally:
                sim.close()
            raise NotFound(f"unknown simulator endpoint: {url.path}")

        raise NotFound(f"no route for {method} {url.path}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", required=True,
                        help="persistent data directory")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    app = App(Path(args.workdir))
    handler = type("BoundHandler", (Handler,), {"app": app})
    server = ThreadingHTTPServer((args.host, args.port), handler)
    print(f"rotation scheduler listening on http://{args.host}:{args.port} "
          f"(workdir={args.workdir})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        app.scheduler.close()
        app.service.close()


if __name__ == "__main__":
    main()
