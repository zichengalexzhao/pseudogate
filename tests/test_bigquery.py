"""BigQuery: the dry-run byte cap and tokens computed by BigQuery itself.

Intent: a BigQuery query over the byte cap is refused before it runs, and so is a pseudogate
reveal lookup, PHI mode reads BigQuery's keys, (the plan's query time limit) a job that runs
past query_timeout is answered at the limit, carries BigQuery's own job timeout and is
cancelled, and reading every table through the subquery of its checked columns scans no more
bytes than reading the table directly, and (the plan's catalog refresh part) a catalog reload
gives a column added after startup its policy tag's kind and a new table its keys, keeps
unqualified names in the startup dataset, and reads the tables' descriptions several at a time,
and (its review) the value check reads the last rows of a table too, and (the plan's safe-parts
part) a year part gives the demo shop's average age, is filtered and grouped and stays out of
SELECT *, and a 3-digit ZIP part gives 000 for a small area, on BigQuery too, and (the plan's
search-dialects part) a keyword search on cleaned text runs on BigQuery: its LIKE keeps case and
its ILIKE ignores it, no job holds the term, the matching digests reach the second query as an
array parameter, and max_bytes counts both of the search's queries. The safe-parts-domain plan also checks whole-table email domain groups and that SELECT *
leaves out the part. The stand-in tests show
the order of jobs the gateway sends; the live tests run against a real BigQuery project and are
skipped unless PSEUDOGATE_TEST_BIGQUERY_PROJECT names one (a free sandbox project is enough).
Set PSEUDOGATE_TEST_BIGQUERY_ACCESS_TOKEN to use an access token instead of Application Default
Credentials.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import secrets
import threading
import time
import uuid
from types import SimpleNamespace

import duckdb
import pytest
import sqlglot
from conftest import (
    CUSTOMER_COUNT,
    JOIN_OF_FIVE,
    ORDER_COUNT,
    ORDER_DATES,
    SIGNUPS_FROM_CUSTOMERS,
    STATUS_VALUES,
    TEST_KEY,
    TOP_CUSTOMER,
    expected_token,
    stopped_after,
    table_rows,
)
from leakfuzz import preview_leaks
from preview_cases import PREVIEWS, Shop, assert_answer, assert_originals_refused

from pseudogate import backends, phi
from pseudogate.audit import AuditLog
from pseudogate.backends import BigQueryBackend, BigQuerySettings, DuckDBBackend, MissingColumn, human_bytes
from pseudogate.catalog import Catalog, Table
from pseudogate.cli import _apply_phi_detected
from pseudogate.config import load_settings
from pseudogate.demo import DEMO_CONFIG
from pseudogate.fakes import Fakes
from pseudogate.freetext import Cleaner, PatternDetector
from pseudogate.gateway import Gateway, GatewayError, missing_column_answer
from pseudogate.groups import Rule
from pseudogate.hints import ValueHints
from pseudogate.labels import apply_labels, labels_from_config
from pseudogate.parts import apply_parts, rules_from_config
from pseudogate.refresh import Refresh, Rules
from pseudogate.reveal import look_up
from pseudogate.rewrite import rewrite
from pseudogate.tokens import BIGQUERY_PARAM_NAMES, TokenKey, token_sql
from pseudogate.valuescan import ValueScan

BIGQUERY_PROJECT = os.environ.get("PSEUDOGATE_TEST_BIGQUERY_PROJECT")
BIGQUERY_DATASET = f'{os.environ.get("PSEUDOGATE_TEST_BIGQUERY_DATASET", "pseudogate_demo")}_{uuid.uuid4().hex}'
GIGABYTE = 1_000_000_000


def labelled(tables: list[Table]) -> list[Table]:
    apply_labels(tables, labels_from_config(load_settings(DEMO_CONFIG).personal))
    return tables


class DryRunOnly:
    """Stands in for the BigQuery client: records each job and answers dry runs only."""

    def __init__(self, scanned: int, statement_type: str = "SELECT", schema: list | None = None):
        self.scanned = scanned
        self.statement_type = statement_type
        self.schema = schema
        self.jobs = []

    def query(self, sql, job_config, **limits):
        self.jobs.append(job_config)
        if not job_config.dry_run:
            raise AssertionError("a query ran past the dry run")
        return SimpleNamespace(
            statement_type=self.statement_type, total_bytes_processed=self.scanned, schema=self.schema
        )


class StillRunning(DryRunOnly):
    """Stands in for the BigQuery client: dry runs pass, and each job runs until it is cancelled.
    As with BigQuery, the wait for a job's rows ends only when the job does, whatever its
    timeout, and a cancel request is answered only once the test lets it."""

    def __init__(self):
        super().__init__(scanned=10)
        self.cancelled = []
        self.job_ended = threading.Event()
        self.answer_cancel = threading.Event()

    def query(self, sql, job_config):
        if job_config.dry_run:
            return super().query(sql, job_config)
        self.jobs.append(job_config)
        ended = self.job_ended

        class Job:
            job_id, project, location = "stop_job", "demo-project", "US"

            def result(self, **options):
                from google.api_core.exceptions import BadRequest

                ended.wait(10)
                raise BadRequest("Job execution was cancelled: User requested cancellation")

        return Job()

    def cancel_job(self, job_id, **options):
        self.cancelled.append(job_id)
        self.answer_cancel.wait(10)
        self.job_ended.set()


class FinishesInTime(DryRunOnly):
    """Stands in for the BigQuery client: dry runs pass, and each job counts the demo orders in
    0.2 s, as BigQuery names an unnamed count."""

    def __init__(self):
        super().__init__(scanned=10)
        self.cancelled = []

    def query(self, sql, job_config):
        if job_config.dry_run:
            return super().query(sql, job_config)
        self.jobs.append(job_config)

        class Job:
            job_id, project, location = "count_job", "demo-project", "US"

            def result(self, **options):
                from google.cloud.bigquery import SchemaField
                from google.cloud.bigquery.table import Row

                class Rows(list):
                    schema = [SchemaField("f0_", "INTEGER")]

                # A job takes time: one already done when the wait starts would hide a deadline
                # that has already passed.
                time.sleep(0.2)
                return Rows([Row((ORDER_COUNT,), {"f0_": 0})])

        return Job()

    def cancel_job(self, job_id, **options):
        self.cancelled.append(job_id)


@pytest.fixture
def stand_in_gateway(demo_duckdb):
    def build(client, **settings):
        backend = DuckDBBackend(str(demo_duckdb))
        tables = backend.load_catalog([]).tables
        backend.close()
        for table in tables:
            table.schema, table.database = "shop", "demo-project"
        catalog = Catalog("bigquery", labelled(tables), search_schemas=["shop"], database="demo-project")
        backend = BigQueryBackend(
            BigQuerySettings(project="demo-project", datasets=["shop"], max_bytes=GIGABYTE, **settings), client=client
        )
        return Gateway(backend, catalog, TokenKey(TEST_KEY.encode()))

    return build


def test_preview_sql_rewrites_and_originals_never_start_a_bigquery_dry_run(stand_in_gateway):
    """VEIL-486: parser coverage only; hosted result parity needs the sandbox test."""
    client = DryRunOnly(scanned=0)
    gateway = stand_in_gateway(client)
    assert_originals_refused(gateway, "bigquery", client.jobs)
    with pytest.raises(GatewayError) as refused:
        gateway.run_query("SELECT ANY_VALUE(email HAVING MIN email) FROM customers")
    assert refused.value.reason == "token-math"
    assert "HAVING MIN" in str(refused.value)
    assert client.jobs == []
    for preview in PREVIEWS.values():
        ready = rewrite(preview.sql, gateway.catalog, max_rows=100)
        parsed = sqlglot.parse_one(ready.sql, read="bigquery")
        assert ready.uses_key
        assert tuple(parsed.named_selects) == preview.columns


def test_query_over_the_byte_cap_is_refused_before_it_runs(stand_in_gateway):
    client = DryRunOnly(scanned=5 * GIGABYTE)
    with pytest.raises(GatewayError, match="Refused before running: this query would scan 5.0 GB, over the limit of 1.0 GB"):
        stand_in_gateway(client).run_query("SELECT * FROM orders")
    assert [job.dry_run for job in client.jobs] == [True]


def test_the_historical_domain_statement_obeys_the_byte_cap_and_reports_its_job(stand_in_gateway):
    # The review choice puts eligibility and result in the same historical, byte-capped SELECT.
    from google.cloud.bigquery import SchemaField
    from google.cloud.bigquery.table import Row

    class DomainJob(DryRunOnly):
        def __init__(self, estimated):
            super().__init__(estimated)
            self.sql = []

        def query(self, sql, job_config, **limits):
            self.sql.append(sql)
            if job_config.dry_run:
                return super().query(sql, job_config, **limits)
            self.jobs.append(job_config)

            class Rows(list):
                schema = [SchemaField(name, "INTEGER") for name in ("n", "present", "failed")]

            return SimpleNamespace(
                total_bytes_processed=880_000_000,
                result=lambda **options: Rows([Row((14, 1, None), {"n": 0, "present": 1, "failed": 2})]),
            )

    sql = ("SELECT count(*) AS n FROM customers FOR SYSTEM_TIME AS OF TIMESTAMP '2026-12-01 00:00:00+00' "
           "WHERE email_domain = 'example.com'")
    for estimate in (900_000_000, 1_100_000_000):
        client = DomainJob(estimate)
        gateway = stand_in_gateway(client)
        apply_parts(gateway.catalog.tables, rules_from_config({"customers.email": "domain"}))
        if estimate < GIGABYTE:
            answer = gateway.run_query(sql)
            assert table_rows(answer) == [["14"]] and "Scanned 880.0 MB." in answer
            assert [job.maximum_bytes_billed for job in client.jobs if not job.dry_run] == [GIGABYTE]
        else:
            with pytest.raises(GatewayError, match="this query would scan 1.1 GB") as refused:
                gateway.run_query(sql)
            assert refused.value.reason == "byte-cap"
            assert [bool(job.dry_run) for job in client.jobs] == [True]
        assert client.sql == [client.sql[0]] * len(client.jobs)
        assert client.sql[0].count("FOR SYSTEM_TIME AS OF CAST('2026-12-01 00:00:00+00' AS TIMESTAMP)") == 2


def test_a_domain_read_with_a_bigquery_sample_or_external_source_is_refused_before_a_job(stand_in_gateway):
    # The review choice keeps ordinary BigQuery reads and refuses sources without a stable whole cohort.
    client = DryRunOnly(scanned=2 * GIGABYTE)
    gateway = stand_in_gateway(client)
    apply_parts(gateway.catalog.tables, rules_from_config({"customers.email": "domain"}))
    for source in (
        "customers TABLESAMPLE SYSTEM (10 PERCENT)",
        "customers FOR SYSTEM_TIME AS OF TIMESTAMP '2026-12-01 00:00:00+00' TABLESAMPLE SYSTEM (10 PERCENT)",
    ):
        with pytest.raises(GatewayError, match="Remove TABLESAMPLE") as sampled:
            gateway.run_query(f"SELECT count(email_domain) FROM {source}")
        assert sampled.value.reason == "domain-source"
    gateway.catalog.find("customers").external = True
    with pytest.raises(GatewayError, match="from a native BigQuery table") as external:
        gateway.run_query("SELECT count(email_domain) FROM customers")
    assert external.value.reason == "domain-source"
    assert not client.jobs
    # An ordinary sample never needs the whole-table domain check and still reaches the backend.
    with pytest.raises(GatewayError, match="over the limit") as ordinary:
        gateway.run_query("SELECT count(*) FROM customers TABLESAMPLE SYSTEM (10 PERCENT)")
    assert ordinary.value.reason == "byte-cap"
    assert len(client.jobs) == 1
    gateway.catalog.find("customers").external = False
    with pytest.raises(GatewayError, match="over the limit") as different_table:
        gateway.run_query(
            "SELECT count(c.email_domain) FROM customers c JOIN orders o TABLESAMPLE SYSTEM (10 PERCENT) "
            "ON c.id = o.customer_id"
        )
    assert different_table.value.reason == "byte-cap"
    assert len(client.jobs) == 2


def test_reveal_over_the_byte_cap_is_refused_before_it_runs(stand_in_gateway, tmp_path):
    # Intent: the plan's token lookup, pseudogate reveal, keeps max_bytes as every query does.
    client = DryRunOnly(scanned=5 * GIGABYTE)
    gateway = stand_in_gateway(client)
    audit = AuditLog(tmp_path / "audit.jsonl")
    found = look_up(gateway.backend, gateway.catalog, gateway.key, expected_token("EMAIL", TOP_CUSTOMER["email"]), audit)
    audit.close()
    assert found.values == []
    assert [why.split(": Refused before running: ")[0] for why in found.unsearched] == [
        "shop.customers.email was not searched",
        "shop.newsletter_signups.email was not searched",
    ]
    assert all("this query would scan 5.0 GB, over the limit of 1.0 GB" in why for why in found.unsearched)
    assert [job.dry_run for job in client.jobs] == [True, True]
    lines = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(line["tool"], line["outcome"], line["reason"]) for line in lines] == [("reveal", "refused", "byte-cap")] * 2


class Listing:
    """Stands in for the BigQuery client's catalog calls, answering with real table objects."""

    def __init__(self, tables):
        self.tables = {table.table_id: table for table in tables}

    def list_tables(self, dataset):
        return [SimpleNamespace(reference=table.reference) for table in self.tables.values()]

    def get_table(self, reference):
        return self.tables[reference.table_id]


