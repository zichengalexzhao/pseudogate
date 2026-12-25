"""BIRD Mini-Dev: 500 text-to-SQL questions over 11 databases, with gold SQL written by its authors.

BIRD Mini-Dev (https://github.com/bird-bench/mini_dev) is licensed CC BY-SA 4.0. The bench
downloads it when it runs, into a cache folder outside the repository, and reads it there:

- the questions and their SQLite and PostgreSQL gold SQL from the Hugging Face dataset
  ``birdsql/bird_mini_dev`` at one pinned revision, each file checked against its SHA-256;
- the databases from the authors' ``minidev.zip``, checked against its SHA-256: a SQLite
  file per database, and a PostgreSQL dump that holds all eleven in one schema.

Nothing in either is changed or kept in the repository. The SQLite files are copied into
DuckDB, one file per database, and the dump is loaded into Postgres when its test variable
is set.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
import urllib.request
import zipfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

DATASET = "birdsql/bird_mini_dev"
REVISION = "5b256b5a9c17478f06ed6912612e9a14d17065c8"
QUESTIONS = {
    "sqlite": ("data/mini_dev_sqlite.jsonl", "926af2a0d1b47e5d0d15a7aa8a34d4721007f4550a881555b6a89496b54a2606"),
    "postgres": ("data/mini_dev_postgresql.jsonl", "ff8b561724d8e643bc906434e9e612cc43a782a385764f1c288ffe82c73cbc2c"),
}
PACKAGE_URL = "https://bird-bench.oss-cn-beijing.aliyuncs.com/minidev.zip"
PACKAGE_SHA256 = "cc48ba16838204e4e214512030cb572eeb5f7bcdd999bae4b9b6ff12ec13b92f"
SQLITE_FOLDER = "minidev/MINIDEV/dev_databases"
POSTGRES_DUMP = "minidev/MINIDEV_postgresql/BIRD_dev.sql"
LICENCE = "CC BY-SA 4.0"
CREDIT = (
    "BIRD Mini-Dev by the BIRD team (https://github.com/bird-bench/mini_dev), licensed CC BY-SA 4.0 "
    "(https://creativecommons.org/licenses/by-sa/4.0/); read, not changed or redistributed."
)
# Rows copied from SQLite to DuckDB at a time: the widest table has 115 columns of text.
CHUNK_ROWS = 20_000


@dataclass(frozen=True)
class Question:
    id: int
    db_id: str
    question: str
    difficulty: str
    sql: dict[str, str]  # "sqlite" and "postgres" -> that dialect's gold SQL


@dataclass(frozen=True)
class Source:
    """The downloaded files: the question files by dialect and the database package."""

    questions: dict[str, Path]
    package: Path


def default_cache() -> Path:
    from bench.phi.nemotron import default_cache as phi_cache

    return phi_cache()


def download(cache: Path) -> Source:
    """The question files and the database package, each downloaded once into ``cache`` and checked."""
    questions = {}
    for dialect, (file, sha256) in QUESTIONS.items():
        url = f"https://huggingface.co/datasets/{DATASET}/resolve/{REVISION}/{file}"
        questions[dialect] = _fetch(url, sha256, cache / f"bird-mini-dev-{REVISION[:12]}-{Path(file).name}")
    package = _fetch(PACKAGE_URL, PACKAGE_SHA256, cache / f"bird-mini-dev-{PACKAGE_SHA256[:12]}.zip")
    return Source(questions, package)


def _fetch(url: str, sha256: str, path: Path) -> Path:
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


def load_questions(files: dict[str, Path]) -> list[Question]:
    """The questions in id order, each with its gold SQL in every dialect the files give."""
    by_dialect = {
        dialect: {row["question_id"]: row for row in map(json.loads, path.read_text(encoding="utf-8").splitlines()) if row}
        for dialect, path in files.items()
    }
    first = next(iter(by_dialect.values()))
    questions = []
    for qid in sorted(first):
        rows = {dialect: found[qid] for dialect, found in by_dialect.items()}
        if {row["db_id"] for row in rows.values()} != {first[qid]["db_id"]}:
            raise ValueError(f"question {qid} names another database in one dialect's file")
        questions.append(Question(
            id=qid,
            db_id=first[qid]["db_id"],
            question=first[qid]["question"],
            difficulty=first[qid].get("difficulty", ""),
            sql={dialect: row["SQL"] for dialect, row in rows.items()},
        ))
    return questions


def sqlite_files(package: Path, folder: Path) -> dict[str, Path]:
    """Each database's SQLite file, taken out of the package into ``folder`` once."""
    found = {}
    with zipfile.ZipFile(package) as archive:
        for member in archive.infolist():
            parts = member.filename.split("/")
            if member.filename.startswith(SQLITE_FOLDER + "/") and member.filename.endswith(".sqlite") and len(parts) == 5:
                db_id = parts[3]
                if parts[4] != f"{db_id}.sqlite":
                    continue
                target = folder / db_id / parts[4]
                if not (target.exists() and target.stat().st_size == member.file_size):
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(member) as source, target.open("wb") as out:
                        while chunk := source.read(1 << 20):
                            out.write(chunk)
                found[db_id] = target
    return found


