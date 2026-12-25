"""Keyed-hash tokens computed inside the database.

A token is ``KIND_`` followed by the first 16 hex digits of HMAC-SHA256(key, value),
where value is the column's text form in UTF-8. The database computes it, so raw
values never leave the warehouse. The key reaches the database only as two bind
parameters, the HMAC inner and outer pads (RFC 2104), never in the SQL pseudogate writes.
MySQL's driver, PyMySQL, has no server-side parameters: it escapes them into the statement
text it sends, where the server's process list, statement history and query logs show them.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
from collections.abc import Mapping

from sqlglot import exp

KEY_ENV = "PSEUDOGATE_TOKEN_KEY"
# What the server instructions and list_tables say when the key was drawn at random. The
# startup log says it too, but an agent never sees the log.
RANDOM_KEY_NOTE = (
    f"{KEY_ENV} is not set, so tokens stay the same only until this server restarts: a token from "
    "an earlier session will not match the same value. If the user needs tokens that stay the same "
    f"across restarts, they can set {KEY_ENV} in this server's settings, never in this chat."
)


def random_key_note(connection: str | None = None) -> str:
    """RANDOM_KEY_NOTE, or for a server started with --connection, the same note naming the command
    that saves the connection's key in the system's secret store instead of a client setting."""
    if connection is None:
        return RANDOM_KEY_NOTE
    return (
        f"{KEY_ENV} is not set and connection {connection} has no saved token key, so tokens stay the same only "
        "until this server restarts: a token from an earlier session will not match the same value. If the user "
        "needs tokens that stay the same across restarts, they can save a key by running pseudogate secret set "
        f"--connection {connection} token-key in their own terminal, never in this chat."
    )


TOKEN_HEX_DIGITS = 16
KIND_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{0,31}$")
TOKEN_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{0,31}_[0-9a-f]{%d}$" % TOKEN_HEX_DIGITS)
TOKEN_IN_TEXT = re.compile(r"\b[A-Z][A-Z0-9_]{0,31}_[0-9a-f]{%d}\b" % TOKEN_HEX_DIGITS)

_BLOCK = 64  # SHA-256 block size in bytes, fixed by RFC 2104

# Parameter names as each dialect writes them. DuckDB and Postgres use numbered
# parameters, BigQuery and MySQL named ones. MySQL's driver takes only positional %s
# parameters, so the MySQL backend swaps each name for one (backends.bind_mysql).
_PARAMS = {
    "duckdb": ("$1", "$2"),
    "postgres": ("$1", "$2"),
    "bigquery": ("@pseudogate_ipad", "@pseudogate_opad"),
    "mysql": (":pseudogate_ipad", ":pseudogate_opad"),
}
BIGQUERY_PARAM_NAMES = ("pseudogate_ipad", "pseudogate_opad")
MYSQL_PARAM_NAMES = BIGQUERY_PARAM_NAMES
# MySQL and MariaDB types whose stored bytes are hashed as they are. Bytes that are not
# UTF-8 do not survive a conversion to it: MySQL turns them into NULL and MariaDB into '?',
# so a value would lose its token or share one with another value.
MYSQL_BYTE_TYPES = frozenset({
    "binary", "varbinary", "tinyblob", "blob", "mediumblob", "longblob", "bit", "geometry", "point",
    "linestring", "polygon", "multipoint", "multilinestring", "multipolygon", "geometrycollection",
    "geomcollection",
})


class TokenKey:
    """The server-side secret, kept as the two HMAC pads the database needs."""

    def __init__(self, secret: bytes):
        if len(secret) < 16:
            raise ValueError(f"{KEY_ENV} must be at least 16 bytes long")
        block_key = hashlib.sha256(secret).digest() if len(secret) > _BLOCK else secret
        block_key = block_key.ljust(_BLOCK, b"\0")
        self.ipad = bytes(b ^ 0x36 for b in block_key)
        self.opad = bytes(b ^ 0x5C for b in block_key)
        self._secret_forms = (secret, self.ipad, self.opad)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> tuple[TokenKey, bool]:
        """Return the key from PSEUDOGATE_TOKEN_KEY, or a random one; the flag says which."""
        value = (os.environ if environ is None else environ).get(KEY_ENV)
        if value:
            return cls(value.encode("utf-8")), False
        return cls(secrets.token_bytes(32)), True

    def params(self) -> list[bytes]:
        return [self.ipad, self.opad]

    def token(self, kind: str, value: str) -> str:
        """The token the database computes for ``value``, computed here for text found in free text."""
        message = value.encode("utf-8")
        inner = hashlib.sha256(self.ipad + message).digest()
        digest = hashlib.sha256(self.opad + inner).hexdigest()
        return f"{check_kind(kind)}_{digest[:TOKEN_HEX_DIGITS]}"

    def appears_in(self, text: str) -> bool:
        """True when the key or a pad shows up in text as text, hex or Python bytes."""
        for raw in self._secret_forms:
            for form in (raw.hex(), raw.hex().upper(), repr(raw)):
                if form in text:
                    return True
            try:
                if raw.decode("utf-8") in text:
                    return True
            except UnicodeDecodeError:
                pass
        return False

    def __repr__(self) -> str:
        return "TokenKey(<hidden>)"


def check_kind(kind: str) -> str:
    kind = str(kind).strip().upper()
    if not KIND_PATTERN.match(kind):
        raise ValueError(
            f"token kind {kind!r} must be letters, digits and underscores, starting with a letter"
        )
    return kind


def key_params(dialect: str) -> tuple[str, ...]:
    """The key's pad parameters as ``dialect`` writes them, in the order TokenKey.params gives them."""
    return _PARAMS[dialect]


