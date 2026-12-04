"""Public-text patch format shared by editors (offline) and the verifier.

An edit is a list of non-overlapping replacement operations against a base
text identified by its SHA-256:

    {"start": 12, "end": 15, "replacement": "→"}

Offsets are Unicode code-point offsets into the base text.  Applying a patch
requires the exact base hash to match, so a patch can only ever be judged
against the public text version it was authored on.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable

from .crypto import sha256_hex
from .errors import InvalidInput


@dataclass(frozen=True)
class EditOp:
    start: int
    end: int
    replacement: str

    def to_json(self) -> dict[str, Any]:
        return {"start": self.start, "end": self.end, "replacement": self.replacement}


def normalize_ops(ops: Iterable[dict[str, Any]] | None) -> list[EditOp]:
    if not ops:
        return []
    result: list[EditOp] = []
    for raw in ops:
        if not isinstance(raw, dict):
            raise InvalidInput("each edit op must be an object")
        try:
            start = int(raw["start"])
            end = int(raw["end"])
            replacement = raw["replacement"]
        except (KeyError, TypeError, ValueError) as exc:
            raise InvalidInput("edit op needs start, end, replacement") from exc
        if not isinstance(replacement, str):
            raise InvalidInput("replacement must be a string")
        if start < 0 or end < start:
            raise InvalidInput(f"invalid range {start}:{end}")
        result.append(EditOp(start, end, replacement))
    return result


def validate_ops(ops: list[EditOp], text_length: int) -> None:
    previous_end = -1
    for op in ops:
        if op.end > text_length:
            raise InvalidInput(f"op ends past text: {op.end} > {text_length}")
        if op.start < previous_end:
            raise InvalidInput("edit ops overlap or are out of order")
        previous_end = op.end


def apply_ops(base_text: str, ops: Iterable[EditOp]) -> str:
    ops = list(ops)
    validate_ops(ops, len(base_text))
    pieces: list[str] = []
    cursor = 0
    for op in ops:
        if op.start < cursor:
            raise InvalidInput("edit ops overlap")
        pieces.append(base_text[cursor : op.start])
        pieces.append(op.replacement)
        cursor = op.end
    pieces.append(base_text[cursor:])
    return "".join(pieces)


def whitespace_normalized(text: str) -> str:
    """Collapse runs of whitespace to a single space for coarse comparison."""
    return re.sub(r"\s+", " ", text).strip()
