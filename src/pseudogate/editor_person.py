"""Version 1 utilities for the trusted editor's person process, never agent tools."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import duckdb
import sqlglot
import yaml
from sqlglot.tokens import TokenType

from . import cli as _cli
from . import connection as _connection
from . import keystore as _keystore
from . import knowntoken as _knowntoken
from .backends import _Deadline, _open_duckdb
from .config import Settings as _Settings
from .config import load_settings as _load_settings
from .demo import DEMO_CONFIGS as _DEMO_CONFIGS
from .freetext import Cleaner as _Cleaner
from .freetext import PatternDetector as _PatternDetector
from .source import Source as _Source
from .source import from_args as _from_args
from .tokens import TokenKey as _TokenKey
from .tokens import check_kind as _check_kind

__all__ = ["API_VERSION", "CAPABILITIES", "PersonError", "PersonRows", "clean_prompt", "read_duckdb", "token_for_value"]

API_VERSION = 1
CAPABILITIES = ("bounded_duckdb_read", "pattern_cleaning", "known_value_token")


class PersonError(RuntimeError):
    """A local refusal or error. Its message contains no SQL, rows or key."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class PersonRows:
    columns: tuple[str, ...]
    rows: tuple[tuple, ...] = field(repr=False)
    truncated: bool


def _settings(config: str | Path | None) -> tuple[_Source | None, _Settings]:
    try:
        source = _from_args(None, os.environ)
        path = config if config is not None else _cli._config_from_env()
        if path is None and source is not None and source.kind == "demo":
            path = _DEMO_CONFIGS[source.target]
        settings = _load_settings(path)
    except (OSError, ValueError, TypeError, yaml.YAMLError):
        raise PersonError("configuration", "The editor's pseudogate settings could not be read.") from None
    if settings.phi:
        raise PersonError("phi", "Person utilities are unavailable in PHI mode.")
    return source, settings


def _configured_key() -> _TokenKey:
    try:
        name = _connection.name(None, os.environ)
        key, generated = _connection.token_key(os.environ, name)
    except (ValueError, _keystore.StoreError):
        raise PersonError("configured-key", "The configured token key could not be used.") from None
    if generated:
        raise PersonError("configured-key", "Person utilities need a configured token key.")
    return key


def token_for_value(kind: str, value: str, *, config: str | Path | None = None) -> str:
    """Tokenize a value the person already knows, without opening a database."""
    _settings(config)
    key = _configured_key()
    try:
        return _knowntoken.tokens(key, _check_kind(kind), [value])[0]
    except ValueError:
        raise PersonError("value", "The value or token kind could not be used.") from None


def clean_prompt(text: str, *, config: str | Path | None = None) -> str:
    """Replace recognized values with matching tokens; fixed patterns can miss personal data."""
    _settings(config)
    key = _configured_key()
    try:
        cleaned = _Cleaner(key, _PatternDetector()).clean_text(text)
    except (ValueError, RuntimeError):
        raise PersonError("cleaning", "The prompt could not be cleaned.") from None
    if key.appears_in(cleaned):
        raise PersonError("cleaning", "The cleaned prompt could not be returned.")
    return cleaned


def read_duckdb(sql: str, *, config: str | Path | None = None) -> PersonRows:
    """Read one SELECT on the configured local DuckDB file, using its row and time limits."""
    source, settings = _settings(config)
    _configured_key()
    if source is None or source.kind != "duckdb" or not Path(source.target).is_file():
        raise PersonError("source", "Person reads need an existing local DuckDB file in PSEUDOGATE_SOURCE.")
    only_select = "Person reads accept exactly one SELECT statement."
    try:
        tokens = sqlglot.tokenize(sql, read="duckdb")
    except sqlglot.errors.TokenError:
        raise PersonError("select-only", only_select) from None
    # DuckDB classifies commands such as SHOW as SELECT after lowering them.
    if not tokens or tokens[0].token_type not in (TokenType.SELECT, TokenType.WITH):
        raise PersonError("select-only", only_select)
    try:
        with _open_duckdb(source.target) as connection:
            # DuckDB also checks the original SQL it will execute, without re-rendering the model.
            statements = connection.extract_statements(sql)
            if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
                raise PersonError("select-only", only_select)
            deadline = _Deadline(connection, settings.query_timeout)
            try:
                with deadline:
                    result = connection.execute(sql)
                    columns = tuple(column[0] for column in result.description)
                    rows = result.fetchmany(settings.max_rows + 1)
            except duckdb.Error:
                if not deadline.fired:
                    raise
            if deadline.fired:
                raise PersonError("timeout", "The person read ran past the configured time limit.")
    except duckdb.Error:
        raise PersonError("duckdb", "DuckDB could not read the configured file or SELECT.") from None
    return PersonRows(columns, tuple(rows[:settings.max_rows]), len(rows) > settings.max_rows)
