"""Every table is read through the columns its catalog holds.

Intent (the plan's "Checked columns" part): the catalog loads once at startup, and a column a
migration adds later, such as customer_email on orders, came back raw through SELECT * or by
name, never checked by a name rule or its values, until a restart. Now a column the catalog does
not hold is unknown to the agent until a catalog reload checks it (test_catalog_reload.py), and
on DuckDB until a restart. Each table clause that ran on a table without personal columns keeps
running, and one that cannot be kept is refused with its name. The data is the made-up demo shop
and clinic.
"""

from __future__ import annotations

import duckdb
import pytest
import sqlglot
from conftest import POSTGRES_DSN, TOP_CUSTOMER, expected_token, open_gateway, table_rows
from sqlglot import exp

from pseudogate.backends import DuckDBBackend
from pseudogate.catalog import Catalog, Column, Table
from pseudogate.demo import build_demo_duckdb
from pseudogate.gateway import GatewayError
from pseudogate.refusal import Refused
from pseudogate.rewrite import rewrite

ORDER_COLUMNS = ["id", "customer_id", "ordered_on", "total", "status"]  # orders in src/pseudogate/demo/shop.sql
SCHEMA = {"duckdb": "main", "postgres": "public"}
# The added column holds a made-up customer's email, which must never come back.
LATE_EMAIL = TOP_CUSTOMER["email"]
ADD_LATE_COLUMN = f"ALTER TABLE orders ADD COLUMN customer_email VARCHAR DEFAULT '{LATE_EMAIL}'"


def read_late_column(gateway, whole_row: str) -> tuple:
    star = gateway.query("SELECT * FROM orders", "run_query")
    whole = gateway.run_query(f"SELECT {whole_row}(o) FROM orders o WHERE id = 1000")
    with pytest.raises(GatewayError) as named:
        gateway.run_query("SELECT customer_email FROM orders")
    return star, whole, str(named.value)


def altered_after_startup(path, alter: str, monkeypatch, *options: str):
    """A gateway on a DuckDB file whose table changed after the catalog loaded."""
    gateway = open_gateway("duckdb", str(path), *options, monkeypatch=monkeypatch)
    # The server holds the file open read-only, so the table changes between two openings of
    # it, under the catalog loaded from the first.
    gateway.backend.close()
    with duckdb.connect(str(path)) as con:
        con.execute(alter)
    gateway.backend = DuckDBBackend(str(path))
    return gateway


def test_a_duckdb_column_added_after_startup_does_not_come_back(tmp_path, monkeypatch):
    gateway = altered_after_startup(build_demo_duckdb(tmp_path / "shop.duckdb"), ADD_LATE_COLUMN, monkeypatch)
    try:
        star, whole, named = read_late_column(gateway, "to_json")
    finally:
        gateway.backend.close()
    assert star.columns == ORDER_COLUMNS
    assert "customer_email" not in whole
    assert named.startswith(
        "The database rejected the query. Column customer_email is not in main.orders. "
        "Its columns: id, customer_id, ordered_on, total, status."
    )
    assert LATE_EMAIL not in str(star.rows) + whole + named


def test_a_postgres_column_added_after_startup_comes_back_only_as_a_token_once_checked(postgres_demo, monkeypatch):
    # The catalog refresh part (test_catalog_reload.py) reads the catalog again when a query
    # names a column it lacks, so the column comes back named, and as its token.
    import psycopg

    gateway = open_gateway("postgres", postgres_demo, monkeypatch=monkeypatch)
    try:
        with psycopg.connect(POSTGRES_DSN, autocommit=True) as owner:
            owner.execute("SET lock_timeout = '10s'")
            # A constant default fills every row without rewriting the table, so the demo rows
            # keep their order for the tests that follow.
            owner.execute(ADD_LATE_COLUMN)
        try:
            star = gateway.query("SELECT * FROM orders", "run_query")
            whole = gateway.run_query("SELECT to_jsonb(o) FROM orders o WHERE id = 1000")
            named = table_rows(gateway.run_query("SELECT customer_email FROM orders WHERE id = 1000"))
        finally:
            with psycopg.connect(POSTGRES_DSN, autocommit=True) as owner:
                owner.execute("SET lock_timeout = '10s'")
                owner.execute("ALTER TABLE orders DROP COLUMN customer_email")
    finally:
        gateway.backend.close()
    assert star.columns == ORDER_COLUMNS
    assert "customer_email" not in whole
    assert named == [[expected_token("EMAIL", LATE_EMAIL)]]
    assert LATE_EMAIL not in str(star.rows) + whole


def test_phi_mode_leaves_out_a_column_added_after_startup(tmp_path, monkeypatch):
    # A table whose columns PHI mode all passes as values was sent by name before, so a column
    # added later came back with no change.
    path = build_demo_duckdb(tmp_path / "clinic.duckdb", "clinic")
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE stay_lengths AS SELECT length_of_stay_days, count(*) AS visits FROM visits GROUP BY 1")
    add_ssn = "ALTER TABLE stay_lengths ADD COLUMN patient_ssn VARCHAR DEFAULT '000-12-3456'"
    gateway = altered_after_startup(path, add_ssn, monkeypatch, "--phi")
    try:
        result = gateway.query("SELECT * FROM stay_lengths", "run_query")
    finally:
        gateway.backend.close()
    assert result.columns == ["length_of_stay_days", "visits"]
    assert "000-12-3456" not in str(result.rows)