def test_phi_mode_follows_bigquery_foreign_keys():
    # Intent: in PHI mode primary and foreign keys are identifiers, and a foreign key gets the
    # kind of the column it points to, so a join on them still matches. BigQuery keeps keys as
    # unenforced table constraints.
    from google.cloud import bigquery
    from google.cloud.bigquery.table import ColumnReference, ForeignKey, PrimaryKey, TableConstraints

    charts = bigquery.Table(
        "demo-project.clinic.charts", schema=[bigquery.SchemaField("mrn", "STRING"), bigquery.SchemaField("opened", "DATE")]
    )
    charts.table_constraints = TableConstraints(primary_key=PrimaryKey(columns=["mrn"]), foreign_keys=None)
    scans = bigquery.Table(
        "demo-project.clinic.scans", schema=[bigquery.SchemaField("scan_ref", "STRING"), bigquery.SchemaField("chart", "STRING")]
    )
    scans.table_constraints = TableConstraints(
        primary_key=PrimaryKey(columns=["scan_ref"]),
        foreign_keys=[
            ForeignKey(
                name="scans_chart",
                referenced_table=charts.reference,
                column_references=[ColumnReference(referencing_column="chart", referenced_column="mrn")],
            )
        ],
    )
    settings = BigQuerySettings(project="demo-project", datasets=["clinic"], max_bytes=GIGABYTE)
    backend = BigQueryBackend(settings, client=Listing([charts, scans]))
    catalog = backend.load_catalog(["clinic"])
    backend.load_keys(catalog)
    phi.classify(catalog.tables, [])
    changes = {(t.name, c.name): (c.change, c.kind) for t in catalog.tables for c in t.columns}
    assert changes == {
        ("charts", "mrn"): (phi.FAKE, "MRN"),
        ("charts", "opened"): (phi.YEAR, None),
        ("scans", "scan_ref"): (phi.FAKE, "KEY"),
        ("scans", "chart"): (phi.FAKE, "MRN"),
    }


class Project(DryRunOnly):
    """Stands in for the BigQuery client: lists a project's datasets and tables, real table objects
    the test changes between catalog reads, and keeps the SQL of each dry run."""

    def __init__(self, tables):
        super().__init__(scanned=10, schema=[])
        self.tables = {(table.dataset_id, table.table_id): table for table in tables}
        self.sent = []

    def list_datasets(self, project):
        return [SimpleNamespace(dataset_id=dataset) for dataset in sorted({dataset for dataset, _ in self.tables})]

    def list_tables(self, dataset):
        return [SimpleNamespace(reference=t.reference) for t in self.tables.values() if f"{t.project}.{t.dataset_id}" == dataset]

    def get_table(self, reference):
        return self.tables[(reference.dataset_id, reference.table_id)]

    def query(self, sql, job_config):
        self.sent.append(sql)
        return super().query(sql, job_config)


def test_a_catalog_reload_reads_new_policy_tags_and_keeps_names_in_the_startup_dataset():
    # From the review of the catalog refresh part: a reload took the first dataset the project
    # lists as the place unqualified names are looked up, so on a project with no datasets set,
    # a dataset made later whose name sorts first changed which table "orders" read.
    from google.cloud import bigquery
    from google.cloud.bigquery.table import PrimaryKey, TableConstraints

    tag = "projects/p/locations/us/taxonomies/1/policyTags/2"
    columns = [bigquery.SchemaField("id", "INT64"), bigquery.SchemaField("total", "NUMERIC")]
    client = Project([bigquery.Table("demo-project.shop.orders", schema=columns)])
    backend = BigQueryBackend(
        BigQuerySettings(project="demo-project", max_bytes=GIGABYTE, policy_tag_kinds={tag: "EMAIL"}), client=client
    )
    gateway = Gateway(backend, backend.load_catalog([]), TokenKey(TEST_KEY.encode()))
    gateway.refresh = Refresh(gateway, Rules(schemas=[], labels=[], public=[], detect="names", strict=False), 10)
    tagged = bigquery.SchemaField("buyer", "STRING", policy_tags=bigquery.PolicyTagList(names=[tag]))
    client.tables[("shop", "orders")] = bigquery.Table("demo-project.shop.orders", schema=[*columns, tagged])
    copy = bigquery.Table("demo-project.a_ci.orders", schema=columns)
    copy.table_constraints = TableConstraints(primary_key=PrimaryKey(columns=["id"]), foreign_keys=None)
    client.tables[("a_ci", "orders")] = copy
    changes = gateway.refresh.reload()
    gateway.query("SELECT buyer FROM orders", "postgres", max_rows=0)
    read = sqlglot.parse_one(client.sent[-1], read="bigquery")
    assert (changes.added_tables, changes.added_columns) == (["a_ci.orders"], ["shop.orders.buyer"])
    assert "shop.orders(id int64, total numeric, buyer string token:EMAIL part-off:buyer_domain)" in gateway.schema()
    assert "a_ci.orders(id int64 pk, total numeric)" in gateway.schema()  # a new table's keys, as at startup
    assert {(table.catalog, table.db, table.name) for table in read.find_all(sqlglot.exp.Table)} == {
        ("demo-project", "shop", "orders")
    }


class Overlapping(Project):
    """Stands in for the BigQuery client: each table read waits, up to a second, for another read
    to be in flight, as slow API calls sent together overlap, and the most in flight is kept.
    Tables named in ``broken`` fail to read."""

    def __init__(self, tables, broken=()):
        super().__init__(tables)
        self.broken = set(broken)
        self.in_flight = 0
        self.most = 0
        self.changed = threading.Condition()

    def get_table(self, reference):
        with self.changed:
            self.in_flight += 1
            self.most = max(self.most, self.in_flight)
            self.changed.notify_all()
            # Read one at a time, no second read ever comes, and each one goes on after a second's wait.
            self.changed.wait_for(lambda: self.most > 1, timeout=1)
            self.in_flight -= 1
        if reference.table_id in self.broken:
            from google.api_core.exceptions import NotFound

            raise NotFound(f"Not found: Table {reference.project}:{reference.dataset_id}.{reference.table_id}")
        return super().get_table(reference)


def test_the_catalog_reads_bigquery_tables_several_at_a_time_in_the_listed_order():
    # From the review of the catalog refresh part: BigQuery describes one table per API call, and
    # a reload a query starts runs inside the agent's tool call, so reading hundreds of tables one
    # after another came near the minute after which MCP clients give up. One failed read still
    # fails the whole read, so a failed reload keeps the catalog it had.
    from google.api_core.exceptions import NotFound
    from google.cloud import bigquery

    names = [("shop", "orders"), ("shop", "customers"), ("shop", "support_notes"), ("shop_archive", "orders")]
    tables = [bigquery.Table(f"demo-project.{d}.{t}", schema=[bigquery.SchemaField("id", "INT64")]) for d, t in names]
    settings = BigQuerySettings(project="demo-project", max_bytes=GIGABYTE)
    client = Overlapping(tables)
    catalog = BigQueryBackend(settings, client=client).load_catalog([])
    with pytest.raises(NotFound):
        BigQueryBackend(settings, client=Overlapping(tables, broken={"support_notes"})).load_catalog([])
    assert client.most > 1
    assert [(t.schema, t.name) for t in catalog.tables] == names
    assert catalog.search_schemas == ["shop"]


