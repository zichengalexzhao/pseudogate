"""The credential check: `pseudogate check-env` and the warning at startup.

Intent: the project's plan asks for `pseudogate check-env` and a startup warning when the
database credentials the gateway uses can also be read in the agent's working folder or
shell environment (DATABASE_URL or PGPASSWORD set for the client, .env files, ~/.pgpass,
GOOGLE_APPLICATION_CREDENTIALS). Its check: the warning fires on a planted .env and not on
a clean folder. A finding names where the credential is, never the secret itself. The MySQL
setup work adds MySQL's places: MYSQL_PWD, a mysql:// URL, ~/.my.cnf and ~/.mylogin.cnf.
"""

from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path

import pytest
from conftest import DETECTED_FILE, READER_PASSWORD, READER_ROLE, TEST_KEY, role_dsn

from pseudogate import credentials
from pseudogate.cli import build_gateway, main, parse_args

GATEWAY_DSN = "host=db.internal port=5432 dbname=shop user=pseudogate_reader"
PLANTED_PASSWORD = "planted-secret-4417"
GATEWAY_URL = f"postgresql://pseudogate_reader:{PLANTED_PASSWORD}@db.internal:5432/shop"
CLEAN = "No credentials for the database pseudogate serves were found"
KEPT_VARIABLES = ("PATH", "SYSTEMROOT", "TMPDIR", "TEMP", "TMP")  # what Python and the databases need to run


@pytest.fixture
def shell(tmp_path, monkeypatch) -> Path:
    """An environment holding no credentials, with a home folder of its own; returns that home."""
    for name in list(os.environ):
        if name not in KEPT_VARIABLES:
            monkeypatch.delenv(name)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return home


@pytest.fixture
def folder(tmp_path) -> Path:
    """The agent's working folder, holding a project's ordinary files."""
    folder = tmp_path / "project"
    (folder / "app").mkdir(parents=True)
    (folder / "README.md").write_text("# shop\n", encoding="utf-8")
    (folder / "app" / ".env").write_text("APP_NAME=shop\nLOG_LEVEL=info\n", encoding="utf-8")
    return folder


def check_env(capsys, *args: str) -> tuple[int, list[str]]:
    with pytest.raises(SystemExit) as finished:
        main(["check-env", *args])
    return finished.value.code, capsys.readouterr().out.splitlines()


@pytest.mark.parametrize(
    "database, what",
    [
        (["--postgres", GATEWAY_DSN], "a password for role pseudogate_reader on db.internal:5432, the role pseudogate signs in as"),
        ([], "a Postgres password for role pseudogate_reader on db.internal:5432"),
    ],
    ids=["gateway-dsn", "any-database"],
)
def test_check_env_finds_a_planted_env_file(shell, folder, capsys, database, what):
    (folder / ".env").write_text(f"APP_NAME=shop\nDATABASE_URL={GATEWAY_URL}\n", encoding="utf-8")
    code, out = check_env(capsys, *database, "--folder", str(folder))
    assert code == 1
    assert out[0] == f"FOUND .env line 2 (DATABASE_URL): {what}."
    assert len(out) == 2
    assert PLANTED_PASSWORD not in "\n".join(out)


def test_check_env_passes_a_clean_folder(shell, folder, capsys):
    code, out = check_env(capsys, "--postgres", GATEWAY_DSN, "--folder", str(folder))
    assert code == 0
    assert out[0].startswith(CLEAN)


def test_another_databases_password_is_not_the_gateways(shell, folder, capsys):
    (folder / ".env").write_text(
        f"ANALYTICS_URL=postgresql://reporting:{PLANTED_PASSWORD}@warehouse.internal:5432/events\n", encoding="utf-8"
    )
    code, out = check_env(capsys, "--postgres", GATEWAY_DSN, "--folder", str(folder))
    assert (code, out[0][: len(CLEAN)]) == (0, CLEAN)


