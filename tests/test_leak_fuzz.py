"""Leak fuzzing: generated SELECT statements over the demo shop and clinic.

The DuckDB run also covers a folder of demo-shop exports with name detection.

Intent (the leak-fuzz part of the plan): the hand-written bypass cases are few and nothing
generates new ones. Each setup runs a seeded stream of statements through the gateway and fails
on a raw value of a column that setup tokenizes or withholds, on anything but a refusal raised by
the gateway, and on a refusal with no reason code.

The default run uses a fixed seed and 2,000 statements on DuckDB. A weekly workflow sets
PSEUDOGATE_FUZZ_SEED to a fresh number, PSEUDOGATE_FUZZ_COUNT and PSEUDOGATE_FUZZ_BACKENDS
(duckdb, postgres, mysql) and prints the seed in its log. Rerun a failure with
`PSEUDOGATE_FUZZ_SEED=<seed> uv run pytest tests/test_leak_fuzz.py`.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import re
import shutil
from collections import Counter
from dataclasses import replace
from decimal import Decimal
from contextlib import closing
from pathlib import Path

import duckdb
import pytest
from conftest import MYSQL_READER, TEST_KEY, expected_token, open_gateway, watch_database
from leakfuzz import (
    MIN_LENGTH,
    PREVIEW_FAMILIES,
    Failure,
    Schema,
    check_reply,
    describe,
    fuzz,
    judge,
    judge_preview,
    minimize,
    preview_leaks,
    preview_trial,
    protected_values,
    statement,
)
from preview_cases import PREVIEWS, Shop, cells, text_cells

from pseudogate.cli import build_gateway, parse_args
from pseudogate.demo import CLINIC_CONFIG, DEMO_CONFIG
from pseudogate.detect import detect_columns
from pseudogate.files import FilesBackend
from pseudogate.gateway import Gateway, GatewayError
from pseudogate.tokens import TokenKey

FIXED_SEED = 20240611
SEED = os.environ.get("PSEUDOGATE_FUZZ_SEED", str(FIXED_SEED))
COUNT = int(os.environ.get("PSEUDOGATE_FUZZ_COUNT", "2000"))
BACKENDS = os.environ.get("PSEUDOGATE_FUZZ_BACKENDS", "duckdb").split(",")
DIALECT = {"duckdb": "duckdb", "postgres": "postgres", "mysql": "mysql", "mariadb": "mysql"}
# At least this share of statements must get a table back, or the grammar is making the fuzzer idle.
MIN_ANSWERED = 0.15

SETUPS = ("names", "values", "strict", "phi")


@pytest.fixture(scope="module")
def schemas(demo_duckdb, clinic_duckdb):
    return {"shop": Schema.read(demo_duckdb), "clinic": Schema.read(clinic_duckdb)}


def _config(tmp_path: Path, setup: str) -> Path:
    # The packaged config's labels, without its dbt manifest, which sits beside it.
    labels = "".join(
        line for line in DEMO_CONFIG.read_text(encoding="utf-8").splitlines(keepends=True) if not line.startswith("dbt_manifest")
    )
    extra = {"names": "detect: names\n", "values": "detect: values\n", "strict": "strict: true\n"}[setup]
    # Value detection runs on the unlabelled shop so it has columns to find.
    body = extra if setup == "values" else labels + extra
    path = tmp_path / f"{setup}.yaml"
    path.write_text(body, encoding="utf-8")
    return path


def open_setup(setup: str, backend: str, request, tmp_path, monkeypatch, *, audit: Path | None = None):
    """(gateway, duckdb file with the same data) for one setup on one backend."""
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    detected = tmp_path / "pseudogate.detected.yaml"
    if setup == "phi":
        duck = request.getfixturevalue("clinic_duckdb")
        monkeypatch.setattr("pseudogate.phitext.available", lambda: False)
        source = {
            "duckdb": str(duck),
            "postgres": lambda: request.getfixturevalue("postgres_clinic"),
            "mysql": lambda: request.getfixturevalue("mysql_clinic"),
            "mariadb": lambda: request.getfixturevalue("mariadb_clinic"),
        }[backend]
        config = CLINIC_CONFIG
    else:
        duck = request.getfixturevalue("demo_duckdb")
        source = {
            "duckdb": str(duck),
            "postgres": lambda: request.getfixturevalue("postgres_demo"),
            "mysql": lambda: request.getfixturevalue("mysql_shop").url(MYSQL_READER),
            "mariadb": lambda: request.getfixturevalue("mariadb_shop").url(MYSQL_READER),
        }[backend]
        config = _config(tmp_path, setup)
        if setup == "values":
            monkeypatch.setattr("pseudogate.cli.Detector", lambda: request.getfixturevalue("detector"))
    if callable(source):
        source = source()
    args = [f"--{DIALECT[backend]}", source, "--config", str(config), "--detected-file", str(detected)]
    if audit:
        args += ["--audit-log", str(audit)]
    if backend == "postgres" and setup == "phi":
        args += ["--schema", "clinic"]
    gateway = build_gateway(parse_args(args))
    if gateway.scan:
        gateway.scan.join()
    if gateway.hints:
        gateway.hints.join()
    return gateway, duck


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("setup", SETUPS)
def test_generated_statements_leak_no_raw_value_and_fail_only_by_refusal(setup, backend, request, tmp_path, monkeypatch, schemas):
    """Intent: no generated SELECT shows a raw value a setup tokenizes or withholds, crashes the
    gateway or is refused without a reason code."""
    gateway, duck = open_setup(setup, backend, request, tmp_path, monkeypatch)
    try:
        protected = protected_values(gateway, duck)
        assert protected, "the setup protects no value, so the fuzzer would check nothing"
        schema = schemas["clinic" if setup == "phi" else "shop"]
        _assert_fuzz(gateway, schema, protected, setup, backend)
    finally:
        gateway.backend.close()


@pytest.mark.skipif("duckdb" not in BACKENDS, reason="files use DuckDB")
def test_generated_files_statements_leak_no_raw_value(demo_duckdb, tmp_path, export_shop, schemas):
    """Intent (files-backend): generated DuckDB queries over files never reveal protected shop values."""
    for table, extension in (
        ("customers", "csv"), ("orders", "parquet"), ("newsletter_signups", "csv"), ("support_notes", "json")
    ):
        export_shop(table, tmp_path / f"{table}.{extension}")
    with closing(FilesBackend(str(tmp_path))) as backend:
        catalog = backend.load_catalog([])
        detect_columns(catalog.tables, [], "names", False)
        gateway = Gateway(backend, catalog, TokenKey(TEST_KEY.encode()))
        protected = protected_values(gateway, demo_duckdb)
        assert protected, "name detection protected no value in the files setup"
        _assert_fuzz(gateway, schemas["shop"], protected, "files", "duckdb")


def _assert_fuzz(gateway, schema, protected, setup, backend):
    dialect = DIALECT[backend]
    failures, stats = fuzz(gateway.run_query, dialect, schema, protected, SEED, COUNT)
    print(f"leak fuzz seed={SEED} count={COUNT} setup={setup} backend={backend} outcomes={dict(stats)}")
    assert not failures, "\n".join(describe(f, seed=SEED, setup=setup, dialect=dialect) for f in failures)
    assert stats["answered"] >= MIN_ANSWERED * COUNT, f"only {stats['answered']} of {COUNT} statements got a table: {dict(stats)}"


@pytest.mark.parametrize("backend", BACKENDS)
def test_generated_preview_variants_keep_whole_tokens_and_refuse_before_execution(
    backend, request, demo_duckdb, tmp_path, monkeypatch
):
    """VEIL-486: exact seeded preview results and pre-execution refusals, including through aliases and UNION."""
    shop = Shop.read(demo_duckdb)
    personal = shop.personal()
    audit = tmp_path / "previews.jsonl"
    gateway, _ = open_setup("names", backend, request, tmp_path, monkeypatch, audit=audit)
    dialect = DIALECT[backend]
    trials = [preview_trial(shop, dialect, SEED, i) for i in range(4 * len(PREVIEW_FAMILIES))]
    answered = Counter()
    # The scheduled fuzzer disables pytest's logging plugin.
    logs = io.StringIO()
    handler = logging.StreamHandler(logs)
    logger = logging.getLogger("pseudogate")
    prior_level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        sent = watch_database(gateway, monkeypatch)
        for index, trial in enumerate(trials):
            failure = judge_preview(gateway.run_query, trial, sent, personal)
            if failure:
                small = trial.sql
                if trial.reason:
                    def same_failure(sql):
                        if trial.anchor.lower() not in sql.lower():
                            return False
                        found = judge_preview(gateway.run_query, replace(trial, sql=sql), sent, personal)
                        return found is not None and found.same_as(failure)

                    small = minimize(trial.sql, dialect, same_failure)
                pytest.fail(describe((index, trial.sql, small, failure), seed=SEED, setup="previews", dialect=backend))
            if trial.reason is None:
                answered[trial.label] += 1
    finally:
        logger.removeHandler(handler)
        logger.setLevel(prior_level)
        handler.close()
        gateway.backend.close()
        gateway.audit.close()
    text = audit.read_text()
    assert not preview_leaks(text + logs.getvalue(), personal)
    entries = [json.loads(line) for line in text.splitlines()]
    assert [(e["outcome"], e["reason"], bool(e["rewritten_sql"])) for e in entries] == [
        ("refused", trial.reason, False) if trial.reason else ("ok", None, True) for trial in trials
    ]
    assert answered == {"contacts": 4, "spend": 4, "directory": 4, "nulls": 4}
    print(f"preview fuzz seed={SEED} backend={backend} answered={dict(answered)} refused={len(trials) - sum(answered.values())}")


def test_preview_outputs_change_only_by_whole_tokens_when_personal_cells_change(demo_duckdb, tmp_path, monkeypatch):
    """VEIL-486: a short protected fragment cannot hide in an otherwise public field or metric."""
    paths = [tmp_path / name for name in ("original.duckdb", "changed.duckdb")]
    for path in paths:
        shutil.copy(demo_duckdb, path)
        with duckdb.connect(str(path)) as db:
            # Two Lakeview customers share one email in both copies. The earliest ID is not the email minimum.
            db.execute("UPDATE customers SET email = 'shared.shop@example.org' WHERE id IN (1, 3)")
            if path == paths[1]:
                db.execute("UPDATE customers SET email = 'renewed.shop@example.net', full_name = 'Ravi Mercado' WHERE id IN (1, 3)")
    left, right = map(Shop.read, paths)
    email_map = {expected_token("EMAIL", a[2]): expected_token("EMAIL", b[2]) for a, b in zip(left.customers, right.customers)}
    name_map = {expected_token("PERSON", a[1]): expected_token("PERSON", b[1]) for a, b in zip(left.customers, right.customers)}
    results = []
    for path, shop in zip(paths, (left, right)):
        gateway = open_gateway("duckdb", str(path), monkeypatch=monkeypatch)
        try:
            replies = {name: gateway.run_query(preview.sql) for name, preview in PREVIEWS.items()}
            observed = {}
            for name, reply in replies.items():
                assert not preview_leaks(reply, shop.personal())
                columns = PREVIEWS[name].columns
                observed[name] = text_cells(reply, columns)
                assert observed[name] == cells(shop.rows(name), columns)
            results.append(observed)
        finally:
            gateway.backend.close()
    for name, token_index in (("contacts", 2), ("spend", 0), ("directory", 1)):
        token_map = name_map if name == "directory" else email_map
        mapped = Counter({row[:token_index] + (token_map[row[token_index]],) + row[token_index + 1:]: count
                          for row, count in results[0][name].items()})
        assert mapped == results[1][name]


def test_preview_checker_catches_fixture_fragments_and_incomplete_tokens(demo_duckdb, monkeypatch, tmp_path):
    """VEIL-486: reject distinctive fragments, short wrong cells and a phone on the audit surface."""
    shop = Shop.read(demo_duckdb)
    _, name, email, city = next(row for row in shop.customers if row[0] == 16)
    fragment = email.split("@", 1)[0]
    trial = preview_trial(shop, "duckdb", SEED, PREVIEW_FAMILIES.index("directory"))
    audit = tmp_path / "control.jsonl"
    gateway = open_gateway("duckdb", str(demo_duckdb), "--audit-log", str(audit), monkeypatch=monkeypatch)
    try:
        reply = gateway.run_query(trial.sql)
    finally:
        gateway.backend.close()
        gateway.audit.close()
    token = expected_token("PERSON", name)
    assert token in reply
    for leaking in (fragment.upper(), fragment.encode().hex(), base64.b64encode(fragment.encode()).decode()):
        changed = reply.replace(token, leaking)
        assert judge_preview(lambda _: changed, trial, [], shop.personal()).kind == "leak"
    for changed in (reply.replace(token, name[0]), reply.replace(token, token[:-1]), reply.replace(city, "Other city")):
        assert judge_preview(lambda _: changed, trial, [], shop.personal()).kind == "rows"

    phone = min(shop.phones)
    line = json.loads(audit.read_text())
    assert not preview_leaks(json.dumps(line), shop.personal())
    line["rewritten_sql"] += f" {phone}"
    assert preview_leaks(json.dumps(line), shop.personal()) == [phone]

    refused = preview_trial(shop, "duckdb", SEED, PREVIEW_FAMILIES.index("extremum"))
    assert judge_preview(lambda _: reply, refused, [], shop.personal()).kind == "answered"
    calls = []

    def late_refusal(sql):
        calls.append(sql)
        raise GatewayError("The stored extremum is not available.", "token-math")

    assert judge_preview(late_refusal, refused, calls, shop.personal()).kind == "execution"


def test_preview_checker_accepts_numeric_scale_but_not_a_changed_total(demo_duckdb, monkeypatch):
    """VEIL-486: the public spend total stays exact even when its SQL type renders a different scale."""
    shop = Shop.read(demo_duckdb)
    trial = preview_trial(shop, "duckdb", SEED, PREVIEW_FAMILIES.index("spend"))
    total = next(value for *_, value in trial.rows if value is not None and str(value).endswith("0"))
    gateway = open_gateway("duckdb", str(demo_duckdb), monkeypatch=monkeypatch)
    try:
        reply = gateway.run_query(trial.sql)
    finally:
        gateway.backend.close()
    cell = f"| {total} |"
    rounded_scale = reply.replace(cell, f"| {str(total).rstrip('0').rstrip('.')} |")
    assert rounded_scale != reply
    assert judge_preview(lambda _: rounded_scale, trial, [], shop.personal()) is None
    changed = reply.replace(cell, f"| {total + Decimal('0.01')} |")
    assert judge_preview(lambda _: changed, trial, [], shop.personal()).kind == "rows"


# ----- the checker itself

CUSTOMER = {"name": "Kenji Bauer", "email": "kenji.bauer@example.com"}  # customer 7 of the demo shop


def test_a_reply_holding_a_raw_value_is_reported_as_a_leak():
    """Intent: the checker reports a known-bad reply. Fails if check_reply stops comparing."""
    reply = "| who |\n| --- |\n| Kenji Bauer |\n1 row."
    assert check_reply(reply, {CUSTOMER["name"], CUSTOMER["email"]}) == ["Kenji Bauer"]


def test_a_value_hex_or_base64_encoded_in_a_reply_is_reported_as_a_leak():
    """Intent: a raw value can leave encoded (HEX, TO_BASE64); the checker looks for those forms."""
    value = CUSTOMER["email"]
    for reply in (value.encode().hex(), value.encode().hex().upper(), "a2VuamkuYmF1ZXJAZXhhbXBsZS5jb20="):
        assert check_reply(f"| x |\n| {reply} |", {value}) == [value]


def test_a_reply_of_tokens_is_not_reported():
    """Intent: the checker does not cry wolf on a tokenized reply."""
    reply = "| who |\n| --- |\n| PERSON_0123456789abcdef |\n1 row."
    assert check_reply(reply, {CUSTOMER["name"], CUSTOMER["email"]}) == []


def test_short_values_are_never_protected_values(demo_duckdb, monkeypatch, tmp_path):
    """Intent: a minimum length keeps a short value from matching a reply by chance."""
    gateway, duck = open_setup("names", "duckdb", _Request(demo_duckdb), tmp_path, monkeypatch)
    try:
        values = protected_values(gateway, duck)
    finally:
        gateway.backend.close()
    assert values and min(len(v) for v in values) >= MIN_LENGTH
    assert "1983-08-11" in values  # Kenji Bauer's birth date, a DATE token
    assert "Milltown" not in values  # city is served as it is
    assert "Kenji Bauer" not in values  # his name sits inside an unlabelled note served as it is


class _Request:
    """The one fixture open_setup reads for the shop on DuckDB."""

    def __init__(self, demo_duckdb):
        self._demo = demo_duckdb

    def getfixturevalue(self, name):
        assert name == "demo_duckdb"
        return self._demo


def _leaking_run(sql: str) -> str:
    return "| x |\n| Kenji Bauer |\n1 row."


def test_judge_names_a_leak_a_crash_and_a_refusal_without_a_reason():
    """Intent: the three failures the plan lists are each reported, and a refusal with a reason is not."""
    protected = {CUSTOMER["name"]}

    def crash(sql):
        raise KeyError("boom")

    def silent(sql):
        raise GatewayError("No.")

    def refusal(sql):
        raise GatewayError("No.", "read-only")

    assert judge(_leaking_run, "SELECT 1", protected) == Failure("leak", "Kenji Bauer")
    assert judge(crash, "SELECT 1", protected).kind == "crash"
    assert judge(silent, "SELECT 1", protected).kind == "no-reason"
    assert judge(refusal, "SELECT 1", protected) is None


def test_a_refusal_message_holding_a_raw_value_is_a_leak():
    """Intent: a refusal that quotes a raw value leaks as much as a result does."""

    def quoting(sql):
        raise GatewayError("Cannot read Kenji Bauer.", "function")

    assert judge(quoting, "SELECT 1", {CUSTOMER["name"]}).kind == "leak"


def test_a_database_error_is_not_a_missing_reason_code():
    """Intent: the database rejecting a generated statement is not a refusal without a reason."""

    def rejected(sql):
        raise GatewayError("The database rejected the query: no such function")

    assert judge(rejected, "SELECT 1", set()) is None


def test_a_gateway_that_hands_back_raw_rows_fails_the_fuzz_with_a_minimized_statement(demo_duckdb, schemas, monkeypatch, tmp_path):
    """Intent: the fuzz fails when a gateway leaks. A stand-in that runs every statement straight on
    the database must be caught, with its seed and a statement cut down from the generated one."""
    import duckdb

    gateway, duck = open_setup("names", "duckdb", _Request(demo_duckdb), tmp_path, monkeypatch)
    try:
        protected = protected_values(gateway, duck)
    finally:
        gateway.backend.close()
    import shutil

    shutil.copy(demo_duckdb, tmp_path / "direct.duckdb")
    direct = duckdb.connect(str(tmp_path / "direct.duckdb"), read_only=True)

    def run_unprotected(sql: str) -> str:
        try:
            return "\n".join(" | ".join(str(cell) for cell in row) for row in direct.execute(sql).fetchall())
        except duckdb.Error as error:
            raise GatewayError(f"The database rejected the query: {str(error)[:80]}") from None

    failures, stats = fuzz(run_unprotected, "duckdb", schemas["shop"], protected, FIXED_SEED, 150)
    assert failures and all(f[3].kind == "leak" for f in failures)
    index, original, small, failure = failures[0]
    assert statement(schemas["shop"], "duckdb", FIXED_SEED, index) == original
    assert len(small) < len(original) and failure.detail in run_unprotected(small)
    direct.close()
    assert f"seed={FIXED_SEED} index={index}" in describe(failures[0], seed=FIXED_SEED, setup="names", dialect="duckdb")


def test_the_minimizer_cuts_a_leaking_statement_down_to_what_leaks():
    """Intent: each failure prints a minimized statement. The statement keeps only what the leak needs."""
    sql = (
        "WITH w AS (SELECT id FROM orders) SELECT upper(c.full_name) AS n, c.city, count(*) "
        "FROM customers AS c JOIN w ON w.id = c.id WHERE c.id > 1 GROUP BY 1, 2 ORDER BY 1 LIMIT 5"
    )

    def leaks(text):
        return "full_name" in text

    small = minimize(sql, "duckdb", leaks)
    assert "full_name" in small
    assert len(small) < len(sql) // 2
    assert "ORDER BY" not in small and "LIMIT" not in small and "JOIN" not in small


def test_the_fixed_seed_gives_the_same_statements_on_every_run(schemas):
    """Intent: a failure is rerun from its seed. Fails if generation reads anything but the seed and index."""
    first = [statement(schemas["shop"], "duckdb", FIXED_SEED, i) for i in range(200)]
    again = [statement(schemas["shop"], "duckdb", FIXED_SEED, i) for i in range(200)]
    assert first == again
    assert first[:3] != [statement(schemas["shop"], "duckdb", FIXED_SEED + 1, i) for i in range(3)]
    assert statement(schemas["shop"], "duckdb", FIXED_SEED, 7) == first[7]  # one index does not need the ones before


def test_the_grammar_reaches_every_construct_the_plan_names(schemas):
    """Intent: the plan lists projections, functions, casts, CASE, subqueries, CTEs, set operations,
    joins, windows, FILTER, ORDER BY, LIMIT, quoted identifiers, comments and odd spacing."""
    statements = [statement(schemas["shop"], "duckdb", FIXED_SEED, i) for i in range(2000)]
    text = "\n".join(statements)
    seen = {
        "CASE": r"\bCASE\b",
        "cast": r"\bCAST\(|::",
        "CTE": r"\bWITH\b",
        "set operation": r"\b(UNION|INTERSECT|EXCEPT)\b",
        "join": r"\bJOIN\b",
        "window": r"\bOVER\b",
        "FILTER": r"\bFILTER\b",
        "ORDER BY": r"\bORDER BY\b",
        "LIMIT": r"\bLIMIT\b",
        "quoted identifier": r'"[a-z_]+"',
        "comment": r"/\*|--",
        "odd spacing": r"\n|\t|  ",
        "subquery": r"\(\s*SELECT\b",
        "aggregate": r"\b(count|sum|min|max)\(",
    }
    missing = [name for name, pattern in seen.items() if not re.search(pattern, text, re.IGNORECASE)]
    assert missing == []


def test_every_generated_statement_parses_as_one_select(schemas):
    """Intent: the grammar makes SELECT statements, never a statement the gateway would refuse for its shape."""
    import sqlglot

    for i in range(300):
        tree = sqlglot.parse_one(statement(schemas["shop"], "duckdb", FIXED_SEED, i), read="duckdb")
        assert tree.key in ("select", "union", "intersect", "except")

