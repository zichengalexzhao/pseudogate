"""The demo shop and clinic on each database the bench runs on, and a direct connection to each.

DuckDB always runs: each demo is written to a new file in a temporary folder. Postgres and MySQL
run when their test variables name a scratch server, as the optional test suites read them:

- ``PSEUDOGATE_TEST_POSTGRES_DSN``, a superuser. The bench creates the schemas
  ``answer_bench_shop`` and ``answer_bench_clinic`` and a role ``pseudogate_answer_bench`` that
  can only read them, which both pseudogate and the direct connection sign in as, since
  pseudogate refuses a superuser. It drops all three when it ends.
- ``PSEUDOGATE_TEST_MYSQL_URL``, root. The bench creates the databases ``answer_bench_shop``
  and ``answer_bench_clinic`` and a user ``pseudogate_answer_bench`` that can only read them,
  and drops all three when it ends.
"""

from __future__ import annotations

import os
import secrets
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from pseudogate.demo import CLINIC_MYSQL_SQL, DEMO_SQL, SHOP_MYSQL_SQL, build_demo_duckdb

from .classify import Answer

DATABASES = ("duckdb", "sqlite", "postgres", "mysql")
VARIABLES = {"postgres": "PSEUDOGATE_TEST_POSTGRES_DSN", "mysql": "PSEUDOGATE_TEST_MYSQL_URL"}
DEMOS = ("shop", "clinic")
PLACES = {"shop": "answer_bench_shop", "clinic": "answer_bench_clinic"}  # Postgres schemas, MySQL databases
READER = "pseudogate_answer_bench"
MYSQL_SQL = {"shop": SHOP_MYSQL_SQL, "clinic": CLINIC_MYSQL_SQL}


class Direct:
    """A connection that runs a query on the database itself."""

    def run(self, sql: str) -> Answer:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError


@dataclass
class Place:
    """Where one demo lives: pseudogate's source options, and how to open a direct connection."""

    source: list[str]
    direct: Callable[[], Direct]


def available(environ=os.environ) -> list[str]:
    """DuckDB, SQLite and each other database whose test variable is set."""
    return ["duckdb", "sqlite", *(name for name, variable in VARIABLES.items() if environ.get(variable))]


@contextmanager
def demos(database: str, folder: Path, environ=os.environ) -> Iterator[dict[str, Place]]:
    """Both demos on ``database``, for as long as the block runs."""
    if database == "duckdb":
        yield _duckdb(folder)
    elif database == "sqlite":
        yield _sqlite(folder)
    elif database == "postgres":
        with _postgres(_variable(database, environ)) as places:
            yield places
    elif database == "mysql":
        with _mysql(_variable(database, environ)) as places:
            yield places
    else:
        raise ValueError(f"unknown database {database}")


def _variable(database: str, environ) -> str:
    value = environ.get(VARIABLES[database])
    if not value:
        raise RuntimeError(f"set {VARIABLES[database]} to a scratch server to run the bench on {database}")
    return value


class _SQLite(Direct):
    def __init__(self, path: Path):
        self._con = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)

    def run(self, sql: str) -> Answer:
        cursor = self._con.execute(sql)
        return Answer(tuple(d[0] for d in cursor.description), tuple(cursor.fetchall()))

    def close(self) -> None:
        self._con.close()


def _sqlite(folder: Path) -> dict[str, Place]:
    places = {}
    for demo in DEMOS:
        path = folder.resolve() / f"{demo}.sqlite"
        con = sqlite3.connect(path)
        try:
            lines = DEMO_SQL[demo].read_text(encoding="utf-8").splitlines()
            con.executescript("\n".join(line for line in lines if not line.startswith("COMMENT ON ")))
        finally:
            con.close()
        places[demo] = Place(["--sqlite", str(path)], lambda path=path: _SQLite(path))
    return places


class _DuckDB(Direct):
    def __init__(self, path: Path):
        import duckdb

        self._con = duckdb.connect(str(path), read_only=True)

    def run(self, sql: str) -> Answer:
        cursor = self._con.execute(sql)
        return Answer(tuple(d[0] for d in cursor.description), tuple(cursor.fetchall()))

    def close(self) -> None:
        self._con.close()


def _duckdb(folder: Path) -> dict[str, Place]:
    places = {}
    for demo in DEMOS:
        path = build_demo_duckdb(folder / f"{demo}.duckdb", demo)
        places[demo] = Place(["--duckdb", str(path)], lambda path=path: _DuckDB(path))
    return places


