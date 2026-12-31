"""STUD-4 requires binding each dbt call, not each relation name."""

import pytest
import sqlglot
from sqlglot import exp

from pseudogate.flow import FlowError
from pseudogate.flow_sql import resolve_bound_model_sql, _resolve_model_sql


MANIFEST = {
    "metadata": {"project_name": "shop_demo", "adapter_type": "duckdb"},
    "nodes": {
        "model.shop_demo.stg_customers": {
            "resource_type": "model", "name": "stg_customers", "package_name": "shop_demo",
            "relation_name": '"main"."stg_customers"',
        },
    },
}


def test_public_binding_uses_inclusive_offset_in_resolved_sql():
    resolved, calls = resolve_bound_model_sql(MANIFEST, "SELECT * FROM {{ ref('stg_customers') }}")
    assert resolved.sql == 'SELECT * FROM "main"."stg_customers"'
    assert resolved.dependencies == ("model.shop_demo.stg_customers",)
    assert calls == {35: "model.shop_demo.stg_customers"}


@pytest.mark.parametrize("ref_first", [True, False])
def test_same_name_join_binds_call_and_refuses_literal(ref_first):
    ref = "{{ ref('stg_customers') }}"
    literal = '"main"."stg_customers"'
    left, right = (ref, literal) if ref_first else (literal, ref)
    sql = f"SELECT a.id FROM {left} AS a JOIN {right} AS b ON a.id = b.id"
    resolved, calls = _resolve_model_sql(MANIFEST, sql, None)
    tables = list(sqlglot.parse_one(resolved.sql, read="duckdb").find_all(exp.Table))
    assert [calls.get(table.this.meta["end"]) for table in tables] == (
        ["model.shop_demo.stg_customers", None] if ref_first
        else [None, "model.shop_demo.stg_customers"]
    )
    with pytest.raises(FlowError, match="not bound"):
        resolve_bound_model_sql(MANIFEST, sql)


def test_repeated_calls_keep_separate_occurrences():
    sql = "SELECT a.id FROM {{ ref('stg_customers') }} a JOIN {{ ref('stg_customers') }} b ON a.id = b.id"
    resolved, calls = resolve_bound_model_sql(MANIFEST, sql)
    tables = list(sqlglot.parse_one(resolved.sql, read="duckdb").find_all(exp.Table))
    assert [calls[table.this.meta["end"]] for table in tables] == [
        "model.shop_demo.stg_customers", "model.shop_demo.stg_customers"
    ]
    assert len(calls) == 2


def test_distinct_ids_with_the_same_relation_stay_distinct():
    manifest = {**MANIFEST, "nodes": {**MANIFEST["nodes"],
        "model.shop_demo.other_customers": {**MANIFEST["nodes"]["model.shop_demo.stg_customers"],
                                            "name": "other_customers"}}}
    sql = "SELECT a.id FROM {{ ref('stg_customers') }} a JOIN {{ ref('other_customers') }} b ON a.id = b.id"
    resolved, calls = resolve_bound_model_sql(manifest, sql)
    tables = list(sqlglot.parse_one(resolved.sql, read="duckdb").find_all(exp.Table))
    assert [calls[table.this.meta["end"]] for table in tables] == [
        "model.shop_demo.stg_customers", "model.shop_demo.other_customers"
    ]


def test_source_call_has_its_own_stable_id():
    manifest = {**MANIFEST, "sources": {"source.shop_demo.shop.customers": {
        "source_name": "shop", "name": "customers", "package_name": "shop_demo",
        "relation_name": '"main"."customers"',
    }}}
    resolved, calls = resolve_bound_model_sql(manifest, "SELECT * FROM {{ source('shop', 'customers') }}")
    table = sqlglot.parse_one(resolved.sql, read="duckdb").find(exp.Table)
    assert calls[table.this.meta["end"]] == "source.shop_demo.shop.customers"


def test_table_function_is_refused_without_execution():
    with pytest.raises(FlowError, match="not bound"):
        resolve_bound_model_sql(MANIFEST, "SELECT * FROM read_csv('shop.csv')")


def test_call_outside_table_position_is_refused():
    with pytest.raises(FlowError, match="not a physical table"):
        resolve_bound_model_sql(MANIFEST, "SELECT {{ ref('stg_customers') }}")
