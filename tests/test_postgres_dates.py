from datetime import date

from conftest import TEST_KEY

from pseudogate.backends import PostgresBackend
from pseudogate.rewrite import Rewritten
from pseudogate.tokens import TokenKey


def test_direct_postgres_preserves_dates_across_leap_day_and_null(postgres_demo):
    query = Rewritten(
        """
        SELECT delivered_on
        FROM (VALUES (DATE '2024-03-01'), (NULL::date), (DATE '2024-02-29'), (DATE '2024-02-28'))
            AS deliveries(delivered_on)
        ORDER BY delivered_on NULLS LAST
        """,
        [],
        False,
    )
    backend = PostgresBackend(postgres_demo)
    try:
        result = backend.execute(query, TokenKey(TEST_KEY.encode()), max_rows=10)
    finally:
        backend.close()

    assert result.rows == [(date(2024, 2, 28),), (date(2024, 2, 29),), (date(2024, 3, 1),), (None,)]
