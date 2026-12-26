"""Approved editor plan: compare one unsaved dbt model's columns and leaks, offline."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from pseudogate.cli import main
from pseudogate.flow import follow, graph, read_manifest
from pseudogate.flow_preview import what_if
from pseudogate.flow_sql import resolve_model_sql
from pseudogate.labels import dbt_docs, labels_from_config

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "tests/fixtures/flow/manifest.json"
CONTACTS_SQL = ROOT / "examples/shop_dbt/models/ai/ai_customer_contacts.sql"
CONTACTS = "model.shop_demo.ai_customer_contacts"
STAGING = "model.shop_demo.stg_customers"
CUSTOMERS = "source.shop_demo.shop.customers"
NEWSLETTER = "source.shop_demo.shop.newsletter_signups"


def _proposal(projection: str) -> str:
    return CONTACTS_SQL.read_text(encoding="utf-8").replace("min(c.email) as sample_email", projection)


def _column(name: str, *, source: str = STAGING, personal: list[dict] | None = None) -> dict:
    return {"node": CONTACTS, "column": name, "from": [{"node": source, "column": "email"}], "personal": personal or []}


def _origin(name: str, *, source: str = CUSTOMERS, masked: bool = False) -> dict:
    return {"column": name, "from": {"node": source, "column": "email", "kind": "EMAIL"},
            "path": [CUSTOMERS, STAGING, CONTACTS] if source == CUSTOMERS else [source, CONTACTS],
            "masked": masked, "leak": not masked}


def test_count_replaces_the_leaking_column_without_mutating_the_manifest():
    manifest = read_manifest(MANIFEST)
    manifest["nodes"][CONTACTS]["columns"]["sample_email"] = {"name": "sample_email", "description": "Example email"}
    original = json.dumps(manifest)
    removed = _origin("sample_email")

    assert what_if(manifest, CONTACTS, _proposal("count(distinct c.email) as emails")) == {
        "version": 1,
        "model": CONTACTS,
        "not_followed": {"before": [], "after": []},
        "columns": {"added": [_column("emails")], "removed": [_column("sample_email", personal=[removed])], "changed": []},
        "leaks": {"before": 2, "after": 1, "opened": [], "closed": [{"node": CONTACTS, **removed}], "uncertain": []},
    }
    assert json.dumps(manifest) == original


def test_cli_previews_a_masked_projection_as_json(monkeypatch, capsys):
    monkeypatch.delenv("PSEUDOGATE_CONFIG", raising=False)
    monkeypatch.setattr("sys.stdin", io.StringIO(_proposal("sha256(min(c.email)) as sample_key")))
    with pytest.raises(SystemExit) as stop:
        main(["flow", "--manifest", str(MANIFEST), "--what-if", CONTACTS])
    assert stop.value.code == 0
    result = json.loads(capsys.readouterr().out)
    assert result["columns"]["added"] == [_column("sample_key", personal=[_origin("sample_key", masked=True)])]
    assert result["leaks"] == {"before": 2, "after": 1, "opened": [], "closed": [{"node": CONTACTS, **_origin("sample_email")}], "uncertain": []}


def test_switching_to_a_new_source_opens_only_the_new_leak():
    manifest = read_manifest(MANIFEST)
    proposal = "select min(n.email) as sample_email from {{ source('shop', 'newsletter_signups') }} n"
    result = what_if(manifest, CONTACTS, proposal)
    opened = _origin("sample_email", source=NEWSLETTER)
    closed = _origin("sample_email")
    assert result["columns"]["changed"] == [{"before": _column("sample_email", personal=[closed]),
                                             "after": _column("sample_email", source=NEWSLETTER, personal=[opened]),
                                             "expression_changed": True}]
    assert result["leaks"] == {"before": 2, "after": 2, "opened": [{"node": CONTACTS, **opened}],
                               "closed": [{"node": CONTACTS, **closed}], "uncertain": []}


def test_edit_changes_a_named_expression_even_with_the_same_lineage():
    result = what_if(read_manifest(MANIFEST), CONTACTS, _proposal("max(c.email) as sample_email") + "; -- keep one example\n")
    column = _column("sample_email", personal=[_origin("sample_email")])
    assert result["columns"] == {"added": [], "removed": [],
                                 "changed": [{"before": column, "after": column, "expression_changed": True}]}
    assert result["leaks"] == {"before": 2, "after": 2, "opened": [], "closed": [], "uncertain": []}


def test_a_staging_edit_changes_the_downstream_contact_leak():
    manifest = read_manifest(MANIFEST)
    proposal = "select * replace (sha256(email) as email) from {{ source('shop', 'customers') }}"
    result = what_if(manifest, STAGING, proposal)
    change = next(change for change in result["columns"]["changed"] if change["after"]["node"] == CONTACTS)
    assert change == {"before": _column("sample_email", personal=[_origin("sample_email")]),
                      "after": _column("sample_email", personal=[_origin("sample_email", masked=True)]),
                      "expression_changed": False}
    assert result["leaks"] == {"before": 2, "after": 1, "opened": [],
                               "closed": [{"node": CONTACTS, **_origin("sample_email")}], "uncertain": []}


def test_resolver_uses_the_manifest_relation_and_dbt_ids():
    resolved = resolve_model_sql(read_manifest(MANIFEST), "select * from {{ ref(\"shop_demo\", 'stg_customers') }} "
                                 "join {{ source('shop', 'orders') }} using (id)")
    assert resolved.sql == 'select * from "shop"."main"."stg_customers" join "shop"."main"."orders" using (id)'
    assert resolved.dependencies == (STAGING, "source.shop_demo.shop.orders")


def test_resolver_can_name_a_model_version():
    manifest = read_manifest(MANIFEST)
    staging = manifest["nodes"].pop(STAGING)
    manifest["nodes"][f"{STAGING}.v1"] = {**staging, "version": 1, "latest_version": 2,
                                         "relation_name": '"shop"."main"."stg_customers_v1"'}
    manifest["nodes"][f"{STAGING}.v2"] = {**staging, "version": 2, "latest_version": 2,
                                         "relation_name": '"shop"."main"."stg_customers_v2"'}
    resolved = resolve_model_sql(manifest, "select * from {{ ref('stg_customers', v=1) }} "
                                 "join {{ ref('stg_customers') }} using (id)")
    assert resolved.sql == 'select * from "shop"."main"."stg_customers_v1" join "shop"."main"."stg_customers_v2" using (id)'
    assert resolved.dependencies == (f"{STAGING}.v1", f"{STAGING}.v2")


def test_removing_a_staging_input_does_not_close_an_unknown_downstream_leak():
    manifest = read_manifest(MANIFEST)
    result = what_if(manifest, STAGING, "select * exclude(email) from {{ source('shop', 'customers') }}")
    assert [(col["node"], col["column"]) for col in result["columns"]["removed"]] == [(STAGING, "email")]
    assert result["leaks"] == {"before": 2, "after": None, "opened": [], "closed": [],
                               "uncertain": [{"before": {"node": CONTACTS, **_origin("sample_email")}, "after": None}]}
    assert {"node": CONTACTS, "column": "sample_email", "reason": "column inputs could not be fully followed"} in result["not_followed"]["after"]


def test_an_unfollowed_relation_function_is_not_a_leak_fix():
    manifest = read_manifest(MANIFEST)
    result = what_if(manifest, CONTACTS, "select min(t.email) as sample_email from query_table('stg_customers') t")
    assert result["leaks"] == {"before": 2, "after": None, "opened": [], "closed": [],
                               "uncertain": [{"before": {"node": CONTACTS, **_origin("sample_email")}, "after": None}]}
    assert result["not_followed"]["after"] == [
        {"node": CONTACTS, "column": "sample_email", "reason": "column inputs could not be fully followed"}
    ]


def test_an_unexpanded_star_is_not_a_confirmed_removal_of_declared_headings():
    manifest = read_manifest(MANIFEST)
    model = manifest["nodes"][STAGING]
    model["compiled_code"] = 'select * from "shop"."main"."customers"'
    model["columns"] = {"city": {"name": "city"}, "email": {"name": "email"}}
    manifest["sources"][CUSTOMERS]["columns"] = {}
    result = what_if(manifest, STAGING, "select * from {{ source('shop', 'customers') }}")
    assert result["columns"] == {"added": [], "removed": [], "changed": []}
    assert {"node": STAGING, "reason": "output column names could not all be followed"} in result["not_followed"]["after"]


@pytest.mark.parametrize("join", ["semi", "anti"])
def test_dependencies_include_filtering_joins_and_exclude_case_insensitive_ctes(join):
    sql = f"""with base as (
        select c.email from {{{{ ref('stg_customers') }}}} c
        {join} join {{{{ source('shop', 'orders') }}}} o on c.id = o.customer_id
    ) select min(email) as sample_email from BASE"""
    result = what_if(read_manifest(MANIFEST), CONTACTS, sql)
    assert result["not_followed"] == {"before": [], "after": []}
    assert result["leaks"] == {"before": 2, "after": 2, "opened": [], "closed": [], "uncertain": []}


def test_unchanged_sql_binds_the_same_catalog_relations_in_both_snapshots():
    manifest = read_manifest(MANIFEST)
    staging = manifest["nodes"][STAGING]
    archive = "source.shop_demo.archive.customers"
    manifest["sources"][archive] = {**manifest["sources"][CUSTOMERS], "source_name": "archive", "database": "archive",
                                      "relation_name": '"archive"."main"."customers"'}
    staging["depends_on"]["nodes"] = [archive, CUSTOMERS]
    staging["compiled_code"] = ('select c.* from "shop"."main"."customers" c '
                                'join "archive"."main"."customers" a on c.id = a.id')
    result = what_if(manifest, STAGING, "select c.* from {{ source('shop', 'customers') }} c "
                     "join {{ source('archive', 'customers') }} a on c.id = a.id")
    assert result["columns"] == {"added": [], "removed": [], "changed": []}
    assert result["leaks"] == {"before": 2, "after": 2, "opened": [], "closed": [], "uncertain": []}


def test_source_binding_uses_the_rendered_manifest_relation():
    manifest = read_manifest(MANIFEST)
    manifest["sources"][NEWSLETTER]["relation_name"] = '"shop"."main"."Newsletter Signups"'
    result = what_if(manifest, CONTACTS, "select min(n.email) as sample_email from {{ source('shop', 'newsletter_signups') }} n")
    assert result["leaks"]["opened"] == [{"node": CONTACTS, **_origin("sample_email", source=NEWSLETTER)}]


def test_quoted_postgres_headings_and_origins_remain_distinct():
    manifest = read_manifest(MANIFEST)
    manifest["metadata"]["adapter_type"] = "postgres"
    columns = manifest["sources"][CUSTOMERS]["columns"]
    columns["Email"] = {**columns["email"], "name": "Email"}
    result = what_if(manifest, CONTACTS, '''select min(c."Email") as "Contact", count(c.email) as contact
        from {{ source('shop', 'customers') }} c''')
    origin = {"node": CUSTOMERS, "column": "Email", "kind": "EMAIL"}
    leak = {"column": "Contact", "from": origin, "path": [CUSTOMERS, CONTACTS], "masked": False, "leak": True}
    assert result["columns"]["added"] == [
        {"node": CONTACTS, "column": "Contact", "from": [{"node": CUSTOMERS, "column": "Email"}], "personal": [leak]},
        {"node": CONTACTS, "column": "contact", "from": [{"node": CUSTOMERS, "column": "email"}], "personal": []},
    ]
    assert result["leaks"]["opened"] == [{"node": CONTACTS, **leak}]
    assert result["leaks"]["after"] == 2


def test_preview_applies_config_labels_to_quoted_columns_like_the_gateway():
    manifest = read_manifest(MANIFEST)
    manifest["metadata"]["adapter_type"] = "postgres"
    manifest["sources"][CUSTOMERS]["columns"]["Email"] = {"name": "Email"}
    labels = labels_from_config({"customers.email": "EMAIL"})
    result = what_if(manifest, CONTACTS, '''select min(c."Email") as "Contact"
        from {{ source('shop', 'customers') }} c''', labels=labels)
    assert result["leaks"]["opened"] == [{"node": CONTACTS, "column": "Contact",
                                          "from": {"node": CUSTOMERS, "column": "Email", "kind": "EMAIL"},
                                          "path": [CUSTOMERS, CONTACTS], "masked": False, "leak": True}]


@pytest.mark.parametrize("surface", ["graph", "preview"])
def test_comment_metadata_is_not_a_dbt_relation_binding(surface):
    manifest = read_manifest(MANIFEST)
    sql = '''select min(c.email) as contact_email
        from "shop"."main"."stg_customers" /* sqlglot.meta flow_dbt_id=annotation */ c'''
    source = [{"node": STAGING, "column": "email"}]
    if surface == "graph":
        manifest["nodes"][CONTACTS]["compiled_code"] = sql
        before = graph(follow(manifest, dbt_docs(manifest).labels))
        assert before["columns"][CONTACTS] == [{"column": "contact_email", "from": source}]
    else:
        result = what_if(manifest, CONTACTS, sql)
        assert result["columns"]["added"] == [_column("contact_email", personal=[_origin("contact_email")])]
        assert result["leaks"]["opened"] == [{"node": CONTACTS, **_origin("contact_email")}]


def test_union_by_name_follows_the_personal_column_not_its_position():
    manifest = read_manifest(MANIFEST)
    result = what_if(manifest, CONTACTS, """
        select count(c.email) as emails, cast(null as varchar) as sample_email from {{ ref('stg_customers') }} c
        union all by name
        select min(c.email) as sample_email, count(c.email) as emails from {{ ref('stg_customers') }} c
    """)
    assert result["columns"]["added"] == [_column("emails")]
    assert result["columns"]["changed"] == [{"before": _column("sample_email", personal=[_origin("sample_email")]),
                                             "after": _column("sample_email", personal=[_origin("sample_email")]),
                                             "expression_changed": True}]
    assert result["leaks"] == {"before": 2, "after": 2, "opened": [], "closed": [], "uncertain": []}


def test_explicit_source_calls_keep_distinct_dbt_ids_for_the_same_relation():
    manifest = read_manifest(MANIFEST)
    mirror = "source.shop_demo.mirror.customers"
    manifest["sources"][mirror] = {**manifest["sources"][CUSTOMERS], "source_name": "mirror", "unique_id": mirror}
    result = what_if(manifest, CONTACTS, """
        select min(c.email) as first_email, min(m.email) as second_email
        from {{ source('shop', 'customers') }} c join {{ source('mirror', 'customers') }} m using (id)
    """)
    assert [(entry["column"], entry["from"]) for entry in result["columns"]["added"]] == [
        ("first_email", [{"node": CUSTOMERS, "column": "email"}]),
        ("second_email", [{"node": mirror, "column": "email"}]),
    ]
    assert result["leaks"] == {"before": 2, "after": 3, "closed": [{"node": CONTACTS, **_origin("sample_email")}],
                               "opened": [{"node": CONTACTS, "column": name,
                                           "from": {"node": source, "column": "email", "kind": "EMAIL"},
                                           "path": [source, CONTACTS], "masked": False, "leak": True}
                                          for name, source in (("first_email", CUSTOMERS), ("second_email", mirror))],
                               "uncertain": []}


def test_resolver_prefers_root_then_calling_package_for_unqualified_calls():
    manifest = read_manifest(MANIFEST)
    staging = manifest["nodes"][STAGING]
    orders = "source.shop_demo.shop.orders"
    for package in ("reporting", "archive"):
        manifest["nodes"][f"model.{package}.stg_customers"] = {**staging, "package_name": package,
                                                            "relation_name": f'"{package}"."main"."stg_customers"'}
        manifest["sources"][f"source.{package}.shop.orders"] = {**manifest["sources"][orders], "package_name": package,
                                                               "relation_name": f'"{package}"."main"."orders"'}
    sql = "select * from {{ ref('stg_customers') }} join {{ source('shop', 'orders') }} using (id)"
    assert resolve_model_sql(manifest, sql, model_id="model.reporting.stg_customers").dependencies == (STAGING, orders)
    del manifest["nodes"][STAGING], manifest["sources"][orders]
    assert resolve_model_sql(manifest, sql, model_id="model.reporting.stg_customers").dependencies == (
        "model.reporting.stg_customers", "source.reporting.shop.orders"
    )


@pytest.mark.parametrize("projection", [
    "with d as (select {aggregate}(email) as sample_email from {relation}) select sample_email from d",
    "select sample_email from (select {aggregate}(email) as sample_email from {relation}) d",
    "select min(email) as sample_email from {relation} union all select {aggregate}(email) from {relation}",
    "(select {aggregate}(email) as sample_email from {relation})",
])
def test_retained_projection_edits_are_followed_through_query_scopes(projection):
    manifest = read_manifest(MANIFEST)
    manifest["nodes"][CONTACTS]["compiled_code"] = projection.format(aggregate="min", relation='"shop"."main"."stg_customers"')
    result = what_if(manifest, CONTACTS, projection.format(aggregate="max", relation="{{ ref('stg_customers') }}"))
    column = _column("sample_email", personal=[_origin("sample_email")])
    assert result["columns"] == {"added": [], "removed": [],
                                 "changed": [{"before": column, "after": column, "expression_changed": True}]}
    assert result["leaks"] == {"before": 2, "after": 2, "opened": [], "closed": [], "uncertain": []}


def test_preview_keeps_unrelated_flow_warnings_visible():
    manifest = read_manifest(MANIFEST)
    spend = "model.shop_demo.ai_customer_spend"
    del manifest["nodes"][spend]["compiled_code"]
    result = what_if(manifest, CONTACTS, _proposal("count(distinct c.email) as emails"))
    warning = {"node": spend, "reason": "no compiled SQL; run `dbt compile` and use its manifest.json"}
    assert result["not_followed"] == {"before": [warning], "after": [warning]}


@pytest.mark.parametrize(("proposal", "message"), [
    ("select min('private@example.org') + from", "could not read its SQL"),
    ("select 1; select 2", "single SELECT"),
    ("select 1 into contacts", "single SELECT"),
    ("explain select 'private@example.org'", "single SELECT"),
    ("{{ config(materialized='table') }} select 1", "Unsupported Jinja config"),
    ("{% if execute %}select 1{% endif %}", "Unsupported Jinja if"),
    ("select * from {{ ref(var('staging_model')) }}", "Unsupported arguments to Jinja ref()"),
    ("select * from {{ ref('missing_model') }}", "Jinja ref() did not match"),
    ("select * from {{ ref('ai_customer_contacts') }}", "circular dbt dependency"),
])
def test_refusals_exit_without_a_partial_report(monkeypatch, capsys, caplog, proposal, message):
    monkeypatch.delenv("PSEUDOGATE_CONFIG", raising=False)
    monkeypatch.setattr("sys.stdin", io.StringIO(proposal))
    with pytest.raises(SystemExit) as stop:
        main(["flow", "--manifest", str(MANIFEST), "--what-if", CONTACTS])
    assert stop.value.code == 2
    assert capsys.readouterr().out == ""
    assert message in caplog.text
    assert "private@example.org" not in caplog.text


def test_preview_cannot_write_a_graph_file(tmp_path, capsys):
    destination = tmp_path / "graph.json"
    with pytest.raises(SystemExit) as stop:
        main(["flow", "--manifest", str(MANIFEST), "--what-if", CONTACTS, "--graph", str(destination)])
    assert stop.value.code == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert "--what-if cannot be combined with --graph" in output.err
    assert not destination.exists()
