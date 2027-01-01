"""The public set: US health records from NVIDIA's Nemotron-PII test split.

Nemotron-PII is synthetic, made by NVIDIA from personas grounded in US Census data, and
licensed CC BY 4.0. The bench downloads one pinned revision of the test split when it
runs, checks its SHA-256 and keeps it in a cache folder outside the repository.
"""

from __future__ import annotations

import ast
import hashlib
import os
import random
import sys
import tempfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .kinds import nemotron_kind

DATASET = "nvidia/Nemotron-PII"
REVISION = "b70ffaf5ff39e079776134c5bf4381f00a9fd1ed"
FILE = "data/test-00000-of-00001.parquet"
SHA256 = "1a4b0512ecb5370f0992d29d0f9c07351e6de13f0d7ea33bb18cecb984780247"
URL = f"https://huggingface.co/datasets/{DATASET}/resolve/{REVISION}/{FILE}"
CREDIT = (
    "Nemotron-PII by NVIDIA (https://huggingface.co/datasets/nvidia/Nemotron-PII), "
    "synthetic, licensed CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/); "
    "read, not changed or redistributed."
)
DOMAINS = ("Health", "Healthcare Providers")
LOCALE = "us"
# The baseline of 2026-12-21 read these records in this order.
SEED = 20261221
RECORDS = 1000


@dataclass(frozen=True)
class Identifier:
    kind: str
    text: str
    start: int
    end: int


@dataclass(frozen=True)
class Record:
    text: str
    identifiers: tuple[Identifier, ...]


def default_cache() -> Path:
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Caches"
    elif sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "pseudogate-bench"


def download(cache: Path) -> Path:
    """The test split's file, downloaded once into ``cache`` and checked against its SHA-256."""
    path = cache / f"nemotron-pii-{REVISION[:12]}-test.parquet"
    return fetch(URL, SHA256, path)


def fetch(url: str, sha256: str, path: Path) -> Path:
    if path.exists() and _sha256(path) == sha256:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, partial = tempfile.mkstemp(dir=path.parent, suffix=".partial")
    try:
        with os.fdopen(handle, "wb") as out, urllib.request.urlopen(url, timeout=120) as response:
            while chunk := response.read(1 << 20):
                out.write(chunk)
        found = _sha256(Path(partial))
        if found != sha256:
            raise RuntimeError(f"{url} has SHA-256 {found}, expected {sha256}; the file was not kept")
        os.replace(partial, path)
    finally:
        if os.path.exists(partial):
            os.remove(partial)
    return path


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def records(path: Path, count: int = RECORDS, seed: int = SEED) -> list[Record]:
    """``count`` US records from the health domains, shuffled by ``seed`` from their order by uid."""
    import duckdb

    rows = duckdb.connect().execute(
        "SELECT uid, text, spans FROM read_parquet(?) WHERE domain IN (?, ?) AND locale = ? ORDER BY uid",
        [str(path), *DOMAINS, LOCALE],
    ).fetchall()
    random.Random(seed).shuffle(rows)
    return [Record(text, _identifiers(spans)) for _, text, spans in rows[:count]]


def _identifiers(spans: str) -> tuple[Identifier, ...]:
    # The spans column is a Python literal (single quotes), not JSON.
    found = []
    for span in ast.literal_eval(spans):
        text = str(span["text"])
        kind = nemotron_kind(span["label"], text)
        if kind:
            found.append(Identifier(kind, text, span["start"], span["end"]))
    return tuple(found)
