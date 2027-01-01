"""Second pass over outgoing data. Independent of column classification and text finders."""

from __future__ import annotations

import datetime
import decimal
import json
import re
import unicodedata
import uuid

from .fakes import StandInText

# Bound work per reply, including repeated decoding of nested JSON strings.
MAX_CHARS = 4_000_000
MAX_ITEMS = 250_000
MAX_DEPTH = 24
EMAIL = re.compile(r"[\w.+%-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,8}")
SIGNALS = (
    re.compile(r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)"),
    re.compile(r"(?<!\d)(?:\+?1[ .-]?)?\(?[2-9]\d{2}\)?[ .-]\d{3}[ .-]\d{4}(?!\d)"),
    re.compile(r"(?i)\bbearer[ \t]{1,8}[\w.~+/-]{8}"),
    re.compile(r"""(?i)\b(?:password|api[_-]?key|access[_-]?token|secret)["']?\s{0,16}[:=]\s{0,16}["']?[\w.~+/-]{6}"""),
)
ASSIGNMENT = re.compile(r"password|api[_-]?key|access[_-]?token|secret", re.I)
SCALARS = (int, float, decimal.Decimal, datetime.date, datetime.time, datetime.timedelta, uuid.UUID)
WARNINGS = {
    "possible-match": "Output inspection flagged possible sensitive data. Avoid quoting values and ask the owner to review protection.",
    "incomplete": "Output inspection was incomplete. Ask the owner to review the result before sharing it.",
}


class _Pairs(list):
    """Distinguish JSON objects from arrays without losing duplicate keys."""


def _unmarked(value: str) -> str:
    if not isinstance(value, StandInText):
        return value
    parts = []
    pos = 0
    for left, right, _ in value.spans:
        if not pos <= left < right <= len(value):
            raise ValueError("invalid stand-in boundary")
        parts.extend((value[pos:left], " "))
        pos = right
    return "".join([*parts, value[pos:]])


def inspect_result(result) -> str:
    """Return only a fixed status. A match is sufficient to withhold the whole result."""
    chars, items = MAX_CHARS, MAX_ITEMS
    incomplete = False

    def visit(value, depth):
        nonlocal chars, items, incomplete
        items -= 1
        if items < 0 or depth > MAX_DEPTH:
            incomplete = True
            return False
        if value is None or isinstance(value, SCALARS):
            return False
        if isinstance(value, (dict, _Pairs)):
            for key, cell in value.items() if isinstance(value, dict) else value:
                if visit(key, depth + 1) or visit(cell, depth + 1):
                    return True
                if items < 0:
                    break
                if (isinstance(key, str) and ASSIGNMENT.fullmatch(key)
                        and isinstance(cell, str) and len(cell) <= MAX_CHARS
                        and re.match(r"[\w.~+/-]{6}", _unmarked(cell))):
                    return True
            return False
        if isinstance(value, (list, tuple)):
            for item in value:
                if visit(item, depth + 1):
                    return True
                if items < 0:
                    break
            return False
        if isinstance(value, (bytes, memoryview, bytearray)):
            if memoryview(value).nbytes > chars:
                incomplete = True
                return False
            try:
                value = bytes(value).decode("utf-8")
            except UnicodeDecodeError:
                incomplete = True
                return False
        if not isinstance(value, str) or len(value) > chars:
            incomplete = True
            return False
        chars -= len(value)
        text = unicodedata.normalize("NFKC", _unmarked(value))
        if ("@" in text and EMAIL.search(text)) or any(signal.search(text) for signal in SIGNALS):
            return True
        # Raw JSON already exposes ordinary strings. Also check escaped content, preserving
        # duplicate keys. Decode the original form so normalization cannot break JSON syntax.
        if "\\" in value and value.lstrip().startswith(("{", "[", '"')):
            try:
                decoded = json.loads(_unmarked(value), object_pairs_hook=_Pairs)
            except (ValueError, RecursionError):
                incomplete = True
                return False
            return visit(decoded, depth + 1)
        return False

    if visit(result.columns, 0) or visit(result.rows, 0):
        return "possible-match"
    return "incomplete" if incomplete else "no-match"
