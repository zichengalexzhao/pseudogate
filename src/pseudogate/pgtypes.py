"""PostgreSQL types on the wire: which type a result column is announced as, and how a
value is written in text or binary form, or read from a bound parameter.

Every database pseudogate serves names its result types its own way, so each column is
mapped to one of a fixed set of built-in PostgreSQL types. A column whose values do not
fit the type it was mapped to is announced as ``text``, so a client never receives a value
it cannot read for the type it was told.
"""

from __future__ import annotations

import datetime
import decimal
import ipaddress
import json
import math
import re
import struct
import uuid
from dataclasses import dataclass

from sqlglot import exp

from .temporal import TemporalInfinity

TEXT = 25


@dataclass(frozen=True)
class PgType:
    oid: int
    name: str  # pg_type.typname
    array: int  # oid of the array type over this one
    length: int  # pg_type.typlen; -1 for variable length
    category: str  # pg_type.typcategory
    sql: str  # the name format_type() and information_schema.columns.data_type give


BUILTIN = [
    PgType(16, "bool", 1000, 1, "B", "boolean"),
    PgType(17, "bytea", 1001, -1, "U", "bytea"),
    PgType(18, "char", 1002, 1, "Z", '"char"'),
    PgType(19, "name", 1003, 64, "S", "name"),
    PgType(20, "int8", 1016, 8, "N", "bigint"),
    PgType(21, "int2", 1005, 2, "N", "smallint"),
    PgType(23, "int4", 1007, 4, "N", "integer"),
    PgType(25, "text", 1009, -1, "S", "text"),
    PgType(26, "oid", 1028, 4, "N", "oid"),
    PgType(114, "json", 199, -1, "U", "json"),
    PgType(142, "xml", 143, -1, "U", "xml"),
    PgType(650, "cidr", 651, -1, "I", "cidr"),
    PgType(700, "float4", 1021, 4, "N", "real"),
    PgType(701, "float8", 1022, 8, "N", "double precision"),
    PgType(790, "money", 791, 8, "N", "money"),
    PgType(829, "macaddr", 1040, 6, "U", "macaddr"),
    PgType(869, "inet", 1041, -1, "I", "inet"),
    PgType(1042, "bpchar", 1014, -1, "S", "character"),
    PgType(1043, "varchar", 1015, -1, "S", "character varying"),
    PgType(1082, "date", 1182, 4, "D", "date"),
    PgType(1083, "time", 1183, 8, "D", "time without time zone"),
    PgType(1114, "timestamp", 1115, 8, "D", "timestamp without time zone"),
    PgType(1184, "timestamptz", 1185, 8, "D", "timestamp with time zone"),
    PgType(1186, "interval", 1187, 16, "T", "interval"),
    PgType(1266, "timetz", 1270, 12, "D", "time with time zone"),
    PgType(1560, "bit", 1561, -1, "V", "bit"),
    PgType(1562, "varbit", 1563, -1, "V", "bit varying"),
    PgType(1700, "numeric", 1231, -1, "N", "numeric"),
    PgType(2950, "uuid", 2951, 16, "U", "uuid"),
    PgType(3802, "jsonb", 3807, -1, "U", "jsonb"),
]
SCALARS = {t.oid: t for t in BUILTIN}
ARRAYS = {t.array: t.oid for t in BUILTIN}  # array oid -> element oid


def type_name(oid: int) -> str:
    """The typname a client sees for an oid, such as int4 or _text."""
    if oid in ARRAYS:
        return "_" + SCALARS[ARRAYS[oid]].name
    return SCALARS[oid].name if oid in SCALARS else "text"


# ---- which type a result column is announced as -------------------------------------

