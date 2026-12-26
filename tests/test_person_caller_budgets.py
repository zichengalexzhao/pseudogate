"""Caller budgets bound the person adapter's effective settings."""

from contextlib import contextmanager
from types import SimpleNamespace

import duckdb
import pytest

from pseudogate import editor_person


@pytest.fixture
def person_read_setup(tmp_path, monkeypatch):
    def setup(configured_rows, configured_seconds, available=6, fired=False):
        path = tmp_path / "shop.duckdb"
        path.touch()
        reads, deadlines, fetches = [], [], []

        def settings(config):
            reads.append(config)
            return SimpleNamespace(kind="duckdb", target=str(path)), SimpleNamespace(
                max_rows=configured_rows, query_timeout=configured_seconds
            )

        class Connection:
            def extract_statements(self, sql):
                return [SimpleNamespace(type=duckdb.StatementType.SELECT)]

            def execute(self, sql):
                self.description = [("order_id",)]
                return self

            def fetchmany(self, count):
                fetches.append(count)
                return [(1,), (2,), (3,), (4,), (5,), (6,)][:min(count, available)]

        @contextmanager
        def open_connection(path):
            yield Connection()

        class Deadline:
            def __init__(self, connection, seconds):
                deadlines.append(seconds)
                self.fired = fired

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        monkeypatch.setattr(editor_person, "_settings", settings)
        monkeypatch.setattr(editor_person, "_configured_key", lambda: None)
        monkeypatch.setattr(editor_person, "_open_duckdb", open_connection)
        monkeypatch.setattr(editor_person, "_Deadline", Deadline)
        return reads, deadlines, fetches

    return setup


@pytest.mark.parametrize("available", [2, 6])
@pytest.mark.parametrize(
    ("configured_rows", "configured_seconds", "caller_rows", "caller_seconds", "expected_rows", "expected_seconds"),
    [
        (5, 10, 2, 3, 2, 3),
        (2, 3, 5, 10, 2, 3),
        (2, 3, None, None, 2, 3),
        pytest.param(5, 0.25, 2, 3, 2, 0.25, id="caller-rows-configured-time"),
        pytest.param(2, 3, 5, 0.5, 2, 0.5, id="configured-rows-caller-time"),
    ],
)
def test_caller_and_configured_limits_both_apply(
    person_read_setup, configured_rows, configured_seconds, caller_rows, caller_seconds,
    expected_rows, expected_seconds, available,
):
    reads, deadlines, fetches = person_read_setup(configured_rows, configured_seconds, available)
    result = editor_person.read_duckdb(
        "SELECT order_id FROM orders", config="shop.yaml", max_rows=caller_rows,
        query_timeout=caller_seconds,
    )
    assert reads == ["shop.yaml"]
    assert deadlines == [expected_seconds]
    assert fetches == [expected_rows + 1]
    assert result.rows == tuple((i,) for i in range(1, expected_rows + 1))
    assert result.truncated is (available > expected_rows)


@pytest.mark.parametrize("kwargs", [
    {"max_rows": 0}, {"max_rows": True}, {"max_rows": 1.5},
    {"query_timeout": 0}, {"query_timeout": True}, {"query_timeout": float("nan")},
    pytest.param({"query_timeout": float("inf")}, id="positive-infinity"),
    pytest.param({"query_timeout": float("-inf")}, id="negative-infinity"),
    {"query_timeout": 10 ** 400},
])
def test_invalid_caller_budget_is_refused_before_settings_read(monkeypatch, kwargs):
    def unexpected(config):
        pytest.fail("Invalid limits must not load settings")

    monkeypatch.setattr(editor_person, "_settings", unexpected)
    with pytest.raises(editor_person.PersonError) as error:
        editor_person.read_duckdb("SELECT 1", **kwargs)
    assert error.value.code == "configuration"


@pytest.mark.parametrize(("yaml", "caller_limits"), [
    pytest.param(f"query_timeout: {10 ** 400}\n", {}, id="oversized-timeout"),
    pytest.param("max_rows: true\n", {"max_rows": 4}, id="boolean-configured-rows"),
])
def test_invalid_config_budget_is_a_safe_refusal(tmp_path, monkeypatch, yaml, caller_limits):
    monkeypatch.delenv("PSEUDOGATE_SOURCE", raising=False)

    def unexpected_key():
        pytest.fail("Invalid configuration must not access the configured key")

    monkeypatch.setattr(editor_person, "_configured_key", unexpected_key)
    config = tmp_path / "shop.yaml"
    config.write_text(yaml)
    with pytest.raises(editor_person.PersonError) as error:
        editor_person.read_duckdb("SELECT 1", config=config, **caller_limits)
    assert error.value.code == "configuration"
    assert str(error.value) == "The editor's pseudogate settings could not be read."


@pytest.mark.parametrize(
    ("caller", "message"),
    [(1, "The person read ran past the caller time limit."),
     (3, "The person read ran past the configured time limit."),
     (5, "The person read ran past the configured time limit."),
     (None, "The person read ran past the configured time limit.")],
)
def test_timeout_identifies_the_limit_that_wins(person_read_setup, caller, message):
    person_read_setup(2, 3, fired=True)
    with pytest.raises(editor_person.PersonError) as error:
        editor_person.read_duckdb("SELECT order_id FROM orders", query_timeout=caller)
    assert error.value.code == "timeout"
    assert str(error.value) == message
