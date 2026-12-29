"""PostgreSQL bound parameters, before the query reaches the database."""

import struct

import pytest

from pseudogate.pgtypes import BadParameter, parameter_literal


@pytest.mark.parametrize(
    "oid, payload, text",
    [
        (1082, bytes.fromhex("80000000"), b"-infinity"),
        (1082, bytes.fromhex("7fffffff"), b"infinity"),
        (1114, bytes.fromhex("8000000000000000"), b"-infinity"),
        (1114, bytes.fromhex("7fffffffffffffff"), b"infinity"),
        (1082, struct.pack(">i", -1), b"1999-12-31"),
        (1114, struct.pack(">q", 1), b"2000-01-01 00:00:00.000001"),
    ],
)
def test_binary_date_and_timestamp_bind_like_typed_text(oid, payload, text):
    literal = parameter_literal(payload, oid, binary=True, dialect="duckdb")
    assert literal == parameter_literal(text, oid, binary=False, dialect="duckdb")


@pytest.mark.parametrize("oid, width", [(1082, 4), (1114, 8)])
def test_binary_date_and_timestamp_null_and_wrong_length(oid, width):
    assert parameter_literal(None, oid, binary=True, dialect="duckdb").sql() == "NULL"
    for length in (width - 1, width + 1):
        with pytest.raises(BadParameter, match="invalid binary input"):
            parameter_literal(bytes(length), oid, binary=True, dialect="duckdb")
