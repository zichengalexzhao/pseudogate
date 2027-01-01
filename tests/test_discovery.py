"""Coverage of the value-free connection catalog and its continuation protocol."""
import json

import anyio
import pytest
from mcp import Client

from pseudogate import discovery, phi
from pseudogate.catalog import Catalog, Column, Table
from pseudogate.config import load_settings
from pseudogate.editor import EditorGateway
from pseudogate.gateway import Gateway, GatewayError
from pseudogate.server import _startup_catalog, build_server
from pseudogate.tokens import TokenKey


def make(*tables, **options):
    return Gateway(None, Catalog("duckdb", list(tables), ["main"]), TokenKey(b"k" * 32), **options)


def first(gateway):
    return json.loads(gateway.schema(catalog=True))


def test_connection_has_all_authorized_facts_before_any_tool_call(monkeypatch):
    gateway = make(
        Table("main", "doctors", [Column("id", "INT", primary=True), Column("name", "VARCHAR", kind="PERSON")]),
        Table("main", "claims", [
            Column("doctor_id", "INT", references=("main", "doctors", "id")),
            Column("amount", "DECIMAL(12,2)", description="private note"),
            Column("contact", "VARCHAR", kind="PHONE"),
            Column("secret", "VARCHAR", hidden="name"),
        ], description="owner comment"),
        Table("main", "unrelated", [Column("flag", "ENUM('private value', 'other')")]),
    )
    monkeypatch.setattr(gateway, "_hints", lambda *args: pytest.fail("read hints"))
    server = build_server(gateway)
    assert "Skip repeat schema and list_tables calls" in server.instructions
    assert "name both keys and flag any inferred link" in server.instructions
    assert "owner comment" not in server.instructions and "private note" not in server.instructions
    assert "private value" not in server.instructions and "secret" not in server.instructions
    data = first(gateway)
    assert data["complete"] and data["next"] is None
    assert [t[2] for t in data["index"]] == ["claims", "doctors", "unrelated"]
    assert data["fields"] == 6 and data["tables"] == 3
    assert data["columns"] == [
        [0, "doctor_id", "INT", "stored", False, [1, "id"]],
        [0, "amount", "DECIMAL(12,2)", "stored"],
        [0, "contact", "VARCHAR", "token:PHONE"],
        [1, "id", "INT", "stored", True],
        [1, "name", "VARCHAR", "token:PERSON"],
        [2, "flag", "ENUM", "stored"],
    ]

    async def run():
        async with Client(server) as client:
            assert gateway.schema(catalog=True) in client.instructions
            assert len((await client.list_tools()).tools) == 4
            reply = await client.call_tool("schema", {"catalog": True})
            assert json.loads(reply.content[0].text) == data
            assert EditorGateway(gateway).schema(catalog=True)["text"] == reply.content[0].text
    anyio.run(run)


def test_pages_are_exhaustive_stable_and_scoped(monkeypatch):
    monkeypatch.setattr(discovery, "PAGE_CHARS", 220)
    tables = [Table("main", f"t{i}", [Column(f"f{j}", "INT") for j in range(25)]) for i in range(35)]
    gateway = make(*reversed(tables))
    data = first(gateway)
    assert not data["complete"] and data["fields"] == 875 and data["tables"] == 35
    assert "t0" in build_server(gateway).instructions and '"complete":false' in build_server(gateway).instructions
    assert "Skip repeat" not in build_server(gateway).instructions
    assert "Follow next with offset and version" in build_server(gateway).instructions
    version = data["version"]
    assert json.loads(gateway.schema(catalog=True, version=version))["unchanged"]
    assert first(make(*tables))["version"] != version
    assert json.loads(discovery.page(gateway, scope="second"))["version"] != version
    index, columns = [], []
    while True:
        index.extend(data["index"])
        columns.extend(data["columns"])
        if data["next"] is None:
            break
        data = json.loads(gateway.schema(catalog=True, version=version, offset=data["next"]))
    assert len(index) == 35 and len(columns) == 875
    names = {i: name for i, _, name, *_ in index}
    assert {(names[i], field) for i, field, *_ in columns} == {
        (t.name, c.name) for t in tables for c in t.columns
    }
    tables[0].columns[1].hidden = "name"
    with pytest.raises(GatewayError, match="restart"):
        gateway.schema(catalog=True, version=version, offset=1)
    assert first(gateway)["fields"] == 874
    assert not json.loads(gateway.schema(catalog=True, version=version)).get("unchanged")
    assert not EditorGateway(gateway).schema(catalog=True, offset=1)["ok"]
    assert not EditorGateway(gateway).schema(catalog=True, search="doctor")["ok"]


