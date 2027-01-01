"""The answer bench in bench/answers: its classes and its gate.

Intent: for each query in a fixed list, the bench runs it straight on the database and
through pseudogate and puts the pair in a class: same (equal rows); same through tokens
(equal once each token is matched one to one with a raw value, worked out from the two
results, with no token computed by the bench); refused with a way forward (the refusal names
what to send instead); refused bare; or changed (the rows differ in any other way). A result
altered on purpose is changed, a token in place of its value is same through tokens, and two
people's tokens swapped is changed. The bench exits non-zero when a query is changed or its
class is worse than its baseline.

The rows are real readings of the made-up demo shop, straight from DuckDB and through
pseudogate with the demo's config, as the bench reads them.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from bench.answers import run
from bench.answers.classify import (
    CHANGED,
    REFUSED_BARE,
    REFUSED_WAY_FORWARD,
    SAME_THROUGH_TOKENS,
    Answer,
    classify,
)
from bench.answers.databases import demos
from pseudogate.tokens import TOKEN_PATTERN

CUSTOMERS = "SELECT * FROM customers ORDER BY id"
SPEND = (
    "SELECT c.id, c.full_name, c.email, sum(o.total) AS spent FROM customers c JOIN orders o ON o.customer_id = c.id "
    "WHERE c.id <= 6 GROUP BY c.id, c.full_name, c.email ORDER BY c.id"
)
SPLIT_PART = "SELECT split_part(email, '@', 2) AS domain, count(*) AS customers FROM customers GROUP BY domain"
TYPO = "SELEC id FROM customers"


def _query(name: str, sql: str, *, anchor: bool = False) -> run.Query:
    return run.Query(
        id=name, demo="shop", area="join", ask=name, sql={"duckdb": sql, "postgres": None, "mysql": None},
        ordered=True, anchor=anchor,
    )


QUERIES = [_query("customers", CUSTOMERS, anchor=True), _query("spend", SPEND), _query("split", SPLIT_PART)]


@pytest.fixture(scope="module")
def shop(detector):
    """Each query's answer straight from DuckDB and through pseudogate, with Presidio as the bench runs it."""
    with tempfile.TemporaryDirectory() as folder, pytest.MonkeyPatch.context() as patch:
        patch.setattr("pseudogate.cli.Detector", lambda: detector)
        with demos("duckdb", Path(folder), {}) as places:
            asked = [*QUERIES, _query("typo", TYPO)]
            direct = run.read_direct(places["shop"], [q for q in asked if q.id != "typo"], "duckdb")
            through = run.read_through(places["shop"], asked, "duckdb", "shop", Path(folder))
    return direct, through


def test_a_token_in_place_of_its_value_is_same_through_tokens(shop):
    direct, through = shop
    names = [row[1] for row in through[SPEND].rows]
    assert all(TOKEN_PATTERN.fullmatch(name) for name in names)  # pseudogate answered with tokens
    verdict = classify(direct[SPEND], through[SPEND], ordered=True)
    assert verdict.cls == SAME_THROUGH_TOKENS
    assert [verdict.tokens.forward[name] for name in names] == [row[1] for row in direct[SPEND].rows]


def test_a_deliberately_altered_result_is_changed(shop):
    direct, through = shop
    rows = [list(row) for row in through[SPEND].rows]
    rows[2][3] += 1  # one customer's spend, a number pseudogate passes through as it is
    altered = Answer(through[SPEND].columns, tuple(tuple(row) for row in rows))
    assert classify(direct[SPEND], altered, ordered=True).cls == CHANGED
    dropped = Answer(through[SPEND].columns, through[SPEND].rows[:-1])
    assert classify(direct[SPEND], dropped, ordered=True).cls == CHANGED


