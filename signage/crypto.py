"""Demo-grade authenticated encryption used by the signage service.

This module deliberately depends only on the Python standard library so the
demo can run anywhere.  It implements:

  * HKDF-SHA256 (RFC 5869) for key separation.
  * A PRF-based stream cipher: keystream blocks are
    HMAC-SHA256(enc_key, nonce || counter).
  * Encrypt-then-MAC with HMAC-SHA256 over (aad || nonce || ciphertext).

This construction is sound as long as HMAC-SHA256 is a PRF, and is suitable
for demonstrating crypto-shredding semantics.  It is **not** a replacement
for a vetted library such as libsodium / OpenSSL in production.  The
production seam is the ``KeyManagementService`` plus a real AEAD; the service
code only depends on ``seal``/``open_sealed``.

AAD is canonical JSON (UTF-8, sorted keys) and binds ciphertext to the
manuscript id, appearance number, public text hash, version and purpose, so a
ciphertext cannot be transplanted onto a different manuscript even when two
manuscripts carry the exact same public text.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from typing import Any

from .errors import CryptoError

_AEAD_INFO = b"signage-demo-aead-v1"
_BLOCK = 32


def canonical_json(value: Any) -> bytes:
    """Deterministic UTF-8 JSON used for AAD and sealed plaintexts."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def sha256_hex(data: str | bytes) -> str:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()


def _hkdf(ikm: bytes, salt: bytes, info: bytes, length: int = 64) -> bytes:
    """HKDF-SHA256 with a short, simple expand step."""
    prk = hmac.new(salt or b"\x00" * _BLOCK, ikm, hashlib.sha256).digest()
    out = b""
    block = b""
    counter = 1
    while len(out) < length:
        block = hmac.new(
            prk, block + info + counter.to_bytes(1, "big"), hashlib.sha256
        ).digest()
        out += block
        counter += 1
    return out[:length]


def _derive(material: bytes) -> tuple[bytes, bytes]:
    okm = _hkdf(material, b"signage-demo", _AEAD_INFO, 64)
    return okm[:32], okm[32:]


def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    blocks = (length + _BLOCK - 1) // _BLOCK
    chunks = []
    for counter in range(blocks):
        chunks.append(
            hmac.new(
                enc_key, nonce + counter.to_bytes(8, "big"), hashlib.sha256
            ).digest()
        )
    return b"".join(chunks)[:length]


def _xor(a: bytes, b: bytes) -> bytes:
    return bytes(x ^ y for x, y in zip(a, b))


def _tag(mac_key: bytes, aad: bytes, nonce: bytes, ciphertext: bytes) -> bytes:
    return hmac.new(mac_key, aad + nonce + ciphertext, hashlib.sha256).digest()


def seal(material: bytes, plaintext: bytes, aad: bytes) -> dict[str, bytes]:
    """Encrypt ``plaintext`` and bind it to ``aad``.

    Returns ``{"nonce", "ciphertext", "tag"}``.  A fresh random 192-bit nonce
    is used for every call; keys are per-manuscript KMS keys.
    """
    if not material:
        raise CryptoError("missing key material")
    enc_key, mac_key = _derive(material)
    nonce = os.urandom(24)
    stream = _keystream(enc_key, nonce, len(plaintext))
    ciphertext = _xor(plaintext, stream)
    return {
        "nonce": nonce,
        "ciphertext": ciphertext,
        "tag": _tag(mac_key, aad, nonce, ciphertext),
    }


def open_sealed(material: bytes, sealed: dict[str, bytes], aad: bytes) -> bytes:
    """Verify the tag, then decrypt.  Raises :class:`CryptoError` on any
    mismatch (tampered record, wrong key, wrong binding)."""
    if not material:
        raise CryptoError("missing key material")
    enc_key, mac_key = _derive(material)
    nonce = sealed["nonce"]
    ciphertext = sealed["ciphertext"]
    tag = sealed["tag"]
    expected = _tag(mac_key, aad, nonce, ciphertext)
    if not hmac.compare_digest(expected, tag):
        raise CryptoError("authentication tag mismatch")
    stream = _keystream(enc_key, nonce, len(ciphertext))
    return _xor(ciphertext, stream)


def seal_json(material: bytes, value: Any, aad: bytes) -> dict[str, bytes]:
    return seal(material, canonical_json(value), aad)


def open_json(material: bytes, sealed: dict[str, bytes], aad: bytes) -> Any:
    return json.loads(open_sealed(material, sealed, aad).decode("utf-8"))


def blob_to_jsonable(sealed: dict[str, bytes]) -> dict[str, str]:
    return {k: v.hex() for k, v in sealed.items()}


def blob_from_jsonable(blob: dict[str, str]) -> dict[str, bytes]:
    try:
        return {k: bytes.fromhex(blob[k]) for k in ("nonce", "ciphertext", "tag")}
    except (KeyError, TypeError, ValueError) as exc:  # pragma: no cover
        raise CryptoError("malformed sealed blob") from exc
