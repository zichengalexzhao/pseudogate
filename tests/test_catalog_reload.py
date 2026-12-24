"""The catalog is read again while pseudogate runs.

Intent (the plan's "catalog refresh" part): after the checked-columns part, a table or column
added after startup stayed unknown until a restart. Now the catalog is read again every
refresh_minutes (pseudogate.yaml, default 10, 0 turns it off), and at once, at most once a
minute, when a query names a table the catalog lacks. A new table or column goes through the
labels, dbt manifest, name rules, strict mode, value check and PHI classes startup applies before
it is served, and a query naming it gets the still-checking answer until then. Dropped tables and
columns leave the catalog; schema, list_tables and describe_table show the current one. The log
names what was added and dropped, never a value, and a failed reload keeps the last catalog and
logs one line.

Intent (asked once PHI mode's number check and same-name stand-in sharing landed): a table or
column picked up after startup gets that number check and that sharing too.

Intent (asked after a code filled on two rows passed for a record number): a catalog read
withholds a number column whose sample holds fewer than 20 values, too few to tell a record
number from a code, and judges it once a later read finds 20, keeping it withheld while a read
samples none of its values; the startup scan judges whatever its sample holds.

DuckDB files cannot change while pseudogate holds them, so these tests run on Postgres, and they
call the reload instead of waiting for it. The data is the made-up demo shop and clinic.
"""

from __future__ import annotations

import json
import logging
import re
import threading

import pytest
from conftest import (
    CLINIC_SCHEMA,
    DETECTED_FILE,
    ORDER_COUNT,
    POSTGRES_DSN,
    READER_PASSWORD,
    READER_ROLE,
    TEST_KEY,
    TOP_CUSTOMER,
    expected_token,
    open_gateway,
    table_rows,
)

from pseudogate import phi
from pseudogate.backends import PostgresBackend
from pseudogate.catalog import Column
from pseudogate.cli import build_gateway, parse_args
from pseudogate.demo import CLINIC_CONFIG, DEMO_CONFIG
from pseudogate.gateway import GatewayError

ORDER_COLUMNS = ["id", "customer_id", "ordered_on", "total", "status"]  # orders in src/pseudogate/demo/shop.sql
GRANT = f"GRANT SELECT ON {{}} TO {READER_ROLE}"
FAILED_RELOAD = "could not read the catalog again, so the tables and columns read before stay served: "


def as_owner(*statements: str) -> None:
    """Change the test database as its owner, as a migration would while pseudogate runs."""
    import psycopg

    with psycopg.connect(POSTGRES_DSN, autocommit=True) as owner:
        owner.execute("SET lock_timeout = '10s'")
        for statement in statements:
            owner.execute(statement)


def schema_line(gateway, table: str) -> str:
    return next(line for line in gateway.schema().splitlines() if line.startswith(f"public.{table}("))


@pytest.fixture
def shop(postgres_demo, monkeypatch):
    gateway = open_gateway("postgres", postgres_demo, monkeypatch=monkeypatch)
    yield gateway
    gateway.backend.close()


def test_a_column_named_email_added_to_orders_comes_back_as_email_tokens_after_a_reload(shop, caplog):
    # A constant default fills every row without rewriting the table, so the demo rows keep
    # their order for the tests that follow.
    as_owner(f"ALTER TABLE orders ADD COLUMN email VARCHAR DEFAULT '{TOP_CUSTOMER['email']}'")
    try:
        with caplog.at_level(logging.INFO, logger="pseudogate"):
            changes = shop.refresh.reload()
        rows = table_rows(shop.run_query("SELECT id, email FROM orders WHERE id = 1000"))
        line = schema_line(shop, "orders")
    finally:
        as_owner("ALTER TABLE orders DROP COLUMN email")
    assert changes.added_columns == ["public.orders.email"]
    assert rows == [["1000", expected_token("EMAIL", TOP_CUSTOMER["email"])]]
    assert "email charactervarying token:EMAIL" in line
    assert "catalog read again: added columns public.orders.email" in caplog.text
    assert TOP_CUSTOMER["email"] not in caplog.text


