"""Exhibit re-signage scheduling (展区换版调度).

This module adds a *rotation scheduler* on top of the signage proofreading
service.  A duty operator registers an exhibit (entrances, an exit, screens,
which controller owns each screen, and the currently displayed public
manuscript / destination), sets a publication target, and issues batches of
work orders.  Every work order is addressed to exactly one controller and
covers all of that controller's screens; the controller swaps the whole group
at once or voids the whole group and keeps the old display.

Safety model
============

A display configuration is a functional graph over screens: every screen has
exactly one destination, either another screen in the same exhibit or the
exhibit's exit token.  The graph is safe when every entrance reaches the exit
by following arrows.

At issuance time the scheduler considers controllers that (a) have no
unresolved work order and (b) own at least one screen whose manuscript, text
or destination differs from the latest publication target.  A candidate batch
is safe only if, *together with the still-pending work orders*, every possible
combination of "this controller swaps" / "this controller keeps its old
display" keeps every entrance able to reach the exit.  The scheduler issues a
largest safe batch, breaking ties by the lexicographically smallest sorted
controller-id list.  With at most 12 controllers this is a bounded, exact
search (at most ``3**12`` combinations over all candidate subsets).

Durability / concurrency
========================

Exhibits, confirmed display, targets, work orders, acks and issue requests all
live in ``rotation.db``.  Order content is frozen at issuance: later target
updates or manuscript edits never rewrite an old order.  Issuance writes the
whole batch (and its request record) in one SQLite transaction; ack receipt is
serialized against issuance by the scheduler lock, so concurrent calls behave
like some serial order and a partial batch is never emitted.  A request id
replayed with the same capacity returns the original batch; the same id with a
different capacity is rejected.

Accepts are bound to the exact work order by :func:`order_digest`.  Duplicate
acks return the original result, conflicting/unknown acks are rejected, and a
late duplicate ack never mutates the confirmed display or another controller's
pending order.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from itertools import combinations
from pathlib import Path
from typing import Any, Iterable

from .crypto import canonical_json, sha256_hex
from .errors import IntegrityError, InvalidInput, InvalidState, NotFound

MAX_CONTROLLERS = 12
DEFAULT_EXIT = "EXIT"

_SCREEN_FIELDS = (
    "screen_id",
    "manuscript_id",
    "version",
    "text",
    "text_hash",
    "destination",
)
_OUTCOMES = ("swapped", "voided")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def _dump(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _load(text: str) -> Any:
    return json.loads(text)


def projected_order(order: dict[str, Any]) -> dict[str, Any]:
    """The immutable, content-bearing projection of a work order."""
    try:
        screens = order["screens"]
        payload = {
            "order_id": order["order_id"],
            "exhibit_id": order["exhibit_id"],
            "controller_id": order["controller_id"],
            "screens": [
                {field: screen[field] for field in _SCREEN_FIELDS}
                for screen in sorted(screens, key=lambda item: item["screen_id"])
            ],
        }
        # Validate the projection eagerly so a malformed order cannot produce
        # a digest that silently ignores fields.
        if not isinstance(payload["screens"], list) or not payload["screens"]:
            raise InvalidInput("work order must contain at least one screen")
    except (KeyError, TypeError) as exc:
        raise InvalidInput("malformed work order") from exc
    return payload


def order_digest(order: dict[str, Any]) -> str:
    """Digest binding an ack to the exact frozen work-order content."""
    return sha256_hex(canonical_json(projected_order(order)))


def _reaches_exit(start: str, destinations: dict[str, str], exit_token: str) -> bool:
    seen: set[str] = set()
    current = start
    while current != exit_token:
        if current in seen or current not in destinations:
            return False
        seen.add(current)
        current = destinations[current]
    return True


class RotationStore:
    """SQLite persistence for exhibits, targets, orders and issue requests."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(
            str(self.path), timeout=30, check_same_thread=False, isolation_level=None
        )
        self.conn.row_factory = sqlite3.Row
        try:
            self.conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.DatabaseError:  # pragma: no cover - exotic filesystems
            pass
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS exhibits (
                exhibit_id     TEXT PRIMARY KEY,
                exit_token     TEXT NOT NULL,
                entrances_json TEXT NOT NULL,
                created_at     TEXT NOT NULL,
                created_by     TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS screens (
                exhibit_id     TEXT NOT NULL,
                screen_id      TEXT NOT NULL,
                controller_id  TEXT NOT NULL,
                manuscript_id  TEXT NOT NULL,
                version        INTEGER NOT NULL,
                text           TEXT NOT NULL,
                text_hash      TEXT NOT NULL,
                destination    TEXT NOT NULL,
                PRIMARY KEY (exhibit_id, screen_id)
            );
            CREATE TABLE IF NOT EXISTS targets (
                exhibit_id    TEXT PRIMARY KEY,
                target_id     TEXT NOT NULL,
                entries_json  TEXT NOT NULL,
                updated_at    TEXT NOT NULL,
                updated_by    TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS orders (
                order_id       TEXT PRIMARY KEY,
                exhibit_id     TEXT NOT NULL,
                controller_id  TEXT NOT NULL,
                request_id     TEXT NOT NULL,
                screens_json   TEXT NOT NULL,
                order_digest   TEXT NOT NULL,
                state          TEXT NOT NULL,
                outcome        TEXT,
                created_at     TEXT NOT NULL,
                completed_at   TEXT,
                ack_id         TEXT,
                ack_json       TEXT,
                result_json    TEXT
            );
            CREATE UNIQUE INDEX IF NOT EXISTS orders_one_pending_per_controller
                ON orders(exhibit_id, controller_id) WHERE state='pending';
            CREATE UNIQUE INDEX IF NOT EXISTS orders_ack_unique
                ON orders(ack_id) WHERE ack_id IS NOT NULL;
            CREATE TABLE IF NOT EXISTS issue_requests (
                exhibit_id   TEXT NOT NULL,
                request_id   TEXT NOT NULL,
                capacity     INTEGER NOT NULL,
                result_json  TEXT NOT NULL,
                issued_at    TEXT NOT NULL,
                PRIMARY KEY (exhibit_id, request_id)
            );
            """
        )

    @contextmanager
    def immediate(self):
        """One write transaction (``BEGIN IMMEDIATE`` … ``COMMIT``)."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    def close(self) -> None:
        self.conn.close()

    # exhibits ---------------------------------------------------------
    def add_exhibit(
        self,
        exhibit_id: str,
        exit_token: str,
        entrances: list[str],
        screens: list[dict[str, Any]],
        created_at: str,
        created_by: str,
    ) -> None:
        with self.immediate():
            self.conn.execute(
                "INSERT INTO exhibits (exhibit_id, exit_token, entrances_json,"
                " created_at, created_by) VALUES (?,?,?,?,?)",
                (exhibit_id, exit_token, _dump(entrances), created_at, created_by),
            )
            for screen in screens:
                self.conn.execute(
                    "INSERT INTO screens (exhibit_id, screen_id, controller_id,"
                    " manuscript_id, version, text, text_hash, destination)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (
                        exhibit_id,
                        screen["screen_id"],
                        screen["controller_id"],
                        screen["manuscript_id"],
                        screen["version"],
                        screen["text"],
                        screen["text_hash"],
                        screen["destination"],
                    ),
                )

    def get_exhibit_row(self, exhibit_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM exhibits WHERE exhibit_id=?", (exhibit_id,)
        ).fetchone()
        if not row:
            return None
        record = dict(row)
        record["entrances"] = _load(record.pop("entrances_json"))
        return record

    def get_screens(self, exhibit_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM screens WHERE exhibit_id=? ORDER BY screen_id",
            (exhibit_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def update_screen_displays(
        self, exhibit_id: str, screens: Iterable[dict[str, Any]]
    ) -> None:
        for screen in screens:
            self.conn.execute(
                "UPDATE screens SET manuscript_id=?, version=?, text=?, text_hash=?,"
                " destination=? WHERE exhibit_id=? AND screen_id=?",
                (
                    screen["manuscript_id"],
                    screen["version"],
                    screen["text"],
                    screen["text_hash"],
                    screen["destination"],
                    exhibit_id,
                    screen["screen_id"],
                ),
            )

    # targets ----------------------------------------------------------
    def set_target(
        self,
        exhibit_id: str,
        target_id: str,
        entries: list[dict[str, Any]],
        updated_at: str,
        updated_by: str,
    ) -> None:
        with self.immediate():
            self.conn.execute(
                "INSERT OR REPLACE INTO targets (exhibit_id, target_id, entries_json,"
                " updated_at, updated_by) VALUES (?,?,?,?,?)",
                (exhibit_id, target_id, _dump(entries), updated_at, updated_by),
            )

    def get_target(self, exhibit_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM targets WHERE exhibit_id=?", (exhibit_id,)
        ).fetchone()
        if not row:
            return None
        record = dict(row)
        record["entries"] = _load(record.pop("entries_json"))
        record["entries_by_screen"] = {
            entry["screen_id"]: entry for entry in record["entries"]
        }
        return record

    # orders -----------------------------------------------------------
    def insert_orders_and_request(
        self,
        orders: list[dict[str, Any]],
        request_id: str,
        capacity: int,
        result: dict[str, Any],
        issued_at: str,
    ) -> None:
        with self.immediate():
            for order in orders:
                self.conn.execute(
                    "INSERT INTO orders (order_id, exhibit_id, controller_id,"
                    " request_id, screens_json, order_digest, state, created_at)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (
                        order["order_id"],
                        order["exhibit_id"],
                        order["controller_id"],
                        request_id,
                        _dump(order["screens"]),
                        order["order_digest"],
                        "pending",
                        order["created_at"],
                    ),
                )
            self.conn.execute(
                "INSERT INTO issue_requests (exhibit_id, request_id, capacity,"
                " result_json, issued_at) VALUES (?,?,?,?,?)",
                (
                    orders[0]["exhibit_id"] if orders else result["exhibit_id"],
                    request_id,
                    capacity,
                    _dump(result),
                    issued_at,
                ),
            )

    def _order_from_row(self, row: sqlite3.Row) -> dict[str, Any]:
        record = dict(row)
        record["screens"] = _load(record.pop("screens_json"))
        ack_json = record.pop("ack_json")
        result_json = record.pop("result_json")
        record["ack"] = _load(ack_json) if ack_json else None
        record["result"] = _load(result_json) if result_json else None
        return record

    def get_order(self, order_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM orders WHERE order_id=?", (order_id,)
        ).fetchone()
        return self._order_from_row(row) if row else None

    def get_order_by_ack(self, ack_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM orders WHERE ack_id=?", (ack_id,)
        ).fetchone()
        return self._order_from_row(row) if row else None

    def list_orders(
        self, exhibit_id: str, state: str | None = None
    ) -> list[dict[str, Any]]:
        if state is None:
            rows = self.conn.execute(
                "SELECT * FROM orders WHERE exhibit_id=? ORDER BY created_at, order_id",
                (exhibit_id,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM orders WHERE exhibit_id=? AND state=?"
                " ORDER BY created_at, order_id",
                (exhibit_id, state),
            ).fetchall()
        return [self._order_from_row(row) for row in rows]

    def complete_order(
        self,
        order: dict[str, Any],
        outcome: str,
        ack: dict[str, Any],
        result: dict[str, Any],
        completed_at: str,
    ) -> bool:
        """Apply the terminal ack and (for a swap) the group display update."""
        with self.immediate():
            cursor = self.conn.execute(
                "UPDATE orders SET state='completed', outcome=?, completed_at=?,"
                " ack_id=?, ack_json=?, result_json=?"
                " WHERE order_id=? AND state='pending'",
                (
                    outcome,
                    completed_at,
                    ack["ack_id"],
                    _dump(ack),
                    _dump(result),
                    order["order_id"],
                ),
            )
            if cursor.rowcount != 1:
                return False
            if outcome == "swapped":
                self.update_screen_displays(order["exhibit_id"], order["screens"])
            return True

    # issue requests ---------------------------------------------------
    def get_request(self, exhibit_id: str, request_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM issue_requests WHERE exhibit_id=? AND request_id=?",
            (exhibit_id, request_id),
        ).fetchone()
        if not row:
            return None
        record = dict(row)
        record["result"] = _load(record.pop("result_json"))
        return record


class RotationScheduler:
    """Register exhibits, set targets and issue/apply work orders."""

    def __init__(
        self,
        workdir: str | Path,
        *,
        manuscripts: Any | None = None,
        db_path: str | Path | None = None,
    ) -> None:
        self.workdir = Path(workdir)
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.manuscripts = manuscripts
        self.store = RotationStore(db_path or (self.workdir / "rotation.db"))
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ #
    # Registration
    # ------------------------------------------------------------------ #
    def register_exhibit(
        self,
        *,
        exhibit_id: str,
        entrances: Iterable[str],
        screens: Iterable[dict[str, Any]],
        exit_token: str = DEFAULT_EXIT,
        actor: str,
    ) -> dict[str, Any]:
        """Register an exhibit's screens and their current confirmed display.

        Each screen binds a registered public manuscript (id, version, text
        and hash are taken from the editing store now).  ``entrances`` must
        name screens in this exhibit; every destination must be another screen
        here or the exit token; and the *current* display must already let
        every entrance reach the exit.
        """
        if not exhibit_id or not actor:
            raise InvalidInput("exhibit_id and actor are required")
        if not isinstance(exit_token, str) or not exit_token:
            raise InvalidInput("exit_token must be a non-empty string")
        with self._lock:
            if self.store.get_exhibit_row(exhibit_id) is not None:
                raise InvalidState(f"exhibit already registered: {exhibit_id}")
            normalized = self._normalize_screens(screens, exit_token)
            screen_by_id = {screen["screen_id"]: screen for screen in normalized}
            entrance_list = list(dict.fromkeys(entrances))
            if not entrance_list:
                raise InvalidInput("at least one entrance is required")
            for entrance in entrance_list:
                if entrance not in screen_by_id:
                    raise InvalidInput(f"entrance is not a screen in this exhibit: {entrance}")
            controllers = {screen["controller_id"] for screen in normalized}
            if len(controllers) > MAX_CONTROLLERS:
                raise InvalidInput(
                    f"an exhibit may have at most {MAX_CONTROLLERS} controllers"
                )
            destinations = {
                screen["screen_id"]: screen["destination"] for screen in normalized
            }
            for entrance in entrance_list:
                if not _reaches_exit(entrance, destinations, exit_token):
                    raise InvalidInput(
                        f"entrance {entrance} cannot currently reach the exit; "
                        "registration requires a safe current display"
                    )
            created_at = _now()
            self.store.add_exhibit(
                exhibit_id, exit_token, entrance_list, normalized, created_at, actor
            )
            return self.get_exhibit(exhibit_id)

    def _normalize_screens(
        self, screens: Iterable[dict[str, Any]], exit_token: str
    ) -> list[dict[str, Any]]:
        raw_list = list(screens)
        if not raw_list:
            raise InvalidInput("at least one screen is required")
        normalized: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw in raw_list:
            if not isinstance(raw, dict):
                raise InvalidInput("each screen must be an object")
            try:
                screen_id = raw["screen_id"]
                controller_id = raw["controller_id"]
                manuscript_id = raw["manuscript_id"]
                destination = raw["destination"]
            except KeyError as exc:
                raise InvalidInput(f"screen is missing {exc.args[0]}") from exc
            version = raw.get("version")
            if not isinstance(screen_id, str) or not screen_id:
                raise InvalidInput("screen_id must be a non-empty string")
            if screen_id == exit_token:
                raise InvalidInput("a screen id may not equal the exit token")
            if screen_id in seen:
                raise InvalidInput(f"duplicate screen id: {screen_id}")
            seen.add(screen_id)
            if not isinstance(controller_id, str) or not controller_id:
                raise InvalidInput("controller_id must be a non-empty string")
            manuscript = self._resolve_manuscript(manuscript_id, version)
            normalized.append(
                {
                    "screen_id": screen_id,
                    "controller_id": controller_id,
                    "manuscript_id": manuscript["manuscript_id"],
                    "version": manuscript["version"],
                    "text": manuscript["text"],
                    "text_hash": manuscript["text_hash"],
                    "destination": destination,
                }
            )
        screen_ids = {screen["screen_id"] for screen in normalized}
        for screen in normalized:
            destination = screen["destination"]
            if not isinstance(destination, str) or not destination:
                raise InvalidInput("destination must be a non-empty string")
            if destination not in screen_ids and destination != exit_token:
                raise InvalidInput(
                    "destination must be a screen in this exhibit or the exit: "
                    f"{destination}"
                )
        if exit_token in screen_ids:
            raise InvalidInput("a screen id may not equal the exit token")
        return normalized

    def _resolve_manuscript(
        self, manuscript_id: Any, version: Any
    ) -> dict[str, Any]:
        if not isinstance(manuscript_id, str) or not manuscript_id:
            raise InvalidInput("manuscript_id must be a non-empty string")
        if version is not None and (
            not isinstance(version, int) or isinstance(version, bool)
        ):
            raise InvalidInput("version must be an integer")
        if self.manuscripts is None:
            raise InvalidState("no registered-manuscript source is configured")
        row = self.manuscripts.resolve_manuscript(manuscript_id, version)
        if row is None:
            raise NotFound(
                f"manuscript is not registered: {manuscript_id}"
                + ("" if version is None else f" v{version}")
            )
        return {
            "manuscript_id": row["manuscript_id"],
            "version": int(row["version"]),
            "text": row["text"],
            "text_hash": row["text_hash"],
        }

    # ------------------------------------------------------------------ #
    # Reads
    # ------------------------------------------------------------------ #
    def get_exhibit(self, exhibit_id: str) -> dict[str, Any]:
        with self._lock:
            row = self.store.get_exhibit_row(exhibit_id)
            if row is None:
                raise NotFound(f"unknown exhibit: {exhibit_id}")
            screens = self.store.get_screens(exhibit_id)
            return {
                "exhibit_id": row["exhibit_id"],
                "exit_token": row["exit_token"],
                "entrances": row["entrances"],
                "controllers": sorted({s["controller_id"] for s in screens}),
                "screens": screens,
                "created_at": row["created_at"],
                "created_by": row["created_by"],
            }

    def get_display(self, exhibit_id: str) -> dict[str, Any]:
        """The confirmed on-site display (survives restarts)."""
        exhibit = self.get_exhibit(exhibit_id)
        return {
            "exhibit_id": exhibit_id,
            "exit_token": exhibit["exit_token"],
            "entrances": exhibit["entrances"],
            "screens": exhibit["screens"],
        }

    def get_target(self, exhibit_id: str) -> dict[str, Any] | None:
        with self._lock:
            target = self.store.get_target(exhibit_id)
            if target is None:
                return None
            return {
                "exhibit_id": target["exhibit_id"],
                "target_id": target["target_id"],
                "entries": target["entries"],
                "updated_at": target["updated_at"],
                "updated_by": target["updated_by"],
            }

    def get_order(self, order_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self.store.get_order(order_id)

    def list_orders(
        self, exhibit_id: str, *, state: str | None = None
    ) -> list[dict[str, Any]]:
        with self._lock:
            return self.store.list_orders(exhibit_id, state)

    def list_pending(self, exhibit_id: str) -> list[dict[str, Any]]:
        """Unresolved work orders (no terminal ack received yet)."""
        return self.list_orders(exhibit_id, state="pending")

    def get_issue_result(
        self, exhibit_id: str, request_id: str
    ) -> dict[str, Any] | None:
        """The persisted result of a previously issued request."""
        with self._lock:
            record = self.store.get_request(exhibit_id, request_id)
            if record is None:
                return None
            result = dict(record["result"])
            result["capacity"] = record["capacity"]
            result["issued_at"] = record["issued_at"]
            return result

    # ------------------------------------------------------------------ #
    # Publication target
    # ------------------------------------------------------------------ #
    def set_target(
        self,
        *,
        exhibit_id: str,
        entries: Iterable[dict[str, Any]] | dict[str, dict[str, Any]],
        actor: str,
    ) -> dict[str, Any]:
        """Publish a new target; the text is snapshotted from the registry."""
        if not actor:
            raise InvalidInput("actor is required")
        with self._lock:
            exhibit = self.get_exhibit(exhibit_id)
            screen_ids = {screen["screen_id"] for screen in exhibit["screens"]}
            raw_entries = self._entries_list(entries)
            normalized = [
                self._normalize_target_entry(raw, exhibit["exit_token"])
                for raw in raw_entries
            ]
            covered = {entry["screen_id"] for entry in normalized}
            if covered != screen_ids:
                missing = sorted(screen_ids - covered)
                extra = sorted(covered - screen_ids)
                raise InvalidInput(
                    "a publication target must name every screen exactly once "
                    f"(missing={missing}, unknown={extra})"
                )
            for entry in normalized:
                if (
                    entry["destination"] != exhibit["exit_token"]
                    and entry["destination"] not in screen_ids
                ):
                    raise InvalidInput(
                        "target destination must be a screen in this exhibit "
                        f"or the exit: {entry['destination']}"
                    )
            normalized.sort(key=lambda entry: entry["screen_id"])
            target_id = _new_id("target")
            updated_at = _now()
            self.store.set_target(exhibit_id, target_id, normalized, updated_at, actor)
            return {
                "exhibit_id": exhibit_id,
                "target_id": target_id,
                "entries": normalized,
                "updated_at": updated_at,
                "updated_by": actor,
            }

    @staticmethod
    def _entries_list(
        entries: Iterable[dict[str, Any]] | dict[str, dict[str, Any]]
    ) -> list[dict[str, Any]]:
        if isinstance(entries, dict):
            result = []
            for screen_id, spec in entries.items():
                if not isinstance(spec, dict):
                    raise InvalidInput("target entry must be an object")
                item = dict(spec)
                item["screen_id"] = screen_id
                result.append(item)
            return result
        if isinstance(entries, list):
            return list(entries)
        raise InvalidInput("target entries must be a mapping or a list")

    def _normalize_target_entry(
        self, raw: dict[str, Any], exit_token: str
    ) -> dict[str, Any]:
        if not isinstance(raw, dict):
            raise InvalidInput("target entry must be an object")
        try:
            screen_id = raw["screen_id"]
            manuscript_id = raw["manuscript_id"]
            destination = raw["destination"]
        except KeyError as exc:
            raise InvalidInput(f"target entry is missing {exc.args[0]}") from exc
        if not isinstance(screen_id, str) or not screen_id:
            raise InvalidInput("screen_id must be a non-empty string")
        if destination != exit_token and not isinstance(destination, str):
            raise InvalidInput("destination must be a screen id or the exit")
        manuscript = self._resolve_manuscript(manuscript_id, raw.get("version"))
        return {
            "screen_id": screen_id,
            "manuscript_id": manuscript["manuscript_id"],
            "version": manuscript["version"],
            "text": manuscript["text"],
            "text_hash": manuscript["text_hash"],
            "destination": destination,
        }

    # ------------------------------------------------------------------ #
    # Issuance
    # ------------------------------------------------------------------ #
    def issue_batch(
        self,
        *,
        exhibit_id: str,
        request_id: str,
        capacity: int,
        actor: str = "duty-operator",
    ) -> dict[str, Any]:
        """Issue the largest safe batch, or an empty batch if none is safe."""
        if not isinstance(request_id, str) or not request_id:
            raise InvalidInput("request_id must be a non-empty string")
        if not isinstance(capacity, int) or isinstance(capacity, bool) or capacity < 0:
            raise InvalidInput("capacity must be a non-negative integer")
        with self._lock:
            exhibit = self.get_exhibit(exhibit_id)
            existing = self.store.get_request(exhibit_id, request_id)
            if existing is not None:
                if existing["capacity"] != capacity:
                    raise InvalidState(
                        f"request {request_id} was issued with capacity "
                        f"{existing['capacity']}, not {capacity}"
                    )
                return existing["result"]

            target = self.store.get_target(exhibit_id)
            if target is None:
                raise InvalidState("no publication target has been set for this exhibit")

            screens: list[dict[str, Any]] = exhibit["screens"]
            target_by_screen = target["entries_by_screen"]
            controllers: dict[str, list[dict[str, Any]]] = {}
            for screen in screens:
                controllers.setdefault(screen["controller_id"], []).append(screen)

            pending_orders = self.store.list_orders(exhibit_id, state="pending")
            pending_controllers = {order["controller_id"] for order in pending_orders}
            pending_destinations = {
                order["controller_id"]: {
                    screen["screen_id"]: screen["destination"]
                    for screen in order["screens"]
                }
                for order in pending_orders
            }

            eligible: list[str] = []
            target_destinations: dict[str, dict[str, str]] = {}
            for controller_id in sorted(controllers):
                if controller_id in pending_controllers:
                    continue
                screen_list = controllers[controller_id]
                different = False
                destinations: dict[str, str] = {}
                for screen in screen_list:
                    wanted = target_by_screen[screen["screen_id"]]
                    destinations[screen["screen_id"]] = wanted["destination"]
                    if (
                        screen["manuscript_id"] != wanted["manuscript_id"]
                        or screen["version"] != wanted["version"]
                        or screen["text_hash"] != wanted["text_hash"]
                        or screen["destination"] != wanted["destination"]
                    ):
                        different = True
                if different:
                    eligible.append(controller_id)
                    target_destinations[controller_id] = destinations

            chosen: tuple[str, ...] | None = None
            max_size = min(capacity, len(eligible))
            for size in range(max_size, 0, -1):
                for combo in combinations(eligible, size):
                    order_destinations = dict(pending_destinations)
                    for controller_id in combo:
                        order_destinations[controller_id] = target_destinations[controller_id]
                    if self._all_assignments_safe(
                        screens, exhibit["entrances"], exhibit["exit_token"],
                        order_destinations,
                    ):
                        chosen = combo
                        break
                if chosen is not None:
                    break

            issued_at = _now()
            orders: list[dict[str, Any]] = []
            for controller_id in chosen or ():
                payload_screens = []
                for screen in sorted(controllers[controller_id], key=lambda s: s["screen_id"]):
                    wanted = target_by_screen[screen["screen_id"]]
                    payload_screens.append(
                        {
                            "screen_id": screen["screen_id"],
                            "manuscript_id": wanted["manuscript_id"],
                            "version": wanted["version"],
                            "text": wanted["text"],
                            "text_hash": wanted["text_hash"],
                            "destination": wanted["destination"],
                        }
                    )
                order = {
                    "order_id": _new_id("work"),
                    "exhibit_id": exhibit_id,
                    "controller_id": controller_id,
                    "request_id": request_id,
                    "screens": payload_screens,
                    "created_at": issued_at,
                }
                order["order_digest"] = order_digest(order)
                orders.append(order)

            result = {
                "exhibit_id": exhibit_id,
                "request_id": request_id,
                "capacity": capacity,
                "issued_at": issued_at,
                "order_ids": [order["order_id"] for order in orders],
                "orders": orders,
            }
            self.store.insert_orders_and_request(
                orders, request_id, capacity, result, issued_at
            )
            return result

    @staticmethod
    def _all_assignments_safe(
        screens: list[dict[str, Any]],
        entrances: list[str],
        exit_token: str,
        order_destinations: dict[str, dict[str, str]],
    ) -> bool:
        """Every swap/keep combination for controllers with orders is safe."""
        controllers = sorted(order_destinations)
        index = {controller: position for position, controller in enumerate(controllers)}
        for mask in range(1 << len(controllers)):
            destinations: dict[str, str] = {}
            for screen in screens:
                controller = screen["controller_id"]
                position = index.get(controller)
                if position is not None and (mask >> position) & 1:
                    destinations[screen["screen_id"]] = order_destinations[controller][
                        screen["screen_id"]
                    ]
                else:
                    destinations[screen["screen_id"]] = screen["destination"]
            if all(_reaches_exit(e, destinations, exit_token) for e in entrances):
                continue
            return False
        return True

    # ------------------------------------------------------------------ #
    # Ack receipt
    # ------------------------------------------------------------------ #
    def receive_ack(self, ack: dict[str, Any]) -> dict[str, Any]:
        """Apply a terminal controller ack exactly once."""
        if not isinstance(ack, dict):
            raise InvalidInput("ack must be an object")
        for field in ("ack_id", "order_id", "order_digest", "exhibit_id",
                      "controller_id", "outcome"):
            if field not in ack:
                raise InvalidInput(f"ack is missing {field}")
        if not isinstance(ack["ack_id"], str) or not ack["ack_id"]:
            raise InvalidInput("ack_id must be a non-empty string")
        if ack["outcome"] not in _OUTCOMES:
            raise InvalidInput("ack outcome must be 'swapped' or 'voided'")
        with self._lock:
            order = self.store.get_order(ack["order_id"])
            if order is None:
                raise NotFound(f"unknown work order: {ack['order_id']}")
            expected = order_digest(order)
            if ack["order_digest"] != expected:
                raise IntegrityError("ack digest does not match the work order")
            if ack["exhibit_id"] != order["exhibit_id"]:
                raise IntegrityError("ack exhibit does not match the work order")
            if ack["controller_id"] != order["controller_id"]:
                raise IntegrityError("ack controller does not match the work order")

            if order["state"] != "pending":
                recorded = order["ack"]
                if recorded and recorded.get("ack_id") == ack["ack_id"]:
                    if recorded.get("outcome") != ack["outcome"]:
                        raise InvalidState(
                            "ack id was already used with a different outcome"
                        )
                    return order["result"]
                raise InvalidState(
                    "work order is already completed with a different ack"
                )

            if self.store.get_order_by_ack(ack["ack_id"]) is not None:
                raise InvalidState("ack id is already bound to another work order")
            completed_at = _now()
            result = {
                "ack_id": ack["ack_id"],
                "order_id": order["order_id"],
                "exhibit_id": order["exhibit_id"],
                "controller_id": order["controller_id"],
                "outcome": ack["outcome"],
                "display_updated": ack["outcome"] == "swapped",
                "screen_ids": [screen["screen_id"] for screen in order["screens"]],
                "accepted_at": completed_at,
            }
            if not self.store.complete_order(
                order, ack["outcome"], ack, result, completed_at
            ):
                raise InvalidState("work order was completed concurrently")
            return result

    def close(self) -> None:
        self.store.close()