def test_exact_owner_metadata_cannot_enable_selection_or_expose_other_names(tmp_path):
    path = tmp_path / "settings.yaml"
    path.write_text("catalog_metadata: [[main, protected, note]]")
    permitted = load_settings(path).catalog_metadata
    table = Table("main", "protected", [Column("note", "VARCHAR", hidden="name"),
                                        Column("private", "VARCHAR", hidden="name")])
    source = Table("main", "orders", [Column("id", "INT", primary=True, references=("main","protected","private")),
                                      Column("another", "INT", primary=True, change=phi.REMOVED)])
    assert first(make(table))["tables"] == 0
    gateway = make(table, source, catalog_metadata=permitted)
    data = first(gateway)
    assert data["index"][1][-1] == "metadata-only"
    assert data["columns"] == [[0, "id", "INT", "stored"], [1, "note", "VARCHAR", "metadata-only"]]
    assert EditorGateway(gateway).run_query("SELECT note FROM protected")["reason"] == "hidden-column"
    assert table.columns[0].hidden == "name"
    assert "private" not in json.dumps(data)
    for invalid in ("true", "[[main, protected, '*']]", "[protected.note]", "[[x, y, 123]]"):
        path.write_text("catalog_metadata: " + invalid)
        with pytest.raises(ValueError):
            load_settings(path)


def test_protection_change_hidden_keys_and_no_discovery_for_unknown_access():
    col = Column("id", "INT", change=phi.FAKE)
    table = Table("main", "events", [col, Column("when", "DATE", change=phi.YEAR),
                                      Column("body", "VARCHAR", change=phi.CLEAN),
                                      Column("suppressed", "VARCHAR", change=phi.WITHHELD)])
    gateway = make(table, phi=object())
    data = first(gateway)
    assert [r[3] for r in data["columns"]] == ["stand-in", "year", "clean"]
    col.change = phi.REMOVED
    assert first(gateway)["version"] != data["version"]
    assert "events" not in _startup_catalog(gateway, http=True)
    assert "schema(catalog=true)" in _startup_catalog(gateway, http=True)


def test_dotted_names_and_free_form_identifiers_use_data_channel():
    gateway = make(Table("main", "a.b", [Column("arbitrary\ntext", "INT")]),
                   Table("main.a", "b", [Column("id", "INT")]))
    assert "arbitrary" not in build_server(gateway).instructions
    assert "schema(catalog=true)" in build_server(gateway).instructions
    assert first(gateway)["index"] == [[0,"main","a.b",1,"select"], [1,"main.a","b",1,"select"]]
    assert first(gateway)["columns"][0][1] == "arbitrary\ntext"


def test_host_loads_connection_snapshot_recovers_clipping_and_revalidates(monkeypatch):
    gateway = make(Table("main", "claims", [Column("id", "INT"), Column("person", "VARCHAR", kind="PERSON")]))
    server = build_server(gateway)

    async def run():
        async with Client(server) as client:
            class Host:
                instructions = client.instructions
                requests = []

                async def call_tool(self, name, args):
                    self.requests.append(args)
                    return await client.call_tool(name, args)

            host = Host()
            initial = await discovery.load_catalog(host)
            assert not host.requests and initial["fields"] == 2
            host.instructions = host.instructions[:512]
            assert await discovery.load_catalog(host) == initial
            assert host.requests == [{"catalog": True}]
            assert await discovery.load_catalog(host, cached=initial) == initial
            assert host.requests[-1]["version"] == initial["version"]
            gateway.catalog.tables[0].columns[1].hidden = "name"
            refreshed = await discovery.load_catalog(host, cached=initial)
            assert refreshed["fields"] == 1 and "person" not in json.dumps(refreshed)
            monkeypatch.setattr(discovery, "PAGE_CHARS", 20)
            combined = await discovery.load_catalog(host)
            assert combined["complete"] and combined["fields"] == 1 and combined["next"] is None
            assert host.requests[-1]["offset"] == 1

    anyio.run(run)


