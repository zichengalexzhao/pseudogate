"""Intent: VEIL-364's pool-limits part keeps Postgres read-only and bounded per transaction.

Use the optional Postgres suite's demo shop. Set PSEUDOGATE_TEST_PGBOUNCER_PORT to
run against a transaction-mode pooler on the scratch server's host, or
PSEUDOGATE_TEST_PGBOUNCER_STATEMENT_PORT to check refusal in statement mode.
"""

from __future__ import annotations

import os

import psycopg
import pytest
from conftest import POSTGRES_DSN, READER_ROLE, TEST_KEY, TOP_CUSTOMER
from psycopg.conninfo import make_conninfo

from pseudogate.backends import PostgresBackend, PostgresLimitsError, QueryTimeout
from pseudogate.catalog import Table
from pseudogate.cli import parse_args, run_check
from pseudogate.demo import DEMO_CONFIG
from pseudogate.rewrite import Rewritten
from pseudogate.tokens import TokenKey


@pytest.fixture(params=[False, True], ids=["direct", "pooler"])
def postgres_path(request, postgres_demo):
    if request.param:
        port = os.environ.get("PSEUDOGATE_TEST_PGBOUNCER_PORT")
        if not port:
            pytest.skip("set PSEUDOGATE_TEST_PGBOUNCER_PORT for the scratch transaction pooler")
        return make_conninfo(postgres_demo, port=port), True
    return postgres_demo, False


@pytest.fixture
def shop_read_settings(postgres_demo):
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as admin:
        admin.execute("""
            CREATE VIEW public.shop_read_settings AS
            SELECT id, pg_catalog.current_setting('transaction_read_only') AS read_only,
                   pg_catalog.current_setting('statement_timeout') AS timeout,
                   pg_catalog.current_setting('jit') AS jit,
                   birth_date::text AS iso_date
            FROM public.customers WHERE id = 7
        """)
        try:
            admin.execute(f"GRANT SELECT ON public.shop_read_settings TO {READER_ROLE}")
            yield Table("public", "shop_read_settings", [])
        finally:
            admin.execute("DROP VIEW public.shop_read_settings")


def test_every_postgres_read_sets_its_own_transaction_limits(postgres_path, shop_read_settings):
    dsn, pooled = postgres_path
    backend = PostgresBackend(dsn, timeout=10)
    try:
        if not pooled:
            # Model a server session whose startup defaults did not survive. These settings
            # are changed on the actual connection, not in the rows the assertions read.
            with backend._conn.transaction():
                backend._conn.execute("SET statement_timeout = 0; SET jit = on; SET DateStyle = 'SQL, DMY'")
        key = TokenKey(TEST_KEY.encode())
        fields = "read_only", "timeout", "jit", "iso_date"
        sql = "SELECT read_only, timeout, jit, iso_date FROM public.shop_read_settings"
        expected = ("on", "10s", "off", TOP_CUSTOMER["birth_date"])
        assert backend.execute(Rewritten(sql, [], False), key, 1).rows == [expected]
        assert backend.hint_rows(sql, 1) == [("on", "5s", "off", TOP_CUSTOMER["birth_date"])]
        assert backend.sample(shop_read_settings, list(fields), 1) == [expected]
        assert backend.execute(Rewritten("SHOW statement_timeout", [], False), key, 1).rows == [("10s",)]
    finally:
        backend.close()


def test_a_postgres_timeout_cancels_the_query_and_the_next_read_works(postgres_path):
    dsn, _ = postgres_path
    key = TokenKey(TEST_KEY.encode())
    backend = PostgresBackend(dsn, timeout=0.2)
    try:
        with pytest.raises(QueryTimeout) as stopped:
            backend.execute(Rewritten("SELECT pg_sleep(2)", [], False), key, 1)
        assert stopped.value.sqlstate == "57014"
        query = Rewritten("SELECT id FROM public.customers WHERE id = 7", [], False)
        assert backend.execute(query, key, 1).rows == [(TOP_CUSTOMER["id"],)]
    finally:
        backend.close()