@pytest.mark.parametrize("name, value", [("PGPASSWORD", PLANTED_PASSWORD), ("DATABASE_URL", GATEWAY_URL)])
def test_check_env_finds_the_password_in_the_shell(shell, folder, capsys, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    code, out = check_env(capsys, "--postgres", GATEWAY_DSN, "--folder", str(folder))
    assert code == 1
    assert out[0].startswith(f"FOUND environment variable {name}: ")
    assert PLANTED_PASSWORD not in "\n".join(out)


def test_the_source_variable_counts_in_the_agents_shell_and_not_at_startup(shell, folder):
    # Intent (agent-ready plan): PSEUDOGATE_SOURCE can hold the Postgres password. An MCP
    # client sets it for pseudogate alone, so startup and `pseudogate check` leave it out,
    # but in the agent's shell it is a password the agent can read.
    environ = {"PSEUDOGATE_SOURCE": GATEWAY_URL}
    assert credentials.check("postgres", GATEWAY_URL, environ, folder, shell, agent_shell=False) == []
    (found,) = credentials.check("postgres", GATEWAY_URL, environ, folder, shell, agent_shell=True)
    assert found.where == "environment variable PSEUDOGATE_SOURCE"
    assert PLANTED_PASSWORD not in found.what


def test_check_env_finds_the_gateways_entry_in_pgpass(shell, folder, capsys):
    (shell / ".pgpass").write_text(
        f"warehouse.internal:5432:events:reporting:{PLANTED_PASSWORD}\n"
        f"db.internal:5432:shop:pseudogate_reader:{PLANTED_PASSWORD}\n",
        encoding="utf-8",
    )
    code, out = check_env(capsys, "--postgres", GATEWAY_DSN, "--folder", str(folder))
    assert code == 1
    assert out[0] == (
        f"FOUND {Path('~') / '.pgpass'} line 2: a password for role pseudogate_reader on db.internal:5432, "
        "the role pseudogate signs in as, which psql reads without asking."
    )
    assert len(out) == 2
    assert PLANTED_PASSWORD not in "\n".join(out)


MYSQL_GATEWAY_URL = "mysql://pseudogate_reader@db.internal:3306/shop"


def test_check_env_finds_each_place_mysql_reads_a_password_from(shell, folder, capsys, monkeypatch):
    (shell / ".my.cnf").write_text(
        f'[mysqld]\npassword=server-side-only\n\n[client]\nuser=pseudogate_reader\npassword="{PLANTED_PASSWORD}"\n',
        encoding="utf-8",
    )
    (shell / ".mylogin.cnf").write_bytes(b"\x00" * 24)  # its contents are scrambled; being there is the finding
    (folder / ".env").write_text(f"DATABASE_URL=mysql://pseudogate_reader:{PLANTED_PASSWORD}@db.internal:3306/shop\n", encoding="utf-8")
    monkeypatch.setenv("MYSQL_PWD", PLANTED_PASSWORD)
    code, out = check_env(capsys, "--mysql", MYSQL_GATEWAY_URL, "--folder", str(folder))
    assert code == 1
    assert out[:4] == [
        "FOUND environment variable MYSQL_PWD: a MySQL password that mysql and other MySQL and MariaDB tools send to "
        "any server they connect to.",
        "FOUND .env line 1 (DATABASE_URL): a password for user pseudogate_reader on db.internal:3306, the user "
        "pseudogate signs in as.",
        f"FOUND {Path('~') / '.my.cnf'} line 6 ([client]): a password for user pseudogate_reader on db.internal:3306, "
        "the user pseudogate signs in as, which mysql reads without asking.",
        f"FOUND the login path file {Path('~') / '.mylogin.cnf'}: it holds MySQL sign-ins that mysql uses without "
        "asking, with passwords scrambled by a key kept in the same file, so whoever reads it can read them.",
    ]
    assert len(out) == 5
    assert PLANTED_PASSWORD not in "\n".join(out)
    assert "server-side-only" not in "\n".join(out)


@pytest.mark.parametrize(
    "line",
    [
        f"SPRING_DATASOURCE_URL=jdbc:mysql://db.internal:3306/shop?user=pseudogate_reader&password={PLANTED_PASSWORD}",
        f"DATABASE_URL=mysql2://pseudogate_reader:{PLANTED_PASSWORD}@db.internal:3306/shop",
        f"DATABASE_URL=trilogy://pseudogate_reader:{PLANTED_PASSWORD}@db.internal:3306/shop",
    ],
    ids=["connector-j", "rails-mysql2", "rails-trilogy"],
)
def test_check_env_finds_a_mysql_password_in_jdbc_and_rails_urls(shell, folder, capsys, line):
    """Review of the MySQL setup work: a password in Connector/J's query string, or in a URL for Rails'
    mysql2 or trilogy adapter, is found as in a mysql:// URL."""
    (folder / ".env").write_text(line + "\n", encoding="utf-8")
    code, out = check_env(capsys, "--mysql", MYSQL_GATEWAY_URL, "--folder", str(folder))
    variable = line.partition("=")[0]
    assert (code, out[0]) == (
        1,
        f"FOUND .env line 1 ({variable}): a password for user pseudogate_reader on db.internal:3306, the user "
        "pseudogate signs in as.",
    )
    assert PLANTED_PASSWORD not in "\n".join(out)


def test_check_env_names_the_places_it_read_for_mysql(shell, folder, capsys):
    code, out = check_env(capsys, "--mysql", MYSQL_GATEWAY_URL, "--folder", str(folder))
    assert code == 0
    assert out[0] == f"{CLEAN} in this shell's environment, .env files in {folder.resolve()}, ~/.my.cnf or ~/.mylogin.cnf."


def test_check_env_finds_google_credentials(shell, folder, capsys, monkeypatch):
    code, out = check_env(capsys, "--bigquery", "shop-analytics", "--folder", str(folder))
    assert (code, out[0][: len(CLEAN)]) == (0, CLEAN)

    adc = shell / ".config" / "gcloud" / "application_default_credentials.json"
    adc.parent.mkdir(parents=True)
    adc.write_text('{"type": "authorized_user"}', encoding="utf-8")
    code, out = check_env(capsys, "--bigquery", "shop-analytics", "--folder", str(folder))
    assert code == 1
    assert out[0].startswith(f"FOUND gcloud application-default credentials ({Path('~') / '.config' / 'gcloud' / adc.name}): ")

    key_file = shell / "keys" / "reader.json"
    key_file.parent.mkdir()
    key_file.write_text('{"type": "service_account"}', encoding="utf-8")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(key_file))
    code, out = check_env(capsys, "--bigquery", "shop-analytics", "--folder", str(folder))
    assert code == 1
    assert out[0].startswith("FOUND environment variable GOOGLE_APPLICATION_CREDENTIALS: ")