def test_a_new_table_is_served_only_after_its_value_check(postgres_demo, monkeypatch, detector):
    # payee matches no name rule, so only the value check can find the people in it.
    monkeypatch.setattr("pseudogate.cli.Detector", lambda: detector)
    gateway = open_gateway("postgres", postgres_demo, monkeypatch=monkeypatch)
    entered, release = threading.Event(), threading.Event()
    sample = PostgresBackend.sample

    def held(self, table, columns, rows, **options):
        entered.set()
        release.wait(10)
        return sample(self, table, columns, rows, **options)

    monkeypatch.setattr(PostgresBackend, "sample", held)
    gateway.scan.wait = 0.5
    as_owner(
        "CREATE TABLE refunds AS SELECT o.id, o.customer_id, c.full_name AS payee, o.total AS amount "
        "FROM orders o JOIN customers c ON c.id = o.customer_id",
        GRANT.format("refunds"),
    )
    try:
        changes = gateway.refresh.reload()
        assert entered.wait(10)
        with pytest.raises(GatewayError) as waiting:
            gateway.run_query("SELECT payee FROM refunds")
        listed_while_checking = gateway.list_tables()
        release.set()
        gateway.scan.join()
        gateway.hints.join()
        payees = table_rows(gateway.run_query(f"SELECT DISTINCT payee FROM refunds WHERE customer_id = {TOP_CUSTOMER['id']}"))
        described = gateway.describe_table("refunds")
        listed = gateway.list_tables()
    finally:
        release.set()
        as_owner("DROP TABLE refunds")
        gateway.backend.close()
    assert changes.added_tables == ["public.refunds"]
    assert waiting.value.reason == "still-checking"
    assert "- public.refunds (4 columns); still checking this table for personal data" in listed_while_checking
    assert payees == [[expected_token("PERSON", TOP_CUSTOMER["full_name"])]]
    assert "payee (PERSON, detected by values)" in listed
    assert "payee" in described and TOP_CUSTOMER["full_name"] not in described


def test_a_column_added_empty_is_checked_again_at_the_next_reload_once_filled(postgres_demo, monkeypatch, detector):
    """From the review of this part: a column a migration adds is usually empty when the reload
    first checks it, so only a column whose sample held text counts as checked, and each reload
    checks the others again. The application then fills it on the rows it adds, so that check
    reads the newest rows by primary key: 20 rows picked across these 73,000 hold one of the
    new ones about one time in a hundred. The table is the test's own, so no demo row changes."""
    monkeypatch.setattr("pseudogate.cli.Detector", lambda: detector)
    as_owner(
        "CREATE TABLE refunds AS SELECT g * 10000 + o.id AS id, o.customer_id, o.total AS amount "
        "FROM orders o, generate_series(1, 500) g",
        "ALTER TABLE refunds ADD PRIMARY KEY (id)",
        GRANT.format("refunds"),
    )
    try:
        gateway = open_gateway("postgres", postgres_demo, monkeypatch=monkeypatch)
        try:
            as_owner("ALTER TABLE refunds ADD COLUMN payee VARCHAR")
            gateway.refresh.reload()
            gateway.scan.join()
            # The refunds of the 20 newest orders and of the top customer's, after the migration.
            as_owner(
                "INSERT INTO refunds SELECT 10000000 + o.id, o.customer_id, o.total, c.full_name "
                "FROM orders o JOIN customers c ON c.id = o.customer_id "
                f"WHERE o.id > (SELECT max(id) - 20 FROM orders) OR o.customer_id = {TOP_CUSTOMER['id']}"
            )
            filled = gateway.refresh.reload()
            gateway.scan.join()
            payees = table_rows(
                gateway.run_query(
                    f"SELECT DISTINCT payee FROM refunds WHERE customer_id = {TOP_CUSTOMER['id']} AND payee IS NOT NULL"
                )
            )
            listed = gateway.list_tables()
        finally:
            gateway.backend.close()
    finally:
        as_owner("DROP TABLE refunds")
    assert not filled  # filling the column changed no table or column the catalog lists
    assert payees == [[expected_token("PERSON", TOP_CUSTOMER["full_name"])]]
    assert "payee (PERSON, detected by values)" in listed