def test_a_bigquery_column_filled_only_on_its_last_rows_is_found_when_a_read_checks_it_again(
    demo_duckdb, detector, tmp_path
):
    # From the review of the catalog refresh part: an application fills a column a migration added
    # on the rows it adds next, which the table data API reads last, and the value check read only
    # a table's first rows, so checking the column again at each catalog read never saw a value.
    from google.cloud.bigquery.table import Row

    from pseudogate.catalog import Column
    from pseudogate.valuescan import ValueScan

    with duckdb.connect(str(demo_duckdb), read_only=True) as con:
        emails = [email for (email,) in con.execute("SELECT email FROM customers ORDER BY id LIMIT 10").fetchall()]
    payees = [None] * 200  # the refunds made before the migration

    class Page(list):
        total_rows = 0

    class Client:
        def list_rows(self, reference, selected_fields, max_results, start_index=0, **bounds):
            page = Page(Row((payee,), {"payee": 0}) for payee in payees[start_index : start_index + max_results])
            page.total_rows = len(payees)
            return page

    backend = BigQueryBackend(BigQuerySettings(project="demo-project", max_bytes=GIGABYTE), client=Client())
    refunds = Table("shop", "refunds", [Column("id", "INT64"), Column("payee", "STRING")], database="demo-project")
    catalog = Catalog("bigquery", [refunds], search_schemas=["shop"], database="demo-project")
    scan = ValueScan(backend, catalog, detector, [], tmp_path / "pseudogate.detected.yaml")
    scan.start()
    scan.join()
    empty = refunds.columns[1].kind
    payees.extend(emails)  # the refunds made since
    scan.add([], unchanged=[refunds])
    scan.join()
    assert (empty, refunds.columns[1].kind) == (None, "EMAIL")


def load_time_backend() -> BigQueryBackend:
    """Three tables split three ways: by load time per day and per hour, and by a date column."""
    from google.cloud import bigquery

    schema = [bigquery.SchemaField("id", "INT64"), bigquery.SchemaField("ordered_on", "DATE")]
    partitioning = {
        "loads": bigquery.TimePartitioning(type_="DAY"),
        "hourly_loads": bigquery.TimePartitioning(type_="HOUR"),
        "orders_by_day": bigquery.TimePartitioning(field="ordered_on"),
    }
    tables = []
    for name, split in partitioning.items():
        table = bigquery.Table(f"demo-project.shop.{name}", schema=schema)
        table.time_partitioning = split
        tables.append(table)
    settings = BigQuerySettings(project="demo-project", datasets=["shop"], max_bytes=GIGABYTE)
    return BigQueryBackend(settings, client=Listing(tables))


def subquery_columns(sql: str) -> list[str]:
    return [item.alias_or_name for item in sqlglot.parse_one(sql, read="bigquery").args["from_"].this.this.expressions]


# From the review of the checked-columns change: a table BigQuery partitions by load time skips
# partitions only on a filter on _PARTITIONTIME or _PARTITIONDATE, columns BigQuery adds that no
# column list holds, so the subquery must still let the agent filter on them.
def test_bigquery_catalog_records_the_load_time_columns_of_each_table():
    tables = load_time_backend().load_catalog([]).tables
    assert {table.name: table.pseudo_columns for table in tables} == {
        "loads": ("_PARTITIONTIME", "_PARTITIONDATE"),
        "hourly_loads": ("_PARTITIONTIME",),
        "orders_by_day": (),
    }


def test_a_filter_on_load_time_reaches_the_table_inside_the_subquery():
    catalog = load_time_backend().load_catalog([])
    sent = rewrite("SELECT count(*) FROM loads WHERE _PARTITIONDATE = '2026-01-02'", catalog, max_rows=100).sql
    read = sqlglot.parse_one(sent, read="bigquery")
    listed = read.args["from_"].this.this.expressions[-1]
    # BigQuery reserves the name and selects it only under another.
    assert (listed.this.name, listed.alias) == ("_PARTITIONDATE", "pseudogate_partitiondate")
    assert read.args["where"].this.left.name == "pseudogate_partitiondate"
    assert subquery_columns(rewrite("SELECT * FROM loads", catalog, max_rows=100).sql) == ["id", "ordered_on"]


def test_phi_mode_serves_no_load_time():
    catalog = load_time_backend().load_catalog([])
    phi.classify(catalog.tables, [])
    mode = phi.Mode(Fakes(TokenKey(TEST_KEY.encode())))
    sent = rewrite("SELECT count(*) FROM loads WHERE _PARTITIONDATE = '2026-01-02'", catalog, max_rows=100, phi=mode).sql
    assert subquery_columns(sent) == ["id", "ordered_on"]
    assert sqlglot.parse_one(sent, read="bigquery").args["where"].this.left.name == "_PARTITIONDATE"


def test_list_tables_and_schema_name_the_load_time_columns():
    backend = load_time_backend()
    gateway = Gateway(backend, backend.load_catalog([]), TokenKey(TEST_KEY.encode()))
    note = "partitioned by load time: filter on _PARTITIONTIME or _PARTITIONDATE to read fewer partitions"
    assert f"- shop.loads (2 columns); {note}" in gateway.list_tables().splitlines()
    assert f"shop.loads(id int64, ordered_on date) ({note})" in gateway.schema().splitlines()


def test_a_load_time_column_named_on_another_table_is_answered_by_the_name_written():
    # The query reads loads, so o._PARTITIONDATE is sent under the subquery's name for it, and
    # BigQuery reports that name missing from o.
    catalog = load_time_backend().load_catalog([])
    query = rewrite("SELECT o._PARTITIONDATE FROM orders_by_day o JOIN loads l ON l.id = o.id", catalog, max_rows=100)
    answer = missing_column_answer(MissingColumn("pseudogate_partitiondate", "o"), query, phi=False)
    assert answer == "The database rejected the query. Column _PARTITIONDATE is not in shop.orders_by_day. Its columns: id, ordered_on."


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT DATE_BUCKET(ordered_on, INTERVAL 7 DAY) AS week, COUNT(*) FROM orders GROUP BY week",
        "SELECT DATETIME_BUCKET(DATETIME(ordered_on), INTERVAL 1 DAY) FROM orders",
        "SELECT TIMESTAMP_BUCKET(TIMESTAMP(ordered_on), INTERVAL 1 HOUR) FROM orders",
    ],
)
def test_bigquery_functions_allowed_by_name_reach_the_dry_run(stand_in_gateway, sql):
    # From the SQL-errors work: BigQuery functions sqlglot does not know, which pseudogate allows by name
    # because each reads only its arguments. The dry run is BigQuery's first look at the query.
    client = DryRunOnly(scanned=5 * GIGABYTE)
    with pytest.raises(GatewayError, match="Refused before running: this query would scan 5.0 GB"):
        stand_in_gateway(client).run_query(sql)
    assert [job.dry_run for job in client.jobs] == [True]


@pytest.mark.parametrize("sql", ["SELECT ISERROR(total / 0) FROM orders", "SELECT IFERROR(total / 0, 0) FROM orders"])
def test_functions_bigquery_lacks_are_refused_before_the_dry_run(stand_in_gateway, sql):
    # A live BigQuery project answered Function not found for ISERROR and for IFERROR.
    client = DryRunOnly(scanned=1)
    with pytest.raises(GatewayError) as refusal:
        stand_in_gateway(client).run_query(sql)
    assert refusal.value.reason == "function"
    assert client.jobs == []


def test_a_job_past_the_time_limit_is_answered_at_the_limit_and_then_cancelled(stand_in_gateway):
    client = StillRunning()
    started = time.monotonic()
    with pytest.raises(GatewayError) as stopped:
        stand_in_gateway(client, query_timeout=1).run_query(JOIN_OF_FIVE)
    elapsed = time.monotonic() - started
    # A live run answered over two seconds late: the wait for the job's rows lasted until
    # BigQuery ended the job, and the cancel request's round trip came before the answer.
    assert 1 <= elapsed < 1 + 0.5
    client.answer_cancel.set()
    assert str(stopped.value) == stopped_after(1)
    # The client library keeps the setting as the API's int64 string.
    assert [job.job_timeout_ms for job in client.jobs if not job.dry_run] == ["1000"]
    assert client.job_ended.wait(5)
    assert client.cancelled == ["stop_job"]


def test_a_job_that_finishes_within_the_limit_returns_its_rows_and_is_not_cancelled(stand_in_gateway):
    client = FinishesInTime()
    reply = stand_in_gateway(client, query_timeout=1).run_query("SELECT count(*) FROM orders")
    assert table_rows(reply) == [[str(ORDER_COUNT)]]
    assert client.cancelled == []


def test_dry_run_that_is_not_a_select_is_refused(stand_in_gateway):
    client = DryRunOnly(scanned=10, statement_type="SCRIPT")
    with pytest.raises(GatewayError, match="read-only"):
        stand_in_gateway(client).run_query("SELECT id FROM orders")
    assert [job.dry_run for job in client.jobs] == [True]


def test_asking_for_the_columns_only_stops_at_the_dry_run(stand_in_gateway):
    # Review of the Postgres endpoint: describing a prepared statement ran it in full, and
    # BigQuery bills a query but not its dry run, which already knows the columns.
    from google.cloud.bigquery import SchemaField

    schema = [SchemaField("id", "INTEGER"), SchemaField("city", "STRING")]
    client = DryRunOnly(scanned=10, schema=schema)
    result = stand_in_gateway(client).query("SELECT id, city FROM customers", "postgres", max_rows=0)
    assert (result.columns, result.types, result.rows) == (["id", "city"], ["INTEGER", "STRING"], [])
    assert [job.dry_run for job in client.jobs] == [True]


