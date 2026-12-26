"""VEIL-487 row reader requires a bound, acyclic model dependency graph."""

import pytest

from pseudogate.flow import FlowError
from pseudogate.flow_sql import resolve_model_dependencies


def manifest():
    def model(name, sql):
        return {"resource_type": "model", "package_name": "shop", "name": name,
                "relation_name": f'"main"."{name}"', "raw_code": sql}

    return {
        "metadata": {"project_name": "shop", "adapter_type": "duckdb"},
        "nodes": {
            "model.shop.root": model("root", "select * from {{ ref('upstream') }} a join {{ ref('upstream') }} b on a.id = b.id"),
            "model.shop.upstream": model("upstream", "select * from {{ source('shop', 'customers') }}"),
        },
        "sources": {"source.shop.shop.customers": {
            "package_name": "shop", "source_name": "shop", "name": "customers",
            "relation_name": '"main"."customers"',
        }},
    }


def test_repeated_references_preserve_both_bindings_and_visit_model_once():
    graph = resolve_model_dependencies(manifest(), "model.shop.root")
    assert list(graph) == ["model.shop.upstream", "model.shop.root"]
    result, bindings = graph["model.shop.root"]
    assert result.dependencies == ("model.shop.upstream",)
    assert list(bindings.values()) == ["model.shop.upstream", "model.shop.upstream"]
    assert len(bindings) == 2
    assert list(graph["model.shop.upstream"][1].values()) == ["source.shop.shop.customers"]


def test_missing_model_reference_is_refused():
    data = manifest()
    del data["nodes"]["model.shop.upstream"]
    with pytest.raises(FlowError, match="did not match"):
        resolve_model_dependencies(data, "model.shop.root")


def test_ambiguous_model_reference_is_refused():
    data = manifest()
    data["nodes"]["model.shop.other"] = dict(data["nodes"]["model.shop.upstream"])
    with pytest.raises(FlowError, match="ambiguous"):
        resolve_model_dependencies(data, "model.shop.root")


@pytest.mark.parametrize("sql", ["select * from {{ ref('root') }}", "select * from {{ ref('upstream') }}"])
def test_cycle_is_refused(sql):
    data = manifest()
    data["nodes"]["model.shop.upstream"]["raw_code"] = sql
    with pytest.raises(FlowError, match="circular"):
        resolve_model_dependencies(data, "model.shop.root")


def test_missing_raw_sql_is_refused():
    data = manifest()
    del data["nodes"]["model.shop.upstream"]["raw_code"]
    with pytest.raises(FlowError, match="no raw SQL"):
        resolve_model_dependencies(data, "model.shop.root")


def test_source_and_model_sharing_an_id_are_refused():
    data = manifest()
    source_id = "source.shop.shop.customers"
    data["nodes"][source_id] = {"resource_type": "model"}
    with pytest.raises(FlowError, match="inconsistent"):
        resolve_model_dependencies(data, "model.shop.root")


def test_non_model_reference_is_refused():
    data = manifest()
    data["nodes"]["model.shop.upstream"]["resource_type"] = "seed"
    with pytest.raises(FlowError, match="not a SQL model"):
        resolve_model_dependencies(data, "model.shop.root")
