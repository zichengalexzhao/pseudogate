"""A server that cannot serve its database still starts, and every tool says why and what to do.

Intent: the agent-ready plan asks that startup failures give one line with the cause and
the fix, with no traceback, for Postgres unreachable or refusing, a missing DuckDB file,
no BigQuery credentials and a missing extra (naming the uvx form as well as pip). An agent
cannot see a server that exits, and an MCP registry client starts plain `uvx pseudogate`
with no extras, so the server over stdio keeps running and every tool answers with that
line, as it does when no database is set. Each case starts the real command as an MCP
client does and calls every tool through a real MCP client. `suggest` still stops with the
line, since a person reads it in a shell.
"""

from __future__ import annotations

import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path

import anyio
import pytest
from conftest import MYSQL_READER, POSTGRES_DSN, READER_ROLE, TEST_KEY
from mcp import Client, StdioServerParameters, stdio_client

from pseudogate.cli import main

KEPT_VARIABLES = ("PATH", "SYSTEMROOT", "TMPDIR", "TEMP", "TMP")
CALLS = [("schema", {}), ("list_tables", {}), ("describe_table", {"table": "customers"}), ("run_query", {"sql": "SELECT 1"})]
ANSWER = (
    "pseudogate could not start serving its database, so every tool gives this answer until the cause "
    "is fixed and this server restarts: "
)
OPENING = (
    "pseudogate gives read-only SQL access to a database, but could not start serving the one set: "
    "each tool says why and how to fix it. Tell the user."
)


@pytest.fixture
def scratch_env(tmp_path) -> dict[str, str]:
    """No database settings or Google sign-in, in an empty home folder."""
    home = tmp_path / "home"
    home.mkdir()
    env = {name: os.environ[name] for name in KEPT_VARIABLES if name in os.environ}
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        APPDATA=str(home),
        CLOUDSDK_CONFIG=str(home / "gcloud"),
        NO_GCE_CHECK="true",  # google.auth otherwise probes the cloud metadata server for about ten seconds
        PSEUDOGATE_TOKEN_KEY=TEST_KEY,
    )
    return env


@dataclass
class Session:
    instructions: str
    answers: list  # (is_error, text) for each of CALLS
    log: list[str]


def serve(env: dict[str, str], *args: str, cwd: Path, blocked: tuple[str, ...] = ()) -> Session:
    """Start the server as an MCP client does, with ``blocked`` modules made unimportable, and call every tool."""
    prelude = "".join(f"sys.modules[{name!r}] = None; " for name in blocked)
    params = StdioServerParameters(
        command=sys.executable,
        args=["-c", f"import sys; {prelude}from pseudogate.cli import main; main({list(args)!r})"],
        env=env,
        cwd=cwd,
    )
    errlog = cwd / "server.log"

    async def session():
        with errlog.open("w", encoding="utf-8") as log:
            with anyio.fail_after(60):
                async with Client(stdio_client(params, errlog=log)) as client:
                    assert sorted(tool.name for tool in (await client.list_tools()).tools) == sorted(n for n, _ in CALLS)
                    answers = []
                    for name, arguments in CALLS:
                        result = await client.call_tool(name, arguments)
                        answers.append((result.is_error, "\n".join(part.text for part in result.content)))
                    return client.instructions or "", answers

    instructions, answers = anyio.run(session)
    return Session(instructions, answers, errlog.read_text(encoding="utf-8").splitlines())


def one_line(session: Session) -> str:
    """The one line the server logged, once every tool has answered with it as an error."""
    assert len(session.log) == 1, session.log
    assert session.log[0].startswith("pseudogate: ")
    line = session.log[0].removeprefix("pseudogate: ")
    for is_error, text in session.answers:
        assert is_error, text
        assert text.endswith(ANSWER + line), text
    assert session.instructions.startswith(OPENING)
    return line


def test_postgres_refusing_the_connection(scratch_env, tmp_path):
    line = one_line(serve(scratch_env, "--postgres", "postgresql://reader@127.0.0.1:1/shop", cwd=tmp_path))
    assert line == (
        "cannot reach Postgres at 127.0.0.1:1 (connection refused); start the database server, "
        "or fix the host and port in --postgres"
    )


def test_postgres_refusing_the_password(scratch_env, tmp_path, postgres_demo):
    from psycopg.conninfo import make_conninfo

    wrong = make_conninfo(postgres_demo, password="wrong-password-7731")
    session = serve({**scratch_env, "PSEUDOGATE_SOURCE": wrong}, cwd=tmp_path)
    line = one_line(session)
    assert line.startswith("Postgres at ")
    assert line.endswith(
        f"refused the password for role {READER_ROLE}; set the right password in PGPASSWORD in this server's "
        "settings in the MCP client, marked secret, never in chat or a project file"
    )
    assert "wrong-password-7731" not in session.instructions + "".join(text for _, text in session.answers)


def test_a_superuser_role_is_refused(scratch_env, tmp_path, postgres_demo):
    line = one_line(serve(scratch_env, "--postgres", POSTGRES_DSN, cwd=tmp_path))
    assert line.startswith("refusing to connect to Postgres as ")
    assert line.endswith("Connect as a role that can only SELECT the tables you serve.")