class SearchesNotes(DryRunOnly):
    """Stands in for the BigQuery client for a keyword search on support_notes.note: a dry run says
    a search's first query scans ``read`` bytes and any other query ``scanned``. A first query that
    runs returns ``notes`` with their MD5 digests in hex, as TO_HEX(MD5(note)) gives them, and any
    other counts the notes whose digest is among those bound to it, as its digest test would."""

    def __init__(self, notes: list[str], read: int, scanned: int):
        super().__init__(scanned=scanned)
        self.notes, self.read = notes, read
        self.sent = []  # (sql, job config) of each dry run and job

    def query(self, sql, job_config):
        from google.cloud.bigquery import SchemaField
        from google.cloud.bigquery.table import Row

        self.sent.append((sql, job_config))
        first = sql.startswith("SELECT DISTINCT")
        if job_config.dry_run:
            return SimpleNamespace(statement_type="SELECT", total_bytes_processed=self.read if first else self.scanned)

        class Rows(list):
            schema = [SchemaField("note", "STRING"), SchemaField("f1_", "STRING")] if first else [SchemaField("f0_", "INTEGER")]

        if first:
            rows = Rows(Row((note, hashlib.md5(note.encode()).hexdigest()), {"note": 0, "f1_": 1}) for note in self.notes)
        else:
            [digests] = [p.values for p in job_config.query_parameters if p.name == "pseudogate_digests_1"]
            found = sum(hashlib.md5(note.encode()).hexdigest() in digests for note in self.notes)
            rows = Rows([Row((found,), {"f0_": 0})])
        return SimpleNamespace(result=lambda **options: rows)


@pytest.fixture
def search_gateway(stand_in_gateway, demo_duckdb):
    """A stand-in BigQuery gateway whose support_notes.note is cleaned text, as the value scan marks
    it from the phone numbers and addresses inside, cleaned as on a plain install; call it with the
    stand-in client. Also the demo notes."""
    with duckdb.connect(str(demo_duckdb), read_only=True) as con:
        notes = [note for (note,) in con.execute("SELECT note FROM support_notes ORDER BY id").fetchall()]

    def build(make_client):
        client = make_client(notes)
        gateway = stand_in_gateway(client)
        [note] = [c for t in gateway.catalog.tables if t.name == "support_notes" for c in t.columns if c.name == "note"]
        note.clean_text = True
        gateway.column_cleaner = Cleaner(gateway.key, PatternDetector())
        return gateway, client

    return build


def test_a_search_whose_two_queries_together_pass_max_bytes_is_refused_before_either_runs(search_gateway):
    # The plan: on BigQuery, count both queries against max_bytes and say so in a refusal. Each
    # alone stays under the limit of 1 GB.
    gateway, client = search_gateway(lambda notes: SearchesNotes(notes, read=600_000_000, scanned=500_000_000))
    with pytest.raises(GatewayError) as refusal:
        gateway.run_query("SELECT count(*) FROM support_notes WHERE note LIKE '%Refund%'")
    assert refusal.value.reason == "byte-cap"
    assert str(refusal.value) == (
        "Refused before running: with its keyword search, this query runs as two queries that would together scan "
        "1.1 GB, over the limit of 1.0 GB: 600.0 MB to read the different texts in note, and 500.0 MB for the query "
        "itself. Select fewer columns, filter on a partition or date column, or answer without the search."
    )
    assert [job.dry_run for _, job in client.sent] == [True, True]


def test_a_bigquery_search_keeps_case_for_like_and_reports_the_bytes_of_both_queries(search_gateway):
    # The plan: BigQuery's LIKE is case-sensitive. Note 5 alone holds refund, as "Refund".
    gateway, client = search_gateway(lambda notes: SearchesNotes(notes, read=2_000, scanned=3_000))
    counted = {}
    for search in ("note LIKE '%refund%'", "note LIKE '%Refund%'", "note ILIKE '%refund%'"):
        reply = gateway.run_query(f"SELECT count(*) FROM support_notes WHERE {search}")
        counted[search] = table_rows(reply)
    assert counted == {"note LIKE '%refund%'": [["0"]], "note LIKE '%Refund%'": [["1"]], "note ILIKE '%refund%'": [["1"]]}
    assert "Scanned 5.0 KB." in reply.splitlines()
    # Each query's dry run is made once, before either query runs.
    assert [bool(job.dry_run) for _, job in client.sent[-4:]] == [True, True, False, False]
    (first, _), _, _, (second, config) = client.sent[-4:]
    assert first == "SELECT DISTINCT `note`, TO_HEX(MD5(`note`)) FROM `demo-project`.`shop`.`support_notes` WHERE NOT `note` IS NULL LIMIT 100001"
    assert "WHERE (TO_HEX(MD5(note)) IN UNNEST(@pseudogate_digests_1))" in second
    assert not [sql for sql, _ in client.sent if "refund" in sql.lower() or "like" in sql.lower()]
    [digests] = [p for p in config.query_parameters if p.name == "pseudogate_digests_1"]
    refund = hashlib.md5(b"Refund of order 1004 approved by the shop team.").hexdigest()
    assert (digests.array_type, digests.values) == ("STRING", ["", refund])
    assert "searchable: note" in gateway.list_tables()


def test_bigquery_rewrite_leaves_the_filter_out_of_a_marked_tables_search_read(search_gateway):
    # The group-size plan keeps the search cap independent of filters on a marked table.
    # Inspect the generated SQL locally; the BigQuery stand-in does not execute that filter.
    gateway, _ = search_gateway(lambda notes: SearchesNotes(notes, read=2_000, scanned=3_000))
    table = gateway.catalog.find("support_notes").display_name
    sql = "SELECT count(*) FROM support_notes WHERE customer_id = 7 AND note ILIKE '%parcel%'"
    for rules in ({}, {table: Rule("customer_id", 2)}):
        query = rewrite(sql, gateway.catalog, max_rows=10, searchable=gateway.searchable, groups_only=rules)
        [first] = query.search_reads
        sent = first.select.sql(dialect="bigquery")
        if rules:
            assert sent == (
                "SELECT DISTINCT `note`, TO_HEX(MD5(`note`)) FROM `demo-project`.`shop`.`support_notes` "
                "WHERE NOT `note` IS NULL"
            )
        else:
            assert sent.endswith("WHERE NOT `note` IS NULL AND customer_id = 7")


class CountsOrders(DryRunOnly):
    """Stands in for the BigQuery client: records the SQL of each job, and each job that runs
    counts customer 7's orders, as BigQuery names an unnamed count."""

    def __init__(self):
        super().__init__(scanned=10)
        self.sql = []

    def query(self, sql, job_config):
        from google.cloud.bigquery import SchemaField
        from google.cloud.bigquery.table import Row

        self.sql.append(sql)
        if job_config.dry_run:
            return super().query(sql, job_config)

        class Rows(list):
            schema = [SchemaField("f0_", "INTEGER")]

        return SimpleNamespace(result=lambda **options: Rows([Row((TOP_CUSTOMER["orders"],), {"f0_": 0})]))


def test_a_postgres_clients_bound_parameter_reaches_bigquery_as_a_value(stand_in_gateway):
    """From trying serve-pg over MySQL: sqlglot's BigQuery dialect, like its MySQL one, reads $1 as
    a column name, so a client's bound parameter never became a value."""
    import psycopg
    from psycopg.conninfo import make_conninfo

    from pseudogate.pgwire import PgServer

    client = CountsOrders()
    gateway = stand_in_gateway(client)
    password = secrets.token_urlsafe(24)
    server = PgServer(gateway, password=password, port=0)
    server.start()
    try:
        info = make_conninfo(host=server.host, port=server.port, user="agent", password=password, connect_timeout=5)
        with psycopg.connect(info, autocommit=True) as conn:
            count = conn.execute("SELECT count(*) FROM orders WHERE customer_id = %s", [TOP_CUSTOMER["id"]]).fetchone()
    finally:
        server.close()
    typed = rewrite("SELECT count(*) FROM orders WHERE customer_id = 7", gateway.catalog, max_rows=gateway.max_rows).sql
    assert count == (TOP_CUSTOMER["orders"],)
    assert client.sql == [typed, typed]  # the dry run, then the query


class Billed:
    """Stands in for the BigQuery client: its dry run reports ``scanned`` bytes, and a query that
    runs returns the statuses of the demo shop's orders."""

    def __init__(self, scanned: int):
        self.scanned = scanned
        self.jobs = []

    def query(self, sql, job_config):
        from google.cloud.bigquery.table import Row

        self.jobs.append(job_config)
        if job_config.dry_run:
            return SimpleNamespace(total_bytes_processed=self.scanned)
        rows = [Row((status,), {"status": 0}) for status in ("shipped", "delivered", "returned")]
        return SimpleNamespace(result=lambda max_results, timeout: rows[:max_results])


HINT_SQL = "SELECT DISTINCT SUBSTRING(status, 1, 41) FROM `demo-project`.shop.orders WHERE NOT status IS NULL LIMIT 13"


@pytest.mark.parametrize(
    ("scanned", "max_bytes", "billed"),
    [
        (99_999_999, GIGABYTE, 100_000_000),  # under 100 MB: runs, billed at most 100 MB
        (100_000_000, GIGABYTE, None),  # 100 MB: not run
        (50_000_000, 50_000_000, 50_000_000),  # at max_bytes: runs, billed at most max_bytes
        (50_000_001, 50_000_000, None),  # over max_bytes: not run
    ],
)
def test_a_hint_runs_only_when_its_dry_run_reads_under_100_mb_and_within_max_bytes(scanned, max_bytes, billed):
    """Intent: on BigQuery a schema hint is computed only when its dry run is under 100 MB and
    within max_bytes."""
    client = Billed(scanned)
    backend = BigQueryBackend(BigQuerySettings(project="demo-project", datasets=["shop"], max_bytes=max_bytes), client=client)
    rows = backend.hint_rows(HINT_SQL, 13)
    if billed is None:
        assert rows is None
        assert [job.dry_run for job in client.jobs] == [True]
    else:
        assert rows == [("shipped",), ("delivered",), ("returned",)]
        assert [bool(job.dry_run) for job in client.jobs] == [True, False]
        assert client.jobs[1].maximum_bytes_billed == billed


