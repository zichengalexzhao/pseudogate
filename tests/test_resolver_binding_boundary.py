"""VEIL-558 requires exact, typed and private model relation binding."""

import logging

import pytest

from pseudogate import flow_sql
from pseudogate.flow import FlowError
from pseudogate.flow_sql import resolve_bound_model_sql, resolve_model_dependencies


@pytest.fixture
def manifest():
    return {
        "metadata": {"project_name": "shop", "adapter_type": "duckdb"},
        "nodes": {"model.shop.items": {
            "resource_type": "model", "name": "items", "package_name": "shop",
            "relation_name": '"main"."items"',
            "raw_code": "select id from {{ source('shop', 'items') }}",
        }},
        "sources": {"source.shop.shop.items": {
            "source_name": "shop", "name": "items", "package_name": "shop",
            "relation_name": '"raw"."items"',
        }},
    }


def test_extra_catalog_before_bound_call_is_refused(manifest):
    with pytest.raises(FlowError):
        resolve_bound_model_sql(manifest, "select * from elsewhere.{{ ref('items') }}")


@pytest.mark.parametrize("sql", [
    "select * from unnest([1, 2])",
    "select * from {{ ref('items') }} join unnest([1, 2]) u(id) on true",
    "select * from unnest([1, 2]) u(id) join {{ ref('items') }} i on true",
    "select * from (values (1)) v(id)",
    "select * from range(1, 2) r",
    "select * from {{ ref('items') }} i, lateral (select i.id) x",
])
def test_unbound_table_function_is_refused(manifest, sql):
    with pytest.raises(FlowError):
        resolve_bound_model_sql(manifest, sql)


@pytest.mark.parametrize("sql", [
    "with x as (select id from {{ ref('items') }}) select id from x",
    "select id from (select id from {{ ref('items') }}) x",
])
def test_bound_input_in_derived_scope_remains_accepted(manifest, sql):
    resolved, bindings = resolve_bound_model_sql(manifest, sql)
    assert resolved.dependencies == ("model.shop.items",)
    assert tuple(bindings.values()) == ("model.shop.items",)


@pytest.mark.parametrize("operation", [
    lambda manifest: resolve_bound_model_sql(manifest, "select 1"),
    lambda manifest: resolve_model_dependencies(manifest, "model.shop.items"),
])
def test_malformed_metadata_has_typed_refusal(manifest, operation):
    manifest["metadata"] = "not a metadata object"
    with pytest.raises(FlowError):
        operation(manifest)


@pytest.mark.parametrize("bad_nodes", [["not a node"], {"model.shop.items": "not a node"}])
def test_malformed_nodes_have_typed_refusal(manifest, bad_nodes):
    manifest["nodes"] = bad_nodes
    with pytest.raises(FlowError):
        resolve_bound_model_sql(manifest, "select * from {{ ref('items') }}")
    with pytest.raises(FlowError):
        resolve_model_dependencies(manifest, "model.shop.items")


def test_dependency_graph_validates_manifest_once(manifest, monkeypatch):
    manifest["nodes"]["model.shop.root"] = {
        "resource_type": "model", "name": "root", "package_name": "shop",
        "relation_name": '"main"."root"', "raw_code": "select id from {{ ref('items') }}",
    }
    validations = []
    validate = flow_sql._validate_manifest

    def record(value):
        validations.append(value)
        validate(value)

    monkeypatch.setattr(flow_sql, "_validate_manifest", record)
    result = resolve_model_dependencies(manifest, "model.shop.root")
    assert tuple(result) == ("model.shop.items", "model.shop.root")
    assert len(validations) == 1


def test_unsupported_command_does_not_log_sql(manifest, caplog):
    caplog.set_level(logging.WARNING, logger="sqlglot")
    with pytest.raises(FlowError):
        resolve_bound_model_sql(manifest, "SHOW synthetic_private_literal")
    assert "synthetic_private_literal" not in caplog.text