def test_pending_protection_is_explicit_without_losing_known_tokens():
    class Scan:
        pending = True

        def waiting(self):
            return {"main.clients"} if self.pending else set()

    scan = Scan()
    col = Column("note", "VARCHAR")
    gateway = make(Table("main", "clients", [Column("phone", "VARCHAR", kind="PHONE"), col,
                                              Column("id", "INTEGER")]), scan=scan, column_cleaner=object())
    before = first(gateway)
    assert before["checking"]
    assert before["protection"]["text"] == "pending" and before["protection"]["pending"] == 1
    assert [r[3] for r in before["columns"]] == ["token:PHONE", "checking", "stored"]
    col.clean_text = True
    scan.pending = False
    after = first(gateway)
    assert not after["checking"] and before["version"] != after["version"]
    assert after["columns"][1][-1] == "cleaned"


def test_parts_partition_columns_and_empty_catalog():
    empty = first(make())
    assert empty["complete"] and empty["tables"] == empty["fields"] == 0
    table = Table("main", "logs", [Column("dob", "DATE", kind="DATE", part="year")],
                  pseudo_columns=("_PARTITIONDATE", "_PARTITIONTIME"))
    data = first(make(table))
    assert [c[1:] for c in data["columns"]] == [
        ["dob", "DATE", "token:DATE"], ["dob_year", "INTEGER", "year"],
        ["_PARTITIONDATE", "DATE", "partition"], ["_PARTITIONTIME", "TIMESTAMP", "partition"],
    ]


@pytest.mark.parametrize("tables,width", [(1, 1500), (500, 4)])
def test_wide_and_large_catalogs_without_declared_keys(tables, width):
    gateway = make(*(Table("main", f"t{i}", [Column(f"f{j}", "INT") for j in range(width)])
                     for i in range(tables)))

    async def verify():
        async with Client(build_server(gateway)) as client:
            assert not first(gateway)["complete"]
            loaded = await discovery.load_catalog(client)
            assert loaded["complete"]
            assert {tab[2] for tab in loaded["index"]} == {f"t{i}" for i in range(tables)}
            assert loaded["columns"] == [[i, f"f{j}", "INT", "stored"]
                                         for i in range(tables) for j in range(width)]

    anyio.run(verify)


def test_host_sends_only_resolved_modes_within_one_scope():
    gateway = make(Table("main", "t", [Column("id", "INT"), Column("note", "VARCHAR")]))
    current = first(gateway)
    previous = json.loads(json.dumps(current))
    previous["columns"][1][3] = "checking"
    previous.update(version="old", checking=True)
    assert discovery.catalog_update(previous, current)["modes"] == [[1, "stored"]]
    replacement = json.loads(discovery.page(gateway, scope="other"))
    assert discovery.catalog_update(previous, replacement) == {"replace": replacement}
    gateway.catalog.tables[0].columns[1].hidden = "name"
    restricted = first(gateway)
    assert discovery.catalog_update(previous, restricted) == {"replace": restricted}


def test_host_restarts_if_access_changes_after_initial_page(monkeypatch):
    monkeypatch.setattr(discovery, "PAGE_CHARS", 16)
    table = Table("main", "claims", [Column("id", "INT"), Column("note", "VARCHAR")])
    server = build_server(make(table))
    table.columns[1].hidden = "name"

    async def run():
        async with Client(server) as client:
            assert (await discovery.load_catalog(client))["columns"] == [[0, "id", "INT", "stored"]]

    anyio.run(run)


@pytest.mark.parametrize(("dialect", "native"), [
    ("bigquery", "STRING"), ("postgres", "text"), ("mysql", "varchar"), ("duckdb", "VARCHAR"),
])
def test_domain_catalog_tracks_native_type_and_owner_threshold(dialect, native):
    email = Column("email", native, kind="EMAIL")
    table = Table("shop", "customers", [email])
    gateway = Gateway(None, Catalog(dialect, [table], ["shop"]), TokenKey(b"k" * 32))
    assert first(gateway)["fields"] == 1
    email.part = "domain"
    enabled = first(gateway)
    assert enabled["columns"] == [[0, "email", native, "token:EMAIL"], [0, "email_domain", native, "domain"]]
    email.part_min_rows += 1
    assert first(gateway)["version"] != enabled["version"]
    email.kind = None
    assert first(gateway)["fields"] == 1