def test_a_hint_job_stops_at_query_timeout_when_that_is_shorter():
    """Intent: query_timeout stops every query pseudogate sends, a hint query included."""
    client = Billed(scanned=10)
    settings = BigQuerySettings(project="demo-project", datasets=["shop"], query_timeout=10)
    BigQueryBackend(settings, client=client).hint_rows(HINT_SQL, 13)
    assert client.jobs[1].job_timeout_ms == "10000"


@pytest.fixture(scope="module")
def bigquery_client():
    if not BIGQUERY_PROJECT:
        pytest.skip("set PSEUDOGATE_TEST_BIGQUERY_PROJECT to run the live BigQuery tests")
    from google.api_core.exceptions import NotFound
    from google.cloud import bigquery

    credentials = None
    if os.environ.get("PSEUDOGATE_TEST_BIGQUERY_ACCESS_TOKEN"):
        from google.oauth2.credentials import Credentials

        credentials = Credentials(os.environ["PSEUDOGATE_TEST_BIGQUERY_ACCESS_TOKEN"])
    client = bigquery.Client(project=BIGQUERY_PROJECT, credentials=credentials, location="US")
    dataset = f"{BIGQUERY_PROJECT}.{BIGQUERY_DATASET}"
    try:
        client.create_dataset(dataset)
        try:
            yield client
        finally:
            client.delete_dataset(dataset, delete_contents=True)
            with pytest.raises(NotFound):
                client.get_dataset(dataset)
            print(f"Verified removal of scratch dataset {BIGQUERY_DATASET}")
    finally:
        client.close()


BIGQUERY_TYPES = {"INTEGER": "INT64", "VARCHAR": "STRING", "DATE": "DATE", "DECIMAL(10,2)": "NUMERIC"}


# The days the copy of orders split by load time is loaded on: recent ones, since a BigQuery
# sandbox project drops partitions older than 60 days.
_TODAY = datetime.datetime.now(datetime.timezone.utc).date()
LOAD_DAYS = (_TODAY - datetime.timedelta(days=1), _TODAY)


def bigquery_table(con, table):
    from google.cloud import bigquery

    described = con.execute(f"DESCRIBE {table}").fetchall()
    schema = [bigquery.SchemaField(name, BIGQUERY_TYPES[kind]) for name, kind, *_ in described]
    cursor = con.execute(f"SELECT * FROM {table}")
    names = [d[0] for d in cursor.description]
    rows = [{n: (v if isinstance(v, (int, str)) or v is None else str(v)) for n, v in zip(names, row)} for row in cursor.fetchall()]
    return schema, rows


@pytest.fixture(scope="module")
def bigquery_demo(bigquery_client, tmp_path_factory):
    """Copy the demo shop's four tables into the dataset with free load jobs (a sandbox allows no DML)."""
    from google.cloud import bigquery

    from pseudogate.demo import build_demo_duckdb

    def load(name: str, rows: list, config) -> None:
        config.write_disposition = "WRITE_TRUNCATE"
        bigquery_client.load_table_from_json(rows, f"{BIGQUERY_PROJECT}.{BIGQUERY_DATASET}.{name}", job_config=config).result()

    source = build_demo_duckdb(tmp_path_factory.mktemp("bq") / "shop.duckdb")
    loaded = {}
    with duckdb.connect(str(source), read_only=True) as con:
        for table in ("customers", "orders", "newsletter_signups", "support_notes"):
            schema, rows = bigquery_table(con, table)
            load(table, rows, bigquery.LoadJobConfig(schema=schema))
            loaded[table] = schema, rows
    # Two copies of orders BigQuery can skip parts of, to read partition pruning through the
    # subquery: one split by ranges of customer_id, whose partitions never expire, and one split
    # by load time that requires a partition filter, with the even order ids loaded on the first
    # of LOAD_DAYS and the odd ones on the second.
    schema, rows = loaded["orders"]
    ranges = bigquery.RangePartitioning(field="customer_id", range_=bigquery.PartitionRange(start=0, end=50, interval=5))
    load("orders_by_customer", rows, bigquery.LoadJobConfig(schema=schema, range_partitioning=ranges))
    by_load_day = bigquery.Table(f"{BIGQUERY_PROJECT}.{BIGQUERY_DATASET}.orders_by_load_day", schema=schema)
    by_load_day.time_partitioning = bigquery.TimePartitioning(type_="DAY")
    by_load_day.require_partition_filter = True
    bigquery_client.create_table(by_load_day, exists_ok=True)
    for day, parity in zip(LOAD_DAYS, (0, 1)):
        day_rows = [row for row in rows if row["id"] % 2 == parity]
        load(f"orders_by_load_day${day:%Y%m%d}", day_rows, bigquery.LoadJobConfig(schema=schema))
    return bigquery_client


def live_gateway(client, max_bytes: int, *, dataset=BIGQUERY_DATASET, **options) -> Gateway:
    settings = BigQuerySettings(
        project=BIGQUERY_PROJECT, datasets=[dataset], location="US", max_bytes=max_bytes, **options
    )
    backend = BigQueryBackend(settings, client=client)
    catalog = backend.load_catalog([])
    labelled(catalog.tables)
    return Gateway(backend, catalog, TokenKey(TEST_KEY.encode()))


@pytest.fixture
def preview_dataset(bigquery_client, demo_duckdb):
    from google.api_core.exceptions import NotFound
    from google.cloud import bigquery

    name = f"pseudogate_previews_{uuid.uuid4().hex}"
    target = f"{BIGQUERY_PROJECT}.{name}"
    with pytest.raises(NotFound):
        bigquery_client.get_dataset(target)
    dataset = bigquery.Dataset(target)
    dataset.location = "US"
    dataset.default_table_expiration_ms = 86_400_000
    bigquery_client.create_dataset(dataset, exists_ok=False)
    print("Preview sandbox dataset was absent before creation.")
    try:
        with duckdb.connect(str(demo_duckdb), read_only=True) as con:
            for table in ("customers", "orders"):
                schema, rows = bigquery_table(con, table)
                config = bigquery.LoadJobConfig(schema=schema, write_disposition="WRITE_EMPTY")
                bigquery_client.load_table_from_json(rows, f"{target}.{table}", job_config=config).result()
        yield name
    finally:
        bigquery_client.delete_dataset(target, delete_contents=True)
        with pytest.raises(NotFound):
            bigquery_client.get_dataset(target)
        print("Preview sandbox dataset is absent after cleanup.")


def test_live_token_previews_match_the_demo_shop(bigquery_client, preview_dataset, demo_duckdb, monkeypatch, tmp_path, caplog):
    """VEIL-486: exact typed and agent results, with no BigQuery client call on a refusal."""
    shop = Shop.read(demo_duckdb)
    mib = 1024 * 1024
    # Spend joins two tables, each subject to BigQuery's 10 MiB minimum per table.
    limits = {"contacts": 10 * mib, "spend": 20 * mib, "directory": 10 * mib}
    gateway = live_gateway(bigquery_client, max_bytes=limits["contacts"], dataset=preview_dataset)
    audit = tmp_path / "previews.jsonl"
    gateway.audit = AuditLog(audit)
    jobs = []
    query = bigquery_client.query

    def watched(sql, *args, **kwargs):
        config = kwargs["job_config"]
        jobs.append((bool(config.dry_run), config.maximum_bytes_billed))
        return query(sql, *args, **kwargs)

    monkeypatch.setattr(bigquery_client, "query", watched)
    try:
        messages = assert_originals_refused(gateway, "bigquery", jobs)
        assert jobs == []
        for name, cap in limits.items():
            gateway.backend.settings.max_bytes = cap
            messages.append(assert_answer(gateway, shop, name))
        assert jobs == [job for cap in limits.values() for job in ((True, None), (False, cap)) * 2]
    finally:
        gateway.audit.close()
    assert not preview_leaks("\n".join([*messages, audit.read_text(), caplog.text]), shop.personal())


def query_jobs_holding(client, marker: str) -> list:
    return [job for job in client.list_jobs(max_results=50) if job.job_type == "query" and marker in (job.query or "")]


def live_search_gateway(client, max_bytes: int) -> Gateway:
    """A live gateway whose support_notes.note is cleaned text, as the value scan marks it from the
    phone numbers and addresses inside, cleaned as on a plain install."""
    gateway = live_gateway(client, max_bytes)
    [note] = [c for t in gateway.catalog.tables if t.name == "support_notes" for c in t.columns if c.name == "note"]
    note.clean_text = True
    gateway.column_cleaner = Cleaner(gateway.key, PatternDetector())
    return gateway


# A search's first query, as the live dataset's name gives it.
LIVE_FIRST_QUERY = "SELECT DISTINCT `note`, TO_HEX(MD5(`note`)) FROM "


def test_live_a_search_keeps_case_for_like_and_no_job_holds_its_term(bigquery_demo):
    # The plan: BigQuery's LIKE is case-sensitive; ILIKE, which BigQuery lacks, pseudogate matches
    # either case. Note 5 alone holds refund, as "Refund"; note 1 holds parcel and note 4 "Parcel".
    marker = f"n_{uuid.uuid4().hex[:12]}"
    started = datetime.datetime.now(datetime.timezone.utc)
    gateway = live_search_gateway(bigquery_demo, GIGABYTE)
    searches = ["note LIKE '%refund%'", "note LIKE '%Refund%'", "note ILIKE '%refund%'", "note LIKE '%parcel%'",
                "note NOT LIKE '%parcel%'"]  # fmt: skip
    counted = [table_rows(gateway.run_query(f"SELECT count(*) AS {marker} FROM support_notes WHERE {search}")) for search in searches]
    assert counted == [[["0"]], [["1"]], [["1"]], [["1"]], [["4"]]]
    jobs = [job for job in bigquery_demo.list_jobs(min_creation_time=started, max_results=100) if job.job_type == "query"]
    assert len([job for job in jobs if marker in job.query]) == len(searches)
    assert [job for job in jobs if job.query.startswith(LIVE_FIRST_QUERY)]
    assert not [job.query for job in jobs if any(word in job.query.lower() for word in ("refund", "parcel", "like"))]


