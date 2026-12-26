"""VEIL-487 needs source-only expansion without guessing SQL scope."""

import pytest
import sqlglot
from sqlglot import exp

from pseudogate.flow import FlowError
from pseudogate.flow_inline import inline_model_sources


def fixture():
    def model(name, sql, relation=None):
        return {"resource_type": "model", "package_name": "shop", "name": name,
                "relation_name": relation or f'"main"."{name}"', "raw_code": sql}
    def source(name):
        return {"resource_type": "source", "package_name": "shop", "source_name": "shop", "name": name,
                "relation_name": f'"raw"."{name}"', "columns": {"id": {"name": "id"}}}
    return {"metadata": {"project_name": "shop", "adapter_type": "duckdb"},
            "nodes": {
                "model.shop.first": model("first", "select id from {{ source('shop', 'left_item') }}", '"main"."shared"'),
                "model.shop.second": model("second", "select id from {{ source('shop', 'right_item') }}", '"main"."shared"'),
                "model.shop.root": model("root", "select a.id as customer_id, b.id as order_id from {{ ref('first') }} a join {{ ref('second') }} b on a.id = b.id"),
            },
            "sources": {"source.shop.shop.left_item": source("left_item"),
                        "source.shop.shop.right_item": source("right_item")}}


def test_same_spelling_uses_fresh_occurrence_ids_and_preserves_output_order():
    output = inline_model_sources(fixture(), "model.shop.root")
    tree = sqlglot.parse_one(output, read="duckdb")
    assert [item.alias_or_name for item in tree.expressions] == ["customer_id", "order_id"]
    left = tree.args["from_"].this
    right = tree.args["joins"][0].this
    assert (left.alias, left.this.find(exp.Table).name) == ("a", "left_item")
    assert (right.alias, right.this.find(exp.Table).name) == ("b", "right_item")


def test_repeated_model_has_independent_children_and_preserves_quoted_implicit_alias():
    data = fixture()
    data["nodes"]["model.shop.root"]["raw_code"] = 'select "shared".id from {{ ref(\'first\') }}'
    tree = sqlglot.parse_one(inline_model_sources(data, "model.shop.root"), read="duckdb")
    assert tree.args["from_"].this.args["alias"].this.quoted
    assert tree.args["from_"].this.alias == "shared"
    data["nodes"]["model.shop.root"]["raw_code"] = "select a.id from {{ ref('first') }} a join {{ ref('first') }} b on a.id = b.id"
    tree = sqlglot.parse_one(inline_model_sources(data, "model.shop.root"), read="duckdb")
    left = tree.args["from_"].this
    right = tree.args["joins"][0].this
    assert (left.alias, left.this.find(exp.Table).name) == ("a", "left_item")
    assert (right.alias, right.this.find(exp.Table).name) == ("b", "left_item")
    assert len(list(tree.find_all(exp.Table))) == 2


@pytest.mark.parametrize("sql", [
    "select a.id from alternate.{{ ref('first') }} a",
    "select main.shared.id from {{ ref('first') }}",
    "select a.id from {{ ref('first') }} a(id)",
    "select id from {{ ref('first') }} a join {{ ref('second') }} b on a.id=b.id",
    "select a.id from {{ ref('first') }} a join {{ ref('second') }} A on a.id=A.id",
    "select a.missing from {{ ref('first') }} a",
    "select a.* from {{ ref('first') }} a",
    "select id, id from {{ ref('first') }}",
    "with x as (select 1 as id) select x.id from x join {{ ref('first') }} a on x.id=a.id",
    "select a.id from {{ ref('first') }} a where exists (select id from {{ ref('second') }})",
    "select a.id from {{ ref('first') }} a join main.shared b on a.id=b.id",
])
def test_uncertain_shapes_refuse_without_partial_result(sql):
    data = fixture()
    data["nodes"]["model.shop.root"]["raw_code"] = sql
    with pytest.raises(FlowError):
        inline_model_sources(data, "model.shop.root")


def test_source_must_be_qualified_and_known():
    data = fixture()
    data["sources"]["source.shop.shop.left_item"]["relation_name"] = '"left_item"'
    with pytest.raises(FlowError):
        inline_model_sources(data, "model.shop.root")


def test_non_duckdb_dialect_is_refused():
    data = fixture()
    data["metadata"]["adapter_type"] = "postgres"
    with pytest.raises(FlowError):
        inline_model_sources(data, "model.shop.root")


def test_expansion_growth_is_bounded():
    data = fixture()
    for index in range(9):
        child = "first" if index == 0 else f"layer{index - 1}"
        name = f"layer{index}"
        data["nodes"][f"model.shop.{name}"] = {"resource_type": "model", "package_name": "shop", "name": name,
            "relation_name": f'"main"."{name}"',
            "raw_code": f"select a.id from {{{{ ref('{child}') }}}} a join {{{{ ref('{child}') }}}} b on a.id=b.id"}
    with pytest.raises(FlowError):
        inline_model_sources(data, "model.shop.layer8")


def test_missing_raw_sql_never_uses_compiled_sql():
    data = fixture()
    item = data["nodes"]["model.shop.first"]
    del item["raw_code"]
    item["compiled_code"] = 'select id from "raw"."left_item"'
    with pytest.raises(FlowError):
        inline_model_sources(data, "model.shop.root")


def test_cycle_refuses_before_expansion():
    data = fixture()
    data["nodes"]["model.shop.first"]["raw_code"] = "select id from {{ ref('root') }}"
    with pytest.raises(FlowError, match="circular"):
        inline_model_sources(data, "model.shop.root")


def test_unknown_source_column_is_refused():
    data = fixture()
    data["nodes"]["model.shop.first"]["raw_code"] = "select email from {{ source('shop', 'left_item') }}"
    with pytest.raises(FlowError):
        inline_model_sources(data, "model.shop.root")


def test_positional_group_and_aggregate_preserve_projection_names():
    data = fixture()
    data["nodes"]["model.shop.root"]["raw_code"] = "select id, count(*) as total from {{ ref('first') }} group by 1"
    tree = sqlglot.parse_one(inline_model_sources(data, "model.shop.root"), read="duckdb")
    assert [column.alias_or_name for column in tree.expressions] == ["id", "total"]
    assert tree.args["group"].expressions[0].this == "1"
    assert [table.name for table in tree.find_all(exp.Table)] == ["left_item"]


def test_dependency_depth_is_bounded():
    data = fixture()
    for index in range(25):
        child = "first" if index == 0 else f"depth{index - 1}"
        name = f"depth{index}"
        data["nodes"][f"model.shop.{name}"] = {"resource_type": "model", "package_name": "shop", "name": name,
            "relation_name": f'"main"."{name}"', "raw_code": f"select id from {{{{ ref('{child}') }}}}"}
    with pytest.raises(FlowError, match="limits"):
        inline_model_sources(data, "model.shop.depth24")


def test_ambiguous_source_columns_are_refused():
    data = fixture()
    data["sources"]["source.shop.shop.left_item"]["columns"]["duplicate"] = {"name": "ID"}
    with pytest.raises(FlowError):
        inline_model_sources(data, "model.shop.root")


def test_malformed_manifest_metadata_is_refused():
    data = fixture()
    data["metadata"] = "not a manifest object"
    with pytest.raises(FlowError):
        inline_model_sources(data, "model.shop.root")