_DUCKDB = {
    "BOOLEAN": 16, "TINYINT": 21, "SMALLINT": 21, "UTINYINT": 21, "INTEGER": 23,
    "USMALLINT": 23, "BIGINT": 20, "UINTEGER": 20, "UBIGINT": 1700, "HUGEINT": 1700,
    "UHUGEINT": 1700, "VARINT": 1700, "BIGNUM": 1700, "FLOAT": 700, "REAL": 700,
    "DOUBLE": 701, "VARCHAR": TEXT, "BLOB": 17, "DATE": 1082, "TIME": 1083,
    "TIME WITH TIME ZONE": 1266, "TIMESTAMP": 1114, "TIMESTAMP_S": 1114, "TIMESTAMP_MS": 1114,
    "TIMESTAMP_NS": 1114, "TIMESTAMP WITH TIME ZONE": 1184, "INTERVAL": 1186, "UUID": 2950,
    "JSON": 114, "BIT": 1562,
}
_BIGQUERY = {
    "STRING": TEXT, "BYTES": 17, "INTEGER": 20, "INT64": 20, "FLOAT": 701, "FLOAT64": 701,
    "NUMERIC": 1700, "BIGNUMERIC": 1700, "BOOLEAN": 16, "BOOL": 16, "TIMESTAMP": 1184,
    "DATE": 1082, "TIME": 1083, "DATETIME": 1114, "INTERVAL": 1186, "JSON": 114,
    "RECORD": 114, "STRUCT": 114,
}
_NESTED = ("STRUCT", "MAP", "UNION")  # DuckDB types sent as JSON text
# The catalog copy and the MySQL backend's results both name types as information_schema's
# DATA_TYPE does, and each maps to what PyMySQL reads its values as: every integer, YEAR and the
# catalog's boolean (TINYINT(1)) as bigint, TIME as interval (a timedelta) and JSON as text.
# DATA_TYPE drops UNSIGNED, which bigint holds for every width but BIGINT itself; a value past
# bigint makes its result column text.
_MYSQL = {
    "BOOLEAN": 20, "TINYINT": 20, "SMALLINT": 20, "MEDIUMINT": 20, "INT": 20, "INTEGER": 20,
    "BIGINT": 20, "YEAR": 20, "DECIMAL": 1700, "NUMERIC": 1700, "FLOAT": 701, "DOUBLE": 701,
    "REAL": 701, "DATE": 1082, "DATETIME": 1114, "TIMESTAMP": 1114, "TIME": 1186,
    "CHAR": TEXT, "VARCHAR": TEXT, "TINYTEXT": TEXT, "TEXT": TEXT, "MEDIUMTEXT": TEXT,
    "LONGTEXT": TEXT, "ENUM": TEXT, "SET": TEXT, "JSON": TEXT, "BINARY": 17, "VARBINARY": 17,
    "TINYBLOB": 17, "BLOB": 17, "MEDIUMBLOB": 17, "LONGBLOB": 17, "BIT": 17,
}


def database_oid(dialect: str, database_type) -> int | None:
    """The PostgreSQL type for a column's type as its database named it, or None.

    Postgres gives an oid already; a type outside the built-in set, such as an enum or a
    domain, becomes None so the values decide.
    """
    if database_type is None:
        return None
    if dialect == "postgres":
        oid = int(database_type)
        return oid if oid in SCALARS or oid in ARRAYS else None
    name = str(database_type).upper().strip()
    if dialect == "duckdb":
        array = re.fullmatch(r"(.+)\[\d*\]", name)
        if array:
            element = database_oid(dialect, array.group(1))
            return SCALARS[element].array if element in SCALARS else None
        if name.startswith(_NESTED):
            return 114
        if name.startswith("DECIMAL") or name.startswith("NUMERIC"):
            return 1700
        if name.startswith("VARCHAR") or name.startswith("ENUM"):
            return TEXT
        return _DUCKDB.get(name)
    if dialect == "bigquery":
        repeated = name.endswith("[]")
        oid = _BIGQUERY.get(name.removesuffix("[]"))
        if oid is None:
            return None
        return SCALARS[oid].array if repeated else oid
    if dialect == "mysql":
        return _MYSQL.get(name)
    return None


def infer_oid(value) -> int:
    """The type a value would be sent as when its column's type is not known."""
    if isinstance(value, bool):
        return 16
    if isinstance(value, int):
        return 20 if -(2**63) <= value < 2**63 else 1700
    if isinstance(value, float):
        return 701
    if isinstance(value, decimal.Decimal):
        return 1700
    if isinstance(value, (bytes, bytearray, memoryview)):
        return 17
    if isinstance(value, datetime.datetime):
        return 1184 if value.tzinfo else 1114
    if isinstance(value, datetime.date):
        return 1082
    if isinstance(value, datetime.time):
        return 1266 if value.tzinfo else 1083
    if isinstance(value, datetime.timedelta):
        return 1186
    if isinstance(value, uuid.UUID):
        return 2950
    if isinstance(value, dict):
        return 114
    if isinstance(value, (list, tuple)):
        elements = {infer_oid(v) for v in _flatten(value) if v is not None}
        if len(elements) == 1:
            (element,) = elements
            if element in SCALARS:
                return SCALARS[element].array
        return 1009
    return TEXT


def column_oid(dialect: str, database_type, values) -> int:
    """The type to announce for one result column, checked against every value in it."""
    oid = database_oid(dialect, database_type)
    if oid is None:
        first = next((v for v in values if v is not None), None)
        oid = TEXT if first is None else infer_oid(first)
    if all(v is None or fits(v, oid) for v in values):
        return oid
    return TEXT