def test_live_max_bytes_counts_both_queries_of_a_search(bigquery_demo):
    # The plan: on BigQuery, count both queries against max_bytes and say so in a refusal. Both
    # read the note column alone, so each scans its bytes, and a limit of that much lets each run
    # alone but not both.
    marker = f"n_{uuid.uuid4().hex[:12]}"
    sql = f"SELECT count(*) AS {marker} FROM support_notes WHERE note LIKE '%Refund%'"
    note = dry_run_bytes(bigquery_demo, f"SELECT note FROM `{BIGQUERY_PROJECT}.{BIGQUERY_DATASET}.support_notes`", False)
    started = datetime.datetime.now(datetime.timezone.utc)
    with pytest.raises(GatewayError) as refusal:
        live_search_gateway(bigquery_demo, max_bytes=note).run_query(sql)
    assert str(refusal.value) == (
        f"Refused before running: with its keyword search, this query runs as two queries that would together scan "
        f"{human_bytes(2 * note)}, over the limit of {human_bytes(note)}: {human_bytes(note)} to read the different "
        f"texts in note, and {human_bytes(note)} for the query itself. Select fewer columns, filter on a partition or "
        "date column, or answer without the search."
    )
    jobs = [job for job in bigquery_demo.list_jobs(min_creation_time=started, max_results=100) if job.job_type == "query"]
    assert not [job for job in jobs if marker in job.query or job.query.startswith(LIVE_FIRST_QUERY)]
    # BigQuery bills at least 10 MB a query, so a job under a limit of a few KB would fail: one of 1 GB answers.
    answered = live_search_gateway(bigquery_demo, max_bytes=GIGABYTE).run_query(sql)
    assert table_rows(answered) == [["1"]]
    assert f"Scanned {human_bytes(2 * note)}." in answered.splitlines()


def test_live_query_over_the_byte_cap_never_becomes_a_job(bigquery_demo):
    marker = f"cap_{uuid.uuid4().hex[:12]}"
    gateway = live_gateway(bigquery_demo, max_bytes=100)
    with pytest.raises(GatewayError, match=r"Refused before running: this query would scan .* over the limit of 100 bytes"):
        gateway.run_query(f"SELECT *, 1 AS {marker} FROM customers")
    assert query_jobs_holding(bigquery_demo, marker) == []


def test_live_reveal_finds_the_value_and_a_lookup_over_the_byte_cap_never_becomes_a_job(bigquery_demo):
    # Intent: the plan's token lookup, pseudogate reveal: BigQuery computes each value's token from
    # the key's pads and returns the value, and a lookup over max_bytes is refused at its dry run.
    gateway = live_gateway(bigquery_demo, max_bytes=GIGABYTE)
    found = look_up(gateway.backend, gateway.catalog, gateway.key, expected_token("EMAIL", TOP_CUSTOMER["email"]))
    assert (found.values, found.where) == ([TOP_CUSTOMER["email"]], f"{BIGQUERY_DATASET}.customers.email")

    nobody = expected_token("EMAIL", f"nobody-{uuid.uuid4().hex[:12]}@example.invalid")
    capped = live_gateway(bigquery_demo, max_bytes=100)
    refused = look_up(capped.backend, capped.catalog, capped.key, nobody)
    assert [why.split(": Refused before running: ")[0] for why in refused.unsearched] == [
        f"{BIGQUERY_DATASET}.customers.email was not searched",
        f"{BIGQUERY_DATASET}.newsletter_signups.email was not searched",
    ]
    assert all("over the limit of 100 bytes" in why for why in refused.unsearched)
    assert query_jobs_holding(bigquery_demo, nobody) == []


def test_live_tokens_match_duckdb_and_postgres(bigquery_demo):
    marker = f"n_orders_{uuid.uuid4().hex[:12]}"
    gateway = live_gateway(bigquery_demo, max_bytes=GIGABYTE)
    top = gateway.run_query(
        f"SELECT c.email, count(*) AS {marker} FROM customers c JOIN orders o ON o.customer_id = c.id "
        "GROUP BY 1 ORDER BY 2 DESC LIMIT 1"
    )
    star = gateway.run_query(f"SELECT * FROM customers WHERE id = {TOP_CUSTOMER['id']}")
    joined = gateway.run_query("SELECT count(*) FROM customers c JOIN newsletter_signups n ON n.email = c.email")
    distinct = gateway.run_query("SELECT count(DISTINCT email), count(phone) FROM customers")

    assert table_rows(top) == [[expected_token("EMAIL", TOP_CUSTOMER["email"]), str(TOP_CUSTOMER["orders"])]]
    assert "Scanned " in top
    assert table_rows(star)[0][1:5] == [
        expected_token("PERSON", TOP_CUSTOMER["full_name"]),
        expected_token("EMAIL", TOP_CUSTOMER["email"]),
        expected_token("PHONE", TOP_CUSTOMER["phone"]),
        expected_token("DATE", TOP_CUSTOMER["birth_date"]),
    ]
    assert table_rows(joined) == [[str(SIGNUPS_FROM_CUSTOMERS)]]
    # Customer 40 has no phone, and its NULL stays NULL.
    assert table_rows(distinct) == [[str(CUSTOMER_COUNT), str(CUSTOMER_COUNT - 1)]]
    jobs = query_jobs_holding(bigquery_demo, marker)
    assert len(jobs) == 1 and "@pseudogate_ipad" in jobs[0].query
    assert not gateway.key.appears_in(jobs[0].query)


# A live run of the five-way join was ended by BigQuery itself about 3.5 s in, with
# billingTierLimitExceeded, since it spends much CPU on few bytes; that hides whether the time
# limit stopped it. Each step of a recursive query runs as a stage of its own, so 400 steps
# outlast the limit on little CPU. BigQuery stops a recursive query at 500 steps.
SLOW_COUNT = (
    "WITH RECURSIVE steps AS (SELECT 1 AS step UNION ALL SELECT step + 1 FROM steps WHERE step < 400) "
    "SELECT count(*) AS {marker} FROM steps, orders"
)


def test_live_job_past_the_time_limit_is_stopped_and_the_next_query_answers(bigquery_demo):
    from google.api_core.exceptions import GoogleAPICallError

    marker = f"stop_{uuid.uuid4().hex[:12]}"
    gateway = live_gateway(bigquery_demo, max_bytes=GIGABYTE, query_timeout=2)
    started = time.monotonic()
    with pytest.raises(GatewayError) as stopped:
        gateway.run_query(SLOW_COUNT.format(marker=marker))
    stopped_at = time.monotonic() - started
    assert str(stopped.value) == stopped_after(2)
    # The margin covers the dry run, which checks the byte cap before the limit's clock starts.
    assert stopped_at < 2 + 2
    [job] = query_jobs_holding(bigquery_demo, marker)
    # Waits for the job to end, cancelled by pseudogate or stopped by BigQuery's job timeout.
    with pytest.raises(GoogleAPICallError):
        job.result(timeout=60)
    # result() last read the job while it ran, then raises its failure from the wait for its
    # rows, so the job's error result is still None until it is reloaded.
    job.reload()
    assert job.error_result["reason"] in {"stopped", "timeout"}
    assert job._properties["configuration"]["jobTimeoutMs"] == "2000"
    assert table_rows(gateway.run_query("SELECT count(*) FROM orders")) == [[str(ORDER_COUNT)]]


def live_orders_line(client, max_bytes: int) -> str:
    """schema's line for orders once the hints are read."""
    gateway = live_gateway(client, max_bytes)
    gateway.hints = ValueHints(gateway.backend, gateway.catalog)
    gateway.hints.run()
    return next(line for line in gateway.schema().splitlines() if ".orders(" in line)


def test_live_hints_are_read_only_under_100_mb_and_within_max_bytes(bigquery_demo, monkeypatch):
    """Intent: on BigQuery a schema hint is computed only when its dry run is under 100 MB and
    within max_bytes. Each demo column's dry run reads a few kilobytes, so a limit of 100 bytes
    holds the hints back."""
    shown = live_orders_line(bigquery_demo, max_bytes=GIGABYTE)
    over_max_bytes = live_orders_line(bigquery_demo, max_bytes=100)
    monkeypatch.setattr(backends, "HINT_BYTES", 100)
    over_hint_bytes = live_orders_line(bigquery_demo, max_bytes=GIGABYTE)

    # The sandbox tables carry no column notes, so each hint ends its column's part.
    assert f"ordered_on date {ORDER_DATES}," in shown, shown
    assert f"status string {STATUS_VALUES})" in shown, shown
    for held_back in (over_max_bytes, over_hint_bytes):
        assert "values:" not in held_back and "range:" not in held_back, held_back


def live_phi_numbers(client, max_bytes: int, saved) -> dict[str, tuple[str, str | None, str]]:
    """What PHI mode's number check makes of each column of the order_tickets view."""
    backend = BigQueryBackend(
        BigQuerySettings(project=BIGQUERY_PROJECT, datasets=[BIGQUERY_DATASET], location="US", max_bytes=max_bytes),
        client=client,
    )
    catalog = backend.load_catalog([])
    phi.classify(catalog.tables, [])
    scan = ValueScan(backend, catalog, None, [], saved, on_kind=_apply_phi_detected, numbers=True)
    scan.start()
    scan.join()
    view = next(t for t in catalog.tables if t.name == "order_tickets")
    return {c.name: (c.change, c.kind, c.why) for c in view.columns}


