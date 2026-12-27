"""VEIL-492: repeated shared dependencies must stop at the expansion budget."""

import pytest
import sqlglot
from sqlglot import exp

from pseudogate.flow import FlowError
from pseudogate.flow_inline import inline_model_sources


def shared_graph(extra_refs):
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
    for alias in ("b", "c")[:extra_refs]:
        root += f" join {{{{ ref('leaf') }}}} {alias} on a.id={alias}.id"
    nodes["model.shop.root"] = model("root", root)
    return {"metadata": {"project_name": "shop", "adapter_type": "duckdb"},
            "nodes": nodes,
            "sources": {"source.shop.shop.items": {
                "resource_type": "source", "package_name": "shop", "source_name": "shop",
                "name": "items", "relation_name": '"raw"."items"',
                "columns": {"id": {"name": "id"}}}}}


@pytest.mark.parametrize(("extra_refs", "expansions", "leaves"), [(0, 127, 64), (1, 128, 65)])
def test_shared_dependencies_through_budget_expand_to_all_leaves(extra_refs, expansions, leaves):
    tree = sqlglot.parse_one(inline_model_sources(shared_graph(extra_refs), "model.shop.root"), read="duckdb")
    assert len(list(tree.find_all(exp.Subquery))) == expansions
    assert len(list(tree.find_all(exp.Table))) == leaves


def test_shared_dependencies_over_budget_refuse_before_parent_substitution(monkeypatch):
    parent_replacements = []
    replace = exp.Table.replace

    def record_parent(table, replacement):
        select = table.find_ancestor(exp.Select)
        if select and any(join.this.alias == "c" for join in select.args.get("joins", [])):
            parent_replacements.append(table.alias)
        return replace(table, replacement)

    monkeypatch.setattr(exp.Table, "replace", record_parent)
    with pytest.raises(FlowError, match="unsupported or inconsistent"):
        inline_model_sources(shared_graph(2), "model.shop.root")
    assert not parent_replacements
