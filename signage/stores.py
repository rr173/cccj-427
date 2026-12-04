"""Separate persistent stores for the signage proofreading service.

The service keeps three logically and physically separate SQLite databases:

  * ``editing.db``     — public manuscript texts, downloadable proofreading
                        tasks and offline patch submissions.  This store is
                        explicitly *annotation-free*.
  * ``annotation.db``  — the sealed (encrypted) restricted annotation for
                        each manuscript, per-manuscript inclusion decisions,
                        and sealed annotation-derived suggestion notes.
  * ``approval.db``    — correction-suggestion metadata (public-only edit
                        ops), suggestion states, and approval/return audit
                        rows.  This store never holds annotation plaintext or
                        ciphertext.

Keeping them apart is part of the security boundary: a backup of the editing
or approval stores can never contain the restricted annotation, and a
redaction of annotation storage cannot damage unrelated confidential
manuscripts.

All three are plain SQLite files.  Snapshots are made through SQLite's online
backup API (see :mod:`signage.backup`).
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Iterable


def _connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def _dump_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _load_json(text: str) -> Any:
    return json.loads(text)


class _SqliteStore:
    name = "store"

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.conn = _connect(self.path)
        self._init_schema()

    def _init_schema(self) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    def close(self) -> None:
        self.conn.close()


class EditingStore(_SqliteStore):
    """Public text, tasks and patches.  Contains no restricted material."""

    name = "editing"

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS public_texts (
                manuscript_id   TEXT NOT NULL,
                version         INTEGER NOT NULL,
                appearance_no   INTEGER NOT NULL,
                text            TEXT NOT NULL,
                text_hash       TEXT NOT NULL,
                created_by      TEXT NOT NULL,
                created_at      TEXT NOT NULL,
                PRIMARY KEY (manuscript_id, version)
            );
            CREATE TABLE IF NOT EXISTS tasks (
                task_id         TEXT PRIMARY KEY,
                manuscript_id   TEXT NOT NULL,
                version         INTEGER NOT NULL,
                appearance_no   INTEGER NOT NULL,
                base_text_hash  TEXT NOT NULL,
                created_at      TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS patches (
                patch_id        TEXT PRIMARY KEY,
                task_id         TEXT NOT NULL,
                manuscript_id   TEXT NOT NULL,
                base_text_hash  TEXT NOT NULL,
                ops_json        TEXT NOT NULL,
                editor          TEXT NOT NULL,
                submitted_at    TEXT NOT NULL,
                state           TEXT NOT NULL
            );
            """
        )
        self.conn.commit()

    def add_public_text(
        self,
        manuscript_id: str,
        version: int,
        appearance_no: int,
        text: str,
        text_hash: str,
        created_by: str,
        created_at: str,
    ) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO public_texts"
            " (manuscript_id, version, appearance_no, text, text_hash, created_by, created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (manuscript_id, version, appearance_no, text, text_hash, created_by, created_at),
        )
        self.conn.commit()

    def get_public_text(self, manuscript_id: str, version: int) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM public_texts WHERE manuscript_id=? AND version=?",
            (manuscript_id, version),
        ).fetchone()
        return dict(row) if row else None

    def resolve_manuscript(
        self, manuscript_id: str, version: int | None = None
    ) -> dict[str, Any] | None:
        """Load one registered public-text version for another subsystem.

        With no ``version``, the newest registered version is used.  Returns
        ``None`` when the manuscript (or that version) is not registered.
        """
        if version is None:
            row = self.conn.execute(
                "SELECT * FROM public_texts WHERE manuscript_id=?"
                " ORDER BY version DESC LIMIT 1",
                (manuscript_id,),
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT * FROM public_texts WHERE manuscript_id=? AND version=?",
                (manuscript_id, version),
            ).fetchone()
        return dict(row) if row else None

    def add_task(
        self,
        task_id: str,
        manuscript_id: str,
        version: int,
        appearance_no: int,
        base_text_hash: str,
        created_at: str,
    ) -> None:
        self.conn.execute(
            "INSERT INTO tasks"
            " (task_id, manuscript_id, version, appearance_no, base_text_hash, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (task_id, manuscript_id, version, appearance_no, base_text_hash, created_at),
        )
        self.conn.commit()

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()
        return dict(row) if row else None

    def find_tasks_by_locator(self, text_hash: str, appearance_no: int) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT t.task_id, t.manuscript_id, t.version, t.appearance_no, t.base_text_hash"
            " FROM tasks t JOIN public_texts p"
            "   ON t.manuscript_id = p.manuscript_id AND t.version = p.version"
            " WHERE p.text_hash=? AND p.appearance_no=?"
            " ORDER BY t.task_id",
            (text_hash, appearance_no),
        ).fetchall()
        return [dict(r) for r in rows]

    def add_patch(
        self,
        patch_id: str,
        task_id: str,
        manuscript_id: str,
        base_text_hash: str,
        ops: list[dict[str, Any]],
        editor: str,
        submitted_at: str,
        state: str,
    ) -> None:
        self.conn.execute(
            "INSERT INTO patches"
            " (patch_id, task_id, manuscript_id, base_text_hash, ops_json, editor, submitted_at, state)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (patch_id, task_id, manuscript_id, base_text_hash, _dump_json(ops), editor, submitted_at, state),
        )
        self.conn.commit()

    def get_patch(self, patch_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM patches WHERE patch_id=?", (patch_id,)
        ).fetchone()
        if not row:
            return None
        record = dict(row)
        record["ops"] = _load_json(record.pop("ops_json"))
        return record

    def all_public_rows(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM public_texts").fetchall()]


class AnnotationStore(_SqliteStore):
    """Sealed restricted annotations and annotation-derived sealed notes."""

    name = "annotation"

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS annotation_records (
                manuscript_id    TEXT PRIMARY KEY,
                author           TEXT NOT NULL,
                appearance_no    INTEGER NOT NULL,
                draft_version    INTEGER NOT NULL,
                public_text_hash TEXT NOT NULL,
                key_ref          TEXT NOT NULL,
                sealed_json      TEXT NOT NULL,
                created_at       TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS inclusion_decisions (
                manuscript_id       TEXT PRIMARY KEY,
                draft_version       INTEGER NOT NULL,
                include_annotation  INTEGER NOT NULL,
                actor               TEXT NOT NULL,
                decided_at          TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS suggestion_notes (
                suggestion_id  TEXT PRIMARY KEY,
                manuscript_id  TEXT NOT NULL,
                sealed_json    TEXT NOT NULL,
                created_at     TEXT NOT NULL
            );
            """
        )
        self.conn.commit()

    def add_annotation(
        self,
        manuscript_id: str,
        author: str,
        appearance_no: int,
        draft_version: int,
        public_text_hash: str,
        key_ref: str,
        sealed_blob: dict[str, str],
        created_at: str,
    ) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO annotation_records"
            " (manuscript_id, author, appearance_no, draft_version, public_text_hash,"
            "  key_ref, sealed_json, created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (
                manuscript_id,
                author,
                appearance_no,
                draft_version,
                public_text_hash,
                key_ref,
                _dump_json(sealed_blob),
                created_at,
            ),
        )
        self.conn.commit()

    def get_annotation(self, manuscript_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM annotation_records WHERE manuscript_id=?", (manuscript_id,)
        ).fetchone()
        return dict(row) if row else None

    def get_annotation_blob(self, manuscript_id: str) -> dict[str, str] | None:
        record = self.get_annotation(manuscript_id)
        return _load_json(record["sealed_json"]) if record else None

    def list_annotations(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM annotation_records").fetchall()]

    def set_inclusion(
        self,
        manuscript_id: str,
        draft_version: int,
        include: bool,
        actor: str,
        decided_at: str,
    ) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO inclusion_decisions"
            " (manuscript_id, draft_version, include_annotation, actor, decided_at)"
            " VALUES (?,?,?,?,?)",
            (manuscript_id, draft_version, 1 if include else 0, actor, decided_at),
        )
        self.conn.commit()

    def get_inclusion(self, manuscript_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM inclusion_decisions WHERE manuscript_id=?", (manuscript_id,)
        ).fetchone()
        return dict(row) if row else None

    def add_suggestion_notes(
        self, suggestion_id: str, manuscript_id: str, sealed_blob: dict[str, str], created_at: str
    ) -> None:
        self.conn.execute(
            "INSERT INTO suggestion_notes (suggestion_id, manuscript_id, sealed_json, created_at)"
            " VALUES (?,?,?,?)",
            (suggestion_id, manuscript_id, _dump_json(sealed_blob), created_at),
        )
        self.conn.commit()

    def get_suggestion_notes(self, suggestion_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM suggestion_notes WHERE suggestion_id=?", (suggestion_id,)
        ).fetchone()
        if not row:
            return None
        record = dict(row)
        record["sealed_blob"] = _load_json(record.pop("sealed_json"))
        return record

    def delete_suggestion_notes_for_manuscript(self, manuscript_id: str) -> int:
        cursor = self.conn.execute(
            "DELETE FROM suggestion_notes WHERE manuscript_id=?", (manuscript_id,)
        )
        self.conn.commit()
        return cursor.rowcount

    def delete_suggestion_notes_for_suggestion(self, suggestion_id: str) -> int:
        cursor = self.conn.execute(
            "DELETE FROM suggestion_notes WHERE suggestion_id=?", (suggestion_id,)
        )
        self.conn.commit()
        return cursor.rowcount


class ApprovalStore(_SqliteStore):
    """Suggestion metadata and immutable approval/return audit rows.

    The audit rows deliberately contain **no** annotation or suggestion text:
    only the actor, the manuscript/draft version, the base public-text hash,
    the decision, and a signature over those fields.
    """

    name = "approval"

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS suggestions (
                suggestion_id     TEXT PRIMARY KEY,
                manuscript_id     TEXT NOT NULL,
                draft_version     INTEGER NOT NULL,
                base_text_hash    TEXT NOT NULL,
                public_ops_json   TEXT NOT NULL,
                includes_annotation INTEGER NOT NULL,
                state             TEXT NOT NULL,
                created_by        TEXT NOT NULL,
                created_at        TEXT NOT NULL,
                approval_id       TEXT,
                content_erased    INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS approvals (
                approval_id     TEXT PRIMARY KEY,
                suggestion_id   TEXT NOT NULL,
                manuscript_id   TEXT NOT NULL,
                draft_version   INTEGER NOT NULL,
                base_text_hash  TEXT NOT NULL,
                action          TEXT NOT NULL,
                actor           TEXT NOT NULL,
                decided_at      TEXT NOT NULL,
                signature       TEXT NOT NULL
            );
            """
        )
        self.conn.commit()

    def add_suggestion(
        self,
        suggestion_id: str,
        manuscript_id: str,
        draft_version: int,
        base_text_hash: str,
        public_ops: list[dict[str, Any]],
        includes_annotation: bool,
        state: str,
        created_by: str,
        created_at: str,
    ) -> None:
        self.conn.execute(
            "INSERT INTO suggestions"
            " (suggestion_id, manuscript_id, draft_version, base_text_hash, public_ops_json,"
            "  includes_annotation, state, created_by, created_at, approval_id)"
            " VALUES (?,?,?,?,?,?,?,?,?,NULL)",
            (
                suggestion_id,
                manuscript_id,
                draft_version,
                base_text_hash,
                _dump_json(public_ops),
                1 if includes_annotation else 0,
                state,
                created_by,
                created_at,
            ),
        )
        self.conn.commit()

    def get_suggestion(self, suggestion_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM suggestions WHERE suggestion_id=?", (suggestion_id,)
        ).fetchone()
        if not row:
            return None
        record = dict(row)
        record["public_ops"] = _load_json(record.pop("public_ops_json"))
        record["includes_annotation"] = bool(record["includes_annotation"])
        return record

    def set_suggestion_state(self, suggestion_id: str, state: str, approval_id: str | None) -> None:
        self.conn.execute(
            "UPDATE suggestions SET state=?, approval_id=? WHERE suggestion_id=?",
            (state, approval_id, suggestion_id),
        )
        self.conn.commit()

    def freeze_suggestion(self, suggestion_id: str, state: str, approval_id: str) -> None:
        """Terminal decision: keep audit-relevant metadata, erase wording.

        After a suggestion has actually been approved or returned, the
        suggestion's public edit ops are replaced with ``[]`` and only a
        ``content_erased`` flag is kept.  No annotation text and no
        suggestion/verbatim edit text (not even a reversible derivative)
        remains to reconstruct the deleted original; what stays is who
        decided, which draft, and approved-vs-returned.
        """
        self.conn.execute(
            "UPDATE suggestions"
            " SET state=?, approval_id=?, public_ops_json='[]', content_erased=1"
            " WHERE suggestion_id=?",
            (state, approval_id, suggestion_id),
        )
        self.conn.commit()

    def add_approval(
        self,
        approval_id: str,
        suggestion_id: str,
        manuscript_id: str,
        draft_version: int,
        base_text_hash: str,
        action: str,
        actor: str,
        decided_at: str,
        signature: str,
    ) -> None:
        self.conn.execute(
            "INSERT INTO approvals"
            " (approval_id, suggestion_id, manuscript_id, draft_version, base_text_hash,"
            "  action, actor, decided_at, signature)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (
                approval_id,
                suggestion_id,
                manuscript_id,
                draft_version,
                base_text_hash,
                action,
                actor,
                decided_at,
                signature,
            ),
        )
        self.conn.commit()

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM approvals WHERE approval_id=?", (approval_id,)
        ).fetchone()
        return dict(row) if row else None

    def list_approvals(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM approvals").fetchall()]


def open_stores(
    editing_path: str | Path,
    annotation_path: str | Path,
    approval_path: str | Path,
) -> tuple[EditingStore, AnnotationStore, ApprovalStore]:
    editing = EditingStore(editing_path)
    annotation = AnnotationStore(annotation_path)
    approval = ApprovalStore(approval_path)
    return editing, annotation, approval