def test_live_phi_mode_reads_a_views_numbers_with_a_query_only_under_the_byte_limits(bigquery_demo, tmp_path):
    """Intent: the review's choice for BigQuery views in PHI mode. The table data API cannot read a
    view, so the number check reads a view's sample with a query whose dry run reads under 100 MB
    and within max_bytes, and withholds a view's numbers not named like a measure when it may not."""
    from google.cloud import bigquery

    view = bigquery.Table(f"{BIGQUERY_PROJECT}.{BIGQUERY_DATASET}.order_tickets")
    view.view_query = f"SELECT id AS ticket, total FROM `{BIGQUERY_PROJECT}.{BIGQUERY_DATASET}.orders`"
    bigquery_demo.create_table(view, exists_ok=True)
    read = live_phi_numbers(bigquery_demo, GIGABYTE, tmp_path / "read.yaml")
    refused = live_phi_numbers(bigquery_demo, 100, tmp_path / "refused.yaml")
    # Order ids differ in every row; total is named like a measure, so it is served either way.
    assert read["ticket"] == (phi.FAKE, phi.RECORD_NUMBER, "")
    assert refused["ticket"] == (phi.WITHHELD, None, phi.UNREAD_NUMBER)
    assert read["total"] == refused["total"] == (phi.VALUE, None, "")


def test_live_null_records_and_json_stay_null(bigquery_client):
    from google.cloud import bigquery

    key = TokenKey(TEST_KEY.encode())
    values = [
        ("CAST(NULL AS STRUCT<street STRING>)", "RECORD"),
        ("CAST(NULL AS JSON)", "JSON"),
        ("STRUCT('1 Main St' AS street)", "RECORD"),
    ]
    select = ", ".join(
        token_sql(sqlglot.parse_one(value, read="bigquery"), "PII", "bigquery", kind).sql(dialect="bigquery")
        for value, kind in values
    )
    params = [bigquery.ScalarQueryParameter(n, "BYTES", v) for n, v in zip(BIGQUERY_PARAM_NAMES, key.params())]
    job = bigquery_client.query(f"SELECT {select}", job_config=bigquery.QueryJobConfig(query_parameters=params))
    row = next(iter(job.result()))
    assert tuple(row.values()) == (None, None, expected_token("PII", '{"street":"1 Main St"}'))


def _observe_shared_group_input(sql: str) -> str:
    """Check two reads of the actual grouped input in the same synthetic-view job."""
    exp = sqlglot.exp
    statement = sqlglot.parse_one(sql, read="bigquery")
    source = next(cte for cte in statement.ctes if cte.this.find(exp.RowNumber) is not None)
    slots = {item.unalias().name: item.alias for item in source.this.selects if isinstance(item.unalias(), exp.Column)}
    person, marker = (exp.to_identifier(slots[name], quoted=True).sql("bigquery") for name in ("id", "read_marker"))
    saved = source.args["alias"].this.sql("bigquery")
    checked = sqlglot.parse_one(f"""
        SELECT * FROM page_result
        WHERE IF((SELECT COUNT(*) = 2 AND COUNTIF(a.{marker} = b.{marker}) = 2
                  FROM {saved} AS a JOIN {saved} AS b ON a.{person} = b.{person}),
                 TRUE, ERROR('Shared group input did not retain both per-row markers'))
    """, read="bigquery")
    checked.set("with_", statement.args["with_"].copy())
    statement.set("with_", None)
    checked.args["from_"].set("this", statement.subquery("page_result"))
    return checked.sql("bigquery")


def test_live_marked_groups_check_values_in_the_database(bigquery_client, monkeypatch):
    # VEIL-446: a real BigQuery grouping can compare two differently spelled values as equal.
    from google.cloud import bigquery

    submit = bigquery_client.query
    attempts = observed_attempts = 0
    observe_input = False

    def query_once(sql, *, job_config):
        nonlocal attempts, observed_attempts
        if observe_input:
            sql = _observe_shared_group_input(sql)
        if not job_config.dry_run:
            assert attempts < 3, "The sandbox check may only attempt three SELECT jobs"
            attempts += 1
            observed_attempts += int(observe_input)
        job = submit(sql, job_config=job_config, retry=None, job_retry=None)
        result = job.result

        # The backend sets its own job retry at result time, which can resubmit a failed SELECT.
        def read_once(**kwargs):
            return result(**{**kwargs, "retry": None, "job_retry": None})

        monkeypatch.setattr(job, "result", read_once)
        return job

    monkeypatch.setattr(bigquery_client, "query", query_once)
    dataset = bigquery.Dataset(f"{BIGQUERY_PROJECT}.pseudogate_guard_{uuid.uuid4().hex[:12]}")
    dataset.location = "US"
    dataset = bigquery_client.create_dataset(dataset)
    try:
        view = bigquery.Table(f"{dataset.project}.{dataset.dataset_id}.signups")
        view.view_query = """
            SELECT *, COLLATE(city, 'und:ci') AS city_ci, GENERATE_UUID() AS read_marker FROM UNNEST([
                STRUCT(2 AS id, 'FAIRVIEW' AS city), STRUCT(27 AS id, 'Fairview' AS city),
                STRUCT(3 AS id, 'Lakeview' AS city), STRUCT(10 AS id, 'Lakeview' AS city)
            ])
        """
        bigquery_client.create_table(view)
        settings = BigQuerySettings(project=dataset.project, datasets=[dataset.dataset_id], max_bytes=64 * 1024**2)
        backend = BigQueryBackend(settings, client=bigquery_client)
        catalog = backend.load_catalog([])
        table = catalog.find("signups")
        gateway = Gateway(backend, catalog, TokenKey(TEST_KEY.encode()), groups_only={table.display_name: Rule("id", 2)})
        sql = "SELECT COLLATE(city, 'und:ci') AS place, COUNT(*) AS people FROM signups WHERE {} GROUP BY 1"
        assert table_rows(gateway.run_query(sql.format("id IN (3, 10)"))) == [["Lakeview", "2"]]
        with pytest.raises(GatewayError, match="The database found more than one value") as refusal:
            gateway.run_query(sql.format("id IN (2, 27)") + " LIMIT 0")
        assert refusal.value.reason == "groups-only"
        normalized = (
            "SELECT CASE WHEN COUNT(*) = 2 THEN LOWER(city_ci) "
            "ELSE CAST(CAST(city_ci AS INT64) AS STRING) END AS place, COUNT(read_marker) AS samples "
            "FROM signups WHERE id IN (2, 27) GROUP BY city_ci"
        )
        observe_input = True
        assert table_rows(gateway.run_query(normalized)) == [["fairview", "2"]]
        assert attempts == 3 and observed_attempts == 1
    finally:
        bigquery_client.delete_dataset(dataset.reference, delete_contents=True)


def test_live_misspelled_column_is_answered_with_the_table_and_its_columns(bigquery_demo):
    # From the SQL-errors work: a misspelled column is answered with the table's columns and the
    # database's close matches, on BigQuery as on DuckDB and Postgres.
    gateway = live_gateway(bigquery_demo, max_bytes=GIGABYTE)
    with pytest.raises(GatewayError) as rejected:
        gateway.run_query("SELECT emial FROM customers")
    assert str(rejected.value) == (
        f"The database rejected the query. Column emial is not in {BIGQUERY_DATASET}.customers. "
        "Its columns: id, full_name, email, phone, birth_date, city, signed_up_on. "
        "The database's closest matches: email."
    )


def test_live_time_bucket_functions_run(bigquery_demo):
    # From the SQL-errors work: functions refused as unknown though each reads only its arguments. 2025-01-08
    # is a Wednesday; buckets of 7 days count from 1950-01-01, a Sunday, so its bucket starts 2025-01-05.
    gateway = live_gateway(bigquery_demo, max_bytes=GIGABYTE)
    rows = gateway.run_query(
        "SELECT DATE_BUCKET(DATE '2025-01-08', INTERVAL 7 DAY), "
        "DATETIME_BUCKET(DATETIME '2025-01-08 10:30:00', INTERVAL 1 HOUR), "
        "TIMESTAMP_BUCKET(TIMESTAMP '2025-01-08 10:30:00 UTC', INTERVAL 1 HOUR)"
    )
    assert table_rows(rows) == [["2025-01-05", "2025-01-08T10:00:00", "2025-01-08T10:00:00+00:00"]]


def dry_run_bytes(client, sql: str, uses_key: bool) -> int:
    from google.cloud import bigquery

    pads = TokenKey(TEST_KEY.encode()).params() if uses_key else []
    params = [bigquery.ScalarQueryParameter(n, "BYTES", v) for n, v in zip(BIGQUERY_PARAM_NAMES, pads)]
    config = bigquery.QueryJobConfig(dry_run=True, use_query_cache=False, query_parameters=params)
    return client.query(sql, job_config=config).total_bytes_processed


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM {orders}",
        "SELECT count(*) FROM {orders}",
        "SELECT * FROM {orders}",
        "SELECT email FROM {customers}",
        "SELECT c.city, count(*) FROM {customers} c JOIN {orders} o ON o.customer_id = c.id GROUP BY 1",
        "SELECT total FROM {orders} FOR SYSTEM_TIME AS OF CURRENT_TIMESTAMP()",
    ],
)
def test_live_reading_through_the_checked_columns_scans_no_more_bytes(bigquery_demo, sql):
    # BigQuery bills the columns and partitions a query reads; its planner must still leave out
    # the ones the subquery lists but the query never uses.
    gateway = live_gateway(bigquery_demo, max_bytes=GIGABYTE)
    tables = ("orders", "customers")
    sent = rewrite(sql.format(**{t: t for t in tables}), gateway.catalog, max_rows=gateway.max_rows)
    direct = sql.format(**{t: f"`{BIGQUERY_PROJECT}.{BIGQUERY_DATASET}.{t}`" for t in tables})
    assert dry_run_bytes(bigquery_demo, sent.sql, sent.uses_key) == dry_run_bytes(bigquery_demo, direct, False)


@pytest.mark.parametrize(
    ("table", "where"),
    [
        ("orders_by_customer", "customer_id = 7"),
        ("orders_by_load_day", "_PARTITIONDATE = '{day}'"),
        ("orders_by_load_day", "_PARTITIONTIME = TIMESTAMP '{day}'"),
    ],
)
def test_live_a_partition_filter_through_the_checked_columns_skips_the_same_partitions(bigquery_demo, table, where):
    gateway = live_gateway(bigquery_demo, max_bytes=GIGABYTE)
    sql = "SELECT count(*), sum(total) FROM {table} WHERE " + where.format(day=LOAD_DAYS[0])
    sent = rewrite(sql.format(table=table), gateway.catalog, max_rows=gateway.max_rows)
    skipped = dry_run_bytes(bigquery_demo, sql.format(table=f"`{BIGQUERY_PROJECT}.{BIGQUERY_DATASET}.{table}`"), False)
    whole = dry_run_bytes(bigquery_demo, f"SELECT count(*), sum(total) FROM `{BIGQUERY_PROJECT}.{BIGQUERY_DATASET}.orders`", False)
    # The table read directly skips partitions, so an equal count below means the subquery did too.
    assert 0 < skipped < whole
    assert dry_run_bytes(bigquery_demo, sent.sql, sent.uses_key) == skipped


