"""The approved editor plan needs immediate inputs for every named dbt output, not just labelled outputs."""

from pathlib import Path

from pseudogate import flow

SHOP = Path(__file__).parent / "fixtures" / "flow" / "manifest.json"
CUSTOMERS = "source.shop_demo.shop.customers"
ORDERS = "source.shop_demo.shop.orders"
NEWSLETTER = "source.shop_demo.shop.newsletter_signups"
STG_CUSTOMERS = "model.shop_demo.stg_customers"
STG_ORDERS = "model.shop_demo.stg_orders"
SPEND = "model.shop_demo.ai_customer_spend"
CONTACTS = "model.shop_demo.ai_customer_contacts"
DIRECTORY = "model.shop_demo.customer_directory"


def inputs(document):
    return {
        node: {entry["column"]: None if entry["from"] is None else [
            (parent["node"], parent["column"]) for parent in entry["from"]
        ] for entry in columns}
        for node, columns in document["columns"].items()
    }


def column_inputs(manifest, sql=None):
    if sql is not None:
        manifest["nodes"][CONTACTS]["compiled_code"] = sql
    return inputs(flow.graph(flow.follow(manifest, [])))


def test_the_shop_graph_lists_all_columns_and_their_direct_inputs():
    # This manifest was compiled from examples/shop_dbt. COUNT(column) reads its argument; COUNT(*) does not.
    assert column_inputs(flow.read_manifest(SHOP)) == {
        CUSTOMERS: {"id": [], "full_name": [], "email": [], "phone": [], "birth_date": [], "city": [], "signed_up_on": []},
        ORDERS: {"id": [], "customer_id": [], "ordered_on": [], "total": [], "status": []},
        NEWSLETTER: {"email": [], "signed_up_on": [], "source": []},
        STG_CUSTOMERS: {
            "id": [(CUSTOMERS, "id")], "full_name": [(CUSTOMERS, "full_name")],
            "email": [(CUSTOMERS, "email")], "phone": [(CUSTOMERS, "phone")],
            "birth_date": [(CUSTOMERS, "birth_date")], "city": [(CUSTOMERS, "city")],
        },
        STG_ORDERS: {
            "id": [(ORDERS, "id")], "customer_id": [(ORDERS, "customer_id")],
            "ordered_on": [(ORDERS, "ordered_on")], "total": [(ORDERS, "total")], "status": [(ORDERS, "status")],
        },
        CONTACTS: {"city": [(STG_CUSTOMERS, "city")], "customers": [], "sample_email": [(STG_CUSTOMERS, "email")]},
        SPEND: {
            "customer_key": [(STG_CUSTOMERS, "email")], "city": [(STG_CUSTOMERS, "city")],
            "orders": [(STG_ORDERS, "id")], "total_spent": [(STG_ORDERS, "total")],
        },
        DIRECTORY: {
            "id": [(STG_CUSTOMERS, "id")], "display_name": [(STG_CUSTOMERS, "full_name")],
            "city": [(STG_CUSTOMERS, "city")],
        },
    }


def test_a_named_output_with_an_unknown_input_is_not_a_constant_or_a_guess():
    manifest = flow.read_manifest(SHOP)
    assert column_inputs(manifest, """
        select c.city, count(*) as customers, max(c.preferred_city) as preferred_city
        from "shop"."main"."stg_customers" as c
        group by c.city
    """)[CONTACTS] == {"city": [(STG_CUSTOMERS, "city")], "customers": [], "preferred_city": None}


def test_an_unlisted_relation_cannot_be_matched_by_its_short_name():
    assert column_inputs(flow.read_manifest(SHOP), """
        select c.city from "archive"."main"."stg_customers" as c
    """)[CONTACTS] == {"city": None}


def test_a_star_does_not_expose_an_unnamed_literal_as_a_column_name():
    assert column_inputs(flow.read_manifest(SHOP), """
        select * from (select 'ada@example.com', count(*) as customers from "shop"."main"."stg_customers") as counts
    """)[CONTACTS] == {"customers": []}


def test_declared_outputs_of_an_uncompiled_model_are_not_followed():
    manifest = flow.read_manifest(SHOP)
    node = manifest["nodes"][CONTACTS]
    del node["compiled_code"]
    node["columns"] = {name: {"name": name} for name in ("city", "customers", "sample_email")}
    assert column_inputs(manifest)[CONTACTS] == {"city": None, "customers": None, "sample_email": None}


def test_inputs_pass_through_cte_aliases_and_union_positions():
    assert column_inputs(flow.read_manifest(SHOP), """
        with contacts as (
            select full_name as contact, city from "shop"."main"."stg_customers"
            union all
            select email, city from "shop"."main"."stg_customers"
        )
        select *, contact || ': ' || city as description from contacts
    """)[CONTACTS] == {
        "contact": [(STG_CUSTOMERS, "email"), (STG_CUSTOMERS, "full_name")],
        "city": [(STG_CUSTOMERS, "city")],
        "description": [(STG_CUSTOMERS, "city"), (STG_CUSTOMERS, "email"), (STG_CUSTOMERS, "full_name")],
    }