def test_a_new_table_gets_the_config_labels_the_changed_dbt_manifest_and_strict_mode(postgres_demo, monkeypatch, tmp_path):
    manifest = json.loads((DEMO_CONFIG.parent / "manifest.json").read_text(encoding="utf-8"))
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    config = tmp_path / "pseudogate.yaml"
    config.write_text(
        f"personal:\n  gift_cards.holder: PERSON\ndbt_manifest: {manifest_path.name}\nstrict: true\n", encoding="utf-8"
    )
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    gateway = build_gateway(
        parse_args(["--postgres", postgres_demo, "--config", str(config), "--detected-file", str(DETECTED_FILE[0])])
    )
    as_owner(
        "CREATE TABLE gift_cards (id INTEGER, holder VARCHAR, code VARCHAR, memo VARCHAR)",
        f"INSERT INTO gift_cards VALUES (1, '{TOP_CUSTOMER['full_name']}', 'GC-7781', 'Wrapped in red paper')",
        GRANT.format("gift_cards"),
    )
    # The manifest's next build documents the new table, after pseudogate read the first one.
    manifest["sources"]["source.shop_demo.shop.gift_cards"] = {
        "resource_type": "source",
        "name": "gift_cards",
        "identifier": "gift_cards",
        "description": "Gift cards sold in the shop.",
        "columns": {"code": {"name": "code", "description": "Code printed on the card.", "meta": {"pii": "ID"}}},
    }
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    try:
        gateway.refresh.reload()
        row = table_rows(gateway.run_query("SELECT id, holder, code, memo FROM gift_cards"))
        described = gateway.describe_table("gift_cards")
    finally:
        as_owner("DROP TABLE gift_cards")
        gateway.backend.close()
    assert row == [
        ["1", expected_token("PERSON", TOP_CUSTOMER["full_name"]), expected_token("ID", "GC-7781"), expected_token("TEXT", "Wrapped in red paper")]
    ]
    assert "Gift cards sold in the shop." in described and "Code printed on the card." in described


def test_a_dropped_table_and_column_leave_the_catalog(postgres_demo, monkeypatch, caplog):
    as_owner(
        "ALTER TABLE orders ADD COLUMN gift_note VARCHAR DEFAULT 'Happy birthday'",
        "CREATE TABLE gift_wraps AS SELECT 1 AS id, 'red' AS colour",
        GRANT.format("gift_wraps"),
    )
    gateway = None
    try:
        gateway = open_gateway("postgres", postgres_demo, monkeypatch=monkeypatch)
        assert "gift_note" in schema_line(gateway, "orders") and "public.gift_wraps(" in gateway.schema()
        as_owner("ALTER TABLE orders DROP COLUMN gift_note", "DROP TABLE gift_wraps")
        with caplog.at_level(logging.INFO, logger="pseudogate"):
            changes = gateway.refresh.reload()
        schema = gateway.schema()
        listed = gateway.list_tables()
        star = gateway.query("SELECT * FROM orders", "run_query")
        with pytest.raises(GatewayError) as gone:
            gateway.describe_table("gift_wraps")
    finally:
        as_owner("ALTER TABLE orders DROP COLUMN IF EXISTS gift_note", "DROP TABLE IF EXISTS gift_wraps")
        if gateway is not None:
            gateway.backend.close()
    assert (changes.dropped_tables, changes.dropped_columns) == (["public.gift_wraps"], ["public.orders.gift_note"])
    assert "gift_note" not in schema and "gift_wraps" not in schema + listed
    assert star.columns == ORDER_COLUMNS and len(star.rows) == 100  # max_rows in the demo config
    assert str(gone.value) == "Table gift_wraps is not available. Call list_tables to see the tables you can read."
    assert "catalog read again: dropped tables public.gift_wraps; dropped columns public.orders.gift_note" in caplog.text


