"""Find personal columns by name, and tokenize unlabelled text columns in strict mode.

Both run once at startup on columns that config, dbt meta and BigQuery policy tags left
unlabelled. They read column names and types, never a value.
"""

from __future__ import annotations

import re

from .catalog import Table
from .labels import Label

DETECT_MODES = ("off", "names", "values")
STRICT_KIND = "TEXT"

# Whole snake_case words, so that `voicemail` and `email_sent_at` are not matched.
NAME_RULES: dict[str, tuple[str, ...]] = {
    "EMAIL": ("email", "e_mail", "mail"),
    "PHONE": ("phone", "mobile", "tel", "telephone"),
    "PERSON": ("first_name", "last_name", "full_name", "surname", "given_name"),
    "DATE": ("birth_date", "date_of_birth", "dob"),
    "ID": ("ssn", "national_id", "passport", "tax_id"),
    "ADDRESS": ("street", "address", "postcode", "zip"),
}
# `phone_number` is a phone and `email_address` an email, not an address.
_QUALIFIERS = {"number", "no", "num", "address"}
_TEXT_TYPES = ("CHAR", "TEXT", "STRING")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def is_text_type(type_name: str) -> bool:
    return any(word in type_name.upper() for word in _TEXT_TYPES)


def kind_for_name(column: str) -> str | None:
    """The token kind a column's name implies, or None.

    The name matches when it ends with a rule's words: `email`, `customer_email` and
    `billing_phone_number` all match, `email_verified` does not.
    """
    words = re.split(r"[^a-z0-9]+", _CAMEL.sub("_", column).lower())
    words = [w for w in words if w]
    candidates = [words]
    if len(words) > 1 and words[-1] in _QUALIFIERS:
        candidates.insert(0, words[:-1])
    for candidate in candidates:
        for kind, terms in NAME_RULES.items():
            for term in terms:
                size = len(term.split("_"))
                if candidate[-size:] == term.split("_"):
                    return kind
    return None


def detect_columns(tables: list[Table], public: list[Label], mode: str, strict: bool) -> None:
    """Label still-unlabelled columns: by name when ``mode`` is not off, then every text column when strict.

    A column that matches ``public`` is left as it is. Columns already labelled are
    never touched, so explicit labels win.
    """
    for table in tables:
        for column in table.columns:
            if column.kind or any(label.matches(table, column.name) for label in public):
                continue
            kind = kind_for_name(column.name) if mode != "off" else None
            if kind:
                column.kind, column.detected = kind, "name"
            elif strict and is_text_type(column.type):
                column.kind, column.detected = STRICT_KIND, "strict"