class _Postgres(Direct):
    def __init__(self, dsn: str, schema: str):
        import psycopg
        from psycopg.conninfo import make_conninfo

        # Match the gateway when a benchmark query casts a date to text.
        options = f"-c search_path={schema} -c DateStyle=ISO"
        self._conn = psycopg.connect(make_conninfo(dsn, options=options), autocommit=True)

    def run(self, sql: str) -> Answer:
        with self._conn.cursor() as cursor:
            cursor.execute(sql)
            return Answer(tuple(d.name for d in cursor.description), tuple(cursor.fetchall()))

    def close(self) -> None:
        self._conn.close()


@contextmanager
def _postgres(admin: str) -> Iterator[dict[str, Place]]:
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    password = secrets.token_urlsafe(24)
    reader = sql.Identifier(READER)
    with psycopg.connect(admin, autocommit=True) as conn:
        _drop_postgres(conn, PLACES.values(), READER)
        conn.execute(sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER PASSWORD {}").format(reader, password))
        for demo, schema in PLACES.items():
            conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
            conn.execute(DEMO_SQL[demo].read_text(encoding="utf-8"))
            conn.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(sql.Identifier(schema), reader))
            conn.execute(sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA {} TO {}").format(sql.Identifier(schema), reader))
    dsn = make_conninfo(admin, user=READER, password=password)
    try:
        yield {
            demo: Place(["--postgres", dsn, "--schema", schema], lambda schema=schema: _Postgres(dsn, schema))
            for demo, schema in PLACES.items()
        }
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            _drop_postgres(conn, PLACES.values(), READER)


def _drop_postgres(conn, schemas: Iterable[str], reader: str) -> None:
    from psycopg import sql

    for schema in schemas:
        conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
    if conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", [reader]).fetchone():
        conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = %s", [reader])
        conn.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(reader)))
        conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(reader)))


class _MySQL(Direct):
    def __init__(self, url: str):
        import pymysql

        from pseudogate.backends import mysql_connect_args

        self._conn = pymysql.connect(**mysql_connect_args(url), autocommit=True)

    def run(self, sql: str) -> Answer:
        with self._conn.cursor() as cursor:
            cursor.execute(sql)
            return Answer(tuple(d[0] for d in cursor.description), tuple(cursor.fetchall()))

    def close(self) -> None:
        self._conn.close()


@contextmanager
def _mysql(admin: str) -> Iterator[dict[str, Place]]:
    import pymysql

    from pseudogate.backends import mysql_connect_args

    args = mysql_connect_args(admin)
    password = secrets.token_urlsafe(24)  # letters, digits, - and _ only, so it needs no escape in a URL
    conn = pymysql.connect(**{**args, "database": None}, autocommit=True)
    try:
        with conn.cursor() as cursor:
            _drop_mysql(cursor)
            cursor.execute(f"CREATE USER '{READER}'@'%%' IDENTIFIED BY %s", [password])  # %% for PyMySQL
            for demo, database in PLACES.items():
                cursor.execute(f"CREATE DATABASE `{database}` DEFAULT CHARACTER SET utf8mb4")
                cursor.execute(f"USE `{database}`")
                for statement in MYSQL_SQL[demo].read_text(encoding="utf-8").split(";\n"):
                    if statement.strip():
                        cursor.execute(statement)
                cursor.execute(f"GRANT SELECT ON `{database}`.* TO '{READER}'@'%'")
    finally:
        conn.close()
    try:
        yield {
            demo: Place(
                ["--mysql", url := f"mysql://{READER}:{password}@{args['host']}:{args['port']}/{database}"],
                lambda url=url: _MySQL(url),
            )
            for demo, database in PLACES.items()
        }
    finally:
        conn = pymysql.connect(**{**args, "database": None}, autocommit=True)
        try:
            with conn.cursor() as cursor:
                _drop_mysql(cursor)
        finally:
            conn.close()


def _drop_mysql(cursor) -> None:
    cursor.execute("SELECT ID FROM information_schema.PROCESSLIST WHERE USER = %s", [READER])
    for (connection_id,) in cursor.fetchall():
        cursor.execute(f"KILL {int(connection_id)}")
    for database in PLACES.values():
        cursor.execute(f"DROP DATABASE IF EXISTS `{database}`")
    cursor.execute(f"DROP USER IF EXISTS '{READER}'@'%'")