def test_a_query_naming_a_table_the_catalog_lacks_reads_it_again_at_most_once_a_minute(shop):
    now = [1000.0]
    shop.refresh.clock = lambda: now[0]
    as_owner("CREATE TABLE gift_cards AS SELECT 1 AS id, 25.00 AS balance", GRANT.format("gift_cards"))
    try:
        first = table_rows(shop.run_query("SELECT balance FROM gift_cards"))
        as_owner("CREATE TABLE gift_card_uses AS SELECT 1 AS card_id, 5.00 AS spent", GRANT.format("gift_card_uses"))
        now[0] += 59
        with pytest.raises(GatewayError) as within_the_minute:
            shop.run_query("SELECT spent FROM gift_card_uses")
        now[0] += 1
        described = shop.describe_table("gift_card_uses")
    finally:
        as_owner("DROP TABLE IF EXISTS gift_cards, gift_card_uses")
    assert first == [["25.00"]]
    assert within_the_minute.value.reason == "unknown-table"
    assert "spent" in described


def test_a_column_renamed_after_startup_is_read_again_instead_of_breaking_its_table(shop):
    # Intent (the goal's on-demand reload, reaching columns too): the checked-columns part
    # answered a renamed column by asking for a restart, and every query on its table failed
    # until then.
    now = [1000.0]
    shop.refresh.clock = lambda: now[0]
    as_owner("ALTER TABLE orders RENAME COLUMN status TO state")
    try:
        counted = table_rows(shop.run_query("SELECT count(*) FROM orders"))
        as_owner("ALTER TABLE orders RENAME COLUMN state TO status")
        now[0] += 30
        with pytest.raises(GatewayError) as within_the_minute:
            shop.run_query("SELECT count(*) FROM orders")
        now[0] += 30
        counted_again = table_rows(shop.run_query("SELECT count(*) FROM orders"))
    finally:
        as_owner("DO $$ BEGIN ALTER TABLE orders RENAME COLUMN state TO status; EXCEPTION WHEN undefined_column THEN END $$")
    assert counted == counted_again == [[str(ORDER_COUNT)]]
    assert str(within_the_minute.value) == (
        "The database rejected the query. Column state of public.orders is no longer in the database: the table "
        "changed after pseudogate last read the catalog, and pseudogate reads only the columns it checked. It "
        "reads the catalog again at most once a minute: run the query again in a minute."
    )


def test_a_failed_reload_keeps_the_catalog_and_logs_one_line(shop, caplog):
    import psycopg

    as_owner("CREATE TABLE gift_cards AS SELECT 1 AS id, 25.00 AS balance", GRANT.format("gift_cards"))
    before = shop.catalog
    try:
        # The server ends pseudogate's connection, as a restart or failover would, so the next
        # read of the catalog fails.
        with psycopg.connect(POSTGRES_DSN, autocommit=True) as owner:
            owner.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = %s", [READER_ROLE])
        with caplog.at_level(logging.INFO, logger="pseudogate"), pytest.raises(GatewayError) as unknown:
            shop.run_query("SELECT balance FROM gift_cards")
        counted = table_rows(shop.run_query("SELECT count(*) FROM orders"))
    finally:
        as_owner("DROP TABLE gift_cards")
    assert unknown.value.reason == "unknown-table"
    assert [record.getMessage() for record in caplog.records if "catalog" in record.getMessage()] == [
        FAILED_RELOAD + "AdminShutdown"  # psycopg's class for a connection the server ended
    ]
    assert shop.catalog is before
    assert counted == [[str(ORDER_COUNT)]]
    assert READER_PASSWORD not in caplog.text


def test_refresh_minutes_0_turns_the_reload_off(postgres_demo, monkeypatch, tmp_path):
    config = tmp_path / "pseudogate.yaml"
    config.write_text("personal:\n  customers.email: EMAIL\nrefresh_minutes: 0\n", encoding="utf-8")
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    gateway = build_gateway(
        parse_args(["--postgres", postgres_demo, "--config", str(config), "--detected-file", str(DETECTED_FILE[0])])
    )
    as_owner("CREATE TABLE gift_cards AS SELECT 1 AS id, 25.00 AS balance", GRANT.format("gift_cards"))
    try:
        with pytest.raises(GatewayError) as unknown:
            gateway.run_query("SELECT balance FROM gift_cards")
        schema = gateway.schema()
    finally:
        as_owner("DROP TABLE gift_cards")
        gateway.backend.close()
    assert gateway.refresh is None
    assert unknown.value.reason == "unknown-table"
    assert "gift_cards" not in schema


