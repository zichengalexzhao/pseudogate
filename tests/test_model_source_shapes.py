"""VEIL-487 needs source expansion for five flat demo-shaped models."""

from collections import Counter
import traceback

import pytest
import sqlglot
from sqlglot import exp

from pseudogate.flow import FlowError
from pseudogate.flow_inline import inline_model_sources


def synthetic_manifest():
    def model(name, raw):
        return {"resource_type": "model", "package_name": "sample", "name": name,
                "relation_name": f'"stage"."{name}"', "raw_code": raw}

    def source(name, columns):
        return {"resource_type": "source", "package_name": "sample", "source_name": "inventory",
                "name": name, "relation_name": f'"raw"."{name}"',
                "columns": {name: {"name": name} for name in columns}}

    return {
        "metadata": {"project_name": "sample", "adapter_type": "duckdb"},
        "sources": {
            "source.sample.inventory.members": source("members", ["id", "label", "contact", "area", "phone", "joined"]),
            "source.sample.inventory.purchases": source("purchases", ["id", "member_id", "ordered", "amount", "state"]),
        },
        "nodes": {
            "model.sample.stage_members": model("stage_members", "select id, label, contact, area, phone, joined from {{ source('inventory', 'members') }}"),
            "model.sample.stage_purchases": model("stage_purchases", "select id, member_id, ordered, amount, state from {{ source('inventory', 'purchases') }}"),
            "model.sample.contacts_report": model("contacts_report", "select m.area, count(*) as members, min(m.contact) as first_contact from {{ ref('stage_members') }} as m group by 1"),
            "model.sample.spend_report": model("spend_report", "select sha256(m.contact) as member_key, m.area, count(p.id) as purchases, sum(p.amount) as total from {{ ref('stage_members') }} as m left join {{ ref('stage_purchases') }} as p on p.member_id = m.id group by 1, 2"),
            "model.sample.directory_report": model("directory_report", "select id, upper(label) as display_label, area from {{ ref('stage_members') }}"),
        },
    }


@pytest.mark.parametrize(("model", "outputs", "leaves", "functions", "groups", "joins", "aliases"), [
    ("stage_members", ["id", "label", "contact", "area", "phone", "joined"], ["members"], [], [], [], []),
    ("stage_purchases", ["id", "member_id", "ordered", "amount", "state"], ["purchases"], [], [], [], []),
    ("contacts_report", ["area", "members", "first_contact"], ["members"], [exp.Count, exp.Min], ["1"], [], ["m"]),
    ("spend_report", ["member_key", "area", "purchases", "total"], ["members", "purchases"], [exp.SHA2, exp.Count, exp.Sum], ["1", "2"], ["LEFT"], ["m", "p"]),
    ("directory_report", ["id", "display_label", "area"], ["members"], [exp.Upper], [], [], ["stage_members"]),
])
def test_five_demo_shaped_models_expand_to_ordered_sources(model, outputs, leaves, functions, groups, joins, aliases):
    rendered = inline_model_sources(synthetic_manifest(), f"model.sample.{model}")
    tree = sqlglot.parse_one(rendered, read="duckdb")
    assert [column.alias_or_name for column in tree.expressions] == outputs
    assert Counter((table.db, table.name) for table in tree.find_all(exp.Table)) == Counter(("raw", name) for name in leaves)
    inputs = [tree.args["from_"].this, *(join.this for join in tree.args.get("joins", []))]
    assert [item.alias for item in inputs if isinstance(item, exp.Subquery)] == aliases
    assert Counter(type(node) for node in tree.walk() if type(node) in (exp.Count, exp.Min, exp.SHA2, exp.Sum, exp.Upper)) == Counter(functions)
    group = tree.args.get("group")
    assert ([item.this for item in group.expressions] if group else []) == groups
    assert [join.side for join in tree.args.get("joins", [])] == joins


