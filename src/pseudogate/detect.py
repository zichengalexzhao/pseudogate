"""Find personal columns by name, hide secret-named columns, and tokenize unlabelled text in strict mode.

These run at startup, and on each column a catalog reload finds new, on columns that config,
dbt meta and BigQuery policy tags left unlabelled. They read column names and types, never a
value.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable

from .catalog import Table
from .labels import Label

logger = logging.getLogger("pseudogate")

DETECT_MODES = ("off", "names", "values")
STRICT_KIND = "TEXT"
JSON_KEYS = "json-keys"
NO_PERSONAL_WARNING = (
    "no column is marked personal, so every value it serves reaches the agent as it is. "
    "Label columns in pseudogate.yaml, or run `pseudogate suggest`"
)

# Snake_case words, matched at the end of a column name, so `voicemail` is not matched.
NAME_RULES: dict[str, tuple[str, ...]] = {
    "EMAIL": ("email", "e_mail", "mail", "emailaddress"),
    "PHONE": ("phone", "mobile", "tel", "telephone", "phonenumber"),
    "PERSON": (
        "first_name", "last_name", "full_name", "surname", "given_name",
        "firstname", "lastname", "fullname", "givenname",
    ),
    "DATE": ("birth_date", "date_of_birth", "dob", "birthdate", "dateofbirth"),
    "ID": ("ssn", "national_id", "passport", "tax_id", "nationalid", "taxid"),
    "ADDRESS": ("street", "address", "postcode", "zip", "zip_code", "zipcode", "postal_code", "postalcode"),
}
# A JSON field whose whole string value is a secret, compared in lower case with "-" as "_".
# freetext.py keeps these keys' values whole; the list lives here so detect imports nothing heavy.
SECRET_FIELDS = frozenset(
    {
        "api_key", "apikey", "x_api_key", "secret", "secret_key", "client_secret", "password", "passwd",
        "access_token", "refresh_token", "auth_token", "id_token", "authorization", "private_key",
        "access_key", "secret_access_key",
    }
)
# Hidden, never tokenized. A token of a secret is useless to the agent and still costs context.
# The name ends with one of these words, so `user_api_key` matches and `api_key_created_at` does not.
# A column and a JSON key of one name are treated alike; the three extra names are column names, not keys.
SECRET_NAMES = (*sorted(SECRET_FIELDS), "password_hash", "webhook_secret", "token")
# `phone_number` is a phone and `email_address` an email, not an address.
_QUALIFIERS = {"number", "no", "num", "address"}
_TEXT_TYPES = ("CHAR", "TEXT", "STRING")
# Types that can hold text without being text columns: token_sql hashes their text or JSON form.
_NESTED_TYPES = ("JSON", "ARRAY", "STRUCT", "RECORD", "MAP", "USER-DEFINED")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def is_text_type(type_name: str) -> bool:
    return any(word in type_name.upper() for word in _TEXT_TYPES)


def is_nested_type(type_name: str) -> bool:
    upper = type_name.upper()
    return upper.endswith("]") or any(word in upper for word in _NESTED_TYPES)


def is_json_type(type_name: str) -> bool:
    """A JSON column itself, not an array or struct that holds JSON."""
    return type_name.strip().upper() in ("JSON", "JSONB")


def holds_text(type_name: str) -> bool:
    """Whether strict mode tokenizes a column of this type: text, JSON, arrays, structs and user-defined types."""
    upper = type_name.upper()
    return is_text_type(upper) or upper.endswith("]") or any(word in upper for word in _NESTED_TYPES)


def is_boolean_type(type_name: str) -> bool:
    # Whole name: a STRUCT or array with a boolean member can still hold an address.
    return type_name.upper() in ("BOOL", "BOOLEAN")


def name_words(column: str) -> list[str]:
    """A column name's lower-case words: `billingPhone_Number` is billing, phone, number."""
    return [w for w in re.split(r"[^a-z0-9]+", _CAMEL.sub("_", column).lower()) if w]


def ends_with(words: list[str], terms: Iterable[str]) -> bool:
    """Whether the last words of a name are one of ``terms``, each a snake_case phrase."""
    for term in terms:
        parts = term.split("_")
        if words[-len(parts):] == parts:
            return True
    return False


def kind_for_name(column: str) -> str | None:
    """The token kind a column's name implies, or None.

    The name matches when it ends with a rule's words: `email`, `customer_email` and
    `billing_phone_number` all match, `email_verified` does not.
    """
    words = name_words(column)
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


def is_secret_name(column: str) -> bool:
    """Whether a column's name is a secret the owner hid, such as ``api_key`` or ``user_password_hash``."""
    return ends_with(name_words(column), SECRET_NAMES)


def detect_columns(
    tables: list[Table], public: list[Label], mode: str | None, strict: bool, *, phi_mode: bool = False
) -> None:
    """Apply name and strict rules to columns, and in names-only mode clean native JSON by key.

    An unset mode still applies the column name rules; any JSON cleaning is then up to
    the value scan or PHI mode, not the explicit names-only rule.

    A labelled column is never touched, so explicit labels win. A column that matches ``public``
    is left as it is. Of the rest, a secret name is hidden instead of tokenized.
    """
    for table in tables:
        for column in table.columns:
            if column.kind:
                continue
            if any(label.matches(table, column.name) for label in public):
                column.labelled = "public"
                continue
            # A true/false flag such as is_mobile holds no email, phone or secret.
            # Strict hides every secret-named column, whatever its type: it never serves one stored.
            # detect: off with strict off leaves it stored, with the other name rules.
            if (mode != "off" or strict) and (column.dynamic or not is_boolean_type(column.type)) and is_secret_name(column.name):
                column.hidden = "name"
                continue
            named = mode != "off" and (column.dynamic or not is_boolean_type(column.type))
            kind = kind_for_name(column.name) if named else None
            if kind:
                column.kind, column.detected = kind, "name"
            elif strict and (column.dynamic or holds_text(column.type)):
                column.kind, column.detected = STRICT_KIND, "strict"
            elif mode == "names" and not phi_mode and is_json_type(column.type):
                column.clean_text, column.detected = True, JSON_KEYS


def log_detected(tables: list[Table]) -> None:
    """Column names and kinds only, never a value."""
    for how, text in (
        ("name", "detected by name"),
        ("values", "detected by values"),
        (JSON_KEYS, "cleaned by JSON key"),
        ("strict", "tokenized by strict mode"),
    ):
        found = [f"{t.display_name}.{c.name} ({c.kind or 'free text'})" for t in tables for c in t.columns if c.detected == how]
        if found:
            logger.info("%s: %s", text, ", ".join(found))
    hidden = [f"{t.display_name}.{c.name}" for t in tables for c in t.columns if c.hidden]
    if hidden:
        logger.info("hidden by name: %s", ", ".join(hidden))