def fits(value, oid: int) -> bool:
    if isinstance(value, TemporalInfinity):
        return oid in (1082, 1114, 1184)
    if oid in ARRAYS:
        return isinstance(value, (list, tuple)) and all(
            v is None or fits(v, ARRAYS[oid]) for v in _flatten(value)
        )
    if oid == 16:
        return isinstance(value, bool)
    if oid in (20, 21, 23, 26):
        limit = {20: 2**63, 21: 2**15, 23: 2**31, 26: 2**32}[oid]
        low = 0 if oid == 26 else -limit
        return isinstance(value, int) and not isinstance(value, bool) and low <= value < limit
    if oid in (700, 701):
        return isinstance(value, (float, int)) and not isinstance(value, bool)
    if oid == 1700:
        return isinstance(value, (decimal.Decimal, int, float)) and not isinstance(value, bool)
    if oid == 17:
        return isinstance(value, (bytes, bytearray, memoryview))
    if oid == 1082:
        return isinstance(value, datetime.date) and not isinstance(value, datetime.datetime)
    if oid in (1114, 1184):
        return isinstance(value, datetime.datetime)
    if oid in (1083, 1266):
        return isinstance(value, datetime.time)
    if oid == 1186:
        return isinstance(value, datetime.timedelta)
    if oid == 2950:
        return isinstance(value, uuid.UUID) or (isinstance(value, str) and _is_uuid(value))
    if oid in (114, 3802):
        return _is_json(value)
    if oid in (650, 869):
        return isinstance(value, (ipaddress.IPv4Address, ipaddress.IPv6Address, ipaddress.IPv4Network,
                                  ipaddress.IPv6Network, ipaddress.IPv4Interface, ipaddress.IPv6Interface))
    return isinstance(value, str)


def _flatten(values):
    for value in values:
        if isinstance(value, (list, tuple)):
            yield from _flatten(value)
        else:
            yield value


def _is_uuid(text: str) -> bool:
    try:
        uuid.UUID(text)
    except ValueError:
        return False
    return True


def _is_json(value) -> bool:
    if isinstance(value, str):
        try:
            json.loads(value)
        except ValueError:
            return False
        return True
    try:
        json.dumps(value, default=_json_default)
    except (TypeError, ValueError):
        return False
    return True


# ---- writing values -------------------------------------------------------------------


def _json_default(value):
    if isinstance(value, (datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, datetime.timedelta):
        return _interval_text(value)
    if isinstance(value, decimal.Decimal):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "\\x" + bytes(value).hex()
    if isinstance(value, (uuid.UUID, ipaddress.IPv4Address, ipaddress.IPv6Address)):
        return str(value)
    raise TypeError(type(value).__name__)


def _json_text(value) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, default=_json_default, ensure_ascii=False)


def _float_text(value: float, single: bool) -> str:
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "Infinity" if value > 0 else "-Infinity"
    if single:
        # The shortest form that reads back as the same 32-bit float, as PostgreSQL prints a real.
        packed = struct.pack(">f", value)
        for digits in range(1, 10):
            text = f"{value:.{digits}g}"
            if struct.pack(">f", float(text)) == packed:
                return _pg_exponent(text)
    return _pg_exponent(repr(float(value)))


def _pg_exponent(text: str) -> str:
    # Python writes 1e+20 and 1e-05 as PostgreSQL does; only an integral float differs (1.0 -> 1).
    return text[:-2] if text.endswith(".0") else text


def _interval_text(value: datetime.timedelta) -> str:
    sign = "-" if value < datetime.timedelta(0) else ""
    value = abs(value)
    parts = []
    if value.days:
        parts.append(f"{sign}{value.days} day{'s' if value.days != 1 else ''}")
    seconds = value.seconds
    if seconds or value.microseconds or not parts:
        clock = f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"
        if value.microseconds:
            clock += f".{value.microseconds:06d}".rstrip("0")
        parts.append(f"{sign}{clock}")
    return " ".join(parts)


def _offset_text(value: datetime.datetime | datetime.time) -> str:
    offset = value.utcoffset() or datetime.timedelta(0)
    sign = "-" if offset < datetime.timedelta(0) else "+"
    minutes, seconds = divmod(int(abs(offset).total_seconds()), 60)
    text = f"{sign}{minutes // 60:02d}"
    if minutes % 60 or seconds:
        text += f":{minutes % 60:02d}"
    return text + (f":{seconds:02d}" if seconds else "")


def _datetime_text(value: datetime.datetime, zoned: bool) -> str:
    if zoned:
        if value.tzinfo is None:
            value = value.replace(tzinfo=datetime.timezone.utc)
        value = value.astimezone(datetime.timezone.utc)
        return value.replace(tzinfo=None).isoformat(sep=" ") + "+00"
    return value.replace(tzinfo=None).isoformat(sep=" ")


