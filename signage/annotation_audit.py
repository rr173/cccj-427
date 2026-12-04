"""Deterministic audit signatures for approval rows.

Audit rows must be tamper-evident but must never store annotation or
suggestion text.  This signer is a demo stand-in for a remote signing
service / HSM-backed Ed25519 key: it HMAC-SHA256s a canonical JSON
projection of the auditable fields using a key held only by the approval
service.

Only these fields ever enter an audit signature:
``approval_id, suggestion_id, manuscript_id, draft_version,
base_text_hash, action, actor, decided_at``.
"""

from __future__ import annotations

import hashlib
import hmac
import os

from .crypto import canonical_json

_AUDIT_FIELDS = (
    "approval_id",
    "suggestion_id",
    "manuscript_id",
    "draft_version",
    "base_text_hash",
    "action",
    "actor",
    "decided_at",
)


class AuditSigner:
    def __init__(self, key: bytes) -> None:
        if not key:
            raise ValueError("audit key required")
        self._key = key

    @classmethod
    def generate(cls) -> "AuditSigner":
        return cls(os.urandom(32))

    def _projection(self, record: dict) -> bytes:
        try:
            projected = {field: record[field] for field in _AUDIT_FIELDS}
        except KeyError as exc:  # pragma: no cover
            raise ValueError(f"audit record missing {exc}") from exc
        return canonical_json(projected)

    def sign(self, record: dict) -> str:
        return hmac.new(self._key, self._projection(record), hashlib.sha256).hexdigest()

    def verify(self, record: dict) -> bool:
        signature = record.get("signature")
        if not isinstance(signature, str):
            return False
        return hmac.compare_digest(self.sign(record), signature)
