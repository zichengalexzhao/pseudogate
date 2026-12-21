"""pseudogate suggest: label proposals from a few sample rows, with no value shown or kept.

Intent: the suggest command that proposes labels from a few
sample rows and must never write them to disk or logs, save them or print them. The demo shop's made-up people are the sample.
"""

from __future__ import annotations

import logging
import os
import tempfile

import pytest
from conftest import TEST_KEY

from pseudogate.cli import main, parse_suggest_args, run_suggest
from pseudogate.demo import DEMO_CONFIG
from pseudogate.freetext import Detector

GUESS = "# These are guesses: check each one before you rely on it."
HEADER = "# pseudogate suggest: checked up to {rows} rows per table; no values are shown."


@pytest.fixture(autouse=True)
def session_detector(monkeypatch, detector):
    monkeypatch.setattr("pseudogate.cli.Detector", lambda: detector)


def suggestion(backend_source, *extra: str) -> str:
    backend, source = backend_source
    return run_suggest(parse_suggest_args([f"--{backend}", source, *extra]))


def test_columns_are_proposed_by_name_and_free_text_by_value(backend_source):
    # The demo's column names match the name rules, so each is proposed by name
    # (birth_date too); the order status is plain text and is not.
    schema = _schema(backend_source)
    assert suggestion(backend_source, "--schema", schema).splitlines() == [
        HEADER.format(rows=20),
        GUESS,
        "personal:",
        f"  {schema}.customers.full_name: PERSON  # matched by column name",
        f"  {schema}.customers.email: EMAIL  # matched by column name",
        f"  {schema}.customers.phone: PHONE  # matched by column name",
        f"  {schema}.customers.birth_date: DATE  # matched by column name",
        f"  {schema}.newsletter_signups.email: EMAIL  # matched by column name",
        "",
        "# Names, emails or phone numbers appear inside longer text in these columns.",
        "# Add `clean_free_text: true` to turn them into tokens in results:",
        f"#   {schema}.support_notes.note  (3 of 5 sampled values)",
    ]


def _schema(backend_source) -> str:
    return "main" if backend_source[0] == "duckdb" else "public"


def test_the_row_count_sets_how_many_rows_are_read(demo_duckdb):
    text = suggestion(("duckdb", str(demo_duckdb)), "--rows", "2")
    assert HEADER.format(rows=2) in text
    assert "main.customers.email: EMAIL  # matched by column name" in text
    # The note column is read by value: only the 2 sampled rows are counted.
    assert "main.support_notes.note  (" in text and " of 2 sampled values)" in text


def test_columns_already_labeled_are_not_proposed_again(demo_duckdb):
    text = suggestion(("duckdb", str(demo_duckdb)), "--config", str(DEMO_CONFIG))
    assert "personal:" not in text
    assert "main.support_notes.note" in text


def test_a_rows_option_below_one_is_refused(demo_duckdb, caplog):
    with pytest.raises(SystemExit) as stop:
        main(["suggest", "--duckdb", str(demo_duckdb), "--rows", "0"])
    assert stop.value.code == 2
    assert "--rows must be a positive whole number" in caplog.text


def test_no_sampled_value_is_printed_logged_or_saved(demo_duckdb, raw_personal_values, tmp_path, monkeypatch, capsys, caplog):
    monkeypatch.chdir(tmp_path)
    # tempfile caches its folder at first use, so the cache is pointed at tmp_path directly.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    caplog.set_level(logging.DEBUG)
    main(["suggest", "--duckdb", str(demo_duckdb)])
    seen = capsys.readouterr()
    everything = seen.out + seen.err + caplog.text
    notes = ["Kenji Bauer called", "Ana Farah asked", "late parcel"]
    assert "main.customers.email: EMAIL" in seen.out
    assert not [value for value in raw_personal_values + notes if value in everything]
    assert os.listdir(tmp_path) == []


def test_a_detector_failure_prints_no_text(demo_duckdb, monkeypatch, capsys, caplog):
    class Broken:
        def analyze(self, text, **_):
            raise ValueError(f"cannot read {text}")

    monkeypatch.setattr("pseudogate.cli.Detector", lambda: Detector(Broken()))
    with pytest.raises(SystemExit) as stop:
        main(["suggest", "--duckdb", str(demo_duckdb)])
    seen = capsys.readouterr()
    assert stop.value.code == 2
    assert "Presidio failed with ValueError" in caplog.text
    assert "@example" not in seen.out + seen.err + caplog.text


def test_a_table_whose_rows_cannot_be_read_is_skipped_and_named(demo_duckdb, monkeypatch):
    from pseudogate.backends import DatabaseError, DuckDBBackend

    class NoNotes(DuckDBBackend):
        def sample(self, table, columns, rows):
            if table.name == "support_notes":
                raise DatabaseError("Cannot list a table of type VIEW: Kenji Bauer")
            return super().sample(table, columns, rows)

    monkeypatch.setattr("pseudogate.backends.DuckDBBackend", NoNotes)
    text = run_suggest(parse_suggest_args(["--duckdb", str(demo_duckdb)]))
    assert "main.customers.email: EMAIL" in text
    assert text.endswith(
        "# Could not read rows from these tables or views, so they were not checked:\n#   main.support_notes"
    )
    assert "Kenji" not in text