def _array_text(values, element: int) -> str:
    items = []
    for value in values:
        if value is None:
            items.append("NULL")
        elif isinstance(value, (list, tuple)):
            items.append(_array_text(value, element))
        else:
            text = text_value(value, element)
            if text == "" or text.upper() == "NULL" or re.search(r'[{},"\\\s]', text):
                text = '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
            items.append(text)
    return "{" + ",".join(items) + "}"


def text_value(value, oid: int) -> str:
    """A non-null value in PostgreSQL's text output form for the type."""
    if oid in ARRAYS and isinstance(value, (list, tuple)):
        return _array_text(value, ARRAYS[oid])
    if isinstance(value, bool):
        return "t" if value else "f"
    if isinstance(value, float):
        return _float_text(value, single=oid == 700)
    if isinstance(value, decimal.Decimal):
        if value.is_nan():
            return "NaN"
        if value.is_infinite():
            return "Infinity" if value > 0 else "-Infinity"
        return format(value, "f")
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "\\x" + bytes(value).hex()
    if isinstance(value, datetime.datetime):
        return _datetime_text(value, zoned=oid == 1184)
    if isinstance(value, datetime.time):
        text = value.replace(tzinfo=None).isoformat()
        return text + _offset_text(value) if oid == 1266 else text
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, datetime.timedelta):
        return _interval_text(value)
    if oid in (114, 3802) or isinstance(value, dict):
        return _json_text(value)
    if isinstance(value, (list, tuple)):
        return _array_text(value, TEXT)
    return str(value)


_EPOCH_DATE = datetime.date(2000, 1, 1)
_EPOCH = datetime.datetime(2000, 1, 1)
_EPOCH_UTC = datetime.datetime(2000, 1, 1, tzinfo=datetime.timezone.utc)
_NUMERIC_NAN, _NUMERIC_POS, _NUMERIC_NEG, _NUMERIC_PINF, _NUMERIC_NINF = 0xC000, 0x0000, 0x4000, 0xD000, 0xF000


class UnsupportedBinary(Exception):
    """The client asked for binary output of a type pseudogate writes only as text."""


def _micros(delta: datetime.timedelta) -> int:
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


def _numeric_binary(value) -> bytes:
    # A float goes through its shortest text form: Decimal(0.1) would carry the binary expansion.
    value = decimal.Decimal(repr(value) if isinstance(value, float) else value)
    if value.is_nan():
        return struct.pack(">hhHh", 0, 0, _NUMERIC_NAN, 0)
    if value.is_infinite():
        return struct.pack(">hhHh", 0, 0, _NUMERIC_PINF if value > 0 else _NUMERIC_NINF, 0)
    sign, digits, exponent = value.as_tuple()
    text = "".join(map(str, digits))
    if exponent > 0:
        text += "0" * exponent
        exponent = 0
    scale = -exponent
    whole = text[: len(text) - scale] if len(text) > scale else ""
    fraction = text[len(text) - scale :] if scale else ""
    fraction = fraction.rjust(scale, "0")
    whole = whole.lstrip("0")
    whole = "0" * (-len(whole) % 4) + whole
    fraction = fraction + "0" * (-len(fraction) % 4)
    groups = [int(whole[i : i + 4]) for i in range(0, len(whole), 4)]
    groups += [int(fraction[i : i + 4]) for i in range(0, len(fraction), 4)]
    weight = len(whole) // 4 - 1
    while groups and groups[0] == 0:
        groups.pop(0)
        weight -= 1
    while groups and groups[-1] == 0:
        groups.pop()
    if not groups:
        weight = 0
    header = struct.pack(">hhHh", len(groups), weight, _NUMERIC_NEG if sign else _NUMERIC_POS, scale)
    return header + b"".join(struct.pack(">H", g) for g in groups)


def _array_binary(values, element: int) -> bytes:
    dims = []
    level = values
    while isinstance(level, (list, tuple)):
        dims.append(len(level))
        level = level[0] if level else None
    items = list(_flatten(values)) if len(dims) > 1 else list(values)
    expected = 1
    for size in dims:
        expected *= size
    if len(items) != expected:
        raise UnsupportedBinary("binary output of an array whose inner lists differ in length")
    body = []
    for item in items:
        if item is None:
            body.append(struct.pack(">i", -1))
        else:
            data = binary_value(item, element)
            body.append(struct.pack(">i", len(data)) + data)
    header = struct.pack(">iiI", len(dims) if expected else 0, int(any(i is None for i in items)), element)
    if expected:
        header += b"".join(struct.pack(">ii", size, 1) for size in dims)
    return header + b"".join(body)