def test_check_env_finds_the_duckdb_file_inside_the_folder(shell, folder, tmp_path, capsys):
    outside = tmp_path / "shop.duckdb"
    code, out = check_env(capsys, "--duckdb", str(outside), "--folder", str(folder))
    assert (code, out[0][: len(CLEAN)]) == (0, CLEAN)

    inside = folder / "data" / "shop.duckdb"
    code, out = check_env(capsys, "--duckdb", str(inside), "--folder", str(folder))
    assert code == 1
    assert out[0].startswith(f"FOUND the database file {Path('data') / 'shop.duckdb'}: ")


def warnings_at_start(caplog, *args: str) -> list[str]:
    """The warnings the gateway logs as it starts, with the given source options."""
    with caplog.at_level(logging.WARNING, logger="pseudogate"):
        gateway = build_gateway(parse_args([*args, "--detected-file", str(DETECTED_FILE[0])]))
    if gateway.scan:
        gateway.scan.stop()  # as the server does before it closes the backend the scan reads from
    gateway.backend.close()
    return [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]


def test_startup_warns_about_a_planted_env_file_and_not_a_clean_folder(
    postgres_demo, shell, folder, monkeypatch, caplog
):
    from psycopg.conninfo import conninfo_to_dict

    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    monkeypatch.chdir(folder)
    dsn = role_dsn(READER_ROLE)
    assert warnings_at_start(caplog, "--postgres", dsn) == []

    caplog.clear()
    params = conninfo_to_dict(dsn)
    host, port = params.get("host") or "localhost", params.get("port") or "5432"
    (folder / ".env").write_text(
        f"DATABASE_URL=postgresql://{READER_ROLE}:{READER_PASSWORD}@{host}:{port}/{params['dbname']}\n", encoding="utf-8"
    )
    warned = warnings_at_start(caplog, "--postgres", dsn)
    shown_host = "localhost" if host in ("localhost", "127.0.0.1", "::1") else host  # every local host is shown as localhost
    assert warned[0] == (
        f".env line 1 (DATABASE_URL): a password for role {READER_ROLE} on {shown_host}:{port}, "
        "the role pseudogate signs in as; an agent that reads it can reach the database without pseudogate"
    )
    assert "check-env" in warned[1]
    assert READER_PASSWORD not in caplog.text


def test_startup_warns_when_the_duckdb_file_is_in_the_working_folder(demo_duckdb, shell, folder, tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    database = folder / "data" / "shop.duckdb"
    database.parent.mkdir()
    shutil.copy(demo_duckdb, database)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    assert warnings_at_start(caplog, "--duckdb", str(database)) == []

    caplog.clear()
    monkeypatch.chdir(folder)
    warned = warnings_at_start(caplog, "--duckdb", str(database))
    assert warned[0].startswith(f"the database file {Path('data') / 'shop.duckdb'}: it is the DuckDB file pseudogate serves")


# Some MCP clients start servers in / (Claude Desktop on macOS) or the home folder. The
# chosen behaviour there: read only that folder's own .env files, not the folders below.


def test_startup_in_the_home_folder_reads_only_its_own_env_files(shell, tmp_path):
    (shell / ".env").write_text(f"DATABASE_URL={GATEWAY_URL}\n", encoding="utf-8")
    (shell / "Documents" / "shop").mkdir(parents=True)
    (shell / "Documents" / "shop" / ".env").write_text(f"DATABASE_URL={GATEWAY_URL}\n", encoding="utf-8")
    project = tmp_path / "work"
    (project / "app").mkdir(parents=True)
    (project / "app" / ".env").write_text(f"DATABASE_URL={GATEWAY_URL}\n", encoding="utf-8")

    def places(folder: Path) -> list[str]:
        found = credentials.check("postgres", GATEWAY_DSN, os.environ, folder, shell, agent_shell=False)
        return [finding.where for finding in found]

    assert places(shell) == [".env line 1 (DATABASE_URL)"]
    assert places(project) == [f"{Path('app') / '.env'} line 1 (DATABASE_URL)"]


def test_startup_in_the_filesystem_root_does_not_walk_below_it(shell, monkeypatch):
    root = Path(Path.cwd().anchor)
    walked = []
    walk = os.walk

    def recording(top, *args, **kwargs):
        for entry in walk(top, *args, **kwargs):
            walked.append(entry[0])
            if len(walked) > 1:
                return  # one folder below the root is enough to fail, without reading more of the disk
            yield entry

    monkeypatch.setattr(credentials.os, "walk", recording)
    credentials.check("postgres", GATEWAY_DSN, os.environ, root, shell, agent_shell=False)
    assert walked == [str(root)]
