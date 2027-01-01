"""Keep fixed assignment labels when a detector masks a whole contact field."""

from __future__ import annotations

import re
from dataclasses import replace

# A single address can legally contain "=" in its local part. Require a delimited
# group containing both contact types, with no dynamic keys or trailing prose.
_EMAIL = re.compile(r"[a-zA-Z0-9_.+-]{1,64}@[a-zA-Z0-9-]{1,63}(?:\.[a-zA-Z0-9-]{1,63}){1,6}")
_PHONE = re.compile(r"\+?[0-9](?:[ .-]?[0-9]){7,14}")
_LABELS = {
    "owner": _EMAIL, "email": _EMAIL, "contact_email": _EMAIL, "recipient": _EMAIL,
    "phone": _PHONE, "mobile": _PHONE, "contact_phone": _PHONE, "telephone": _PHONE,
}


def preserve_labels(text, spans):
    """Change only a span's start. Never remove coverage of a field value."""
    if " | " not in text or len(text) > 4096 or "\n" in text or "\r" in text:
        return spans
    prefix, _, suffix = text.rpartition(" | ")
    parts = suffix.split("; ")
    if not prefix.strip() or not 2 <= len(parts) <= len(_LABELS):
        return spans
    offset = len(prefix) + 3
    fields = {}
    for part in parts:
        key, _, value = part.partition("=")
        pattern = _LABELS.get(key)
        if not pattern or key in fields or not pattern.fullmatch(value):
            return spans
        fields[key] = offset, offset + len(key) + 1, offset + len(part)
        offset += len(part) + 2
    if len({_LABELS[key] for key in fields}) != 2:
        return spans
    # These are already merged, non-overlapping spans. A match that crosses a
    # field boundary or leaves even a single value character out is ineligible.
    positions = {span.end: i for i, span in enumerate(spans)}
    updated = list(spans)
    for start, value, end in fields.values():
        if end not in positions:
            return spans
        index = positions[end]
        span = spans[index]
        if not start <= span.start <= value or span.kind not in {"EMAIL", "PHONE", "URL", "SECRET"}:
            return spans
        updated[index] = replace(span, start=value)
    return type(spans)(updated)