def test_two_peoples_tokens_swapped_is_changed(shop):
    direct, through = shop
    rows = [list(row) for row in through[SPEND].rows]
    rows[0][1], rows[1][1] = rows[1][1], rows[0][1]  # customer 1's name token on customer 2's row, and back
    swapped = {**through, SPEND: Answer(through[SPEND].columns, tuple(tuple(row) for row in rows))}
    # Inside this query alone each token still stands for one name; the whole-table read of
    # customers the bench runs first is what pins each token to its own person.
    assert run.classify_all(QUERIES, direct, through, "duckdb")["spend"]["class"] == SAME_THROUGH_TOKENS
    assert run.classify_all(QUERIES, direct, swapped, "duckdb")["spend"]["class"] == CHANGED


def test_a_refusal_that_names_what_to_send_instead_has_a_way_forward_and_one_that_does_not_is_bare(shop):
    _, through = shop
    split = classify(Answer((), ()), through[SPLIT_PART], ordered=True)
    assert split.cls == REFUSED_WAY_FORWARD
    assert split.detail.startswith("Send email as it is")
    assert classify(Answer((), ()), through[TYPO], ordered=True).cls == REFUSED_BARE


def test_the_bench_fails_on_a_class_worse_than_its_baseline(shop, tmp_path):
    direct, through = shop
    report = run.build_report(QUERIES, {"duckdb": run.classify_all(QUERIES, direct, through, "duckdb")})
    held = {"duckdb": {"customers": SAME_THROUGH_TOKENS, "spend": SAME_THROUGH_TOKENS, "split": REFUSED_WAY_FORWARD}}
    assert run.compare(report, held)[0] == []
    held["duckdb"]["split"] = "same"
    problems, _ = run.compare(report, held)
    assert problems == ["duckdb split: refused with a way forward, worse than the baseline's same"]


def test_the_bench_fails_on_a_changed_query_whatever_its_baseline(shop):
    direct, through = shop
    rows = [list(row) for row in through[SPEND].rows]
    rows[0][3] += 1
    altered = {**through, SPEND: Answer(through[SPEND].columns, tuple(tuple(row) for row in rows))}
    report = run.build_report(QUERIES, {"duckdb": run.classify_all(QUERIES, direct, altered, "duckdb")})
    problems, _ = run.compare(report, {"duckdb": {"spend": CHANGED}})
    assert [line.split(":")[0] for line in problems] == ["duckdb spend"]


def test_the_committed_baseline_holds_every_listed_query_on_duckdb():
    listed = {q.id for q in run.load_queries()}
    baseline = json.loads(run.BASELINE.read_text(encoding="utf-8"))
    assert set(baseline["duckdb"]) == listed
    assert CHANGED not in baseline["duckdb"].values()


def test_sqlite_baseline_has_all_portable_questions():
    baseline = json.loads((Path(__file__).parents[1] / "bench/answers/baseline.json").read_text())
    portable = {q.id for q in run.load_queries() if q.sql_for("sqlite")}
    assert set(baseline["sqlite"]) == portable
    assert CHANGED not in baseline["sqlite"].values()


@pytest.mark.parametrize("present", [True, False])
def test_benchmark_cleanup_uses_only_the_requested_schemas_and_role(present):
    from unittest.mock import Mock

    from bench.answers import databases, public

    for schemas, role in ((list(databases.PLACES.values()), databases.READER), ([public.SCHEMA], public.READER)):
        conn = Mock()
        conn.execute.return_value.fetchone.return_value = (1,) if present else None
        databases._drop_postgres(conn, schemas, role)
        calls = [call.args for call in conn.execute.call_args_list]
        assert [args[0].as_string() for args in calls[:len(schemas)]] == [
            f'DROP SCHEMA IF EXISTS "{schema}" CASCADE' for schema in schemas
        ]
        remaining = calls[len(schemas):]
        assert remaining[0] == ("SELECT 1 FROM pg_roles WHERE rolname = %s", [role])
        if not present:
            assert len(remaining) == 1
        else:
            assert remaining[1] == (
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = %s", [role]
            )
            assert [args[0].as_string() for args in remaining[2:]] == [
                f'DROP OWNED BY "{role}"', f'DROP ROLE "{role}"'
            ]
