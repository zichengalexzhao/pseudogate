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


def test_nested_pivot_keeps_explicit_headings_but_does_not_turn_a_value_into_a_name():
    assert column_inputs(flow.read_manifest(SHOP), """
        with counts as (
            select * from (select city, email from "shop"."main"."stg_customers")
            pivot (count(*) for email in ('ada@example.com', 'sam@example.com' as returning_contact)) as p
        )
        select counts.*, 1 as source_count from counts
    """)[CONTACTS] == {"city": None, "returning_contact": None, "source_count": []}


def test_a_qualified_table_reference_keeps_its_physical_binding():
    assert column_inputs(flow.read_manifest(SHOP), """
        with __flow_table_0 as (select 'not a city' as city)
        select "shop"."main"."stg_customers".city from "shop"."main"."stg_customers"
    """)[CONTACTS] == {"city": [(STG_CUSTOMERS, "city")]}


def test_bigquery_table_paths_keep_case_while_columns_are_case_insensitive():
    manifest = flow.read_manifest(SHOP)
    manifest['metadata']['adapter_type'] = 'bigquery'
    manifest['nodes'][STG_CUSTOMERS].update(
        alias='Stg_Customers', compiled_code='select city from `shop.main.customers`'
    )
    assert column_inputs(manifest, 'select c.CITY from `shop.main.Stg_Customers` as c')[CONTACTS] == {
        'city': [(STG_CUSTOMERS, 'city')]
    }
    assert column_inputs(manifest, 'select c.CITY from `shop.main.stg_customers` as c')[CONTACTS] == {
        'city': None
    }


def test_set_filters_and_exists_do_not_add_projected_inputs_from_their_subqueries():
    assert column_inputs(flow.read_manifest(SHOP), """
        select city, exists(select email from "shop"."main"."stg_customers") as has_contact
        from "shop"."main"."stg_customers"
        except select full_name, false from "shop"."main"."stg_customers"
        intersect select phone, false from "shop"."main"."stg_customers"
    """)[CONTACTS] == {"city": [(STG_CUSTOMERS, "city")], "has_contact": []}


def test_using_and_natural_join_keys_follow_the_side_that_supplies_the_output():
    manifest = flow.read_manifest(SHOP)
    assert column_inputs(manifest, """
        with a as (select city as contact from "shop"."main"."stg_customers"),
             b as (select email as contact from "shop"."main"."stg_customers")
        select * from a left join b using (contact)
    """)[CONTACTS] == {"contact": [(STG_CUSTOMERS, "city")]}
    assert column_inputs(manifest, """
        with a as (select city as contact from "shop"."main"."stg_customers"),
             b as (select email as contact from "shop"."main"."stg_customers")
        select contact from a natural right join b
    """)[CONTACTS] == {"contact": [(STG_CUSTOMERS, "email")]}
    assert column_inputs(manifest, """
        with a as (select city as contact from "shop"."main"."stg_customers"),
             b as (select email as contact from "shop"."main"."stg_customers")
        select contact from a full join b using (contact)
    """)[CONTACTS] == {"contact": [(STG_CUSTOMERS, "city"), (STG_CUSTOMERS, "email")]}


def test_an_unknown_star_keeps_other_known_output_names():
    assert column_inputs(flow.read_manifest(SHOP), """
        with customers as (select city from "shop"."main"."stg_customers"),
             unknown_orders as (select * from raw.orders)
        select unknown_orders.*, customers.*, (customers.city) from customers cross join unknown_orders
    """)[CONTACTS] == {"city": None}
    assert column_inputs(flow.read_manifest(SHOP), """
        with customers as (select city from "shop"."main"."stg_customers"),
             unknown_orders as (select * from raw.orders)
        select unknown_orders.*, customers.* from customers cross join unknown_orders
    """)[CONTACTS] == {"city": [(STG_CUSTOMERS, "city")]}
    assert column_inputs(flow.read_manifest(SHOP), """
        select (city) from "shop"."main"."stg_customers"
    """)[CONTACTS] == {"city": [(STG_CUSTOMERS, "city")]}


def test_a_documented_column_and_equivalent_sql_spelling_emit_one_row():
    manifest = flow.read_manifest(SHOP)
    manifest["nodes"][CONTACTS]["columns"] = {"City": {"name": "City"}}
    manifest["nodes"][CONTACTS]["compiled_code"] = 'select city from "shop"."main"."stg_customers"'
    assert flow.graph(flow.follow(manifest, []))["columns"][CONTACTS] == [
        {"column": "City", "from": [{"node": STG_CUSTOMERS, "column": "city"}]},
    ]


def test_a_schema_qualified_column_can_read_the_unaliased_catalog_table():
    assert column_inputs(flow.read_manifest(SHOP), """
        select main.stg_customers.city from "shop"."main"."stg_customers"
    """)[CONTACTS] == {"city": [(STG_CUSTOMERS, "city")]}


def test_bigquery_inner_using_outputs_the_left_key_not_its_match():
    manifest = flow.read_manifest(SHOP)
    manifest["metadata"]["adapter_type"] = "bigquery"
    manifest["nodes"][STG_CUSTOMERS]["compiled_code"] = 'select city, email from `shop.main.customers`'
    for projection in ('*', 'contact'):
        assert column_inputs(manifest, f"""
            with a as (select city as contact from `shop.main.stg_customers`),
                 b as (select email as contact from `shop.main.stg_customers`)
            select {projection} from a inner join b using (contact)
        """)[CONTACTS] == {"contact": [(STG_CUSTOMERS, "city")]}


def test_union_by_name_lists_columns_from_both_arms_without_guessing_inputs():
    assert column_inputs(flow.read_manifest(SHOP), """
        select city from "shop"."main"."stg_customers"
        union all by name
        select email as sample_email from "shop"."main"."stg_customers"
    """)[CONTACTS] == {"city": None, "sample_email": None}


def test_unpivot_keeps_named_outputs_while_leaving_inputs_unresolved():
    assert column_inputs(flow.read_manifest(SHOP), """
        select * from (select city, email, phone from "shop"."main"."stg_customers")
        unpivot (contact for channel in (email, phone)) as p
    """)[CONTACTS] == {"city": None, "channel": None, "contact": None}


def test_bigquery_by_name_lists_only_headings_selected_by_set_modifiers():
    manifest = flow.read_manifest(SHOP)
    manifest["metadata"]["adapter_type"] = "bigquery"
    for modifier, expected in [
        ("INNER UNION ALL BY NAME", {"city": None}),
        ("LEFT OUTER UNION ALL BY NAME", {"city": None, "left_city": None}),
        ("FULL OUTER UNION ALL BY NAME ON (city)", {"city": None}),
    ]:
        assert column_inputs(manifest, f"""
            select city, city as left_city from `shop.main.stg_customers`
            {modifier}
            select city, city as right_city from `shop.main.stg_customers`
        """)[CONTACTS] == expected


def test_a_by_name_arm_with_an_unknown_star_does_not_make_a_join_unambiguous():
    manifest = flow.read_manifest(SHOP)
    manifest["metadata"]["adapter_type"] = "bigquery"
    manifest["nodes"][STG_CUSTOMERS]["compiled_code"] = 'select city, email from `shop.main.customers`'
    assert column_inputs(manifest, """
        with recent as (
            select * from outside.orders
            full outer union all by name
            select email from `shop.main.stg_customers`
        )
        select city, c.city as known_city from `shop.main.stg_customers` as c cross join recent
    """)[CONTACTS] == {"city": None, "known_city": [(STG_CUSTOMERS, "city")]}
