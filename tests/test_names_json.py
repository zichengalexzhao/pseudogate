"""Reported names-only JSON exposure: agent replies protect named fields without flattening the cell."""

from __future__ import annotations

import json
import os
from decimal import Decimal

import duckdb
import pytest
from conftest import POSTGRES_DSN, READER_ROLE, TEST_KEY, TOP_CUSTOMER, expected_token, table_rows
from test_mcp_server import connect, text_of

from pseudogate.cli import _close, build_gateway, parse_args
from pseudogate.groups import Rule


@pytest.fixture(params=["duckdb", "postgres"])
def order_document(tmp_path, request, monkeypatch):
    email = TOP_CUSTOMER["email"]
    document = {
        "shipment": {
            "recipients": [{"first_name": "Kenji", "email": email}, None],
            "packages": [2, {"gift_wrap": True, "color": "blue"}],
        },
    }
    payload = json.dumps(document)
    serialized = '{"first_name":"Meg"}'
    public = '{"color":"blue","first_name":"Meg"}'
    precision = '{"rate":0.12345678901234567890123456789,"package_count":9007199254740993}'
    if request.param == "duckdb":
        path = tmp_path / "shipments.duckdb"
        with duckdb.connect(str(path)) as con:
            con.execute("CREATE TABLE shipments (email VARCHAR, details JSON, sealed JSON, note VARCHAR, rate JSON)")
            con.execute("INSERT INTO shipments VALUES (?, ?, ?, ?, ?)", [email, payload, payload, serialized, precision])
            con.execute("CREATE TABLE palette (details JSON)")
            con.execute("INSERT INTO palette VALUES (?)", [public])
        yield ["--duckdb", str(path)], json.loads
    else:
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import conninfo_to_dict, make_conninfo

        source = conninfo_to_dict(request.getfixturevalue("postgres_demo"))
        monkeypatch.setenv("PGPASSWORD", source.pop("password"))
        with psycopg.connect(POSTGRES_DSN, autocommit=True) as con:
            con.execute("CREATE TABLE shipments (email VARCHAR, details JSONB, sealed JSONB, note VARCHAR, rate JSONB)")
            con.execute("CREATE TABLE palette (details JSONB)")
            try:
                con.execute("INSERT INTO shipments VALUES (%s, %s, %s, %s, %s)", [email, payload, payload, serialized, precision])
                con.execute("INSERT INTO palette VALUES (%s)", [public])
                con.execute(sql.SQL("GRANT SELECT ON shipments, palette TO {}").format(sql.Identifier(READER_ROLE)))
                yield ["--postgres", make_conninfo(**source), "--schema", "public"], json.loads
            finally:
                con.execute("DROP TABLE shipments, palette")


def names_config(tmp_path):
    config = tmp_path / "pseudogate.yaml"
    config.write_text(
        "detect: names\nvalue_hints: false\npersonal:\n  shipments.sealed: METADATA\npublic:\n  - palette.details\n",
        encoding="utf-8",
    )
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