@pytest.mark.parametrize(("mode", "message"), [
    ("mismatch", "The model uses unsupported or inconsistent SQL for source expansion."),
    ("parser_error", "The model could not be safely expanded to sources."),
])
def test_reparse_mismatch_refuses_without_exposing_sql_or_partial_result(monkeypatch, mode, message):
    manifest = synthetic_manifest()
    model = "model.sample.stage_members"
    rendered = inline_model_sources(manifest, model)
    parse_one = sqlglot.parse_one
    injected = []

    def inconsistent_reparse(sql, *args, **kwargs):
        if sql == rendered:
            injected.append(True)
            if mode == "parser_error":
                raise sqlglot.errors.ParseError("unexpected synthetic parser detail")
            tree = parse_one(sql, *args, **kwargs)
            tree.set("limit", exp.Limit(expression=exp.Literal.number(1)))
            return tree
        return parse_one(sql, *args, **kwargs)

    monkeypatch.setattr(sqlglot, "parse_one", inconsistent_reparse)
    with pytest.raises(FlowError) as error:
        inline_model_sources(manifest, model)
    assert injected == [True]
    assert str(error.value) == message
    assert "unexpected synthetic parser detail" not in str(error.value)
    assert "members" not in str(error.value)
    assert rendered not in str(error.value)


def test_recompiled_contacts_count_distinct_column_expands():
    manifest = synthetic_manifest()
    manifest["nodes"]["model.sample.contacts_report"]["raw_code"] = (
        "select m.area, count(*) as members, count(distinct m.contact) as contacts "
        "from {{ ref('stage_members') }} as m group by 1"
    )
    tree = sqlglot.parse_one(inline_model_sources(manifest, "model.sample.contacts_report"), read="duckdb")
    assert [column.alias_or_name for column in tree.expressions] == ["area", "members", "contacts"]
    distinct = tree.expressions[2].this.this
    assert isinstance(distinct, exp.Distinct)
    assert [column.sql(dialect="duckdb") for column in distinct.expressions] == ["m.contact"]
    assert [(table.db, table.name) for table in tree.find_all(exp.Table)] == [("raw", "members")]
    assert tree.args["group"].expressions[0].this == "1"


@pytest.mark.parametrize("expression", ["count(distinct *)", "count(distinct m.id, m.contact)"])
def test_unsupported_distinct_aggregates_refuse(expression):
    manifest = synthetic_manifest()
    manifest["nodes"]["model.sample.contacts_report"]["raw_code"] = (
        f"select {expression} as total from {{{{ ref('stage_members') }}}} as m"
    )
    with pytest.raises(FlowError):
        inline_model_sources(manifest, "model.sample.contacts_report")


@pytest.mark.parametrize("parse_site", [1, 2, 3])
def test_inliner_parser_errors_omit_input_context_at_each_site(monkeypatch, caplog, parse_site):
    manifest = synthetic_manifest()
    parse_one = sqlglot.parse_one
    calls = []
    diagnostics = []
    marker = "synthetic_private_marker"

    def malformed_at_site(sql, *args, **kwargs):
        calls.append(True)
        if len(calls) == parse_site:
            try:
                return parse_one(f"SELECT '{marker}' FROM (", *args, **kwargs)
            except sqlglot.errors.ParseError as error:
                diagnostics.append(str(error.__cause__ or error))
                raise
        return parse_one(sql, *args, **kwargs)

    monkeypatch.setattr(sqlglot, "parse_one", malformed_at_site)
    with pytest.raises(FlowError) as error:
        inline_model_sources(manifest, "model.sample.stage_members")
    assert len(diagnostics) == 1
    assert marker not in diagnostics[0]
    assert marker not in str(error.value)
    assert marker not in "".join(traceback.format_exception(error.value))
    assert marker not in caplog.text


def test_into_table_outer_exception_does_not_escape_inliner(monkeypatch, caplog):
    manifest = synthetic_manifest()
    parse_one = sqlglot.parse_one
    marker = "synthetic_private_marker"
    outer_errors = []

    def malformed_relation(sql, *args, **kwargs):
        if kwargs.get("into") is exp.Table:
            try:
                return parse_one(f"SELECT '{marker}' FROM (", *args, **kwargs)
            except sqlglot.errors.ParseError as error:
                outer_errors.append(str(error))
                raise
        return parse_one(sql, *args, **kwargs)

    monkeypatch.setattr(sqlglot, "parse_one", malformed_relation)
    with pytest.raises(FlowError) as error:
        inline_model_sources(manifest, "model.sample.stage_members")
    assert marker in outer_errors[0]
    assert marker not in str(error.value)
    assert marker not in "".join(traceback.format_exception(error.value))
    assert marker not in caplog.text