def test_check_reports_pooler_detection_and_transaction_limits(postgres_path, tmp_path):
    dsn, pooled = postgres_path
    report = _check(dsn, tmp_path)
    assert report.ready
    lines = [line for line in report.lines if line.item == "pooler"]
    assert len(lines) == 1
    assert lines[0].data == {"detected": pooled}
    assert "read-only and statement timeout are set per transaction" in lines[0].text


def test_preparation_is_disabled_on_a_pooler_and_kept_on_direct_postgres(postgres_path):
    dsn, pooled = postgres_path
    backend = PostgresBackend(dsn)
    try:
        if pooled:
            assert backend._conn.prepare_threshold is None
        else:
            assert backend._conn.prepare_threshold is not None
    finally:
        backend.close()


def test_pooler_detection_follows_the_primary_connection_not_the_hint_connection(postgres_demo, monkeypatch):
    port = os.environ.get("PSEUDOGATE_TEST_PGBOUNCER_PORT")
    if not port:
        pytest.skip("set PSEUDOGATE_TEST_PGBOUNCER_PORT for the scratch transaction pooler")
    connect = psycopg.connect

    def connect_via_pooler(conninfo, **kwargs):
        return connect(make_conninfo(conninfo, port=port), **kwargs)

    backend = PostgresBackend(postgres_demo)
    query = Rewritten("SELECT id FROM public.customers WHERE id = 7", [], False)
    key = TokenKey(TEST_KEY.encode())
    try:
        with monkeypatch.context() as patch:
            patch.setattr(psycopg, "connect", connect_via_pooler)
            assert backend.hint_rows("SHOW transaction_read_only", 1) == [("on",)]
            assert not backend.pooler
            backend._conn.close()
            assert backend.execute(query, key, 1).rows == [(TOP_CUSTOMER["id"],)]
            assert backend.pooler
        backend._conn.close()
        assert backend.execute(query, key, 1).rows == [(TOP_CUSTOMER["id"],)]
        assert not backend.pooler
        assert backend._conn.prepare_threshold is not None
    finally:
        backend.close()


def test_postgres_keeps_supported_options_from_the_address(postgres_path):
    dsn, _ = postgres_path
    dsn = make_conninfo(dsn, options="-c TimeZone=Pacific/Honolulu")
    backend = PostgresBackend(dsn)
    try:
        query = Rewritten("SHOW TimeZone", [], False)
        assert backend.execute(query, TokenKey(TEST_KEY.encode()), 1).rows == [("Pacific/Honolulu",)]
    finally:
        backend.close()


def test_check_refuses_to_drop_custom_options_the_pooler_rejects(postgres_path, tmp_path):
    dsn, pooled = postgres_path
    if not pooled:
        pytest.skip("requires a transaction pooler that rejects untracked options")
    dsn = make_conninfo(dsn, options="-c lock_timeout=250")
    try:
        psycopg.connect(dsn).close()
    except psycopg.OperationalError as error:
        if "unsupported startup parameter in options: lock_timeout" not in str(error):
            raise
    else:
        pytest.skip("the pooler accepts or ignores untracked startup options")
    report = _check(dsn, tmp_path)
    assert not report.ready
    assert any(line.status == "problem" and line.item == "database" and "refused startup options" in line.text
               for line in report.lines)


def test_check_names_the_pool_mode_when_statement_pooling_rejects_transactions(postgres_demo, tmp_path):
    port = os.environ.get("PSEUDOGATE_TEST_PGBOUNCER_STATEMENT_PORT")
    if not port:
        pytest.skip("set PSEUDOGATE_TEST_PGBOUNCER_STATEMENT_PORT for the scratch statement pooler")
    report = _check(make_conninfo(postgres_demo, port=port), tmp_path)
    assert not report.ready
    assert any(line.status == "problem" and line.item == "database" and "Set pool_mode = transaction" in line.text
               for line in report.lines)