def test_a_missing_duckdb_file(scratch_env, tmp_path):
    line = one_line(serve({**scratch_env, "PSEUDOGATE_SOURCE": "duckdb:data/shop.duckdb"}, cwd=tmp_path))
    assert line == (
        f"the DuckDB file {tmp_path / 'data' / 'shop.duckdb'} does not exist (a relative path is read from the "
        "folder pseudogate starts in); give the full path of an existing file in PSEUDOGATE_SOURCE"
    )


def test_bigquery_with_no_credentials(scratch_env, tmp_path):
    line = one_line(serve({**scratch_env, "PSEUDOGATE_SOURCE": "bigquery:example-project"}, cwd=tmp_path))
    assert line == (
        "no Google credentials for BigQuery; set GOOGLE_APPLICATION_CREDENTIALS in this server's settings to a "
        "service account key file outside the agent's folder, or run gcloud auth application-default login"
    )


def test_a_missing_postgres_extra_names_the_uvx_and_pip_installs(scratch_env, tmp_path):
    # A registry client runs plain `uvx pseudogate`, which has no extras.
    session = serve(
        {**scratch_env, "PSEUDOGATE_SOURCE": "postgresql://reader@127.0.0.1:1/shop"},
        cwd=tmp_path, blocked=("psycopg", "presidio_analyzer"),
    )
    assert one_line(session) == (
        "connecting to Postgres needs the postgres extra: start pseudogate with uvx --python 3.12 --from 'pseudogate[postgres]' "
        "pseudogate, or pip install 'pseudogate[postgres]'"
    )


def test_a_missing_postgres_extra_keeps_presidio_in_the_install(scratch_env, tmp_path):
    # With presidio installed the server checks values by default; a fix naming postgres alone
    # would drop that without a word.
    from pseudogate.extras import NLP_MODEL_URL

    session = serve(scratch_env, "--postgres", "postgresql://reader@127.0.0.1:1/shop", cwd=tmp_path, blocked=("psycopg",))
    assert one_line(session) == (
        "connecting to Postgres needs the postgres extra: start pseudogate with uvx --python 3.12 --from "
        f"'pseudogate[postgres,presidio]' --with 'en-core-web-lg @ {NLP_MODEL_URL}' pseudogate, or pip install "
        "'pseudogate[postgres,presidio]' and python -m spacy download en_core_web_lg"
    )


def test_a_missing_postgres_extra_in_phi_mode_names_only_postgres(scratch_env, tmp_path):
    # PHI mode loads presidio only as part of the phi extra, so without that extra the fix leaves
    # out presidio and its model even with presidio installed and free-text cleaning asked for.
    session = serve(
        scratch_env, "--postgres", "postgresql://reader@127.0.0.1:1/shop", "--phi", "--clean-free-text",
        cwd=tmp_path, blocked=("psycopg", "transformers"),
    )
    assert one_line(session) == (
        "connecting to Postgres needs the postgres extra: start pseudogate with uvx --python 3.12 --from 'pseudogate[postgres]' "
        "pseudogate, or pip install 'pseudogate[postgres]'"
    )


def test_a_missing_postgres_extra_in_phi_mode_keeps_the_phi_extra_in_the_fix(monkeypatch):
    # A missing extra's fix names every extra the server uses, so following it does not drop
    # the phi extra that cleans text in PHI mode.
    from pseudogate.cli import parse_args, startup_failure
    from pseudogate.extras import MissingExtra
    from pseudogate.source import from_args

    monkeypatch.setattr("pseudogate.phitext.available", lambda: True)
    args = parse_args(["--postgres", "postgresql://reader@127.0.0.1:1/shop", "--phi"])
    error = MissingExtra("postgres", "connecting to Postgres needs the postgres extra")
    assert startup_failure(error, from_args(args, {}), args) == (
        "connecting to Postgres needs the postgres extra: start pseudogate with uvx --python 3.12 --from 'pseudogate[phi,postgres]' "
        "pseudogate, or pip install 'pseudogate[phi,postgres]'"
    )


def test_a_missing_mysql_extra_names_the_uvx_and_pip_installs(scratch_env, tmp_path):
    """Intent (the MySQL setup work): the missing-extra line names uvx --from 'pseudogate[mysql]'."""
    session = serve(
        {**scratch_env, "PSEUDOGATE_SOURCE": "mysql://reader@127.0.0.1:1/shop"},
        cwd=tmp_path, blocked=("pymysql", "presidio_analyzer"),
    )
    assert one_line(session) == (
        "connecting to MySQL needs the mysql extra: start pseudogate with uvx --python 3.12 --from 'pseudogate[mysql]' "
        "pseudogate, or pip install 'pseudogate[mysql]'"
    )


