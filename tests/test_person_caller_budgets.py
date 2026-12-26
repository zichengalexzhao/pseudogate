"""STUD-22: caller budgets bound the person adapter's effective settings."""

from contextlib import contextmanager
from types import SimpleNamespace

import duckdb
import pytest

from pseudogate import editor_person


@pytest.mark.parametrize(
    ("configured_rows", "configured_seconds", "caller_rows", "caller_seconds", "expected_rows", "expected_seconds"),
    [(5, 10, 2, 3, 2, 3), (2, 3, 5, 10, 2, 3), (2, 3, None, None, 2, 3)],
)
def test_caller_and_configured_limits_both_apply(
    tmp_path, monkeypatch, configured_rows, configured_seconds, caller_rows, caller_seconds,
    expected_rows, expected_seconds,
):
    path = tmp_path / "shop.duckdb"
    path.touch()
    reads = []
    deadlines = []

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
            return [(1,), (2,), (3,), (4,), (5,), (6,)][:count]

    @contextmanager
    def open_connection(path):
        yield Connection()

    class Deadline:
        fired = False

        def __init__(self, connection, seconds):
            deadlines.append(seconds)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(editor_person, "_settings", settings)
    monkeypatch.setattr(editor_person, "_configured_key", lambda: None)
    monkeypatch.setattr(editor_person, "_open_duckdb", open_connection)
    monkeypatch.setattr(editor_person, "_Deadline", Deadline)
    result = editor_person.read_duckdb(
        "SELECT order_id FROM orders", config="shop.yaml", max_rows=caller_rows,
        query_timeout=caller_seconds,
    )
    assert reads == ["shop.yaml"]
    assert deadlines == [expected_seconds]
    assert result.rows == tuple((i,) for i in range(1, expected_rows + 1))
    assert result.truncated


@pytest.mark.parametrize("kwargs", [
    {"max_rows": 0}, {"max_rows": True}, {"max_rows": 1.5},
    {"query_timeout": 0}, {"query_timeout": True}, {"query_timeout": float("nan")},
])
def test_invalid_caller_budget_is_refused_before_settings_read(monkeypatch, kwargs):
    def unexpected(config):
        pytest.fail("Invalid limits must not load settings")

    monkeypatch.setattr(editor_person, "_settings", unexpected)
    with pytest.raises(editor_person.PersonError) as error:
        editor_person.read_duckdb("SELECT 1", **kwargs)
    assert error.value.code == "configuration"