def test_a_column_renamed_after_startup_is_answered_as_a_changed_table(tmp_path, monkeypatch):
    # From the review of this change: the subquery still lists a column the table has lost, so
    # every query on the table fails until a restart, and the database's own error named the
    # column's unchecked new name with no cause or remedy.
    path = build_demo_duckdb(tmp_path / "shop.duckdb")
    gateway = altered_after_startup(path, "ALTER TABLE orders RENAME COLUMN status TO state", monkeypatch)
    try:
        with pytest.raises(GatewayError) as changed:
            gateway.run_query("SELECT count(*) FROM orders")
    finally:
        gateway.backend.close()
    assert str(changed.value) == (
        "The database rejected the query. Column status of main.orders is no longer in the database: the table "
        "changed after pseudogate started, and pseudogate reads only the columns it checked then. Restart "
        "pseudogate to read the table again."
    )


# Each answer is typed from the demo shop: 146 orders; order 1000 is customer 1's, returned,
# 158.21 on 2025-04-28; customer 7 has 1 returned, 1 shipped and 10 delivered orders.
KEPT_CLAUSES = {
    "common": [
        ("SELECT order_id, buyer FROM orders AS o (order_id, buyer) WHERE order_id = 1000", [["1000", "1"]]),
        ("SELECT count(*) FROM orders WITH (NOLOCK)", [["146"]]),
    ],
    "duckdb": [
        ("SELECT count(*) FROM orders TABLESAMPLE reservoir(5 ROWS) REPEATABLE (42)", [["5"]]),
        ("SELECT count(*) FROM orders AS o TABLESAMPLE 100%", [["146"]]),
        ("SELECT count(*) FROM orders USING SAMPLE reservoir(5 ROWS) REPEATABLE (42)", [["5"]]),
        (
            "SELECT * FROM orders UNPIVOT (amount FOR measure IN (total)) WHERE id = 1000",
            [["1000", "1", "2025-04-28", "returned", "total", "158.21"]],
        ),
        (
            "SELECT * FROM orders PIVOT (count(*) FOR status IN ('returned', 'shipped', 'delivered') "
            "GROUP BY customer_id) WHERE customer_id = 7",
            [["7", "1", "1", "10"]],
        ),
    ],
    "postgres": [
        ("SELECT count(*) FROM orders TABLESAMPLE SYSTEM (0)", [["0"]]),
        ("SELECT count(*) FROM orders TABLESAMPLE BERNOULLI (100) REPEATABLE (7)", [["146"]]),
        ("SELECT count(*) FROM ONLY orders", [["146"]]),
    ],
}


@pytest.mark.parametrize("kind", ["common", "duckdb", "postgres"])
def test_table_clauses_on_a_table_without_personal_columns_keep_running(gateway, backend_source, kind):
    if kind not in ("common", backend_source[0]):
        pytest.skip("for the other database")
    for sql, rows in KEPT_CLAUSES[kind]:
        assert table_rows(gateway.run_query(sql)) == rows, sql


def test_with_ordinality_on_a_table_is_refused_by_name(gateway, backend_source):
    with pytest.raises(GatewayError) as refused:
        gateway.run_query("SELECT * FROM orders WITH ORDINALITY")
    assert refused.value.reason == "table-clause"
    assert str(refused.value) == (
        f"WITH ORDINALITY is not supported on {SCHEMA[backend_source[0]]}.orders: pseudogate reads every table "
        "through a subquery of the columns it serves, and the clause cannot be kept there. Leave it out."
    )


@pytest.fixture
def bigquery_catalog(demo_duckdb):
    backend = DuckDBBackend(str(demo_duckdb))
    tables = backend.load_catalog([]).tables
    backend.close()
    for table in tables:
        table.schema, table.database = "shop", "demo-project"
    return Catalog("bigquery", tables, search_schemas=["shop"], database="demo-project")


@pytest.mark.parametrize(
    ("clause", "arg"),
    [
        ("FOR SYSTEM_TIME AS OF TIMESTAMP '2025-06-01 00:00:00+00'", "version"),
        ("TABLESAMPLE SYSTEM (10 PERCENT)", "sample"),
    ],
)
def test_bigquery_clauses_stay_on_the_table_inside_the_subquery(bigquery_catalog, clause, arg):
    # The live BigQuery tests run the same clauses against BigQuery itself.
    sent = rewrite(f"SELECT count(*) FROM orders {clause}", bigquery_catalog, max_rows=100).sql
    read = sqlglot.parse_one(sent, read="bigquery").args["from_"].this
    inner = read.this.args["from_"].this
    assert isinstance(read, exp.Subquery) and read.alias == "orders"
    assert [column.name for column in read.this.expressions] == ORDER_COLUMNS
    assert (inner.catalog, inner.db, inner.name) == ("demo-project", "shop", "orders")
    assert inner.args.get(arg) is not None