def _param(dialect: str, index: int) -> exp.Expression:
    # Parsing keeps each dialect's own parameter node, so the generator writes it back verbatim.
    return exp.maybe_parse(_PARAMS[dialect][index], dialect=dialect)


def _fn(name: str, *args: exp.Expression) -> exp.Expression:
    # Anonymous calls render exactly as named, so no dialect translation can change the hash.
    return exp.Anonymous(this=name, expressions=list(args))


def _cast(value: exp.Expression, to: str, dialect: str) -> exp.Expression:
    return exp.Cast(this=value, to=exp.DataType.build(to, dialect=dialect))


def _bigquery_json(bigquery_type: str) -> bool:
    upper_type = bigquery_type.upper()
    return upper_type in ("RECORD", "STRUCT", "JSON") or upper_type.startswith(("ARRAY", "STRUCT"))


def hashed_text_sql(value: exp.Expression, dialect: str, column_type: str = "") -> exp.Expression:
    """SQL for the text a token is computed from: the value's text form, or on BigQuery and MySQL
    the bytes or JSON text some types hash instead. ``pseudogate reveal`` shows it as the value
    behind a token. ``column_type`` is the stored type as the catalog names it."""
    if dialect == "duckdb":
        return _cast(value, "VARCHAR", dialect)
    if dialect == "postgres":
        return _cast(value, "TEXT", dialect)
    if dialect == "bigquery":
        if column_type.upper() == "BYTES":
            return value
        if _bigquery_json(column_type):
            return _fn("TO_JSON_STRING", value)
        return _cast(value, "STRING", dialect)
    if dialect == "mysql":
        if column_type.lower() in MYSQL_BYTE_TYPES:
            return value
        # CHARACTER SET utf8mb4 makes the text UTF-8 whatever the column's or the connection's
        # character set.
        return exp.Cast(this=value, to=_MYSQL_UTF8.copy())
    raise ValueError(f"unsupported dialect {dialect!r}")


def token_sql(value: exp.Expression, kind: str, dialect: str, column_type: str = "") -> exp.Expression:
    """SQL that turns ``value`` into its token inside the database. ``column_type`` is the stored
    type as the catalog names it; BigQuery and MySQL hash some types' bytes or JSON form instead."""
    kind = check_kind(kind)
    ipad, opad = _param(dialect, 0), _param(dialect, 1)
    prefix = exp.Literal.string(f"{kind}_")
    digits = exp.Literal.number(TOKEN_HEX_DIGITS)
    if dialect == "duckdb":
        message = _fn("encode", hashed_text_sql(value, dialect))
        inner = _fn("unhex", _fn("sha256", exp.DPipe(this=ipad, expression=message)))
        hexdigest = _fn("sha256", exp.DPipe(this=opad, expression=inner))
        return exp.DPipe(this=prefix, expression=_fn("substr", hexdigest, exp.Literal.number(1), digits))
    if dialect == "postgres":
        message = _fn("convert_to", hashed_text_sql(value, dialect), exp.Literal.string("UTF8"))
        inner = _fn("sha256", exp.DPipe(this=_cast(ipad, "BYTEA", dialect), expression=message))
        outer = _fn("sha256", exp.DPipe(this=_cast(opad, "BYTEA", dialect), expression=inner))
        hexdigest = _fn("encode", outer, exp.Literal.string("hex"))
        return exp.DPipe(this=prefix, expression=_fn("substr", hexdigest, exp.Literal.number(1), digits))
    if dialect == "bigquery":
        if column_type.upper() == "BYTES":
            message = value
        elif _bigquery_json(column_type):
            # TO_JSON_STRING(NULL) is the text 'null', which would hash a NULL into a token.
            message = exp.If(
                this=exp.Is(this=value.copy(), expression=exp.Null()),
                true=exp.Null(),
                false=_cast(hashed_text_sql(value, dialect, column_type), "BYTES", dialect),
            )
        else:
            message = _cast(hashed_text_sql(value, dialect, column_type), "BYTES", dialect)
        inner = _fn("SHA256", _fn("CONCAT", ipad, message))
        hexdigest = _fn("TO_HEX", _fn("SHA256", _fn("CONCAT", opad, inner)))
        return _fn("CONCAT", prefix, _fn("SUBSTR", hexdigest, exp.Literal.number(1), digits))
    if dialect == "mysql":
        message = hashed_text_sql(value, dialect, column_type)
        if column_type.lower() not in MYSQL_BYTE_TYPES:
            message = _cast(message, "BINARY", dialect)
        # SHA2 returns hex text, so the inner digest is turned back into its 32 bytes.
        inner = _fn("UNHEX", _fn("SHA2", _fn("CONCAT", ipad, message), exp.Literal.number(256)))
        hexdigest = _fn("SHA2", _fn("CONCAT", opad, inner), exp.Literal.number(256))
        return _fn("CONCAT", prefix, _fn("SUBSTR", hexdigest, exp.Literal.number(1), digits))
    raise ValueError(f"unsupported dialect {dialect!r}")


# DataType.build drops a character set, so the type comes from parsing a cast.
_MYSQL_UTF8 = exp.maybe_parse("CAST(NULL AS CHAR CHARACTER SET utf8mb4)", dialect="mysql").to
