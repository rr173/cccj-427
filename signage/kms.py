"""Key management services.

``LocalKeyManagementService`` keeps key material in memory only; it is the
default used by tests and the demo (redaction still works because the
process holds the only copy).

``FileKeyManagementService`` persists key material to a service-owned
keystore directory so the KMS survives process restarts — the realistic
"old process vs. new process" setup.  The keystore is the KMS's own durable
state; *client* stores and their snapshots never contain key material, only
opaque key references.

Both expose exactly the same tiny interface; production substitutes a
remote KMS/HSM adapter.
"""

from __future__ import annotations

import hashlib
import os
import stat
import threading
from pathlib import Path

from .errors import KeyUnavailable, NotFound


def _safe_name(key_ref: str) -> str:
    return hashlib.sha256(key_ref.encode("utf-8")).hexdigest() + ".key"


class LocalKeyManagementService:
    """In-memory, thread-safe KMS.  Destroying a key deletes the only copy."""

    def __init__(self) -> None:
        self._keys: dict[str, bytes] = {}
        self._lock = threading.RLock()

    def create_key(self, key_ref: str) -> bytes:
        if not isinstance(key_ref, str) or not key_ref:
            raise ValueError("key_ref must be a non-empty string")
        with self._lock:
            if key_ref in self._keys:
                raise ValueError(f"key already exists: {key_ref}")
            material = os.urandom(32)
            self._keys[key_ref] = material
            return material

    def get_key(self, key_ref: str) -> bytes:
        with self._lock:
            material = self._keys.get(key_ref)
        if material is None:
            raise KeyUnavailable(f"key is destroyed or unknown: {key_ref}")
        return material

    def destroy_key(self, key_ref: str) -> None:
        """Irreversibly delete the key.  Raises ``NotFound`` if unknown."""
        with self._lock:
            if key_ref not in self._keys:
                raise NotFound(f"unknown key: {key_ref}")
            del self._keys[key_ref]

    def has_key(self, key_ref: str) -> bool:
        with self._lock:
            return key_ref in self._keys

    def list_key_refs(self, prefix: str = "") -> list[str]:
        """List key references (never key bytes), optionally by prefix."""
        with self._lock:
            return sorted(ref for ref in self._keys if ref.startswith(prefix))


class FileKeyManagementService:
    """KMS whose durable state is a service-owned directory of key files.

    Files are 0600 and contain only the random key material; the mapping from
    key-ref to filename is a one-way hash.  ``destroy_key`` unlinks the file,
    which is the crypto-shredding step.  Snapshots of client stores are
    unrelated to this directory.

    This models a KMS with local durable storage (e.g. an HSM-backed key
    vault or a KMS appliance).  The important property for the service is
    that no client database, and therefore no client snapshot, ever holds
    key bytes.
    """

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        os.chmod(self.root, stat.S_IRWXU)  # 0700
        self._refs: dict[str, str] = {}
        self._keys: dict[str, bytes] = {}
        self._lock = threading.RLock()
        self._load_index()

    def _load_index(self) -> None:
        # The keystore directory holds one 0600 file per key plus a refs
        # sidecar.  Only the KMS can read it; client snapshots never include it.
        index = self.root / "refs.txt"
        if not index.exists():
            return
        for line in index.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            ref, name = line.split("\t", 1)
            path = self.root / name
            if not path.exists():
                # Destroyed key: the ref is deliberately not resurrected.
                continue
            self._refs[ref] = name
            self._keys[ref] = path.read_bytes()

    def _persist_index(self) -> None:
        index = self.root / "refs.txt"
        lines = [f"{ref}\t{name}" for ref, name in sorted(self._refs.items())]
        index.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.chmod(index, stat.S_IRUSR | stat.S_IWUSR)

    def create_key(self, key_ref: str) -> bytes:
        if not isinstance(key_ref, str) or not key_ref:
            raise ValueError("key_ref must be a non-empty string")
        with self._lock:
            if key_ref in self._refs:
                raise ValueError(f"key already exists: {key_ref}")
            material = os.urandom(32)
            name = _safe_name(key_ref)
            path = self.root / name
            path.write_bytes(material)
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
            self._refs[key_ref] = name
            self._keys[key_ref] = material
            self._persist_index()
            return material

    def get_key(self, key_ref: str) -> bytes:
        with self._lock:
            material = self._keys.get(key_ref)
        if material is None:
            raise KeyUnavailable(f"key is destroyed or unknown: {key_ref}")
        return material

    def destroy_key(self, key_ref: str) -> None:
        with self._lock:
            name = self._refs.get(key_ref)
            if name is None:
                raise NotFound(f"unknown key: {key_ref}")
            path = self.root / name
            if path.exists():
                path.unlink()
            del self._refs[key_ref]
            self._keys.pop(key_ref, None)
            self._persist_index()

    def has_key(self, key_ref: str) -> bool:
        with self._lock:
            return key_ref in self._refs

    def list_key_refs(self, prefix: str = "") -> list[str]:
        with self._lock:
            return sorted(ref for ref in self._refs if ref.startswith(prefix))