def test_a_column_written_with_its_schema_still_finds_a_plain_table(gateway, backend_source):
    schema = SCHEMA[backend_source[0]]
    rows = gateway.run_query(f"SELECT {schema}.orders.id FROM orders ORDER BY 1 LIMIT 2")
    assert table_rows(rows) == [["1000"], ["1001"]]


def two_schemas_catalog() -> Catalog:
    """main.orders and an archive.orders beside it, as a Postgres or DuckDB server can hold."""
    columns = [Column("id", "integer"), Column("customer_id", "integer")]
    tables = [Table("main", "orders", list(columns)), Table("archive", "orders", list(columns))]
    return Catalog("duckdb", tables, search_schemas=["main"], database="shop")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT count(*) FROM main.orders, archive.orders",
        # Unqualified, archive.orders.id would find the inner table and compare it with itself.
        "SELECT count(*) FROM main.orders WHERE EXISTS "
        "(SELECT 1 FROM archive.orders WHERE archive.orders.id = main.orders.id)",
    ],
)
def test_two_tables_of_one_name_without_aliases_are_refused(sql):
    with pytest.raises(Refused) as refused:
        rewrite(sql, two_schemas_catalog(), max_rows=100)
    assert refused.value.reason == "table-alias"
    assert refused.value.message == (
        "archive.orders and main.orders are both read without an alias, and pseudogate names each table it "
        "reads by its name alone, so the two would share one name. Give each its own alias, such as "
        "main.orders AS a, and name their columns through the aliases."
    )


def test_two_tables_of_one_name_in_separate_selects_still_run():
    sql = "SELECT count(*) FROM main.orders UNION ALL SELECT count(*) FROM archive.orders"
    read = rewrite(sql, two_schemas_catalog(), max_rows=100).tables
    assert [table.display_name for table in read] == ["main.orders", "archive.orders"]


# Intent: ORDER BY on a token column is refused, through a position into * too (test_gateway's
# TOKEN_MATH). A position counts the columns the subquery serves, which the review of this change
# found it did not: a hidden column the subquery leaves out, or a load-time column it adds, moved
# the sort onto the wrong column.
def test_a_position_into_star_skips_a_hidden_column():
    columns = [
        Column("id", "INTEGER"),
        Column("api_key", "VARCHAR", hidden="name"),
        Column("email", "VARCHAR", kind="EMAIL"),
    ]
    catalog = Catalog("duckdb", [Table("main", "customers", columns)], search_schemas=["main"], database="shop")
    with pytest.raises(Refused) as refused:
        rewrite("SELECT * FROM customers ORDER BY 2", catalog, max_rows=100)
    assert refused.value.reason == "token-math"


def test_a_position_into_star_counts_a_load_time_column_the_query_names():
    loads = Table(
        "shop", "orders", [Column("id", "INT64"), Column("total", "NUMERIC")], database="demo-project",
        pseudo_columns=("_PARTITIONTIME", "_PARTITIONDATE"),
    )
    customers = Table(
        "shop", "customers", [Column("id", "INT64"), Column("email", "STRING", kind="EMAIL"), Column("city", "STRING")],
        database="demo-project",
    )
    catalog = Catalog("bigquery", [loads, customers], search_schemas=["shop"], database="demo-project")
    # orders serves id, total and pseudogate_partitiondate, so email is fifth and customers.id fourth.
    query = "SELECT * FROM orders o JOIN customers c ON c.id = o.id WHERE o._PARTITIONDATE = '2026-01-02' ORDER BY {}"
    with pytest.raises(Refused) as refused:
        rewrite(query.format(5), catalog, max_rows=100)
    assert refused.value.reason == "token-math"
    assert "ORDER BY 4" in rewrite(query.format(4), catalog, max_rows=100).sql


# Intent: the output columns a query builds, from typed text among other ways, are found so a
# cleaner marks a personal value there instead of giving its token (test_free_text's
# test_which_output_columns_the_query_builds). Those positions count the columns the subquery
# serves too: a load-time column the query names is one of the table's, not a built value.
def load_time_catalog() -> Catalog:
    orders = Table(
        "shop", "orders", [Column("id", "INT64"), Column("total", "NUMERIC")], database="demo-project",
        pseudo_columns=("_PARTITIONTIME", "_PARTITIONDATE"),
    )
    return Catalog("bigquery", [orders], search_schemas=["shop"], database="demo-project")


def test_typed_text_after_a_star_counts_a_load_time_column_the_query_names():
    sql = "SELECT *, 'kenji.bauer' || '@example.com' FROM orders WHERE _PARTITIONDATE = '2026-01-02'"
    # orders serves id, total and pseudogate_partitiondate before the typed text.
    assert rewrite(sql, load_time_catalog(), max_rows=100).built_outputs == (False, False, False, True)


def test_a_load_time_column_the_query_reads_is_not_built():
    sql = "SELECT id, _PARTITIONDATE FROM orders WHERE _PARTITIONDATE = '2026-01-02'"
    assert rewrite(sql, load_time_catalog(), max_rows=100).built_outputs == ()