def binary_value(value, oid: int) -> bytes:
    """A non-null value in PostgreSQL's binary form for the type."""
    if isinstance(value, TemporalInfinity) and oid in (1082, 1114, 1184):
        size = 4 if oid == 1082 else 8
        boundary = 1 << (size * 8 - 1)
        code = -boundary if value is TemporalInfinity.NEGATIVE else boundary - 1
        return code.to_bytes(size, "big", signed=True)
    if oid in ARRAYS:
        return _array_binary(value, ARRAYS[oid])
    if oid == 16:
        return b"\x01" if value else b"\x00"
    if oid == 21:
        return struct.pack(">h", value)
    if oid == 23:
        return struct.pack(">i", value)
    if oid == 20:
        return struct.pack(">q", value)
    if oid == 26:
        return struct.pack(">I", value)
    if oid == 700:
        return struct.pack(">f", value)
    if oid == 701:
        return struct.pack(">d", value)
    if oid == 1700:
        return _numeric_binary(value)
    if oid == 17:
        return bytes(value)
    if oid == 1082:
        return struct.pack(">i", (value - _EPOCH_DATE).days)
    if oid == 1114:
        return struct.pack(">q", _micros(value.replace(tzinfo=None) - _EPOCH))
    if oid == 1184:
        zoned = value if value.tzinfo else value.replace(tzinfo=datetime.timezone.utc)
        return struct.pack(">q", _micros(zoned - _EPOCH_UTC))
    if oid == 1083:
        return struct.pack(">q", ((value.hour * 60 + value.minute) * 60 + value.second) * 1_000_000 + value.microsecond)
    if oid == 1186:
        return struct.pack(">qii", _micros(datetime.timedelta(seconds=value.seconds, microseconds=value.microseconds)), value.days, 0)
    if oid == 2950:
        return (value if isinstance(value, uuid.UUID) else uuid.UUID(value)).bytes
    if oid == 3802:
        return b"\x01" + text_value(value, oid).encode("utf-8")
    if oid in (TEXT, 19, 1042, 1043, 114, 18):
        return text_value(value, oid).encode("utf-8")
    raise UnsupportedBinary(f"binary output of type {type_name(oid)}")


# ---- reading bound parameters ---------------------------------------------------------


class BadParameter(Exception):
    """A bound parameter that is not valid for its declared type."""


_NUMBER = re.compile(r"[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?")
_TRUE = {"t", "true", "y", "yes", "on", "1"}
_FALSE = {"f", "false", "n", "no", "off", "0"}
# Parameters of these types are written as a typed literal: CAST('...' AS <type>).
_CAST_TYPES = {
    1082: "DATE", 1083: "TIME", 1114: "TIMESTAMP", 1184: "TIMESTAMPTZ", 1186: "INTERVAL",
    1266: "TIMETZ", 2950: "UUID", 114: "JSON", 3802: "JSONB", 869: "INET", 650: "CIDR",
}


# Types a Describe can bind as CAST(NULL AS ...) with the same result type as Execute's literal.
_NULL_CASTS = {
    16: "BOOLEAN", 20: "BIGINT", 21: "SMALLINT", 23: "INT", 700: "REAL", 701: "DOUBLE", 1700: "DECIMAL",
    1082: "DATE", 1083: "TIME", 1114: "TIMESTAMP", 1184: "TIMESTAMPTZ",
}


def parameter_null(oid: int, dialect: str) -> exp.Expression:
    """A NULL standing for a parameter of type ``oid`` in a Describe, so a column that takes its
    type from the parameter is announced as the client's type, not as text or the other operand's."""
    target = _NULL_CASTS.get(oid)
    # MySQL and MariaDB cannot cast to REAL, DOUBLE or BIGINT, so a NULL stays untyped there.
    if target is None or dialect == "mysql":
        return exp.Null()
    return exp.cast(exp.Null(), target)


def parameter_literal(data: bytes | None, oid: int, binary: bool, dialect: str) -> exp.Expression:
    """A bound parameter as a SQL literal, so it is checked and run like a value typed in the query."""
    if data is None:
        return exp.Null()
    value = _decode_binary(data, oid) if binary else _decode_text(data)
    return _literal(value, oid, dialect)


def _decode_text(data: bytes) -> str:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise BadParameter("a parameter is not valid UTF-8") from None
    if "\x00" in text:
        raise BadParameter("a parameter contains a zero byte")
    return text


