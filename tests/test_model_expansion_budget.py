"""VEIL-492: repeated shared dependencies must stop at the expansion budget."""

import pytest
import sqlglot
from sqlglot import exp

from pseudogate.flow import FlowError
from pseudogate.flow_inline import inline_model_sources


def shared_graph(repeat_root):
    def model(name, sql):
        return {"resource_type": "model", "package_name": "shop", "name": name,
                "relation_name": f'"main"."{name}"', "raw_code": sql}

    nodes = {"model.shop.leaf": model("leaf", "select id from {{ source('shop', 'items') }}")}
    child = "leaf"
    for index in range(6):
        name = f"layer{index}"
        nodes[f"model.shop.{name}"] = model(
            name, f"select a.id from {{{{ ref('{child}') }}}} a "
                  f"join {{{{ ref('{child}') }}}} b on a.id=b.id")
        child = name
    root = f"select a.id from {{{{ ref('{child}') }}}} a"
    if repeat_root:
        root += " join {{ ref('leaf') }} b on a.id=b.id join {{ ref('leaf') }} c on a.id=c.id"
    nodes["model.shop.root"] = model("root", root)
    return {"metadata": {"project_name": "shop", "adapter_type": "duckdb"},
            "nodes": nodes,
            "sources": {"source.shop.shop.items": {
                "resource_type": "source", "package_name": "shop", "source_name": "shop",
                "name": "items", "relation_name": '"raw"."items"',
                "columns": {"id": {"name": "id"}}}}}


def test_shared_dependencies_just_below_budget_expand_to_all_leaves():
    tree = sqlglot.parse_one(inline_model_sources(shared_graph(False), "model.shop.root"), read="duckdb")
    assert len(list(tree.find_all(exp.Subquery))) == 127
    assert len(list(tree.find_all(exp.Table))) == 64


def test_shared_dependencies_over_budget_refuse_before_parent_substitution(monkeypatch):
    replacements = []
    original = exp.Table.replace

    def record_replace(table, expression):
        replacements.append(table.alias_or_name)
        return original(table, expression)

    monkeypatch.setattr(exp.Table, "replace", record_replace)
    with pytest.raises(FlowError) as error:
        inline_model_sources(shared_graph(True), "model.shop.root")
    assert str(error.value) == "The model uses unsupported or inconsistent SQL for source expansion."
    assert replacements == ["a", "b"] * 6
