"""The compact schema call.

Intent: schema-one-call. One call returns table names, column names and types, token
kinds, primary keys and foreign keys, and any table note, with no sample values.
The server instructions tell the agent to start with that call. A result that omits
a foreign key the catalog holds fails.
"""

from __future__ import annotations

from conftest import open_gateway

from pseudogate.catalog import Catalog, Column, Table
from pseudogate.gateway import Gateway
from pseudogate.server import SELF_CONTAINED_CHARS, instructions
from pseudogate.tokens import TokenKey

FOREIGN_KEY = "fk:clinic.patients.id"
# A city stored in src/pseudogate/demo/shop.sql. describe_table returns it in a sample row.
SAMPLE_CITY = "Lakeview"
# The customers table note in src/pseudogate/demo/manifest.json.
CUSTOMERS_NOTE = "People who bought from the shop, one row each."


def _catalog() -> Catalog:
    patients = Table("clinic", "patients", [Column("id", "VARCHAR", primary=True)])
    visits = Table(
        "clinic",
        "visits",
        [
            Column("patient_id", "VARCHAR", primary=True, references=("clinic", "patients", "id")),
            Column("email", "VARCHAR", kind="EMAIL"),
            Column("reason", "VARCHAR"),
        ],
        description="One row per visit.",
    )
    return Catalog("postgres", [patients, visits], ["clinic"])


def test_schema_includes_every_foreign_key_the_catalog_holds():
    text = Gateway(None, _catalog(), TokenKey(b"k" * 32)).schema()
    visits = next(line for line in text.splitlines() if line.startswith("clinic.visits("))

    assert FOREIGN_KEY in visits
    assert "patient_id varchar pk " + FOREIGN_KEY in visits
    assert "email varchar token:EMAIL" in visits
    assert "One row per visit." in visits
    assert "Sample rows" not in text


def test_demo_shop_schema_has_keys_and_notes_and_no_sample_values(demo_duckdb, monkeypatch):
    gateway = open_gateway("duckdb", str(demo_duckdb), monkeypatch=monkeypatch)
    text = gateway.schema()
    customers = next(line for line in text.splitlines() if line.startswith("main.customers("))

    assert "full_name varchar token:PERSON" in customers
    assert "id integer pk" in customers
    assert CUSTOMERS_NOTE in customers
    assert SAMPLE_CITY not in text
    assert SAMPLE_CITY in gateway.describe_table("customers")
    assert "tokens: full_name (PERSON), email (EMAIL), phone (PHONE), birth_date (DATE)" in gateway.list_tables()
    gateway.backend.close()


def test_instructions_tell_the_agent_to_start_with_schema():
    shop = instructions("duckdb", demo="shop")
    clinic = instructions("duckdb", demo="clinic", phi=True)

    assert shop.startswith("pseudogate gives read-only SQL access to its demo shop on DuckDB. The data is made up. Start with schema.")
    assert "Start with schema." in shop[:SELF_CONTAINED_CHARS]
    assert "Start with schema." in clinic[:SELF_CONTAINED_CHARS]