def test_the_catalog_is_read_again_every_10_minutes_by_default(shop):
    assert shop.refresh.minutes == 10


def open_phi_clinic(source: str, monkeypatch):
    """PHI mode on the demo clinic without the phi extra, its startup value scan finished."""
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    monkeypatch.setattr("pseudogate.phitext.available", lambda: False)
    gateway = build_gateway(
        parse_args(
            ["--postgres", source, "--config", str(CLINIC_CONFIG), "--schema", CLINIC_SCHEMA, "--phi"]
            + ["--detected-file", str(DETECTED_FILE[0])]
        )
    )
    gateway.scan.join()
    return gateway


def test_phi_mode_gives_a_phone_column_added_after_startup_stand_ins(postgres_clinic, monkeypatch):
    gateway = open_phi_clinic(postgres_clinic, monkeypatch)
    # Stand-ins are written 202-555-0147; the stored numbers are written another way, so none
    # can equal one.
    stored = "(202) 555-0147"
    as_owner(f"ALTER TABLE {CLINIC_SCHEMA}.patients ADD COLUMN emergency_contact_phone VARCHAR DEFAULT '{stored}'")
    try:
        gateway.refresh.reload()
        phones = [row[0] for row in table_rows(gateway.run_query("SELECT emergency_contact_phone FROM patients"))]
        listed = gateway.list_tables()
    finally:
        as_owner(f"ALTER TABLE {CLINIC_SCHEMA}.patients DROP COLUMN emergency_contact_phone")
        gateway.backend.close()
    assert phones and all(re.fullmatch(r"[2-9]\d\d-555-01\d\d", phone) for phone in phones)
    assert "emergency_contact_phone (PHONE)" in listed


def test_phi_mode_withholds_a_text_column_added_after_startup_with_the_startup_install_line(
    postgres_clinic, monkeypatch
):
    """Without the phi extra a new text column is withheld, and its line names the same install
    line as startup's, which names the source's extra too, so following it drops nothing."""
    gateway = open_phi_clinic(postgres_clinic, monkeypatch)
    as_owner(f"ALTER TABLE {CLINIC_SCHEMA}.patients ADD COLUMN visit_notes VARCHAR DEFAULT 'none'")
    try:
        gateway.refresh.reload()
        described = gateway.describe_table("patients")
    finally:
        as_owner(f"ALTER TABLE {CLINIC_SCHEMA}.patients DROP COLUMN visit_notes")
        gateway.backend.close()
    rows = {row[0]: row[2] for row in table_rows(described.split("\n\n")[0])}
    assert gateway.phi.fix != phi.PHI_EXTRA
    assert rows["visit_notes"] == f"withheld: {phi.TEXT}: {gateway.phi.fix}"


# Made-up chart numbers of five digits: key stand-ins have seven (fakes.py), so none can equal one.
CHARTS = [  # one row each in the charts table: at least phi.MIN_NUMBER_VALUES, so a read judges them
    41207, 41215, 41228, 41236, 41249, 41253, 41262, 41270, 41281, 41294, 41302, 41317,
    41325, 41338, 41346, 41359, 41361, 41374, 41388, 41395, 41403, 41416, 41429, 41437,
]
WARDS = {chart: 1 + i % 2 for i, chart in enumerate(CHARTS)}
VISIT_CHARTS = [41207, 41207, 41215, 41228, 41228]  # one row per visit, so a chart repeats
SCAN_CHARTS = [41236, 41236, 41249]  # too few to judge alone
TRIAGE = [1 + i % 5 for i in range(len(CHARTS))]  # made-up triage levels: a code that repeats


def stand_ins(gateway, sql: str) -> list[str]:
    return [row[0] for row in table_rows(gateway.run_query(sql))]


def is_key_stand_in(value: str) -> bool:
    return re.fullmatch(r"\d{7}", value) is not None