def test_a_missing_presidio_extra_on_mysql_keeps_the_mysql_extra_in_the_fix():
    """Intent (the MySQL setup work): a missing extra's fix names the mysql extra too, so following it
    does not drop the MySQL driver."""
    from pseudogate.cli import parse_args, startup_failure
    from pseudogate.extras import MissingExtra
    from pseudogate.source import from_args

    args = parse_args(["--mysql", "mysql://reader@127.0.0.1:1/shop", "--clean-free-text"])
    error = MissingExtra("presidio", "checking values and cleaning free text need the presidio extra and the spaCy model en_core_web_lg")
    line = startup_failure(error, from_args(args, {}), args)
    assert "start pseudogate with uvx --python 3.12 --from 'pseudogate[mysql,presidio]' " in line
    assert "or pip install 'pseudogate[mysql,presidio]'" in line


def test_mysql_refusing_the_password(scratch_env, tmp_path, mysql_server):
    """Intent (the MySQL setup work): a wrong password prints one line, and never the password, whether
    it came in MYSQL_PWD or in the URL."""
    from pseudogate.backends import mysql_connect_args

    args = mysql_connect_args(mysql_server.url(MYSQL_READER))
    address = f"{args['host']}:{args['port']}/{args['database']}"
    for env in (
        {"PSEUDOGATE_SOURCE": f"mysql://{MYSQL_READER}@{address}", "MYSQL_PWD": "wrong-password-7731"},
        {"PSEUDOGATE_SOURCE": f"mysql://{MYSQL_READER}:wrong-password-7731@{address}"},
    ):
        session = serve({**scratch_env, **env}, cwd=tmp_path)
        assert one_line(session) == (
            f"MySQL at {args['host']}:{args['port']} refused the password for user {MYSQL_READER}; set the right "
            "password in MYSQL_PWD in this server's settings in the MCP client, marked secret, never in chat or a project file"
        )
        assert "wrong-password-7731" not in session.instructions + "".join(text for _, text in session.answers)


def test_mysql_asking_for_a_password_none_is_set_for(scratch_env, tmp_path, mysql_server):
    from pseudogate.backends import mysql_connect_args

    args = mysql_connect_args(mysql_server.url(MYSQL_READER))
    source = f"mysql://{MYSQL_READER}@{args['host']}:{args['port']}/{args['database']}"
    line = one_line(serve({**scratch_env, "PSEUDOGATE_SOURCE": source}, cwd=tmp_path))
    assert line == (
        f"MySQL at {args['host']}:{args['port']} asks user {MYSQL_READER} for a password and none is set; set it in "
        "MYSQL_PWD in this server's settings in the MCP client, marked secret, never in chat or a project file"
    )


def test_a_mysql_root_user_is_refused(scratch_env, tmp_path, mysql_server):
    """Intent (the MySQL setup work): the server calls the powerful-user check before serving."""
    from pseudogate.backends import mysql_connect_args

    password = mysql_connect_args(mysql_server.admin_url)["password"]
    session = serve(scratch_env, "--mysql", mysql_server.admin_url, cwd=tmp_path)
    line = (
        f"refusing to connect to {mysql_server.product} as root: it is root, so it can read or write files on the "
        "database server or change its settings. Connect as a user that can only SELECT the tables you serve."
    )
    # Every copy of the password is hidden, so a root password such as CI's "root" hides that word too.
    assert one_line(session) == line.replace(password, "[hidden]")
    assert password not in "".join(session.log)


def test_an_unreadable_source_is_answered_without_quoting_it(scratch_env, tmp_path):
    session = serve({**scratch_env, "PSEUDOGATE_SOURCE": "mssql://reader:planted-8812@db.internal/shop"}, cwd=tmp_path)
    assert one_line(session).startswith("PSEUDOGATE_SOURCE is not in a form pseudogate reads; set it to demo, duckdb:PATH")
    assert "planted-8812" not in "".join(session.log) + "".join(text for _, text in session.answers)


def test_suggest_still_stops_with_the_line(tmp_path, monkeypatch, caplog):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PSEUDOGATE_SOURCE", raising=False)
    with pytest.raises(SystemExit) as stop:
        main(["suggest", "--duckdb", "data/shop.duckdb"])
    assert stop.value.code == 2
    (record,) = [r for r in caplog.records if r.name == "pseudogate" and r.levelno >= logging.ERROR]
    assert record.getMessage().startswith(f"the DuckDB file {tmp_path / 'data' / 'shop.duckdb'} does not exist")


def test_a_startup_error_that_quotes_the_connection_string_is_logged_without_its_password(monkeypatch):
    from pseudogate.cli import parse_args, startup_failure
    from pseudogate.source import from_args

    dsn = "postgresql://reader:s3cret-made-up@127.0.0.1:1/shop"
    args = parse_args(["--postgres", dsn])
    monkeypatch.setenv("PGPASSWORD", "env-made-up")
    for error in (ValueError(f"bad value in {dsn}"), OSError("failed with password=s3cret-made-up and env-made-up")):
        message = startup_failure(error, from_args(args, {}), args)
        assert message is not None
        assert "s3cret-made-up" not in message
        assert "env-made-up" not in message
        assert "could not start" in message
