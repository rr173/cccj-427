"""Immutable snapshots and the simulated independent backup read port.

Two properties are modelled here:

1. **Snapshots are immutable.**  A snapshot is taken through SQLite's online
   backup API into a fresh file, then made read-only and recorded in a
   manifest with a SHA-256 digest.  Every read re-verifies the digest, so an
   old snapshot cannot be "edited in place" to remove a leaked annotation.
   That is exactly why redaction must not rely on backups: restore is not a
   way back to plaintext because the *key* is gone, not the file.

2. **The backup read port is independent.**  :class:`BackupReadPort` exposes
   only listing and read-only restore into a *new* working directory.  It has
   no write path into the live stores, and (in production) would be a
   credential-scoped, separate identity.  The demo keeps it as a distinct
   class so tests can assert that the service never hands a plaintext
   annotation out through it.

The demo deliberately keeps snapshots in a directory tree rather than
encrypting them; confidentiality comes from the KMS-held per-manuscript key,
whose destruction crypto-shreds the sealed ciphertext regardless of how many
backup copies exist.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .errors import IntegrityError, NotFound


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class BackupVault:
    """Writes immutable snapshots.  Only the service's backup key can write."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def snapshot(self, store_path: str | Path, label: str) -> dict[str, Any]:
        """Copy a live SQLite store into an immutable, digest-recorded file."""
        store_path = Path(store_path)
        if not store_path.exists():
            raise NotFound(f"store does not exist: {store_path}")
        snapshot_id = f"{label}-{uuid.uuid4().hex[:12]}"
        dest = self.root / f"{snapshot_id}.db"
        src = sqlite3.connect(str(store_path))
        dst = sqlite3.connect(str(dest))
        try:
            src.backup(dst)
            dst.commit()
        finally:
            dst.close()
            src.close()
        digest = _file_sha256(dest)
        os.chmod(dest, stat.S_IRUSR | stat.S_IRGRP)  # 0o440: immutable by convention
        manifest = {
            "snapshot_id": snapshot_id,
            "label": label,
            "source": store_path.name,
            "path": str(dest),
            "sha256": digest,
            "created_at": _now(),
        }
        _append_manifest(self.root / "manifest.jsonl", manifest)
        return manifest

    def list_snapshots(self) -> list[dict[str, Any]]:
        path = self.root / "manifest.jsonl"
        if not path.exists():
            return []
        result = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                result.append(json.loads(line))
        return result


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _append_manifest(path: Path, entry: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")


class BackupReadPort:
    """Simulated *independent* backup read-only channel.

    It can list snapshots and restore one into a brand-new directory, but it
    cannot write to the live stores.  Restores are read-only connections and
    the snapshot bytes are verified against the manifest digest on every use.
    """

    def __init__(self, vault: BackupVault) -> None:
        self._vault = vault

    def list_snapshots(self) -> list[dict[str, Any]]:
        return self._vault.list_snapshots()

    def verify(self, snapshot_id: str) -> dict[str, Any]:
        entry = self._find(snapshot_id)
        path = Path(entry["path"])
        if not path.exists():
            raise NotFound(f"snapshot file missing: {snapshot_id}")
        actual = _file_sha256(path)
        if actual != entry["sha256"]:
            raise IntegrityError(
                f"snapshot {snapshot_id} digest mismatch: {actual} != {entry['sha256']}"
            )
        return entry

    def restore_copy(self, snapshot_id: str, destination: str | Path) -> Path:
        """Copy a verified snapshot into a new working file and open read-only."""
        entry = self.verify(snapshot_id)
        destination = Path(destination)
        destination.mkdir(parents=True, exist_ok=True)
        target = destination / f"{snapshot_id}.db"
        shutil.copyfile(entry["path"], target)
        # Read-only copy: the restored data is writable by nobody, so a
        # restore can only ever be used to *read* old state.
        os.chmod(target, stat.S_IRUSR)
        return target

    def rows(self, snapshot_db: str | Path, table: str) -> list[dict[str, Any]]:
        """Read rows from a restored snapshot.  Rejects any write attempt by
        opening the database in SQLite's read-only URI mode."""
        uri = f"file:{Path(snapshot_db).resolve()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(f"SELECT * FROM {table}").fetchall()]
        finally:
            conn.close()

    def _find(self, snapshot_id: str) -> dict[str, Any]:
        for entry in self._vault.list_snapshots():
            if entry["snapshot_id"] == snapshot_id:
                return entry
        raise NotFound(f"unknown snapshot: {snapshot_id}")