def test_phi_mode_checks_the_numbers_of_a_table_added_after_startup_and_shares_its_record_numbers(
    postgres_clinic, monkeypatch, caplog
):
    """A chart number no name rule matches, unique in a table made after startup, comes back as
    key stand-ins once that table is checked. Its stand-ins reach the chart column of another
    table made with it, too small to judge alone, and of a table served since startup, where a
    chart repeats, and the tables still join on them. The served table waits for that check
    meanwhile."""
    visits = f"{CLINIC_SCHEMA}.chart_visits"
    charts = f"{CLINIC_SCHEMA}.charts"
    scans = f"{CLINIC_SCHEMA}.chart_scans"
    caplog.set_level(logging.INFO, logger="pseudogate")
    as_owner(
        f"CREATE TABLE {visits} (chart INTEGER)",
        f"INSERT INTO {visits} VALUES " + ", ".join(f"({chart})" for chart in VISIT_CHARTS),
        GRANT.format(visits),
    )
    try:
        gateway = open_phi_clinic(postgres_clinic, monkeypatch)
        entered, release = threading.Event(), threading.Event()
        sample = PostgresBackend.sample

        def held(self, table, columns, rows, **options):
            if table.name == "charts":
                entered.set()
                release.wait(10)
            return sample(self, table, columns, rows, **options)

        try:
            served_before = stand_ins(gateway, "SELECT chart FROM chart_visits")
            monkeypatch.setattr(PostgresBackend, "sample", held)
            gateway.scan.wait = 0.5
            as_owner(
                f"CREATE TABLE {charts} (chart INTEGER, ward INTEGER)",
                f"INSERT INTO {charts} VALUES " + ", ".join(f"({chart}, {WARDS[chart]})" for chart in CHARTS),
                GRANT.format(charts),
                f"CREATE TABLE {scans} (chart INTEGER)",
                f"INSERT INTO {scans} VALUES " + ", ".join(f"({chart})" for chart in SCAN_CHARTS),
                GRANT.format(scans),
            )
            changes = gateway.refresh.reload()
            assert entered.wait(10)
            with pytest.raises(GatewayError) as waiting:
                gateway.run_query("SELECT chart FROM chart_visits")
            release.set()
            gateway.scan.join()
            found = stand_ins(gateway, "SELECT chart FROM charts")
            shared = stand_ins(gateway, "SELECT chart FROM chart_scans") + stand_ins(gateway, "SELECT chart FROM chart_visits")
            by_ward = table_rows(
                gateway.run_query(
                    "SELECT c.ward, COUNT(*) FROM chart_visits v JOIN charts c ON v.chart = c.chart GROUP BY c.ward ORDER BY c.ward"
                )
            )
        finally:
            release.set()
            if gateway.hints is not None:
                gateway.hints.join()
            gateway.backend.close()
    finally:
        as_owner(f"DROP TABLE IF EXISTS {visits}, {charts}, {scans}")
    assert served_before == [str(chart) for chart in VISIT_CHARTS]
    assert sorted(changes.added_tables) == [scans, charts]
    assert waiting.value.reason == "still-checking"
    assert len(set(found)) == len(CHARTS) and all(is_key_stand_in(value) for value in found)
    assert len(shared) == len(SCAN_CHARTS) + len(VISIT_CHARTS) and set(shared) <= set(found)
    assert by_ward == [["1", str(sum(WARDS[c] == 1 for c in VISIT_CHARTS))], ["2", str(sum(WARDS[c] == 2 for c in VISIT_CHARTS))]]
    assert f"{charts}.chart comes back as made-up key stand-ins" in caplog.text
    for table in (scans, visits):
        assert f"{table}.chart comes back as made-up key stand-ins, as {charts}.chart does" in caplog.text
    assert [chart for chart in CHARTS if str(chart) in caplog.text] == []