def _literal(value, oid: int, dialect: str) -> exp.Expression:
    if value is None:
        return exp.Null()
    if oid in ARRAYS:
        if dialect == "mysql":
            raise BadParameter("MySQL and MariaDB have no arrays; send each value as a parameter of its own")
        element = ARRAYS[oid]
        items = parse_array(value) if isinstance(value, str) else value
        return _array_literal(items, element, dialect)
    if oid == 16:
        if isinstance(value, bool):
            return exp.Boolean(this=value)
        word = str(value).strip().lower()
        if word in _TRUE or word in _FALSE:
            return exp.Boolean(this=word in _TRUE)
        raise BadParameter(f"invalid input for type boolean: {value!r}")
    if oid in (20, 21, 23, 26, 700, 701, 1700):
        text = value if isinstance(value, str) else (format(value, "f") if isinstance(value, decimal.Decimal) else repr(value))
        text = text.strip()
        if _NUMBER.fullmatch(text):
            if oid == 1700 and dialect == "duckdb":
                # Exponent notation and a leading zero plus 38 fractional
                # digits both become DOUBLE when parsed as bare SQL literals.
                number = _duck_number(text)
                fixed = format(number, "f")
                scale = max(0, -number.as_tuple().exponent)
                if scale == 38 or (not scale and number.adjusted() >= 18):
                    width = max(scale, number.adjusted() + 1)
                    return exp.cast(exp.Literal.string(fixed), f"DECIMAL({width},{scale})")
                return exp.Literal.number(fixed)
            if oid in (700, 701):
                # A bare 3.5 is a decimal in DuckDB; the client sent a float.
                return exp.cast(exp.Literal.number(text), "REAL" if oid == 700 else "DOUBLE")
            return exp.Literal.number(text)
        if oid in (700, 701, 1700) and text.lower() in ("nan", "infinity", "-infinity", "inf", "-inf"):
            return exp.cast(exp.Literal.string(text), "DOUBLE" if oid != 1700 else "DECIMAL")
        raise BadParameter(f"invalid input for type {type_name(oid)}: {text!r}")
    if oid == 17:
        raw = bytes(value if isinstance(value, (bytes, bytearray)) else _bytea_from_text(value))
        # A typed string literal where the database has one; BigQuery gets FROM_HEX, a function the rewrite knows.
        if dialect == "postgres":
            return exp.cast(exp.Literal.string("\\x" + raw.hex()), "BYTEA")
        if dialect == "duckdb":
            return exp.cast(exp.Literal.string("".join(f"\\x{byte:02X}" for byte in raw)), "BLOB")
        return exp.Unhex(this=exp.Literal.string(raw.hex()))
    if oid in _CAST_TYPES:
        text = _datetime_input(value, oid, dialect) if isinstance(value, str) else text_value(value, oid)
        if dialect == "mysql":
            return _mysql_literal(text, oid)
        target = "JSON" if oid == 3802 and dialect != "postgres" else _CAST_TYPES[oid]
        return exp.cast(exp.Literal.string(text), target)
    return exp.Literal.string(value if isinstance(value, str) else text_value(value, oid))


# The types MySQL and MariaDB can cast to, with every fraction of a second kept: a plain DATETIME
# or TIME rounds it away on MySQL and cuts it on MariaDB. MySQL has no zoned type, so a
# timestamptz is written as its UTC time, the session time zone the endpoint reports.
_MYSQL_CASTS = {1082: "DATE", 1083: "TIME(6)", 1114: "DATETIME(6)", 1184: "DATETIME(6)"}


def _mysql_literal(text: str, oid: int) -> exp.Expression:
    """A typed parameter for MySQL; one of a type MySQL lacks, such as uuid, inet or json, is sent
    as the text Postgres would read it from (MariaDB has no CAST AS JSON)."""
    target = _MYSQL_CASTS.get(oid)
    if target is None:
        return exp.Literal.string(text)
    if oid == 1184:
        try:
            moment = datetime.datetime.fromisoformat(text)
        except ValueError:
            raise BadParameter(f"MySQL and MariaDB cannot read {text!r} as a time") from None
        if moment.tzinfo is not None:
            moment = moment.astimezone(datetime.timezone.utc).replace(tzinfo=None)
        text = moment.isoformat(sep=" ")
    return exp.cast(exp.Literal.string(text), exp.DataType.build(target, dialect="mysql"))


# A date or timestamp in the forms Postgres reads, such as "2025-03-01 -08", which is how
# pgjdbc sends setDate's value: a date, its time and its zone offset.
_DATETIME_INPUT = re.compile(
    r"(\d{4,}-\d{1,2}-\d{1,2})([ T]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?)?(\s*(?:Z|[+-]\d{1,2}(?::?\d{2}){0,2}))?", re.I
)


def _datetime_input(text: str, oid: int, dialect: str) -> str:
    """The value written so DuckDB and BigQuery read it as Postgres does; other text is left as sent.

    Postgres reads a date from text with a time or zone after it, and a timestamp without
    time zone ignores the zone; DuckDB and BigQuery refuse both.
    """
    match = _DATETIME_INPUT.fullmatch(text.strip()) if oid in (1082, 1114, 1184) else None
    if match is None:
        return text
    date, time, zone = match.groups()
    if oid == 1082:
        return date
    if dialect == "duckdb" and oid == 1184 and zone is None:
        # Only PostgreSQL Session binds use the UTC zone advertised to clients.
        zone = "+00:00"
    if zone is not None and time is None:
        time = " 00:00:00"
    if oid == 1114 or zone is None:
        return date + (time or "")
    return date + time + zone.strip()