@pytest.mark.parametrize("setting", ["transaction_read_only", "statement_timeout"])
def test_check_refuses_when_postgres_does_not_keep_a_transaction_limit(postgres_demo, tmp_path, monkeypatch, setting):
    setup = PostgresBackend._transaction_cursor

    def without_one_limit(self, conn, seconds, **kwargs):
        if setting == "transaction_read_only":
            conn.read_only = False
        cursor = setup(self, conn, seconds, **kwargs)
        if setting == "statement_timeout":
            cursor.execute("SET LOCAL statement_timeout = 0")
        return cursor

    monkeypatch.setattr(PostgresBackend, "_transaction_cursor", without_one_limit)
    report = _check(postgres_demo, tmp_path)
    assert not report.ready
    problems = [line.text for line in report.lines if line.status == "problem" and line.item == "database"]
    assert len(problems) == 1
    assert f"Postgres did not keep {setting}" in problems[0]
    assert "pool_mode = transaction" in problems[0]


def test_a_reopened_postgres_connection_must_verify_its_limits_again(postgres_demo, monkeypatch):
    backend = PostgresBackend(postgres_demo)
    setup = PostgresBackend._transaction_cursor

    def without_timeout(self, conn, seconds, **kwargs):
        cursor = setup(self, conn, seconds, **kwargs)
        cursor.execute("SET LOCAL statement_timeout = 0")
        return cursor

    try:
        backend._conn.close()
        monkeypatch.setattr(PostgresBackend, "_transaction_cursor", without_timeout)
        key = TokenKey(TEST_KEY.encode())
        query = Rewritten("SELECT id FROM public.customers WHERE id = 7", [], False)
        with pytest.raises(PostgresLimitsError, match="statement_timeout"):
            backend.execute(query, key, 1)
    finally:
        backend.close()


def test_an_unrelated_postgres_startup_error_is_not_retried(postgres_demo, monkeypatch):
    connect = psycopg.connect
    attempts = []

    def record_attempt(conninfo, **kwargs):
        attempts.append(conninfo)
        return connect(conninfo, **kwargs)

    monkeypatch.setattr(psycopg, "connect", record_attempt)
    with pytest.raises(psycopg.OperationalError, match='database "missing_demo_shop" does not exist'):
        PostgresBackend(make_conninfo(postgres_demo, dbname="missing_demo_shop"))
    assert len(attempts) == 1


def _check(dsn, folder):
    args = parse_args(["--postgres", dsn, "--config", str(DEMO_CONFIG)], check=True)
    return run_check(args, {"PSEUDOGATE_TOKEN_KEY": TEST_KEY}, folder, folder)


@pytest.mark.parametrize("value", ["null", "true", "[]", "''", "NONE", "a" * 64,
                                   "reader\nallow_functions: [custom_function]"])
def test_invalid_agent_role_never_defaults_to_login(tmp_path, value):
    from pseudogate.config import load_settings
    from pseudogate.diagnostics import ValidationError

    config = tmp_path / "pseudogate.yaml"
    config.write_text(f"postgres_agent_role: {value}\n")
    with pytest.raises(ValidationError, match="postgres_agent_role"):
        load_settings(config)


def test_restricted_role_applies_to_each_transaction_and_hint_connection(postgres_demo):
    from conftest import PROGRAM_ROLE

    with psycopg.connect(POSTGRES_DSN) as conn:
        login = conn.execute("SELECT current_user").fetchone()[0]
    for role in (login, PROGRAM_ROLE, "pseudogate_missing_role"):
        with pytest.raises(PostgresLimitsError):
            PostgresBackend(POSTGRES_DSN, agent_role=role)
    with pytest.raises(PostgresLimitsError):
        PostgresBackend(postgres_demo, agent_role=login)

    backend = PostgresBackend(POSTGRES_DSN, agent_role=READER_ROLE)
    try:
        backend.refuse_powerful_role()
        probe = "SELECT current_user, current_setting('transaction_read_only')"
        expected = [(READER_ROLE, "on")]
        for _ in range(2):
            assert backend.hint_rows(probe, 1) == expected
            assert backend.execute(Rewritten(probe, [], False), TokenKey(TEST_KEY.encode()), 1).rows == expected
            backend._conn.close()
        with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
            conn.execute("ALTER ROLE pseudogate_reader BYPASSRLS")
            try:
                with pytest.raises(PostgresLimitsError):
                    backend.hint_rows(probe, 1)
                with pytest.raises(PostgresLimitsError):
                    backend.load_catalog(["public"])
            finally:
                conn.execute("ALTER ROLE pseudogate_reader NOBYPASSRLS")
    finally:
        backend.close()