# What SQLite stores in a column decides its DuckDB type. A column holding more than one kind
# of value is copied as text, which is how SQLite compares such values with a string.
_DUCKDB_TYPES = {
    frozenset({"integer"}): "BIGINT",
    frozenset({"real"}): "DOUBLE",
    frozenset({"integer", "real"}): "DOUBLE",
    frozenset({"text"}): "VARCHAR",
    frozenset({"blob"}): "BLOB",
}


@dataclass(frozen=True)
class Column:
    name: str
    type: str  # the DuckDB type


@dataclass(frozen=True)
class Table:
    name: str
    columns: tuple[Column, ...]
    rows: int


def sqlite_to_duckdb(sqlite_path: Path, duckdb_path: Path) -> list[Table]:
    """Copy every table of a SQLite file into a new DuckDB file, with each value as SQLite stores it."""
    import duckdb

    source = sqlite3.connect(f"{sqlite_path.resolve().as_uri()}?mode=ro", uri=True)
    target = duckdb.connect(str(duckdb_path))
    tables = []
    try:
        names = [row[0] for row in source.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )]
        for name in names:
            table = _describe(source, name)
            target.execute(
                f"CREATE TABLE {_quote(name)} ("
                + ", ".join(f"{_quote(c.name)} {c.type}" for c in table.columns) + ")"
            )
            _copy_rows(source, target, table)
            tables.append(table)
    finally:
        source.close()
        target.close()
    return tables


def _describe(source: sqlite3.Connection, name: str) -> Table:
    declared = [(row[1], row[2]) for row in source.execute(f"PRAGMA table_info({_quote(name)})")]
    kinds = source.execute(
        "SELECT count(*), " + ", ".join(f"group_concat(DISTINCT typeof({_quote(c)}))" for c, _ in declared)
        + f" FROM {_quote(name)}"
    ).fetchone()
    columns = []
    for (column, declared_type), stored in zip(declared, kinds[1:]):
        held = frozenset(stored.split(",")) - {"null"} if stored else frozenset()
        columns.append(Column(column, _DUCKDB_TYPES.get(held, "VARCHAR") if held else _affinity(declared_type)))
    return Table(name, tuple(columns), kinds[0])


def _affinity(declared: str) -> str:
    """The DuckDB type for a column that holds only NULL, from SQLite's rules for its declared type."""
    declared = declared.upper()
    if "INT" in declared:
        return "BIGINT"
    if any(word in declared for word in ("CHAR", "CLOB", "TEXT")):
        return "VARCHAR"
    if any(word in declared for word in ("REAL", "FLOA", "DOUB")):
        return "DOUBLE"
    return "VARCHAR"


def _copy_rows(source: sqlite3.Connection, target, table: Table) -> None:
    import numpy

    # Each value crosses as text and is cast back in DuckDB: DuckDB guesses the type of a
    # Python column from its first values, and a guess of INTEGER fails on a later 2**40.
    # str() of a float gives the shortest text that reads back as the same double.
    # SQLite's hex(NULL) is the empty string, so a NULL blob is kept NULL by hand.
    columns = ", ".join(
        f"CASE WHEN {_quote(c.name)} IS NULL THEN NULL ELSE hex({_quote(c.name)}) END" if c.type == "BLOB" else _quote(c.name)
        for c in table.columns
    )
    casts = ", ".join(
        f"unhex(c{i})" if c.type == "BLOB" else f"CAST(c{i} AS {c.type})" for i, c in enumerate(table.columns)
    )
    cursor = source.execute(f"SELECT {columns} FROM {_quote(table.name)}")
    while rows := cursor.fetchmany(CHUNK_ROWS):
        chunk = {
            f"c{i}": numpy.array([None if row[i] is None else str(row[i]) for row in rows], dtype=object)
            for i in range(len(table.columns))
        }
        target.register("bird_chunk", chunk)
        try:
            target.execute(f"INSERT INTO {_quote(table.name)} SELECT {casts} FROM bird_chunk")
        finally:
            target.unregister("bird_chunk")


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


# The dump's statements that set up its own server, which a scratch schema does not need.
_SKIPPED = re.compile(r"^(ALTER TABLE \S+ OWNER TO|ALTER SEQUENCE \S+ OWNER TO|SET |SELECT pg_catalog\.set_config)", re.IGNORECASE)


def postgres_statements(lines: Iterable[str], schema: str) -> Iterator[tuple[str, Iterator[str] | None]]:
    """The dump's statements with its ``public`` schema renamed to ``schema``.

    Each item is a statement and, for a ``COPY ... FROM stdin``, an iterator of the data lines
    that follow it, unchanged, which must be read to its end before the next item.
    """
    lines = iter(lines)
    statement: list[str] = []
    for line in lines:
        if not statement and (not line.strip() or line.startswith("--")):
            continue
        statement.append(line)
        if not line.rstrip().endswith(";"):
            continue
        text = re.sub(r"\bpublic\.", f"{schema}.", "".join(statement).strip())
        statement = []
        if _SKIPPED.match(text):
            continue
        if text.upper().startswith("COPY ") and text.rstrip(";").rstrip().upper().endswith("FROM STDIN"):
            yield text, _copy_data(lines)
        else:
            yield text, None


def _copy_data(lines: Iterator[str]) -> Iterator[str]:
    for row in lines:
        if row.rstrip("\n") == "\\.":
            return
        yield row


def postgres_dump_lines(package: Path) -> Iterator[str]:
    with zipfile.ZipFile(package) as archive, archive.open(POSTGRES_DUMP) as raw:
        for line in raw:
            yield line.decode("utf-8")