def _duck_number(text: str) -> decimal.Decimal:
    try:
        number = decimal.Decimal(text)
    except decimal.InvalidOperation:
        raise BadParameter("invalid numeric input") from None
    if number.is_zero():
        return decimal.Decimal(0)
    if not number.is_finite() or max(0, number.adjusted() + 1) + max(0, -number.as_tuple().exponent) > 38:
        raise BadParameter("numeric input exceeds DuckDB's exact decimal precision")
    return number


def _duck_numeric_array(items):
    """Give every element one exact decimal type before DuckDB combines them."""
    numbers = [_duck_number(str(v)) for v in _flatten(items) if v is not None]
    scale = max([0] + [-n.as_tuple().exponent for n in numbers])
    width = max(1, scale + max([0] + [n.adjusted() + 1 for n in numbers]))
    if width > 38:
        raise BadParameter("numeric array exceeds DuckDB's exact decimal precision")

    # Traverse in the same order as _flatten, retaining NULLs and dimensions.
    ordered = iter(numbers)

    def build(values):
        expressions = []
        for value in values:
            if isinstance(value, list):
                expressions.append(build(value))
            else:
                cell = exp.Null() if value is None else exp.Literal.string(format(next(ordered), "f"))
                expressions.append(exp.cast(cell, f"DECIMAL({width},{scale})"))
        return exp.Array(expressions=expressions)

    return build(items)


def _array_literal(items, element: int, dialect: str) -> exp.Expression:
    if element == 1700 and dialect == "duckdb" and items:
        return _duck_numeric_array(items)
    values = [
        _array_literal(item, element, dialect) if isinstance(item, list) else _literal(item, element, dialect)
        for item in items
    ]
    array = exp.Array(expressions=values)
    if values:
        return array
    sql_type = {16: "BOOLEAN", 20: "BIGINT", 21: "SMALLINT", 23: "INT", 700: "REAL", 701: "DOUBLE", 1700: "DECIMAL"}
    return exp.cast(array, exp.DataType.build(f"{sql_type.get(element, 'TEXT')}[]"))


def _bytea_from_text(text: str) -> bytes:
    if text.startswith("\\x"):
        try:
            return bytes.fromhex(text[2:])
        except ValueError:
            raise BadParameter("invalid input for type bytea") from None
    # The older escape form: backslash and three octal digits, or a doubled backslash.
    out = bytearray()
    i = 0
    while i < len(text):
        if text[i] == "\\":
            if text[i + 1 : i + 2] == "\\":
                out.append(0x5C)
                i += 2
                continue
            digits = text[i + 1 : i + 4]
            if len(digits) == 3 and all(c in "01234567" for c in digits):
                out.append(int(digits, 8))
                i += 4
                continue
            raise BadParameter("invalid input for type bytea")
        out += text[i].encode("utf-8")
        i += 1
    return bytes(out)


def parse_array(text: str):
    """The items of a PostgreSQL array literal such as {1,"a b",NULL}, as nested lists of text."""
    position = 0

    def fail():
        raise BadParameter(f"malformed array literal: {text!r}")

    def skip_space():
        nonlocal position
        while position < len(text) and text[position].isspace():
            position += 1

    def read_array():
        nonlocal position
        if position >= len(text) or text[position] != "{":
            fail()
        position += 1
        items = []
        skip_space()
        if position < len(text) and text[position] == "}":
            position += 1
            return items
        while True:
            skip_space()
            if position >= len(text):
                fail()
            if text[position] == "{":
                items.append(read_array())
            elif text[position] == '"':
                position += 1
                chars = []
                while True:
                    if position >= len(text):
                        fail()
                    c = text[position]
                    if c == "\\":
                        if position + 1 >= len(text):
                            fail()
                        chars.append(text[position + 1])
                        position += 2
                    elif c == '"':
                        position += 1
                        break
                    else:
                        chars.append(c)
                        position += 1
                items.append("".join(chars))
            else:
                start = position
                while position < len(text) and text[position] not in ",}":
                    position += 1
                word = text[start:position].strip()
                if not word:
                    fail()
                items.append(None if word.upper() == "NULL" else word)
            skip_space()
            if position >= len(text):
                fail()
            if text[position] == ",":
                position += 1
                continue
            if text[position] == "}":
                position += 1
                return items
            fail()

    text = text.strip()
    if text.startswith("["):  # explicit bounds, such as [0:1]={1,2}
        equals = text.find("=")
        if equals < 0:
            fail()
        text = text[equals + 1 :].strip()
    result = read_array()
    skip_space()
    if position != len(text):
        fail()
    return result


