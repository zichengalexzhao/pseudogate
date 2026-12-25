"""Approved editor plan: compare one unsaved dbt model's columns and leaks, offline."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from pseudogate.cli import main
from pseudogate.flow import read_manifest
from pseudogate.flow_preview import what_if
from pseudogate.flow_sql import resolve_model_sql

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
        "leaks": {"before": 2, "after": 1, "opened": [], "closed": [{"node": CONTACTS, **removed}]},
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
    assert result["leaks"] == {"before": 2, "after": 1, "opened": [], "closed": [{"node": CONTACTS, **_origin("sample_email")}]}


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
                               "closed": [{"node": CONTACTS, **closed}]}


def test_edit_changes_a_named_expression_even_with_the_same_lineage():
    result = what_if(read_manifest(MANIFEST), CONTACTS, _proposal("max(c.email) as sample_email") + "; -- keep one example\n")
    column = _column("sample_email", personal=[_origin("sample_email")])
    assert result["columns"] == {"added": [], "removed": [],
                                 "changed": [{"before": column, "after": column, "expression_changed": True}]}
    assert result["leaks"] == {"before": 2, "after": 2, "opened": [], "closed": []}


def test_a_staging_edit_changes_the_downstream_contact_leak():
    manifest = read_manifest(MANIFEST)
    proposal = "select * replace (sha256(email) as email) from {{ source('shop', 'customers') }}"
    result = what_if(manifest, STAGING, proposal)
    change = next(change for change in result["columns"]["changed"] if change["after"]["node"] == CONTACTS)
    assert change == {"before": _column("sample_email", personal=[_origin("sample_email")]),
                      "after": _column("sample_email", personal=[_origin("sample_email", masked=True)]),
                      "expression_changed": False}
    assert result["leaks"] == {"before": 2, "after": 1, "opened": [],
                               "closed": [{"node": CONTACTS, **_origin("sample_email")}]}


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
