"""Exercise the existing resolver boundary needed by the VEIL-487 row reader."""

import pytest

from pseudogate.flow import FlowError
from pseudogate.flow_sql import resolve_model_sql


@pytest.fixture
def shop_manifest():
    return {
        "metadata": {"project_name": "shop_demo", "adapter_type": "duckdb"},
        "nodes": {
            "model.shop_demo.stg_customers": {
                "resource_type": "model", "package_name": "shop_demo", "name": "stg_customers",
                "relation_name": '"shop"."main"."stg_customers"',
            },
        },
        "sources": {
            "source.shop_demo.shop.customers": {
                "package_name": "shop_demo", "source_name": "shop", "name": "customers",
                "relation_name": '"shop"."main"."customers"',
            },
        },
    }


def test_each_upstream_model_can_be_resolved_to_its_manifest_dependency(shop_manifest):
    current = resolve_model_sql(shop_manifest, "select * from {{ ref('stg_customers') }}")
    upstream = resolve_model_sql(shop_manifest, "select * from {{ source('shop', 'customers') }}")

    assert current.sql == 'select * from "shop"."main"."stg_customers"'
    assert current.dependencies == ("model.shop_demo.stg_customers",)
    assert upstream.sql == 'select * from "shop"."main"."customers"'
    assert upstream.dependencies == ("source.shop_demo.shop.customers",)


def test_ambiguous_source_fails_instead_of_choosing_a_relation(shop_manifest):
    shop_manifest["sources"]["source.other.shop.customers"] = {
        "package_name": "other", "source_name": "shop", "name": "customers",
        "relation_name": '"other"."main"."customers"',
    }
    del shop_manifest["metadata"]["project_name"]

    with pytest.raises(FlowError, match=r"Jinja source\(\) is ambiguous in the manifest"):
        resolve_model_sql(shop_manifest, "select * from {{ source('shop', 'customers') }}")


@pytest.mark.parametrize(
    ("sql", "message"),
    [
        ("select * from {{ source('shop', 'missing') }}", r"Jinja source\(\) did not match"),
        ("select * from {{ source('shop', var('table')) }}", r"Unsupported arguments to Jinja source\(\)"),
        ("select * from {{ source('shop', 'customers')", r"Unclosed Jinja expression"),
    ],
)
def test_unresolvable_source_raises_flow_error(shop_manifest, sql, message):
    with pytest.raises(FlowError, match=message):
        resolve_model_sql(shop_manifest, sql)
