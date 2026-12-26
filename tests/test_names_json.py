"""Reported names-only JSON exposure: agent replies protect named fields without flattening the cell."""

from __future__ import annotations

import ast
import json
import os

import duckdb
import pytest
from conftest import POSTGRES_DSN, READER_ROLE, TEST_KEY, TOP_CUSTOMER, expected_token, table_rows
from test_mcp_server import connect, text_of

from pseudogate.cli import _close, build_gateway, parse_args


@pytest.fixture(params=["duckdb", "postgres"])
def order_document(tmp_path, request, monkeypatch):
    email = TOP_CUSTOMER["email"]
    document = {
        "shipment": {
            "recipients": [{"first_name": "Kenji", "email": email}, None],
            "packages": [2, {"gift_wrap": True, "color": "blue"}],
        },
    }
    if request.param == "duckdb":
        payload = json.dumps(document)
        path = tmp_path / "shipments.duckdb"
        with duckdb.connect(str(path)) as con:
            con.execute("CREATE TABLE shipments (email VARCHAR, details JSON, sealed JSON)")
            con.execute("INSERT INTO shipments VALUES (?, ?, ?)", [email, payload, payload])
        yield ["--duckdb", str(path)], json.loads
    else:
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import conninfo_to_dict, make_conninfo
        from psycopg.types.json import Jsonb

        source = conninfo_to_dict(request.getfixturevalue("postgres_demo"))
        monkeypatch.setenv("PGPASSWORD", source.pop("password"))
        with psycopg.connect(POSTGRES_DSN, autocommit=True) as con:
            con.execute("CREATE TABLE shipments (email VARCHAR, details JSONB, sealed JSONB)")
            try:
                con.execute("INSERT INTO shipments VALUES (%s, %s, %s)", [email, Jsonb(document), Jsonb(document)])
                con.execute(sql.SQL("GRANT SELECT ON shipments TO {}").format(sql.Identifier(READER_ROLE)))
                yield ["--postgres", make_conninfo(**source), "--schema", "public"], ast.literal_eval
            finally:
                con.execute("DROP TABLE shipments")


def names_config(tmp_path):
    config = tmp_path / "pseudogate.yaml"
    config.write_text("detect: names\nvalue_hints: false\npersonal:\n  shipments.sealed: METADATA\n", encoding="utf-8")
    return config


def names_session(tmp_path, args, *queries):
    env = {"PSEUDOGATE_TOKEN_KEY": TEST_KEY, "HOME": str(tmp_path)}
    if args[0] == "--postgres":
        env["PGPASSWORD"] = os.environ["PGPASSWORD"]
    return connect(
        tmp_path / "server.log",
        [*args, "--config", str(names_config(tmp_path))],
        [("run_query", {"sql": query}) for query in queries],
        env=env,
    ).results


def test_names_only_keeps_the_document_shape_with_matching_values_tokenized(tmp_path, order_document):
    args, read_document = order_document
    stored, repeat = names_session(tmp_path, args, "SELECT details, email FROM shipments", "SELECT details FROM shipments")
    assert not stored.is_error and not repeat.is_error, (text_of(stored), text_of(repeat))
    email = TOP_CUSTOMER["email"]
    assert email not in text_of(stored)
    document, email_column = table_rows(text_of(stored))[0]
    email_token = expected_token("EMAIL", email)
    assert email_column == email_token
    assert read_document(document) == read_document(table_rows(text_of(repeat))[0][0]) == {
        "shipment": {
            "recipients": [{"first_name": expected_token("PERSON", "Kenji"), "email": email_token}, None],
            "packages": [2, {"gift_wrap": True, "color": "blue"}],
        },
    }


def test_names_only_refuses_sql_extraction_and_keeps_whole_column_label(tmp_path, order_document):
    args, _ = order_document
    extract = "->'shipment'->'recipients'->0->>'email'" if args[0] == "--postgres" else "->>'$.shipment.recipients[0].email'"
    nested, sealed, labelled = names_session(
        tmp_path, args, f"SELECT details{extract} FROM shipments", "SELECT sealed FROM shipments",
        f"SELECT sealed{extract} FROM shipments",
    )
    assert nested.is_error, text_of(nested)
    assert "pseudogate cleans" in text_of(nested)
    assert not sealed.is_error, text_of(sealed)
    [[token]] = table_rows(text_of(sealed))
    assert token.startswith("METADATA_") and len(token) == len("METADATA_") + 16
    assert labelled.is_error and "sealed comes back as a token (METADATA_...)" in text_of(labelled)


@pytest.mark.parametrize("order_document", ["postgres"], indirect=True)
def test_names_only_protects_jsonb_added_after_startup(tmp_path, order_document, monkeypatch):
    import psycopg

    args, _ = order_document
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    gateway = build_gateway(parse_args([*args, "--config", str(names_config(tmp_path))]))
    try:
        original = table_rows(gateway.run_query("SELECT details FROM shipments"))
        with psycopg.connect(POSTGRES_DSN, autocommit=True) as con:
            con.execute("ALTER TABLE shipments ADD COLUMN revised_details JSONB")
            con.execute("UPDATE shipments SET revised_details = details")
        gateway.refresh.reload()
        updated = gateway.run_query("SELECT revised_details FROM shipments")
    finally:
        _close(gateway)
    assert TOP_CUSTOMER["email"] not in updated
    assert table_rows(updated) == original
