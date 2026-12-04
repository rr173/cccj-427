"""Independently persisted controller simulator (控制器模拟入口).

Each simulated controller owns its own little SQLite state file.  It reads
the scheduler's work orders (it is a separate actor; in production it would be
a controller on the museum network) and executes exactly one of the two
outcomes for a whole order:

* ``swapped`` — all of the controller's screens take the order's manuscript,
  text and destination at once;
* ``voided`` — nothing changes on the controller's screens; the old display
  stays.

Executing an order writes the local display and an ack *bound to that order*
into the simulator's own durable outbox.  The ack is not automatically handed
to the scheduler: the plant can have swapped the panels while the receipt is
still in transit.  Re-sending the same work order only re-fetches the original
ack (even after restarts); a different outcome is never invented for it.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .errors import InvalidInput, InvalidState, NotFound
from .rotation import order_digest, projected_order

_OUTCOMES = ("swapped", "voided")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _dump(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class ControllerSimulator:
    """One controller with its own durable display state and ack outbox."""

    def __init__(
        self,
        rotation_db: str | Path,
        controller_id: str,
        *,
        state_dir: str | Path | None = None,
    ) -> None:
        if not controller_id:
            raise InvalidInput("controller_id is required")
        self.controller_id = controller_id
        self.rotation_db = Path(rotation_db)
        if not self.rotation_db.exists():
            raise NotFound(f"scheduler store does not exist: {self.rotation_db}")
        state_dir = Path(state_dir) if state_dir else self.rotation_db.parent
        state_dir.mkdir(parents=True, exist_ok=True)
        name = hashlib.sha256(controller_id.encode("utf-8")).hexdigest()[:16]
        self.state_path = state_dir / f"controller-{name}.db"
        self.conn = sqlite3.connect(str(self.state_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS executions (
                order_id       TEXT PRIMARY KEY,
                controller_id  TEXT NOT NULL,
                outcome        TEXT NOT NULL,
                screens_json   TEXT NOT NULL,
                ack_json       TEXT NOT NULL,
                executed_at    TEXT NOT NULL,
                delivered      INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS slots (
                screen_id      TEXT PRIMARY KEY,
                manuscript_id  TEXT NOT NULL,
                version        INTEGER NOT NULL,
                text           TEXT NOT NULL,
                text_hash      TEXT NOT NULL,
                destination    TEXT NOT NULL
            );
            """
        )
        self.conn.commit()

    # ------------------------------------------------------------------ #
    def _read_order(self, order_id: str) -> dict[str, Any]:
        """Read the issued order from the scheduler store (read-only view)."""
        conn = sqlite3.connect(str(self.rotation_db), timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT * FROM orders WHERE order_id=?", (order_id,)
            ).fetchone()
        finally:
            conn.close()
        if not row:
            raise NotFound(f"unknown work order: {order_id}")
        record = dict(row)
        record["screens"] = json.loads(record.pop("screens_json"))
        return record

    def pending_orders(self) -> list[dict[str, Any]]:
        """Orders for this controller that the scheduler still treats pending."""
        if not self.rotation_db.exists():
            return []
        conn = sqlite3.connect(str(self.rotation_db), timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT order_id FROM orders WHERE controller_id=? AND state='pending'"
                " ORDER BY created_at, order_id",
                (self.controller_id,),
            ).fetchall()
        finally:
            conn.close()
        result = []
        for row in rows:
            result.append(self._read_order(row["order_id"]))
        return result

    # ------------------------------------------------------------------ #
    def execute(self, order_id: str, outcome: str = "swapped") -> dict[str, Any]:
        """Execute a whole order; return the ack bound to it (idempotent)."""
        existing = self._execution(order_id)
        if existing is not None:
            # Re-sending the same order only re-fetches the original ack.
            return existing["ack"]
        if outcome not in _OUTCOMES:
            raise InvalidInput("outcome must be 'swapped' or 'voided'")
        order = self._read_order(order_id)
        if order["controller_id"] != self.controller_id:
            raise InvalidState("work order belongs to a different controller")
        if order["state"] != "pending":
            raise InvalidState(
                f"work order {order_id} already has a terminal ack from the scheduler"
            )
        screens = projected_order(order)["screens"]
        ack = {
            "ack_id": f"ack_{order_id}_{order['order_digest'][:12]}",
            "order_id": order["order_id"],
            "order_digest": order_digest(order),
            "exhibit_id": order["exhibit_id"],
            "controller_id": self.controller_id,
            "outcome": outcome,
            "executed_at": _now(),
        }
        with self.conn:
            self.conn.execute(
                "INSERT INTO executions (order_id, controller_id, outcome, screens_json,"
                " ack_json, executed_at, delivered) VALUES (?,?,?,?,?,?,0)",
                (
                    order["order_id"],
                    self.controller_id,
                    outcome,
                    _dump(screens),
                    _dump(ack),
                    ack["executed_at"],
                ),
            )
            if outcome == "swapped":
                for screen in screens:
                    self.conn.execute(
                        "INSERT OR REPLACE INTO slots (screen_id, manuscript_id, version,"
                        " text, text_hash, destination) VALUES (?,?,?,?,?,?)",
                        (
                            screen["screen_id"],
                            screen["manuscript_id"],
                            screen["version"],
                            screen["text"],
                            screen["text_hash"],
                            screen["destination"],
                        ),
                    )
        return ack

    def _execution(self, order_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM executions WHERE order_id=?", (order_id,)
        ).fetchone()
        if not row:
            return None
        record = dict(row)
        record["ack"] = json.loads(record.pop("ack_json"))
        return record

    def ack_for(self, order_id: str) -> dict[str, Any] | None:
        execution = self._execution(order_id)
        return execution["ack"] if execution else None

    def outbox(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM executions ORDER BY executed_at"
        ).fetchall()
        result = []
        for row in rows:
            record = dict(row)
            record["ack"] = json.loads(record.pop("ack_json"))
            result.append(record)
        return result

    def undelivered(self) -> list[dict[str, Any]]:
        return [
            item for item in self.outbox() if not item["delivered"]
        ]

    def deliver_to(self, scheduler: Any) -> dict[str, Any]:
        """Hand every undelivered ack to the scheduler and mark it delivered."""
        results = []
        for item in self.undelivered():
            result = scheduler.receive_ack(item["ack"])
            self.conn.execute(
                "UPDATE executions SET delivered=1 WHERE order_id=?",
                (item["order_id"],),
            )
            self.conn.commit()
            results.append(result)
        return {"controller_id": self.controller_id, "results": results}

    def local_display(self) -> list[dict[str, Any]]:
        """The screens as this controller currently shows them (local view)."""
        rows = self.conn.execute(
            "SELECT * FROM slots ORDER BY screen_id"
        ).fetchall()
        return [dict(row) for row in rows]

    def close(self) -> None:
        self.conn.close()
