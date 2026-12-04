"""Shared utilities for the museum group ticketing backend.

Pure Python standard library only:
- durable JSON state store (atomic replace + fsync, in-process lock)
- HMAC-signed ticket tokens (windows can validate a new ticket offline)
- JSON HTTP client used for service-to-service calls
- tiny JSON HTTP application framework
"""

from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import json
import os
import re
import sys
import threading
import time
import traceback
import uuid
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

# ---------------------------------------------------------------------------
# ids / time / encoding
# ---------------------------------------------------------------------------


def now_ms() -> int:
    return int(time.time() * 1000)


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def canonical_json(obj) -> bytes:
    """Deterministic JSON encoding used for idempotency hashes and tokens."""
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def content_hash(obj) -> str:
    return hashlib.sha256(canonical_json(obj)).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Signed tickets.  Center and every window share the runtime secret, so a
# window can verify a freshly issued group ticket without contacting center.
# ---------------------------------------------------------------------------

TOKEN_KIND = "museum-group-ticket-v1"


def sign_token(payload: dict, secret: str) -> str:
    body = dict(payload)
    body.setdefault("typ", TOKEN_KIND)
    body.setdefault("iat", now_ms())
    body_b = b64url_encode(canonical_json(body))
    sig = hmac.new(secret.encode("utf-8"), body_b.encode("ascii"), hashlib.sha256).digest()
    return f"{body_b}.{b64url_encode(sig)}"


class TokenError(ValueError):
    pass


def verify_token(token: str, secret: str) -> dict:
    try:
        body_b, sig_b = token.split(".", 1)
    except (ValueError, AttributeError):
        raise TokenError("malformed token")
    expected = hmac.new(secret.encode("utf-8"), body_b.encode("ascii"), hashlib.sha256).digest()
    try:
        sig = b64url_decode(sig_b)
    except Exception:
        raise TokenError("bad signature encoding")
    if not hmac.compare_digest(expected, sig):
        raise TokenError("bad signature")
    try:
        payload = json.loads(b64url_decode(body_b).decode("utf-8"))
    except Exception:
        raise TokenError("bad token payload")
    if payload.get("typ") != TOKEN_KIND:
        raise TokenError("wrong token type")
    return payload


# ---------------------------------------------------------------------------
# Durable store: one JSON snapshot per node, atomically replaced on every
# committed mutation.  A single server process owns each data directory.
# ---------------------------------------------------------------------------


class Store:
    def __init__(self, path: str, default_factory):
        self.path = os.path.abspath(path)
        self._lock = threading.RLock()
        self._default_factory = default_factory
        self.state = default_factory()
        self._load()

    def _load(self) -> None:
        if os.path.exists(self.path):
            try:
                with open(self.path, "r", encoding="utf-8") as fh:
                    self.state = json.load(fh)
            except (json.JSONDecodeError, OSError):
                # A torn file should not happen with atomic replace; keep a
                # backup aside and start from defaults rather than crash.
                backup = self.path + ".corrupt"
                try:
                    os.replace(self.path, backup)
                except OSError:
                    pass
                self.state = self._default_factory()
        else:
            self._flush_locked()

    def _flush_locked(self) -> None:
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, exist_ok=True)
        tmp = f"{self.path}.tmp-{os.getpid()}-{threading.get_ident()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.state, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)
        try:
            dfd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass

    def mutate(self, fn):
        """Run fn(state) under the write lock and persist afterwards.

        fn may return any value; if it raises, nothing is persisted.
        """
        with self._lock:
            result = fn(self.state)
            self._flush_locked()
            return result

    def read(self):
        with self._lock:
            return copy.deepcopy(self.state)


# ---------------------------------------------------------------------------
# HTTP client (service-to-service).  Transport failures are wrapped in
# EndpointUnreachable so orchestrators can stay PROCESSING and retry.
# ---------------------------------------------------------------------------


class EndpointUnreachable(Exception):
    pass


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str = "", **extra):
        super().__init__(message or code)
        self.status = status
        self.code = code
        self.message = message or code
        self.extra = extra


