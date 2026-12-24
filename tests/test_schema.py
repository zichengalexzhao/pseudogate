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


# Comments on shop.sql columns, typed from that file. customers.email has none.
CITY_COMMENT = "City from the shipping address, as the shopper typed it."
SIGNUP_COMMENT = "Day the shopper created an account."
DBT_EMAIL_NOTE = "Email address the customer signed up with."  # src/pseudogate/demo/manifest.json


def test_a_column_comment_from_the_database_appears_in_schema(gateway):
    """Intent: descriptions raise SQL agents' accuracy, so schema shows each column's comment (DuckDB and Postgres)."""
    line = next(l for l in gateway.schema().splitlines() if ".customers(" in l)

    assert f'"{CITY_COMMENT}"' in line
    assert f'"{SIGNUP_COMMENT}"' in line
    assert "\n" not in line


def test_a_dbt_description_does_not_replace_a_database_comment(backend_source, monkeypatch, tmp_path):
    """Intent: precedence as BigQuery descriptions have it: a dbt description fills only an empty one."""
    from conftest import open_gateway
    from pseudogate.demo import DEMO_CONFIG

    manifest = DEMO_CONFIG.parent / "manifest.json"
    gateway = open_gateway(*backend_source, "--dbt-manifest", str(manifest), monkeypatch=monkeypatch)
    try:
        line = next(l for l in gateway.schema().splitlines() if ".customers(" in l)
        assert f'"{CITY_COMMENT}"' in line
        assert "City of the shipping address." not in line
        assert f'"{DBT_EMAIL_NOTE}"' in line
    finally:
        gateway.backend.close()


def test_a_column_note_is_cut_at_120_characters_on_one_line():
    long_note = "word " * 60 + "\nsecond line"
    table = Table("main", "t", [Column("a", "VARCHAR", description=long_note), Column("b", "INTEGER")])
    text = Gateway(None, Catalog("duckdb", [table], ["main"]), TokenKey(b"k" * 32)).schema()

    assert len(text.splitlines()) == 1
    note = text.split('"')[1]
    assert len(note) == 120 and note.endswith("...")
    assert '..., b integer)' not in text and '...", b integer)' in text


def test_a_column_note_goes_through_the_free_text_cleaner():
    class Masker:
        def clean_text(self, text):
            return text.replace("jo@example.com", "EMAIL_0123456789abcdef")

    table = Table("main", "t", [Column("a", "VARCHAR", description="Ask jo@example.com first.")])
    gateway = Gateway(None, Catalog("duckdb", [table], ["main"]), TokenKey(b"k" * 32), cleaner=Masker())

    assert 'a varchar "Ask EMAIL_0123456789abcdef first."' in gateway.schema()
