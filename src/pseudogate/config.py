"""pseudogate.yaml: which columns are personal, which schemas to serve, and limits."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .diagnostics import ValidationError
from .catalog import DEFAULT_PARTS_MIN_ROWS
from .detect import DETECT_MODES
from .labels import GENERIC_KIND, labels_from_config
from .parts import KIND_LIST as PART_KIND_LIST
from .parts import KINDS as PART_KINDS
from .search import owner_word
from .tokens import check_kind

KNOWN_KEYS = {"block_sensitive_output", "phi_tool_names", "catalog_metadata", "postgres_agent_role", "schemas", "personal", "parts", "parts_min_rows", "dbt_manifest", "max_rows", "max_bytes", "allow_functions", "clean_free_text", "bigquery", "public", "detect", "strict", "audit_log", "phi", "query_timeout", "value_hints", "refresh_minutes", "search_words", "search", "search_rows"}
KNOWN_BIGQUERY_KEYS = {"datasets", "location", "policy_tags"}
DEFAULT_MAX_ROWS = 100
# Seconds: well under the minute after which MCP clients give up on a tool call and leave
# the query running.
DEFAULT_QUERY_TIMEOUT = 30.0
# One day, under Postgres's largest statement_timeout (about 24 days) and the longest wait
# the timer that stops DuckDB queries can hold; past those the limit would fail to connect
# or never fire.
MAX_QUERY_TIMEOUT = 86_400
DEFAULT_REFRESH_MINUTES = 10
# The most different texts one keyword search on cleaned text reads from its column: each is
# cleaned in this process before the match.
DEFAULT_SEARCH_ROWS = 100_000
# One day, far under threading.TIMEOUT_MAX (about 49 days on Windows), past which the
# thread that reloads the catalog could not wait.
MAX_REFRESH_MINUTES = 1_440


@dataclass
class Settings:
    personal: dict[str, str] = field(default_factory=dict)
    parts: dict[str, str] = field(default_factory=dict)  # column: year, zip3 or domain, served beside its token (parts.py)
    parts_min_rows: int = DEFAULT_PARTS_MIN_ROWS
    schemas: list[str] = field(default_factory=list)
    dbt_manifest: Path | None = None
    max_rows: int = DEFAULT_MAX_ROWS
    max_bytes: int = 1_000_000_000
    query_timeout: float = DEFAULT_QUERY_TIMEOUT
    allow_functions: frozenset[str] = frozenset()
    block_sensitive_output: bool = False
    clean_free_text: bool = False
    public: list[str] = field(default_factory=list)
    detect: str | None = None  # None: values, by Presidio when it is installed, else by fixed patterns
    phi_tool_names: frozenset[str] | None = None
    strict: bool = False
    audit_log: Path | None = None  # off unless set
    phi: bool = False  # PHI mode (phi.py): `phi: safe_harbor`
    value_hints: bool = True  # schema's value lists and date ranges (hints.py)
    refresh_minutes: int = DEFAULT_REFRESH_MINUTES  # how often the catalog is read again (refresh.py); 0 never
    search_words: frozenset[str] = frozenset()  # words keyword search may use beyond the bundled list (search.py)
    # The cleaned text columns keyword search runs on, as table.column, schema.table.column or
    # *.column: None for every one, empty for none (`search: false`).
    search: list[str] | None = None
    search_rows: int = DEFAULT_SEARCH_ROWS  # the most different texts one search reads
    bigquery_datasets: list[str] = field(default_factory=list)
    bigquery_location: str | None = None
    bigquery_policy_tags: dict[str, str] = field(default_factory=dict)
    postgres_agent_role: str | None = None
    catalog_metadata: frozenset[tuple[str, str, str]] = frozenset()


class ConfigReadError(OSError):
    """A configuration file could not be read."""

    def __init__(self, path: Path):
        self.path = path
        super().__init__(self.diagnostic())

    def diagnostic(self) -> str:
        return f"could not read configuration file {self.path}; check that it exists and is readable"


class ConfigSyntaxError(ValueError):
    """A configuration file cannot be parsed without quoting its contents."""

    def __init__(self, path: Path, line: int | None, column: int | None):
        self.path, self.line, self.column = path, line, column
        super().__init__(self.diagnostic())

    def diagnostic(self) -> str:
        location = f" at line {self.line}, column {self.column}" if self.line is not None and self.column is not None else ""
        return f"could not parse configuration file {self.path}{location}; check its YAML syntax"


def load_settings(path: str | Path | None) -> Settings:
    try:
        return _load_settings(path)
    except TypeError:
        raise ValidationError("configuration has a value of the wrong type; check the configuration settings") from None


def _load_settings(path: str | Path | None) -> Settings:
    if path is None:
        return Settings()
    path = Path(path)
    try:
        contents = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise ConfigReadError(path) from None
    try:
        data = yaml.safe_load(contents) or {}
    except yaml.YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        raise ConfigSyntaxError(path, mark.line + 1 if mark else None, mark.column + 1 if mark else None) from None
    if not isinstance(data, dict):
        raise ValidationError(f"{path}: expected a mapping at the top level", safe="configuration must be a mapping at the top level")
    unknown = set(data) - KNOWN_KEYS
    if unknown:
        raise ValidationError(f"{path}: unknown keys {sorted(unknown)}; known keys are {sorted(KNOWN_KEYS)}",
                              safe="configuration has unknown keys; check the supported options")
    try:
        bigquery = _mapping(data.get("bigquery"), "bigquery")
        unknown = set(bigquery) - KNOWN_BIGQUERY_KEYS
        if unknown:
            raise ValidationError(f"unknown bigquery keys {sorted(unknown)}", safe="BigQuery configuration has unknown keys")
        policy_tags = _mapping(bigquery.get("policy_tags"), "bigquery.policy_tags")
        manifest = data.get("dbt_manifest")
        audit_log = data.get("audit_log")
        if audit_log is not None and not isinstance(audit_log, str):
            raise ValidationError("audit_log must be a file path")
        role = data.get("postgres_agent_role")
        if "postgres_agent_role" in data:
            if (not isinstance(role, str) or not role.strip() or "\x00" in role
                    or len(role.encode("utf-8")) > 63 or role.lower() == "none"):
                raise ValidationError("postgres_agent_role must name an existing PostgreSQL role")
            if data.get("allow_functions"):
                raise ValidationError("postgres_agent_role cannot be combined with allow_functions")
        return Settings(
            postgres_agent_role=role,
            personal={str(k): str(v) for k, v in _mapping(data.get("personal"), "personal").items()},
            parts={str(k): _part(v, k) for k, v in _mapping(data.get("parts"), "parts").items()},
            parts_min_rows=positive_int(data.get("parts_min_rows", DEFAULT_PARTS_MIN_ROWS), "parts_min_rows"),
            schemas=_strings(data.get("schemas"), "schemas"),
            dbt_manifest=(path.parent / manifest) if manifest else None,
            max_rows=positive_int(data.get("max_rows", DEFAULT_MAX_ROWS), "max_rows"),
            max_bytes=positive_int(data.get("max_bytes", 1_000_000_000), "max_bytes"),
            query_timeout=query_seconds(data.get("query_timeout", DEFAULT_QUERY_TIMEOUT), "query_timeout"),
            allow_functions=frozenset(f.lower() for f in _strings(data.get("allow_functions"), "allow_functions")),
            block_sensitive_output=_flag(data.get("block_sensitive_output", False), "block_sensitive_output"),
            clean_free_text=_flag(data.get("clean_free_text", False), "clean_free_text"),
            public=_strings(data.get("public"), "public"),
            detect=_detect(data.get("detect")),
            strict=_flag(data.get("strict", False), "strict"),
            audit_log=(path.parent / audit_log) if audit_log else None,
            phi_tool_names=_tool_names(data["phi_tool_names"]) if "phi_tool_names" in data else None,
            phi=_phi(data.get("phi")),
            value_hints=_flag(data.get("value_hints", True), "value_hints"),
            refresh_minutes=_minutes(data.get("refresh_minutes", DEFAULT_REFRESH_MINUTES), "refresh_minutes"),
            search_words=_search_words(data.get("search_words")),
            catalog_metadata=_metadata(data.get("catalog_metadata", [])),
            search=_search(data.get("search", True)),
            search_rows=positive_int(data.get("search_rows", DEFAULT_SEARCH_ROWS), "search_rows"),
            bigquery_datasets=_strings(bigquery.get("datasets"), "bigquery.datasets"),
            bigquery_location=bigquery.get("location"),
            bigquery_policy_tags={str(k): check_kind(v) for k, v in policy_tags.items()},
        )
    except ValidationError as error:
        raise ValidationError(f"{path}: {error}", safe=error.diagnostic()) from None
    except ValueError as error:
        raise ValueError(f"{path}: {error}") from None


def _mapping(value, name: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        label = name if name in {"bigquery", "bigquery.policy_tags", "personal", "parts"} else "configuration entry"
        raise ValidationError(f"{name} must be a mapping of key: value lines", safe=f"{label} must be a mapping of key: value lines")
    return value


def _strings(value, name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        label = name if name in {"schemas", "allow_functions", "public", "bigquery.datasets"} else "configuration entry"
        raise ValidationError(f"{name} must be a list, such as [{value}]", safe=f"{label} must be a list")
    return [str(item) for item in value]


def _tool_names(value) -> frozenset[str]:
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,63}", item) for item in value
    ):
        raise ValidationError("phi_tool_names must be a list of exact public tool names")
    return frozenset(value)


def _metadata(value) -> frozenset[tuple[str, str, str]]:
    if not isinstance(value, list) or any(
        not isinstance(row, list) or len(row) != 3 or
        any(not isinstance(name, str) or not name.strip() or name == "*" for name in row)
        for row in value
    ):
        raise ValidationError("catalog_metadata requires exact [schema, table, column] entries",
                              safe="invalid catalog_metadata entries")
    return frozenset((schema, table, column) for schema, table, column in value)


def _search_words(value) -> frozenset[str]:
    if value is None:
        return frozenset()
    if not isinstance(value, list):
        raise ValidationError(f"search_words must be a list, such as [{value}]", safe="search_words must be a list")
    return frozenset(owner_word(item) for item in value)


def _search(value) -> list[str] | None:
    if value is True:
        return None
    if value is False:
        return []
    if not isinstance(value, list):
        raise ValidationError("search must be true, false or a list of columns, such as [support_notes.note]")
    columns = [str(item) for item in value]
    labels_from_config(dict.fromkeys(columns, GENERIC_KIND), "search")  # each names a column
    return columns


def positive_int(value, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValidationError(f"{name} must be a positive whole number",
                              safe=f"{name} must be a positive whole number" if name in {"--rows", "--max-rows", "--max-bytes", "max_rows", "max_bytes", "search_rows"} else "a limit must be a positive whole number")
    return value


def query_seconds(value, name: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not 0 < value <= MAX_QUERY_TIMEOUT
        or not math.isfinite(value)
    ):
        raise ValidationError(f"{name} must be a number of seconds above 0 and at most {MAX_QUERY_TIMEOUT}",
                              safe=f"query_timeout must be a number of seconds above 0 and at most {MAX_QUERY_TIMEOUT}" if name not in {"--query-timeout", "query_timeout"} else f"{name} must be a number of seconds above 0 and at most {MAX_QUERY_TIMEOUT}")
    return float(value)


def _minutes(value, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_REFRESH_MINUTES:
        raise ValidationError(f"{name} must be a whole number of minutes from 0 to {MAX_REFRESH_MINUTES}; 0 turns it off",
                              safe=f"refresh_minutes must be a whole number of minutes from 0 to {MAX_REFRESH_MINUTES}; 0 turns it off")
    return value


def _flag(value, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValidationError(f"{name} must be true or false", safe=f"{name} must be true or false" if name in {"clean_free_text", "strict", "value_hints"} else "a configuration flag must be true or false")
    return value


def _detect(value) -> str:
    # YAML reads a bare `off` as false.
    if value is None:
        return None
    if value is False:
        return "off"
    if value not in DETECT_MODES:
        raise ValidationError(f"detect must be one of {', '.join(DETECT_MODES)}")
    return value


def _part(value, key) -> str:
    if value not in PART_KINDS:
        raise ValidationError(f"parts: {key} must be {PART_KIND_LIST}", safe=f"parts entries must be {PART_KIND_LIST}")
    return value


def _phi(value) -> bool:
    # YAML reads a bare `off` as false.
    if value is None or value is False or value == "off":
        return False
    if value != "safe_harbor":
        raise ValidationError("phi must be safe_harbor or off")
    return True