def http_json(method: str, url: str, body=None, headers=None, timeout: float = 8.0):
    """Return (http_status, parsed_json).  HTTP error statuses are returned
    as (status, body) instead of raising; only transport problems raise."""
    data = None
    hdrs = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, _safe_json(raw)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        return exc.code, _safe_json(raw)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise EndpointUnreachable(f"{method} {url}: {exc}") from exc


def _safe_json(raw: str):
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"raw": raw}


def post_json(url: str, body: dict, timeout: float = 8.0, headers=None):
    status, obj = http_json("POST", url, body=body, headers=headers, timeout=timeout)
    if status >= 500:
        raise EndpointUnreachable(f"POST {url}: server {status}")
    return obj


# ---------------------------------------------------------------------------
# Tiny HTTP framework
# ---------------------------------------------------------------------------


class Request:
    def __init__(self, handler: BaseHTTPRequestHandler, body, params, query):
        self.handler = handler
        self.body = body if isinstance(body, dict) else {}
        self.raw_body = body
        self.params = params
        self.query = query
        self.headers = handler.headers
        self.method = handler.command
        self.path = handler.path

    def header(self, name: str, default=None):
        return self.headers.get(name, default)


class App:
    def __init__(self, name: str):
        self.name = name
        self.routes = []  # (method, regex, fn, internal)
        self.internal_delay_ms = 0
        self.log = lambda msg: print(f"[{self.name}] {msg}", flush=True)

    def route(self, method: str, pattern: str, internal: bool = False):
        regex = "^" + re.sub(r"\{([a-zA-Z_]+)\}", r"(?P<\1>[^/]+)", pattern) + "$"

        def deco(fn):
            self.routes.append((method.upper(), re.compile(regex), fn, internal))
            return fn

        return deco

    def handle(self, handler: BaseHTTPRequestHandler):
        parsed = urlparse(handler.path)
        path = parsed.path
        from urllib.parse import parse_qs

        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        body = None
        if handler.command in ("POST", "PUT", "PATCH"):
            length = int(handler.headers.get("Content-Length") or 0)
            raw = handler.rfile.read(length) if length else b""
            if raw:
                try:
                    body = json.loads(raw.decode("utf-8"))
                except json.JSONDecodeError:
                    self._send(handler, 400, {"ok": False, "code": "BAD_JSON"})
                    return
            else:
                body = {}
        for method, rx, fn, internal in self.routes:
            if method != handler.command:
                continue
            m = rx.match(path)
            if not m:
                continue
            if internal and self.internal_delay_ms:
                time.sleep(self.internal_delay_ms / 1000.0)
            req = Request(handler, body, m.groupdict(), query)
            try:
                result = fn(req)
                if result is None:
                    return
                if isinstance(result, tuple):
                    status, payload = result
                else:
                    status, payload = 200, result
                self._send(handler, status, payload)
            except ApiError as exc:
                payload = {"ok": False, "code": exc.code, "message": exc.message}
                payload.update(exc.extra)
                self._send(handler, exc.status, payload)
            except Exception as exc:  # noqa: BLE001 - last-resort boundary
                traceback.print_exc()
                self._send(
                    handler,
                    500,
                    {"ok": False, "code": "INTERNAL_ERROR", "message": str(exc)},
                )
            return
        self._send(handler, 404, {"ok": False, "code": "NOT_FOUND", "path": path})

    @staticmethod
    def _send(handler: BaseHTTPRequestHandler, status: int, payload):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(data)))
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        try:
            handler.wfile.write(data)
        except BrokenPipeError:
            pass


class JsonServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    # Default socketserver backlog is 5; a burst of concurrent window/finance
    # calls (e.g. concurrent cash transactions at shift close) must not reset
    # connections that are merely waiting to be accepted.
    request_queue_size = 128


def serve(app: App, host: str, port: int) -> JsonServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            app.handle(self)

        def do_POST(self):
            app.handle(self)

        def do_PUT(self):
            app.handle(self)

        def log_message(self, fmt, *args):  # quiet; app logs structured lines
            pass

    server = JsonServer((host, port), Handler)
    server.app = app  # type: ignore[attr-defined]
    return server


def run_forever(app: App, host: str, port: int) -> JsonServer:
    server = serve(app, host, port)
    actual = server.server_address[1]
    app.log(f"listening on http://{host}:{actual}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return server
