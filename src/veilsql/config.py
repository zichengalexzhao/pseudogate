"""veilsql.yaml: which columns are personal, which schemas to serve, and limits."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

KNOWN_KEYS = {"schemas", "personal", "dbt_manifest", "max_rows", "max_bytes", "allow_functions", "bigquery"}
KNOWN_BIGQUERY_KEYS = {"datasets", "location", "policy_tags"}


@dataclass
class Settings:
    personal: dict[str, str] = field(default_factory=dict)
    schemas: list[str] = field(default_factory=list)
    dbt_manifest: Path | None = None
    max_rows: int = 100
    max_bytes: int = 1_000_000_000
    allow_functions: frozenset[str] = frozenset()
    bigquery_datasets: list[str] = field(default_factory=list)
    bigquery_location: str | None = None
    bigquery_policy_tags: dict[str, str] = field(default_factory=dict)


def load_settings(path: str | Path | None) -> Settings:
    if path is None:
        return Settings()
    path = Path(path)
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a mapping at the top level")
    unknown = set(data) - KNOWN_KEYS
    if unknown:
        raise ValueError(f"{path}: unknown keys {sorted(unknown)}; known keys are {sorted(KNOWN_KEYS)}")
    bigquery = data.get("bigquery") or {}
    unknown = set(bigquery) - KNOWN_BIGQUERY_KEYS
    if unknown:
        raise ValueError(f"{path}: unknown bigquery keys {sorted(unknown)}")
    manifest = data.get("dbt_manifest")
    return Settings(
        personal={str(k): str(v) for k, v in (data.get("personal") or {}).items()},
        schemas=[str(s) for s in data.get("schemas") or []],
        dbt_manifest=(path.parent / manifest) if manifest else None,
        max_rows=_positive_int(data.get("max_rows", 100), "max_rows"),
        max_bytes=_positive_int(data.get("max_bytes", 1_000_000_000), "max_bytes"),
        allow_functions=frozenset(str(f).lower() for f in data.get("allow_functions") or []),
        bigquery_datasets=[str(d) for d in bigquery.get("datasets") or []],
        bigquery_location=bigquery.get("location"),
        bigquery_policy_tags={str(k): str(v) for k, v in (bigquery.get("policy_tags") or {}).items()},
    )


def _positive_int(value, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive whole number")
    return value