def test_protection_report_tracks_only_authorized_fields_and_policy():
    code = Column("code", "TEXT", kind="EMAIL", labelled="config")
    cols = [code, Column("phone", "TEXT", detected="name", kind="PHONE"),
            Column("amount", "INT", labelled="public"), Column("omit_me", "TEXT", hidden="name"),
            Column("restricted", "INT", change=phi.WITHHELD)]
    gateway = make(Table("main", "demo", cols), strict=True,
                   catalog_metadata=frozenset({("main", "demo", "restricted")}))
    start = first(gateway)
    report = json.loads(gateway.schema(protection=True))
    assert "omit_me" not in json.dumps(report) and "restricted" not in json.dumps(report)
    assert report["fields"] == 4 and report["stored_selectable"] == 1
    assert report["access"] == {"select": 3, "metadata-only": 1}
    assert report["unclassified_withheld"] == 1 and report["next"]
    summary = report["protection"]
    assert summary == start["protection"] and report["version"] == start["version"]
    assert summary["mode"] == "strict" and summary["independent_output_inspection"] == "inactive"
    assert summary["automatic"] == summary["explicit"] == summary["public"] == 1
    assert json.loads(gateway.schema(protection=True, scope="different"))["version"] != report["version"]
    code.labelled, code.detected = "", "values"
    assert first(gateway)["version"] != start["version"]
    assert first(gateway)["protection"]["automatic"] == 2
    with pytest.raises(GatewayError):
        gateway.schema(protection=True, catalog=True)

    async def check():
        async with Client(build_server(gateway)) as client:
            reply = await client.call_tool("schema", {"protection": True})
            assert json.loads(reply.content[0].text)["protection"] == first(gateway)["protection"]
    anyio.run(check)


@pytest.mark.parametrize("source", ["cli", "config", "phi"])
def test_report_global_request_and_effective_text_policy(tmp_path, monkeypatch, source):
    import duckdb
    from pseudogate import cli, phitext

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PSEUDOGATE_SOURCE", raising=False)
    monkeypatch.setattr(phitext, "available", lambda: False)

    class Model:
        finds_names = True

    monkeypatch.setattr(cli, "Detector", Model)
    with duckdb.connect("local.duckdb") as db:
        db.execute("CREATE TABLE docs(note VARCHAR, flag BOOLEAN)")
    config = 'detect: "off"\nrefresh_minutes: 0\n'
    if source == "config":
        config += "clean_free_text: true\n"
    if source == "phi":
        config += "phi: safe_harbor\n"
    (tmp_path / "rules.yaml").write_text(config)
    args = ["--duckdb", "local.duckdb", "--config", "rules.yaml"]
    if source != "config":
        args.append("--clean-free-text")
    gateway = cli.build_gateway(cli.parse_args(args), value_hints=False)
    try:
        report = json.loads(gateway.schema(protection=True))
        assert report["free_text_configured"] is True
        if source == "phi":
            assert report["global_cleaning"] == "ignored-phi"
            assert report["text_detector"] == "none" and report["cleaned_fields"] == 0
            assert report["protection"]["text"] == "unavailable"
            assert report["unclassified_withheld"] == 0  # Hidden metadata excluded.
        else:
            assert report["global_cleaning"] == "enabled"
            assert report["text_detector"] == "model" and report["cleaned_fields"] == 1
            assert report["protection"]["text"] == "active"
    finally:
        cli._close(gateway, drain_workers=True)


def test_loaded_finder_is_not_coverage():
    class Patterns:
        finds_names = False

    col = Column("note", "VARCHAR")
    gateway = make(Table("main", "docs", [col]), column_cleaner=Patterns())
    report = json.loads(gateway.schema(protection=True))
    assert report["text_detector"] == "patterns" and report["cleaned_fields"] == 0
    assert report["protection"]["text"] == "inactive"
    col.clean_text = True
    active = json.loads(gateway.schema(protection=True))
    assert active["cleaned_fields"] == 1 and active["version"] != report["version"]
    assert active["protection"]["text"] == "column-dependent"
    col.change = phi.CLEAN
    gateway = make(Table("main", "docs", [col]), phi=object(), phi_cleaner=object())
    report = json.loads(gateway.schema(protection=True))
    assert report["text_detector"] == "phi-model" and report["cleaned_fields"] == 1


def test_names_only_json_cleaning_and_empty_global_scope():
    col = Column("payload", "JSON", clean_text=True, detected="json-keys")
    gateway = make(Table("main", "logs", [col]), detection="names")
    report = json.loads(gateway.schema(protection=True))
    assert report["text_detector"] == "patterns" and report["cleaned_fields"] == 1
    assert report["global_cleaning"] == "off"
    gateway = make(Table("main", "metrics", [Column("n", "INTEGER")]),
                   cleaner=object(), clean_text_configured=True)
    report = json.loads(gateway.schema(protection=True))
    assert report["global_cleaning"] == "enabled" and report["cleaned_fields"] == 0
    assert report["protection"]["text"] == "inactive"