def _decode_binary(data: bytes, oid: int):
    try:
        if oid in ARRAYS:
            return _array_from_binary(data, ARRAYS[oid])
        if oid == 16:
            return data != b"\x00"
        if oid == 21:
            return struct.unpack(">h", data)[0]
        if oid == 23:
            return struct.unpack(">i", data)[0]
        if oid == 20:
            return struct.unpack(">q", data)[0]
        if oid == 26:
            return struct.unpack(">I", data)[0]
        if oid == 700:
            return struct.unpack(">f", data)[0]
        if oid == 701:
            return struct.unpack(">d", data)[0]
        if oid == 1700:
            return _numeric_from_binary(data)
        if oid == 17:
            return bytes(data)
        if oid in (1082, 1114, 1184):
            # Check the wire representation before constructing a finite timedelta.
            for infinity in TemporalInfinity:
                if data == binary_value(infinity, oid):
                    return infinity.value
            if oid == 1082:
                return _EPOCH_DATE + datetime.timedelta(days=struct.unpack(">i", data)[0])
            epoch = _EPOCH_UTC if oid == 1184 else _EPOCH
            return epoch + datetime.timedelta(microseconds=struct.unpack(">q", data)[0])
        if oid == 1083:
            micros = struct.unpack(">q", data)[0]
            return (datetime.datetime.min + datetime.timedelta(microseconds=micros)).time()
        if oid == 1186:
            micros, days, months = struct.unpack(">qii", data)
            if months:
                raise BadParameter("a binary interval parameter with months; send it as text")
            return datetime.timedelta(days=days, microseconds=micros)
        if oid == 2950:
            return uuid.UUID(bytes=bytes(data))
        if oid == 3802:
            if data[:1] != b"\x01":
                raise BadParameter("unknown binary jsonb version")
            return _decode_text(data[1:])
        if oid in (0, TEXT, 19, 1042, 1043, 114, 18, 705):
            return _decode_text(data)
    except (struct.error, ValueError, OverflowError):
        raise BadParameter(f"invalid binary input for type {type_name(oid)}") from None
    raise BadParameter(f"binary parameters of type {type_name(oid)} are not supported; send it as text")


def _numeric_from_binary(data: bytes) -> decimal.Decimal:
    count, weight, sign, scale = struct.unpack(">hhHh", data[:8])
    if sign == _NUMERIC_NAN:
        return decimal.Decimal("NaN")
    if sign in (_NUMERIC_PINF, _NUMERIC_NINF):
        return decimal.Decimal("Infinity" if sign == _NUMERIC_PINF else "-Infinity")
    if count < 0 or scale < 0 or sign not in (_NUMERIC_POS, _NUMERIC_NEG) or len(data) != 8 + 2 * count:
        raise BadParameter("invalid binary numeric")
    groups = struct.unpack(f">{count}H", data[8:])
    if any(group >= 10000 for group in groups):
        raise BadParameter("invalid binary numeric digit")
    # Build the coefficient directly. Decimal addition and quantize depend
    # on the caller's precision and can round or reject valid wire values.
    digits = "".join(f"{group:04d}" for group in groups)
    padding = 4 * (weight + 1 - count) + scale
    if padding < 0:
        if digits[padding:].strip("0"):
            raise BadParameter("invalid binary numeric scale")
        digits = digits[:padding]
    else:
        digits += "0" * padding
    return decimal.Decimal((int(sign == _NUMERIC_NEG), tuple(map(int, digits or "0")), -scale))


def _array_from_binary(data: bytes, expected: int):
    dims, _, element = struct.unpack(">iiI", data[:12])
    if element != expected or not 0 <= dims <= 6:
        raise BadParameter("invalid binary array header")
    position = 12
    sizes = []
    for _ in range(dims):
        size, _lower = struct.unpack(">ii", data[position : position + 8])
        if size < 0:
            raise BadParameter("invalid binary array dimension")
        sizes.append(size)
        position += 8
    items = []
    total = 1
    for size in sizes:
        total *= size
    for _ in range(total if dims else 0):
        (length,) = struct.unpack(">i", data[position : position + 4])
        position += 4
        if length < -1 or length > len(data) - position:
            raise BadParameter("invalid binary array element length")
        if length == -1:
            items.append(None)
        else:
            items.append(_decode_binary(data[position : position + length], element))
            position += length
    if position != len(data):
        raise BadParameter("invalid binary array length")
    if not items:
        return []
    for size in reversed(sizes[1:]):
        items = [items[i : i + size] for i in range(0, len(items), size)]
    return items
