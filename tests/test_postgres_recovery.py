"""Direct PostgreSQL recovery contract: an ordinary SQL error must not poison the next read."""

import pytest
from conftest import TEST_KEY, TOP_CUSTOMER

from pseudogate.backends import DatabaseError, PostgresBackend
from pseudogate.rewrite import Rewritten
from pseudogate.tokens import TokenKey


def test_direct_postgres_read_after_sql_error_keeps_transaction_limits(postgres_demo):
    key = TokenKey(TEST_KEY.encode())
    backend = PostgresBackend(postgres_demo, timeout=10)
    try:
        pid = backend._conn.info.backend_pid
        # Startup defaults must not mask missing limits in the next transaction.
        with backend._conn.transaction():
            backend._conn.execute("SET default_transaction_read_only = off; SET statement_timeout = 0")

        with pytest.raises(DatabaseError) as rejected:
            backend.execute(Rewritten("SELECT 1 / 0", [], False), key, 1)
        assert rejected.value.sqlstate == "22012"

        query = Rewritten(
            "SELECT id, pg_catalog.pg_backend_pid(), "
            "pg_catalog.current_setting('transaction_read_only'), "
            "pg_catalog.current_setting('statement_timeout') "
            "FROM public.customers WHERE id = 7",
            [], False,
        )
        assert backend.execute(query, key, 1).rows == [(TOP_CUSTOMER["id"], pid, "on", "10s")]
    finally:
        backend.close()
