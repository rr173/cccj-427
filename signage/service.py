"""The signage proofreading service.

Roles and boundaries
====================

* **Author** — registers a manuscript.  A manuscript consists of *public
 sign text* (stored in ``editing.db``) and an optional *restricted internal
 annotation* (sealed and stored in ``annotation.db`` only).
* **Editor** — downloads a proofreading task located by (public text, appearance
 number), works offline, and submits a patch to the *public* text.  The
 editor never sees the annotation and has no database access.
* **Verifier (校验端)** — for a single manuscript, may or may not include the
 restricted annotation when composing a correction suggestion.  After a
 redaction, the verifier can never obtain the original annotation text again
 — not from storage, not from an old snapshot, and not from a restored old
 in-flight draft whose suggestion was built from it.  Before approval the
 verifier's full storage is controlled by the service.  Once the verifier has
 actually approved and issued a *frozen* suggestion, the service keeps who
 decided, which draft, and approved/returned — but never annotation text or
 suggestion text that could reconstruct the deleted original.
* **Redaction** — for exactly one manuscript: destroy its per-manuscript KMS
 key, delete the annotation record and any annotation-derived sealed notes,
 and leave every other manuscript, the editing store, approvals and snapshots
 untouched (backups remain because the key is gone).

The public-text patch remains independently verifiable after the annotation
is erased: approval of a public-only suggestion never depends on the
annotation, and matching public text in an unrelated manuscript can never
cause its annotation to be attached to this manuscript's suggestion.
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .annotation_audit import AuditSigner
from .backup import BackupReadPort, BackupVault
from .crypto import (
    blob_from_jsonable,
    blob_to_jsonable,
    canonical_json,
    open_json,
    seal_json,
    sha256_hex,
)
from .errors import (
    AmbiguousLookup,
    AnnotationUnavailable,
    CryptoError,
    InvalidInput,
    InvalidState,
    KeyUnavailable,
    NotFound,
)
from .kms import FileKeyManagementService, LocalKeyManagementService
from .patch import apply_ops, normalize_ops, validate_ops
from .stores import open_stores


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


@dataclass(frozen=True)
class AnnotationKeyRef:
    """Deterministic KMS key reference for (manuscript, draft version).

    Key references correlate with manuscript versions, but *key material*
    lives only in the KMS; no store row ever holds key bytes.
    """

    manuscript_id: str
    draft_version: int

    def __str__(self) -> str:
        return f"annotation/{self.manuscript_id}/v{self.draft_version}"


def _annotation_aad(manuscript_id: str, appearance_no: int, draft_version: int,
                    public_text_hash: str, purpose: str) -> bytes:
    """Bind sealed bytes to their exact home.

    The manuscript id and public text hash are both in the AAD, so two
    manuscripts that share identical public text still produce ciphertexts
    that cannot be swapped: the id differs, so the tag differs.
    """
    return canonical_json(
        {
            "purpose": purpose,
            "manuscript_id": manuscript_id,
            "appearance_no": appearance_no,
            "draft_version": draft_version,
            "public_text_hash": public_text_hash,
        }
    )


class SignageService:
    """Facade that wires the three stores, the KMS and the backup port."""

    def __init__(
        self,
        workdir: str | Path,
        kms: LocalKeyManagementService | FileKeyManagementService | None = None,
        backup_root: str | Path | None = None,
        audit_signer: AuditSigner | None = None,
    ) -> None:
        self.workdir = Path(workdir)
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.editing, self.annotations, self.approvals = open_stores(
            self.workdir / "editing.db",
            self.workdir / "annotation.db",
            self.workdir / "approval.db",
        )
        self.kms = kms or LocalKeyManagementService()
        self.audit = audit_signer or AuditSigner.generate()
        self._vault = BackupVault(backup_root or (self.workdir / "backups"))
        self.backup_port = BackupReadPort(self._vault)
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ #
    # Authoring
    # ------------------------------------------------------------------ #
    def register_manuscript(
        self,
        *,
        author: str,
        manuscript_id: str,
        appearance_no: int,
        public_text: str,
        version: int = 1,
        annotation_text: str | None = None,
    ) -> dict[str, Any]:
        """Register or add a new public-text version of a manuscript.

        ``annotation_text`` (restricted) is sealed into ``annotation.db`` and
        never written to the editing store or the approval store.
        """
        if not manuscript_id or not author:
            raise InvalidInput("author and manuscript_id are required")
        if appearance_no < 0:
            raise InvalidInput("appearance_no must be non-negative")
        if annotation_text is not None and not isinstance(annotation_text, str):
            raise InvalidInput("annotation_text must be a string")
        text_hash = sha256_hex(public_text)
        with self._lock:
            existing = self.editing.get_public_text(manuscript_id, version)
            if existing and existing["text_hash"] == text_hash:
                # Idempotent re-registration of the same version/text.
                return {"manuscript_id": manuscript_id, "version": version,
                        "text_hash": text_hash, "annotation": "unchanged"}
            self.editing.add_public_text(
                manuscript_id, version, appearance_no, public_text, text_hash, author, _now()
            )
            if annotation_text is not None:
                prior = self.annotations.get_annotation(manuscript_id)
                # Re-registering the same manuscript/version replaces its draft:
                # destroy the prior version's key so stale ciphertext (including
                # any backup) can no longer be read.
                old_key_refs = []
                if prior:
                    old_key_refs.append(prior["key_ref"])
                key_ref = str(AnnotationKeyRef(manuscript_id, version))
                material = self.kms.create_key(key_ref)
                sealed = seal_json(
                    material,
                    {"annotation_text": annotation_text},
                    _annotation_aad(manuscript_id, appearance_no, version, text_hash, "annotation"),
                )
                self.annotations.add_annotation(
                    manuscript_id,
                    author,
                    appearance_no,
                    version,
                    text_hash,
                    key_ref,
                    blob_to_jsonable(sealed),
                    _now(),
                )
                for old_key_ref in old_key_refs:
                    if old_key_ref != key_ref and self.kms.has_key(old_key_ref):
                        self.kms.destroy_key(old_key_ref)
        return {
            "manuscript_id": manuscript_id,
            "version": version,
            "text_hash": text_hash,
            "annotation": "sealed",
        }

    # ------------------------------------------------------------------ #
    # Editing (annotation-free)
    # ------------------------------------------------------------------ #
    def download_task(self, *, manuscript_id: str | None = None,
                      text_hash: str | None = None,
                      appearance_no: int | None = None) -> dict[str, Any]:
        """Locate a proofreading task by public text hash and appearance no.

        The returned payload contains the public text and never any
        annotation material, even if the manuscript has one.
        """
        with self._lock:
            if manuscript_id is not None:
                version = self.editing.get_public_text(manuscript_id, 1)
                if version is None:
                    raise NotFound(f"unknown manuscript: {manuscript_id}")
                candidates = self.editing.conn.execute(
                    "SELECT * FROM public_texts WHERE manuscript_id=? ORDER BY version",
                    (manuscript_id,),
                ).fetchall()
                candidates = [dict(r) for r in candidates]
                if appearance_no is not None:
                    candidates = [c for c in candidates if c["appearance_no"] == appearance_no]
                if not candidates:
                    raise NotFound("no public text at that appearance number")
                if len(candidates) > 1 and text_hash is None:
                    raise AmbiguousLookup(
                        "multiple versions match; supply text_hash to disambiguate"
                    )
            elif text_hash is not None and appearance_no is not None:
                rows = self.editing.conn.execute(
                    "SELECT * FROM public_texts WHERE text_hash=? AND appearance_no=?"
                    " ORDER BY manuscript_id, version",
                    (text_hash, appearance_no),
                ).fetchall()
                candidates = [dict(r) for r in rows]
                if not candidates:
                    raise NotFound("no public text matches hash + appearance_no")
                if len(candidates) > 1:
                    raise AmbiguousLookup(
                        "public text is shared by several manuscripts; "
                        "the task must be pinned with manuscript_id"
                    )
            else:
                raise InvalidInput("supply manuscript_id, or text_hash + appearance_no")

            chosen = candidates[0]
            task_id = self._ensure_task(chosen)
            return {
                "task_id": task_id,
                "manuscript_id": chosen["manuscript_id"],
                "version": chosen["version"],
                "appearance_no": chosen["appearance_no"],
                "base_text": chosen["text"],
                "base_text_hash": chosen["text_hash"],
            }

    def _ensure_task(self, public_row: dict[str, Any]) -> str:
        existing = self.editing.conn.execute(
            "SELECT task_id FROM tasks WHERE manuscript_id=? AND version=? AND base_text_hash=?",
            (public_row["manuscript_id"], public_row["version"], public_row["text_hash"]),
        ).fetchone()
        if existing:
            return existing["task_id"]
        task_id = _new_id("task")
        self.editing.add_task(
            task_id,
            public_row["manuscript_id"],
            public_row["version"],
            public_row["appearance_no"],
            public_row["text_hash"],
            _now(),
        )
        return task_id

    def submit_public_patch(
        self, *, task_id: str, ops: Iterable[dict[str, Any]], editor: str
    ) -> dict[str, Any]:
        """Store an offline public-text patch.  Refuses any annotation field."""
        with self._lock:
            task = self.editing.get_task(task_id)
            if not task:
                raise NotFound(f"unknown task: {task_id}")
            if not editor:
                raise InvalidInput("editor is required")
            if self.editing.conn.execute(
                "SELECT 1 FROM patches WHERE task_id=? AND editor=? AND state IN ('submitted','accepted')",
                (task_id, editor),
            ).fetchone():
                raise InvalidState("an open patch from this editor already exists")
            public_row = self.editing.get_public_text(task["manuscript_id"], task["version"])
            if public_row is None:
                raise NotFound("task's public text version is gone")
            if public_row["text_hash"] != task["base_text_hash"]:
                raise InvalidState("base text changed since the task was issued")
            edit_ops = normalize_ops(ops)
            validate_ops(edit_ops, len(public_row["text"]))
            patch_id = _new_id("patch")
            self.editing.add_patch(
                patch_id,
                task_id,
                task["manuscript_id"],
                task["base_text_hash"],
                [op.to_json() for op in edit_ops],
                editor,
                _now(),
                "submitted",
            )
            return {
                "patch_id": patch_id,
                "task_id": task_id,
                "manuscript_id": task["manuscript_id"],
                "base_text_hash": task["base_text_hash"],
                "state": "submitted",
            }

    # ------------------------------------------------------------------ #
    # Restricted annotation access (verifier only)
    # ------------------------------------------------------------------ #
    def _load_annotation(self, manuscript_id: str, *, expectation: dict[str, Any] | None = None) -> str:
        record = self.annotations.get_annotation(manuscript_id)
        if not record:
            raise AnnotationUnavailable(f"no annotation for {manuscript_id}")
        blob = self.annotations.get_annotation_blob(manuscript_id)
        if blob is None:
            raise AnnotationUnavailable("annotation record is empty")
        try:
            material = self.kms.get_key(record["key_ref"])
        except KeyUnavailable as exc:
            raise AnnotationUnavailable("annotation has been redacted") from exc
        aad = _annotation_aad(
            record["manuscript_id"],
            record["appearance_no"],
            record["draft_version"],
            record["public_text_hash"],
            "annotation",
        )
        try:
            payload = open_json(material, blob_from_jsonable(blob), aad)
        except CryptoError as exc:
            raise AnnotationUnavailable("annotation failed authentication") from exc
        if expectation:
            for key, expected in expectation.items():
                if record.get(key) != expected:
                    raise AnnotationUnavailable(
                        f"annotation does not belong to the requested draft ({key})"
                    )
        return payload["annotation_text"]

    def get_annotation_for_verifier(self, manuscript_id: str, draft_version: int) -> str:
        """Read the restricted annotation for exactly one manuscript/draft.

        Selection is per manuscript; there is no batch API.  A manuscript with
        identical public text to another must still be asked for by id, and
        its own annotation (not the other's) is returned.
        """
        with self._lock:
            public_row = self.editing.get_public_text(manuscript_id, draft_version)
            if public_row is None:
                raise NotFound(f"unknown manuscript/draft: {manuscript_id} v{draft_version}")
            return self._load_annotation(
                manuscript_id,
                expectation={
                    "manuscript_id": manuscript_id,
                    "draft_version": draft_version,
                    "public_text_hash": public_row["text_hash"],
                },
            )

    def decide_annotation_inclusion(
        self, *, manuscript_id: str, draft_version: int, include: bool, actor: str
    ) -> dict[str, Any]:
        """Verifier's per-manuscript choice whether to include the annotation."""
        with self._lock:
            public_row = self.editing.get_public_text(manuscript_id, draft_version)
            if public_row is None:
                raise NotFound(f"unknown manuscript/draft: {manuscript_id} v{draft_version}")
            record = self.annotations.get_annotation(manuscript_id)
            if include:
                if not record:
                    raise AnnotationUnavailable("nothing to include for this manuscript")
                if record["draft_version"] != draft_version:
                    raise AnnotationUnavailable(
                        "annotation belongs to a different draft of this manuscript"
                    )
                # Prove the annotation is still readable before we commit to it.
                self._load_annotation(
                    manuscript_id,
                    expectation={"draft_version": draft_version,
                                  "public_text_hash": public_row["text_hash"]},
                )
            self.annotations.set_inclusion(
                manuscript_id, draft_version, include, actor, _now()
            )
            return {"manuscript_id": manuscript_id, "draft_version": draft_version,
                    "include_annotation": include, "actor": actor}

    def create_suggestion(
        self,
        *,
        manuscript_id: str,
        draft_version: int,
        verifier: str,
        public_ops: Iterable[dict[str, Any]],
    ) -> dict[str, Any]:
        """Compose a correction suggestion for one manuscript.

        Composition follows the verifier's stored per-manuscript inclusion
        decision.  If included, the annotation is opened *now*, its guidance
        is sealed as a separate suggestion note bound to the suggestion id, and
        the plaintext is not retained in memory beyond this call.  Public edit
        ops (text edits for the sign) are kept in the approval store and are
        independent of the annotation.
        """
        with self._lock:
            public_row = self.editing.get_public_text(manuscript_id, draft_version)
            if public_row is None:
                raise NotFound(f"unknown manuscript/draft: {manuscript_id} v{draft_version}")
            decision = self.annotations.get_inclusion(manuscript_id)
            if decision is None:
                raise InvalidState("verifier has not decided annotation inclusion for this manuscript")
            if decision["draft_version"] != draft_version:
                raise InvalidState(
                    "inclusion decision was made for a different draft of this manuscript"
                )
            include = bool(decision["include_annotation"])
            ops = [op.to_json() for op in normalize_ops(public_ops)]
            validate_ops(normalize_ops(public_ops), len(public_row["text"]))

            suggestion_id = _new_id("suggestion")
            if include:
                annotation_text = self._load_annotation(
                    manuscript_id,
                    expectation={
                        "draft_version": draft_version,
                        "public_text_hash": public_row["text_hash"],
                    },
                )
                note_payload = {
                    "annotation_text": annotation_text,
                    "guidance": "apply the internal annotation when wording the sign",
                    "suggestion_id": suggestion_id,
                    "draft_version": draft_version,
                }
                record = self.annotations.get_annotation(manuscript_id)
                assert record is not None
                material = self.kms.get_key(record["key_ref"])
                # Bind the note to the suggestion id and manuscript so it can
                # never be transplanted onto another manuscript's suggestion.
                note_aad = self._note_aad(
                    manuscript_id=manuscript_id,
                    appearance_no=public_row["appearance_no"],
                    draft_version=draft_version,
                    public_text_hash=public_row["text_hash"],
                    suggestion_id=suggestion_id,
                )
                sealed_note = seal_json(material, note_payload, note_aad)
                self.annotations.add_suggestion_notes(
                    suggestion_id, manuscript_id, blob_to_jsonable(sealed_note), _now()
                )

            self.approvals.add_suggestion(
                suggestion_id,
                manuscript_id,
                draft_version,
                public_row["text_hash"],
                ops,
                include,
                "pending",
                verifier,
                _now(),
            )
            return {
                "suggestion_id": suggestion_id,
                "manuscript_id": manuscript_id,
                "draft_version": draft_version,
                "includes_annotation": include,
                "state": "pending",
            }

    def get_suggestion(self, suggestion_id: str) -> dict[str, Any] | None:
        """Read a suggestion's public-only metadata.

        Frozen suggestions (approved/returned) no longer carry their wording;
        only ``frozen_ops_hash`` survives.
        """
        with self._lock:
            suggestion = self.approvals.get_suggestion(suggestion_id)
            if suggestion is None:
                return None
            result = {
                "suggestion_id": suggestion["suggestion_id"],
                "manuscript_id": suggestion["manuscript_id"],
                "draft_version": suggestion["draft_version"],
                "base_text_hash": suggestion["base_text_hash"],
                "includes_annotation": suggestion["includes_annotation"],
                "state": suggestion["state"],
                "approval_id": suggestion["approval_id"],
                "content_erased": bool(suggestion["content_erased"]),
            }
            if suggestion["state"] == "pending":
                result["public_ops"] = suggestion["public_ops"]
            return result

    def _note_aad(
        self,
        *,
        manuscript_id: str,
        appearance_no: int,
        draft_version: int,
        public_text_hash: str,
        suggestion_id: str,
    ) -> bytes:
        return _annotation_aad(
            manuscript_id, appearance_no, draft_version, public_text_hash,
            f"suggestion-note/{suggestion_id}",
        )

    def get_suggestion_note_for_verifier(self, suggestion_id: str) -> dict[str, Any] | None:
        """Return the annotation-derived note for an *in-flight* suggestion.

        After redaction the sealed note is unreadable (key destroyed) and the
        row is deleted, so this returns ``None``.  Approval audit rows never
        contain note text, so an approved past suggestion cannot be mined for
        the original annotation either.  A *pending* suggestion whose public
        text belongs to another manuscript is refused outright.
        """
        with self._lock:
            record = self.annotations.get_suggestion_notes(suggestion_id)
            if record is None:
                return None
            suggestion = self.approvals.get_suggestion(suggestion_id)
            if suggestion is None:
                raise NotFound(f"unknown suggestion: {suggestion_id}")
            if record["manuscript_id"] != suggestion["manuscript_id"]:
                raise AnnotationUnavailable(
                    "suggestion note does not belong to this manuscript"
                )
            annotation_record = self.annotations.get_annotation(suggestion["manuscript_id"])
            if annotation_record is None:
                return None
            key_ref = annotation_record["key_ref"]
            try:
                material = self.kms.get_key(key_ref)
            except KeyUnavailable:
                return None
            aad = self._note_aad(
                manuscript_id=annotation_record["manuscript_id"],
                appearance_no=annotation_record["appearance_no"],
                draft_version=suggestion["draft_version"],
                public_text_hash=suggestion["base_text_hash"],
                suggestion_id=suggestion_id,
            )
            try:
                return open_json(material, blob_from_jsonable(record["sealed_blob"]), aad)
            except CryptoError:
                return None

    # ------------------------------------------------------------------ #
    # Approval / return
    # ------------------------------------------------------------------ #
    def approve_suggestion(self, *, suggestion_id: str, actor: str,
                           action: str = "approve") -> dict[str, Any]:
        """Approve or return a pending suggestion, freezing it.

        A suggestion that includes the annotation stays **pending** until the
        verifier has actually approved it; "freezing" (dropping the
        annotation-derived note and the suggestion wording) happens here,
        atomically with the approval.  Until that moment the note is still
        readable by the verifier alone, because it is genuinely in flight.

        The audit row records who decided, which draft, the public base hash
        and approved-vs-returned.  It records no annotation text and no
        suggestion/note text, so it cannot be used to reconstruct deleted
        originals.  The row is signed with a service-held audit key.
        """
        if action not in ("approve", "return"):
            raise InvalidInput("action must be 'approve' or 'return'")
        with self._lock:
            suggestion = self.approvals.get_suggestion(suggestion_id)
            if suggestion is None:
                raise NotFound(f"unknown suggestion: {suggestion_id}")
            if suggestion["state"] != "pending":
                raise InvalidState(f"suggestion is {suggestion['state']}, not pending")
            public_row = self.editing.get_public_text(
                suggestion["manuscript_id"], suggestion["draft_version"]
            )
            if public_row is None or public_row["text_hash"] != suggestion["base_text_hash"]:
                raise InvalidState("underlying public draft changed; cannot approve")
            # Verify the public ops still apply cleanly to the public text.
            ops = normalize_ops(suggestion["public_ops"])
            validate_ops(ops, len(public_row["text"]))
            apply_ops(public_row["text"], ops)  # raises if invalid
            if suggestion["includes_annotation"]:
                # A suggestion that claims annotation inclusion must have a
                # readable note; after redaction it cannot be approved as if
                # the annotation were present.
                note = self.get_suggestion_note_for_verifier(suggestion_id)
                if note is None:
                    raise InvalidState(
                        "annotation-derived note is gone; this suggestion can no longer "
                        "be approved with annotation inclusion"
                    )
            approval_id = _new_id("approval")
            decided_at = _now()
            signature = self.audit.sign(
                {
                    "approval_id": approval_id,
                    "suggestion_id": suggestion_id,
                    "manuscript_id": suggestion["manuscript_id"],
                    "draft_version": suggestion["draft_version"],
                    "base_text_hash": suggestion["base_text_hash"],
                    "action": action,
                    "actor": actor,
                    "decided_at": decided_at,
                }
            )
            # Freeze: erase the suggestion wording, keep only audit facts.
            state = "approved" if action == "approve" else "returned"
            self.approvals.add_approval(
                approval_id,
                suggestion_id,
                suggestion["manuscript_id"],
                suggestion["draft_version"],
                suggestion["base_text_hash"],
                action,
                actor,
                decided_at,
                signature,
            )
            self.approvals.freeze_suggestion(suggestion_id, state, approval_id)
            # Frozen: drop the annotation-derived note once the decision is
            # recorded.  The audit row is text-free and survives.
            self.annotations.delete_suggestion_notes_for_suggestion(suggestion_id)
            return {
                "approval_id": approval_id,
                "suggestion_id": suggestion_id,
                "state": state,
                "actor": actor,
                "draft_version": suggestion["draft_version"],
                "base_text_hash": suggestion["base_text_hash"],
            }

    # ------------------------------------------------------------------ #
    # Public verification after redaction
    # ------------------------------------------------------------------ #
    def verify_public_patch(self, *, patch_id: str, verifier: str) -> dict[str, Any]:
        """Independently verify a public patch (no annotation involved)."""
        with self._lock:
            patch = self.editing.get_patch(patch_id)
            if patch is None:
                raise NotFound(f"unknown patch: {patch_id}")
            task = self.editing.get_task(patch["task_id"])
            if task is None:
                raise NotFound(f"unknown task for patch: {patch_id}")
            public_row = self.editing.get_public_text(task["manuscript_id"], task["version"])
            if public_row is None:
                raise NotFound("base public text is gone")
            if public_row["text_hash"] != patch["base_text_hash"]:
                raise InvalidState("base text changed; patch cannot be verified")
            ops = normalize_ops(patch["ops"])
            validate_ops(ops, len(public_row["text"]))
            result_text = apply_ops(public_row["text"], ops)
            return {
                "patch_id": patch_id,
                "manuscript_id": patch["manuscript_id"],
                "base_text_hash": patch["base_text_hash"],
                "result_text": result_text,
                "verified_by": verifier,
                "annotation_used": False,
            }

    def approve_public_patch(self, *, patch_id: str, actor: str,
                             action: str = "approve") -> dict[str, Any]:
        """Approve/return a *public-only* patch, independent of annotations.

        This path never looks at annotation storage, so it keeps working after
        any redaction and cannot leak or attach a stray annotation.
        """
        if action not in ("approve", "return"):
            raise InvalidInput("action must be 'approve' or 'return'")
        with self._lock:
            patch = self.editing.get_patch(patch_id)
            if patch is None:
                raise NotFound(f"unknown patch: {patch_id}")
            if patch["state"] != "submitted":
                raise InvalidState(f"patch is {patch['state']}")
            task = self.editing.get_task(patch["task_id"])
            public_row = self.editing.get_public_text(task["manuscript_id"], task["version"])
            if public_row is None or public_row["text_hash"] != patch["base_text_hash"]:
                raise InvalidState("base text changed; cannot approve")
            ops = normalize_ops(patch["ops"])
            validate_ops(ops, len(public_row["text"]))
            apply_ops(public_row["text"], ops)
            approval_id = _new_id("approval")
            decided_at = _now()
            signature = self.audit.sign(
                {
                    "approval_id": approval_id,
                    "suggestion_id": f"patch:{patch_id}",
                    "manuscript_id": patch["manuscript_id"],
                    "draft_version": task["version"],
                    "base_text_hash": patch["base_text_hash"],
                    "action": action,
                    "actor": actor,
                    "decided_at": decided_at,
                }
            )
            # Record this decision in the same approvals store for a consistent
            # audit trail; no annotation or suggestion text is written.
            self.approvals.conn.execute(
                "INSERT INTO approvals"
                " (approval_id, suggestion_id, manuscript_id, draft_version, base_text_hash,"
                "  action, actor, decided_at, signature)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    approval_id,
                    f"patch:{patch_id}",
                    patch["manuscript_id"],
                    task["version"],
                    patch["base_text_hash"],
                    action,
                    actor,
                    decided_at,
                    signature,
                ),
            )
            self.approvals.conn.commit()
            state = "accepted" if action == "approve" else "returned"
            self.editing.conn.execute(
                "UPDATE patches SET state=? WHERE patch_id=?", (state, patch_id)
            )
            self.editing.conn.commit()
            return {"approval_id": approval_id, "patch_id": patch_id, "state": state,
                    "annotation_used": False}

    # ------------------------------------------------------------------ #
    # Redaction
    # ------------------------------------------------------------------ #
    def redact_annotation(self, *, manuscript_id: str, actor: str,
                          from_backup: bool = False) -> dict[str, Any]:
        """Erase the restricted annotation for exactly one manuscript.

        Steps, in order:
          1. Remove sealed suggestion notes for this manuscript (in-flight
             drafts can no longer yield the annotation).
          2. Destroy the per-manuscript KMS key — this is the shreddable
             core.  Any copy of the ciphertext, including immutable backups,
             becomes undecryptable forever.
          3. Delete the sealed annotation row.
          4. Delete the per-manuscript inclusion decision.

        The service does *not* try to rewrite old backups: the "old process
        backup" is a snapshot taken before the redaction and left alone.  That
        snapshot remains readable as bytes but its ciphertext can never be
        decrypted, because the only key lived in the KMS and was destroyed.

        Other manuscripts, the editing store, approval audit rows and all
        snapshots are untouched.  No human memory is erased (out of scope).
        """
        with self._lock:
            record = self.annotations.get_annotation(manuscript_id)
            key_refs = self.kms.list_key_refs(f"annotation/{manuscript_id}/")
            if record is None and not key_refs:
                raise NotFound(f"no annotation data for {manuscript_id}")
            if record is not None and record["key_ref"] not in key_refs:
                key_refs.append(record["key_ref"])
            removed_notes = self.annotations.delete_suggestion_notes_for_manuscript(manuscript_id)
            for key_ref in key_refs:
                if self.kms.has_key(key_ref):
                    self.kms.destroy_key(key_ref)
            self.annotations.conn.execute(
                "DELETE FROM annotation_records WHERE manuscript_id=?", (manuscript_id,)
            )
            self.annotations.conn.execute(
                "DELETE FROM inclusion_decisions WHERE manuscript_id=?", (manuscript_id,)
            )
            self.annotations.conn.commit()
            return {
                "manuscript_id": manuscript_id,
                "annotation_removed": record is not None,
                "keys_destroyed": len(key_refs),
                "notes_removed": removed_notes,
                "actor": actor,
                "from_backup": from_backup,
            }

    # ------------------------------------------------------------------ #
    # Exhibit re-signage scheduling
    # ------------------------------------------------------------------ #
    def open_rotation_scheduler(self):
        """Create an independent rotation scheduler wired to this registry.

        The scheduler keeps its own ``rotation.db``.  Manuscript text for
        exhibit registration and publication targets is read from this
        service's editing store, so every screen always binds a *registered*
        public manuscript version.
        """
        from .rotation import RotationScheduler

        return RotationScheduler(
            self.workdir / "rotation", manuscripts=self.editing
        )

    # ------------------------------------------------------------------ #
    # Snapshots / restore (demo)
    # ------------------------------------------------------------------ #
    def take_snapshots(self, label: str) -> list[dict[str, Any]]:
        return [
            self._vault.snapshot(self.editing.path, f"{label}-editing"),
            self._vault.snapshot(self.annotations.path, f"{label}-annotation"),
            self._vault.snapshot(self.approvals.path, f"{label}-approval"),
        ]

    def close(self) -> None:
        self.editing.close()
        self.annotations.close()
        self.approvals.close()