def test_phi_mode_withholds_a_number_column_filled_after_startup_until_a_read_finds_20_values(
    postgres_clinic, monkeypatch, caplog
):
    """Number columns a migration adds are empty when the read first checks them, so they stay
    served and each read checks them again on the table's newest rows. Filled on two rows, a
    chart number and a triage code each hold two different values, too few to tell the one from
    the other, so both are withheld, and the log says so once, not again at the read that finds
    a third. Once each holds 24 values, the next read judges them: the chart numbers come back
    as key stand-ins and the triage codes as stored. The table is the test's own, so no demo
    row changes."""
    requests = f"{CLINIC_SCHEMA}.chart_requests"
    filled = [f"({3001 + i}, {WARDS[chart]}, {chart}, {TRIAGE[i]})" for i, chart in enumerate(CHARTS)]
    caplog.set_level(logging.INFO, logger="pseudogate")
    as_owner(
        f"CREATE TABLE {requests} (id INTEGER PRIMARY KEY, ward INTEGER)",
        f"INSERT INTO {requests} SELECT g, 1 + g % 2 FROM generate_series(1, 3000) g",
        GRANT.format(requests),
    )
    try:
        gateway = open_phi_clinic(postgres_clinic, monkeypatch)
        try:
            as_owner(f"ALTER TABLE {requests} ADD COLUMN chart INTEGER, ADD COLUMN triage_level INTEGER")
            gateway.refresh.reload()
            gateway.scan.join()
            empty = table_rows(gateway.run_query("SELECT COUNT(chart) FROM chart_requests"))
            as_owner(f"INSERT INTO {requests} VALUES " + ", ".join(filled[:2]))
            few = gateway.refresh.reload()
            gateway.scan.join()
            described = gateway.describe_table("chart_requests")
            with pytest.raises(GatewayError) as withheld:
                gateway.run_query("SELECT chart FROM chart_requests WHERE chart IS NOT NULL")
            as_owner(f"INSERT INTO {requests} VALUES " + filled[2])
            gateway.refresh.reload()
            gateway.scan.join()
            as_owner(f"INSERT INTO {requests} VALUES " + ", ".join(filled[3:]))
            gateway.refresh.reload()
            gateway.scan.join()
            charts = stand_ins(gateway, "SELECT chart FROM chart_requests WHERE chart IS NOT NULL")
            levels = stand_ins(gateway, "SELECT triage_level FROM chart_requests WHERE triage_level IS NOT NULL")
        finally:
            if gateway.hints is not None:
                gateway.hints.join()
            gateway.backend.close()
    finally:
        as_owner(f"DROP TABLE {requests}")
    rows = {row[0]: row[2] for row in table_rows(described.split("\n\n")[0])}
    assert empty == [["0"]]
    assert not few  # filling the columns changed no table or column the catalog lists
    assert rows["chart"] == rows["triage_level"] == f"withheld: {phi.FEW_NUMBERS}"
    assert f"chart is withheld in PHI mode: {phi.FEW_NUMBERS}" in str(withheld.value)
    assert len(set(charts)) == len(CHARTS) and all(is_key_stand_in(value) for value in charts)
    assert sorted(levels) == sorted(str(level) for level in TRIAGE)
    for column in ("chart", "triage_level"):
        assert caplog.text.count(f"{requests}.{column} is withheld: its sampled rows hold fewer than 20 values") == 1
    assert f"{requests}.chart comes back as made-up key stand-ins" in caplog.text
    assert f"{requests}.triage_level comes back as made-up key stand-ins" not in caplog.text


def test_a_number_column_withheld_for_few_values_stays_withheld_while_a_read_samples_none_of_them():
    """A busy table's newest rows, or the pages a table without an integer key is sampled from,
    can miss a sparse column's few values; a read that samples none of them keeps the column
    withheld instead of serving those values as stored."""
    chart, level = Column("chart", "INTEGER"), Column("triage_level", "INTEGER")
    phi.withhold_few([chart, level], [(CHARTS[0], TRIAGE[0]), (CHARTS[1], TRIAGE[1])])
    phi.withhold_few([chart, level], [(None, None)] * phi.NUMBER_SAMPLE_ROWS)
    assert [(c.change, c.why) for c in (chart, level)] == [(phi.WITHHELD, phi.FEW_NUMBERS)] * 2
