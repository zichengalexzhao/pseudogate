"""The config file named in PSEUDOGATE_CONFIG instead of --config.

Intent: a plugin cannot pass command line options, so the file path must come from the
environment, with --config winning. Check: the variable labels a column the name rules miss.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import TEST_KEY

from pseudogate.cli import parse_args, parse_flow_args, run_check

LABEL = "personal:\n  customers.city: LOCATION\n"


def check_text(args) -> str:
    return run_check(args, {"PSEUDOGATE_TOKEN_KEY": TEST_KEY}, Path.cwd(), Path.cwd()).text()


def test_the_variable_sets_the_config_path(monkeypatch, tmp_path):
    path = tmp_path / "pseudogate.yaml"
    monkeypatch.setenv("PSEUDOGATE_CONFIG", str(path))
    assert parse_args(["--demo"]).config == str(path)
    assert parse_flow_args([]).config == str(path)


def test_the_option_wins_over_the_variable(monkeypatch, tmp_path):
    monkeypatch.setenv("PSEUDOGATE_CONFIG", str(tmp_path / "env.yaml"))
    assert parse_args(["--demo", "--config", "option.yaml"]).config == "option.yaml"


@pytest.mark.parametrize("value", [None, "", "  "])
def test_no_variable_means_no_config(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("PSEUDOGATE_CONFIG", raising=False)
    else:
        monkeypatch.setenv("PSEUDOGATE_CONFIG", value)
    assert parse_args(["--demo"]).config is None


def test_a_label_in_the_file_reaches_the_check(monkeypatch, tmp_path):
    path = tmp_path / "pseudogate.yaml"
    path.write_text(LABEL)
    monkeypatch.delenv("PSEUDOGATE_CONFIG", raising=False)
    assert "main.customers.city becomes" not in check_text(parse_args(["--demo"]))
    monkeypatch.setenv("PSEUDOGATE_CONFIG", str(path))
    assert "main.customers.city becomes LOCATION tokens" in check_text(parse_args(["--demo"]))


def test_an_unreadable_path_is_reported(monkeypatch, tmp_path):
    monkeypatch.setenv("PSEUDOGATE_CONFIG", str(tmp_path / "missing.yaml"))
    text = check_text(parse_args(["--demo"]))
    assert "problem config" in text and "missing.yaml" in text