def test_names_only_cleans_the_kept_document_after_removing_group_counts(tmp_path, order_document, monkeypatch):
    # The group-size plan removes counts before cleaning. Two recipients share the fixture's
    # shipment document; the separate gift parcel has only one recipient.
    args, read_document = order_document
    if args[0] == "--duckdb":
        db = duckdb.connect(args[1])
        bind = "?"
    else:
        import psycopg

        db = psycopg.connect(POSTGRES_DSN, autocommit=True)
        bind = "%s"
    with db:
        db.execute(f"INSERT INTO shipments (email, details) SELECT {bind}, details FROM shipments", ["reader@example.org"])
        db.execute(f"INSERT INTO shipments (email, details) VALUES ({bind}, {bind})", [
            "gift@example.org", '{"shipment":{"gift_wrap":true}}',
        ])

    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    gateway = build_gateway(parse_args([
        *args, "--config", str(names_config(tmp_path)), "--detected-file", str(tmp_path / "detected.yaml"),
    ]))
    try:
        table = gateway.catalog.find("shipments").display_name
        gateway.groups_only = {table: Rule("email", 2)}
        result = gateway.query("SELECT details, count(*) AS parcels FROM shipments GROUP BY details", "query")
    finally:
        _close(gateway)

    assert result.columns == ["details", "parcels"]
    assert result.hidden_groups == 1
    [(document, parcels)] = result.rows
    assert parcels == 2
    assert read_document(document) == {
        "shipment": {
            "recipients": [{"first_name": expected_token("PERSON", "Kenji"),
                            "email": expected_token("EMAIL", TOP_CUSTOMER["email"])}, None],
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
        updated = gateway.run_query("SELECT revised_details FROM shipments")
    finally:
        _close(gateway)
    assert TOP_CUSTOMER["email"] not in updated
    assert table_rows(updated) == original


def _open_names(tmp_path, order_document, monkeypatch):
    args, _ = order_document
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    return build_gateway(parse_args([*args, "--config", str(names_config(tmp_path))]))


def test_names_only_discovery_keeps_serialized_text_as_stored(tmp_path, order_document, monkeypatch):
    gateway = _open_names(tmp_path, order_document, monkeypatch)
    try:
        sample = gateway.describe_table("shipments").split("Sample rows", 1)[1]
    finally:
        _close(gateway)
    [row] = table_rows(sample)
    assert row[3] == '{"first_name":"Meg"}'
    assert expected_token("PERSON", "Kenji") in row[1]


def test_names_only_resolves_joined_columns_before_checking_json_functions(tmp_path, order_document):
    args, _ = order_document
    star = ('SELECT "P".*, p.details FROM shipments p CROSS JOIN palette "P"' if args[0] == "--postgres"
            else "SELECT p.*, s.details FROM palette p CROSS JOIN shipments s")
    public, joined, protected = names_session(
        tmp_path, args,
        "SELECT p.details->>'color', s.details FROM palette p CROSS JOIN shipments s",
        star,
        "WITH parcels AS (SELECT details AS info FROM shipments) "
        "SELECT d.info->>'shipment' FROM (SELECT * FROM parcels) d",
    )
    assert not public.is_error, text_of(public)
    assert table_rows(text_of(public))[0][0] == "blue"
    assert not joined.is_error, text_of(joined)
    [[palette, shipment]] = table_rows(text_of(joined))
    assert "Meg" in palette and expected_token("PERSON", "Kenji") in shipment
    assert protected.is_error and "pseudogate cleans" in text_of(protected)


def test_names_only_tracks_set_arm_positions_through_stars(tmp_path, order_document):
    args, _ = order_document
    [combined] = names_session(
        tmp_path, args,
        "WITH parcels AS (SELECT note, details FROM shipments) "
        "SELECT * FROM parcels UNION ALL SELECT * FROM (SELECT note AS memo, details AS info FROM shipments) d",
    )
    assert not combined.is_error, text_of(combined)
    rows = table_rows(text_of(combined))
    assert len(rows) == 2
    for note, details in rows:
        assert note == '{"first_name":"Meg"}'
        assert expected_token("PERSON", "Kenji") in details


def test_names_only_retains_exact_json_numbers(tmp_path, order_document):
    args, _ = order_document
    [reply] = names_session(tmp_path, args, "SELECT rate FROM shipments")
    assert not reply.is_error, text_of(reply)
    [[rate]] = table_rows(text_of(reply))
    assert json.loads(rate, parse_float=Decimal) == {
        "rate": Decimal("0.12345678901234567890123456789"), "package_count": 9007199254740993,
    }


def test_names_only_withholds_an_unreadable_native_document(tmp_path, monkeypatch):
    path = tmp_path / "shipments.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE shipments (details JSON)")
        con.execute("INSERT INTO shipments VALUES (?)", ['{"first_name":"Mei",}'])
    gateway = _open_names(tmp_path, (["--duckdb", str(path)], json.loads), monkeypatch)
    try:
        [[details]] = table_rows(gateway.run_query("SELECT details FROM shipments"))
    finally:
        _close(gateway)
    assert "withheld" in details and "Mei" not in details


@pytest.mark.parametrize("order_document", ["postgres"], indirect=True)
def test_names_only_prepared_paging_is_text_but_the_cleaned_document_keeps_its_type(tmp_path, order_document, monkeypatch):
    from test_pg_endpoint import described_types, serve

    gateway = _open_names(tmp_path, order_document, monkeypatch)
    served = serve(gateway)
    whole = "SELECT details FROM shipments"
    page = "SELECT substr(details, 2, 16) AS page, substr(details, 2, 999) AS remainder FROM shipments"
    name = expected_token("PERSON", "Kenji")
    try:
        assert described_types(served, whole) == [("details", 3802)]
        assert described_types(served, page) == [("page", 25), ("remainder", 25)]
        with served.connect() as conn:
            cursor = conn.cursor(binary=True)
            cursor.execute(page, prepare=True)
            first, rest = cursor.fetchone()
            assert first.startswith('"shipment": {') and len(first) == 16
            assert json.loads("{" + rest)["shipment"]["recipients"][0]["first_name"] == name
            cursor.execute(whole, prepare=True)
            [details] = cursor.fetchone()
            assert details["shipment"]["recipients"][0]["first_name"] == name
    finally:
        served.server.close()
        _close(gateway)


@pytest.mark.parametrize("projection, cleaned", [("delivery_details", {0}), ("* EXCEPT (delivery_details)", set())])
def test_names_only_preserves_bigquery_load_time_filter(projection, cleaned):
    from sqlglot import exp, parse_one
    from test_bigquery import load_time_backend

    from pseudogate.catalog import Column
    from pseudogate.detect import detect_columns
    from pseudogate.rewrite import rewrite

    catalog = load_time_backend().load_catalog([])
    loads = next(table for table in catalog.tables if table.name == "loads")
    loads.columns.append(Column("delivery_details", "JSON"))
    detect_columns(catalog.tables, [], "names", False)
    query = rewrite(f"SELECT {projection} FROM loads WHERE _PARTITIONDATE = '2026-01-02'", catalog, max_rows=10)
    sent = parse_one(query.sql, read="bigquery")
    predicate = sent.args["where"].this
    partition = sent.args["from_"].this.this.expressions[-1]
    assert isinstance(predicate, exp.EQ) and predicate.left.name == partition.alias == "pseudogate_partitiondate"
    assert partition.this.name == "_PARTITIONDATE"
    assert query.json_key_columns == cleaned


@pytest.mark.parametrize("order_document", ["duckdb"], indirect=True)
def test_names_only_can_exclude_a_document_from_a_star(tmp_path, order_document):
    args, _ = order_document
    [reply] = names_session(tmp_path, args, "SELECT * EXCLUDE (details, rate) FROM shipments")
    assert not reply.is_error, text_of(reply)
    [[email, sealed, note]] = table_rows(text_of(reply))
    assert email == expected_token("EMAIL", TOP_CUSTOMER["email"])
    assert sealed.startswith("METADATA_") and note == '{"first_name":"Meg"}'


@pytest.mark.parametrize("order_document", ["postgres"], indirect=True)
def test_names_only_leaves_unprotected_postgres_json_arrays_as_stored(tmp_path, order_document, monkeypatch):
    import psycopg
    from psycopg.types.json import Json, Jsonb

    with psycopg.connect(POSTGRES_DSN, autocommit=True) as con:
        con.execute("ALTER TABLE shipments ADD COLUMN arrival_windows JSON[], ADD COLUMN box_labels JSONB[]")
        con.execute("UPDATE shipments SET arrival_windows = %s, box_labels = %s",
                    ([Json({"day": "Friday"}), None], [Jsonb({"color": "blue"})]))
    gateway = _open_names(tmp_path, order_document, monkeypatch)
    try:
        [(windows, labels, document)] = gateway.query(
            "SELECT arrival_windows, box_labels, details FROM shipments", "run_query").rows
    finally:
        _close(gateway)
    assert windows == [{"day": "Friday"}, None] and labels == [{"color": "blue"}]
    assert json.loads(document)["shipment"]["recipients"][0]["first_name"] == expected_token("PERSON", "Kenji")
