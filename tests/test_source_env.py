"""The database named in PSEUDOGATE_SOURCE instead of a command line option.

Intent: the agent-ready plan asks that the source can come from the environment (demo,
duckdb:PATH, bigquery:PROJECT or a Postgres URL, and libpq's variables for Postgres), so
an MCP client keeps it in its secret settings, with command line options winning. The MySQL
setup work adds a mysql:// or mariadb:// URL with its password in MYSQL_PWD. Its check: the
environment and the options give the same tokens. The demo shop's people are made up.
"""

from __future__ import annotations

import os

import pytest
from conftest import DETECTED_FILE, MYSQL_READER, TEST_KEY, TOP_CUSTOMER, expected_token, table_rows

from pseudogate.cli import apply_source, build_gateway, parse_args
from pseudogate.demo import DEMO_CONFIG
from pseudogate.source import Source, parse

# Tie-break on min(c.id). Position 2 is a token column, and ORDER BY on a token column is refused.
TOP_SQL = (
    "SELECT c.full_name, c.email, count(*) AS n FROM customers c JOIN orders o ON o.customer_id = c.id "
    "GROUP BY 1, 2 ORDER BY 3 DESC, min(c.id) LIMIT 3"
)


def start(monkeypatch, *args: str, source: str | None = None):
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    if source is None:
        monkeypatch.delenv("PSEUDOGATE_SOURCE", raising=False)
    else:
        monkeypatch.setenv("PSEUDOGATE_SOURCE", source)
    parsed = parse_args([*args, "--config", str(DEMO_CONFIG), "--detected-file", str(DETECTED_FILE[0])])
    apply_source(parsed, os.environ)
    gateway = build_gateway(parsed)
    try:
        return table_rows(gateway.run_query(TOP_SQL))
    finally:
        gateway.backend.close()


def test_duckdb_from_the_environment_gives_the_same_tokens_as_the_option(monkeypatch, demo_duckdb):
    from_env = start(monkeypatch, source=f"duckdb:{demo_duckdb}")
    from_option = start(monkeypatch, "--duckdb", str(demo_duckdb))
    assert from_env == from_option
    assert from_env[0] == [
        expected_token("PERSON", TOP_CUSTOMER["full_name"]),
        expected_token("EMAIL", TOP_CUSTOMER["email"]),
        str(TOP_CUSTOMER["orders"]),
    ]


def test_demo_from_the_environment_serves_the_demo(monkeypatch):
    assert start(monkeypatch, source="demo") == start(monkeypatch, "--demo")


def test_an_option_wins_over_the_environment(monkeypatch, demo_duckdb, tmp_path):
    rows = start(monkeypatch, "--duckdb", str(demo_duckdb), source=f"duckdb:{tmp_path / 'missing.duckdb'}")
    assert rows[0][2] == str(TOP_CUSTOMER["orders"])


def test_postgres_url_in_the_environment_gives_the_same_tokens_as_the_option(monkeypatch, postgres_demo):
    from psycopg.conninfo import conninfo_to_dict

    params = conninfo_to_dict(postgres_demo)
    url = "postgresql://{user}:{password}@{host}:{port}/{dbname}".format(
        user=params["user"], password=params["password"], host=params.get("host", "localhost"),
        port=params.get("port", "5432"), dbname=params["dbname"],
    )
    from_env = start(monkeypatch, source=url)
    assert from_env == start(monkeypatch, "--postgres", postgres_demo)
    assert from_env[0][1] == expected_token("EMAIL", TOP_CUSTOMER["email"])


def test_postgres_from_libpq_variables_gives_the_same_tokens_as_the_option(monkeypatch, postgres_demo):
    from psycopg.conninfo import conninfo_to_dict

    params = conninfo_to_dict(postgres_demo)
    for key, variable in (("host", "PGHOST"), ("port", "PGPORT"), ("user", "PGUSER"), ("password", "PGPASSWORD"), ("dbname", "PGDATABASE")):
        if params.get(key):
            monkeypatch.setenv(variable, params[key])
    from_variables = start(monkeypatch, source="postgres")
    assert from_variables == start(monkeypatch, "--postgres", postgres_demo)
    assert from_variables[0][1] == expected_token("EMAIL", TOP_CUSTOMER["email"])


@pytest.mark.parametrize("scheme", ["mysql", "mariadb"])
def test_mysql_url_in_the_environment_with_mysql_pwd_gives_the_same_tokens_as_the_option(monkeypatch, mysql_server, scheme):
    from pseudogate.backends import mysql_connect_args

    args = mysql_connect_args(mysql_server.url(MYSQL_READER))
    monkeypatch.setenv("MYSQL_PWD", args["password"])
    from_env = start(monkeypatch, source=f"{scheme}://{MYSQL_READER}@{args['host']}:{args['port']}/{args['database']}")
    monkeypatch.delenv("MYSQL_PWD")
    assert from_env == start(monkeypatch, "--mysql", mysql_server.url(MYSQL_READER))
    assert from_env[0][1] == expected_token("EMAIL", TOP_CUSTOMER["email"])


@pytest.mark.parametrize(
    "text, expected",
    [
        ("demo", Source("demo", "shop")),
        ("duckdb:/data/shop.duckdb", Source("duckdb", "/data/shop.duckdb")),
        ("bigquery:my-project", Source("bigquery", "my-project")),
        ("postgresql://reader@db.internal:5432/shop", Source("postgres", "postgresql://reader@db.internal:5432/shop")),
        ("postgres", Source("postgres", "")),
        ("host=db.internal dbname=shop user=reader", Source("postgres", "host=db.internal dbname=shop user=reader")),
        ("mysql://reader@db.internal:3306/shop", Source("mysql", "mysql://reader@db.internal:3306/shop")),
        ("mariadb://reader@db.internal/shop", Source("mysql", "mariadb://reader@db.internal/shop")),
    ],
)
def test_each_documented_form_is_read(text, expected):
    assert parse(text) == expected