def test_live_an_agent_reads_one_load_day_of_a_table_that_requires_a_partition_filter(bigquery_demo):
    gateway = live_gateway(bigquery_demo, max_bytes=GIGABYTE)
    day = LOAD_DAYS[0]
    rows = gateway.run_query(
        f"SELECT count(*), sum(total), min(_PARTITIONDATE) FROM orders_by_load_day WHERE _PARTITIONDATE = '{day}'"
    )
    # The demo shop's 73 orders with an even id, worth 9459.97, were loaded on that day.
    assert table_rows(rows) == [["73", "9459.97", day.isoformat()]]


def live_gateway_with_parts(client, parts: dict[str, str]) -> Gateway:
    gateway = live_gateway(client, max_bytes=GIGABYTE)
    apply_parts(gateway.catalog.tables, rules_from_config(parts))
    return gateway


def test_live_the_year_part_gives_the_average_age_and_stays_out_of_select_star(bigquery_demo):
    gateway = live_gateway_with_parts(bigquery_demo, {"customers.birth_date": "year"})
    top = TOP_CUSTOMER["id"]
    age = gateway.run_query("SELECT avg(2026 - birth_date_year) AS age FROM customers")
    grouped = gateway.run_query(
        "SELECT birth_date_year, count(*) AS n FROM customers WHERE birth_date_year >= 1990 "
        "GROUP BY birth_date_year ORDER BY birth_date_year"
    )
    named = gateway.run_query(f"SELECT birth_date, birth_date_year FROM customers WHERE id = {top}")
    star = gateway.run_query(f"SELECT * FROM customers WHERE id = {top} AND birth_date_year > 1900")
    joined = gateway.run_query(
        f"SELECT * FROM customers c JOIN orders o ON o.customer_id = c.id WHERE c.id = {top} AND birth_date_year > 1900 LIMIT 1"
    )
    # The 40 birth years in shop.sql sum to 78,889: 2026 - 78,889 / 40 = 53.775. BigQuery's AVG of
    # an INT64 is a FLOAT64, so the answer is the nearest double, such as 53.77499999999999.
    assert float(table_rows(age)[0][0]) == pytest.approx(53.775)
    assert table_rows(grouped) == [[year, "1"] for year in ("1992", "1993", "1994", "1995", "1999", "2003")]
    assert table_rows(named) == [[expected_token("DATE", TOP_CUSTOMER["birth_date"]), TOP_CUSTOMER["birth_date"][:4]]]
    customers = "id | full_name | email | phone | birth_date | city | signed_up_on"
    assert star.splitlines()[0] == f"| {customers} |"
    # BigQuery gives a result one name per column, so it names the second id column id_1.
    assert joined.splitlines()[0] == f"| {customers} | id_1 | customer_id | ordered_on | total | status |"


def test_live_the_email_domain_part_groups_addresses_and_stays_out_of_select_star(bigquery_demo, demo_duckdb):
    gateway = live_gateway(bigquery_demo, max_bytes=GIGABYTE)
    before = json.loads(gateway.schema(catalog=True))
    assert all(row[1] != "email_domain" for row in before["columns"])
    with pytest.raises(GatewayError):
        gateway.run_query("SELECT email_domain FROM customers")
    apply_parts(gateway.catalog.tables, rules_from_config({
        "customers.email": "domain", "newsletter_signups.email": "domain",
    }))
    after = json.loads(gateway.schema(catalog=True))
    assert after["version"] != before["version"]
    assert [row[1:] for row in after["columns"] if row[1] == "email_domain"] == [
        ["email_domain", "STRING", "domain"],
        ["email_domain", "STRING", "domain"],
    ]
    with duckdb.connect(str(demo_duckdb), read_only=True) as shop:
        customer_counts = shop.execute(
            "SELECT split_part(email, '@', 2) AS domain, count(*) FROM customers GROUP BY 1 ORDER BY 1"
        ).fetchall()
        signup_counts = shop.execute(
            "SELECT split_part(email, '@', 2), count(*) FROM newsletter_signups GROUP BY 1 ORDER BY 1"
        ).fetchall()
        customer_columns = [column[0] for column in shop.execute("SELECT * FROM customers LIMIT 0").description]
        emails = shop.execute("SELECT email FROM customers WHERE email LIKE '%@example.com'").fetchall()

    customers = gateway.run_query("SELECT email_domain, count(*) FROM customers GROUP BY 1 ORDER BY 1")
    signups = gateway.run_query("SELECT email_domain, count(*) FROM newsletter_signups GROUP BY 1 ORDER BY 1")
    star = gateway.query("SELECT * FROM customers WHERE email_domain = 'example.com'", "run_query")

    assert table_rows(customers) == [[domain, str(count)] for domain, count in customer_counts]
    assert table_rows(signups) == [[domain, str(count)] for domain, count in signup_counts]
    assert star.columns == customer_columns
    assert len(star.rows) == dict(customer_counts)["example.com"]
    assert {row[star.columns.index("email")] for row in star.rows} == {
        expected_token("EMAIL", address) for address, in emails
    }
    apply_parts(gateway.catalog.tables, rules_from_config({"newsletter_signups.email": "domain"}), min_rows=10)
    small = gateway.run_query("SELECT email_domain, count(*) FROM newsletter_signups GROUP BY 1")
    assert table_rows(small) == [["other", str(sum(count for _, count in signup_counts))]]
    other = gateway.run_query("SELECT count(*) FROM newsletter_signups WHERE email_domain = 'other'")
    assert table_rows(other) == [[str(sum(count for _, count in signup_counts))]]
    with pytest.raises(GatewayError) as alias:
        gateway.run_query(
            "WITH cohort AS (SELECT LOWER(email_domain) AS d FROM newsletter_signups) "
            "SELECT count(*) FROM cohort WHERE d = 'example.com'"
        )
    assert alias.value.reason == "small-domain"
    for domain in ("example.com", "example.invalid"):
        with pytest.raises(GatewayError) as refusal:
            gateway.run_query(f"SELECT count(*) FROM newsletter_signups WHERE email_domain = '{domain}'")
        assert refusal.value.reason == "small-domain"


def test_live_a_zip_part_gives_the_first_3_digits_and_000_for_a_small_area(bigquery_client, tmp_path):
    from google.cloud import bigquery

    from pseudogate.demo import build_demo_duckdb

    source = build_demo_duckdb(tmp_path / "clinic.duckdb", "clinic")
    with duckdb.connect(str(source), read_only=True) as con:
        patients = [{"id": i, "zip": z} for i, z in con.execute("SELECT id, zip FROM patients ORDER BY id").fetchall()]
        providers = [{"id": i, "office_zip": z} for i, z in con.execute("SELECT id, office_zip FROM providers ORDER BY id").fetchall()]
    names = {"patients": f"zip_patients_{uuid.uuid4().hex[:8]}", "providers": f"zip_providers_{uuid.uuid4().hex[:8]}"}
    loads = (
        (names["patients"], patients, [bigquery.SchemaField("id", "STRING"), bigquery.SchemaField("zip", "STRING")]),
        (names["providers"], providers, [bigquery.SchemaField("id", "STRING"), bigquery.SchemaField("office_zip", "INT64")]),
    )
    try:
        for name, rows, schema in loads:
            table = f"{BIGQUERY_PROJECT}.{BIGQUERY_DATASET}.{name}"
            bigquery_client.load_table_from_json(rows, table, job_config=bigquery.LoadJobConfig(schema=schema)).result()
        gateway = live_gateway_with_parts(
            bigquery_client, {f"{names['patients']}.zip": "zip3", f"{names['providers']}.office_zip": "zip3"}
        )
        zips = table_rows(gateway.run_query(f"SELECT id, zip_zip3 FROM {names['patients']} ORDER BY id"))
        offices = table_rows(gateway.run_query(f"SELECT id, office_zip_zip3 FROM {names['providers']} ORDER BY id"))
    finally:
        for name in names.values():
            bigquery_client.delete_table(f"{BIGQUERY_PROJECT}.{BIGQUERY_DATASET}.{name}", not_found_ok=True)
    # clinic.sql: areas 821, 059 and 202 held 20,000 people or fewer in the 2020 Census, and
    # 974, 100 and 021 more; office_zip is a number, so PR-02's 2134 is ZIP 02134.
    assert zips == [
        ["PT-0001", "974"], ["PT-0002", "000"], ["PT-0003", "000"], ["PT-0004", "000"],
        ["PT-0005", "100"], ["PT-0006", "974"], ["PT-0007", "021"], ["PT-0008", "NULL"],
    ]
    assert offices == [["PR-01", "974"], ["PR-02", "021"], ["PR-03", "000"]]


@pytest.mark.parametrize("size", [0, None, 5 * GIGABYTE])
def test_estimate_only_never_dispatches_a_paid_job(stand_in_gateway, size):
    client = DryRunOnly(scanned=size)
    gateway = stand_in_gateway(client)
    answer = gateway.run_query("SELECT * FROM orders", estimate_only=True)
    assert ("unknown" if size is None else f"{size} bytes") in answer
    assert "not executed" in answer
    with pytest.raises(GatewayError):
        gateway.run_query("DELETE FROM orders", estimate_only=True)
    assert [job.dry_run for job in client.jobs] == [True]


def test_search_estimate_never_reads_the_search_column(search_gateway):
    gateway, client = search_gateway(lambda notes: SearchesNotes(notes, read=2000, scanned=3000))
    answer = gateway.run_query("SELECT count(*) FROM support_notes WHERE note LIKE '%Refund%'", estimate_only=True)
    assert "unknown" in answer and not client.sent
