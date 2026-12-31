"""Which database pseudogate serves, and one-line messages for when it cannot open it.

The database comes from a command line option or, when none is given, from
PSEUDOGATE_SOURCE, so an MCP client can keep it, password included, in the server's
secret settings instead of in its arguments. Nothing here prints a password: a source is
described by its role or user, host, port and database, and a driver's message is replaced by
pseudogate's own wording wherever it could quote the connection string.
"""

from __future__ import annotations

import getpass
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from . import keystore
from .connection import PASSWORD_ENV, postgres_parameters, save_step, store_password_used
from .credentials import MYSQL_PWD_ENV, parse_conninfo, parse_mysql_url
from .tokens import KEY_ENV

SOURCE_ENV = "PSEUDOGATE_SOURCE"
SOURCE_FORMS = (
    "demo, duckdb:PATH, sqlite:PATH, bigquery:PROJECT, a postgresql:// URL, a mysql:// or mariadb:// URL, "
    "or postgres to connect with the PGHOST, PGUSER, PGDATABASE and other libpq variables"
)
SOURCE_OPTIONS = "--duckdb, --sqlite, --postgres, --mysql, --bigquery or --demo"
SECRET_SETTINGS = "in this server's settings in the MCP client, marked secret, never in chat or a project file"

# What every tool answers when no database is set. The agent reads it, so it says what to
# ask the user for and where the user should put it.
NO_DATABASE = (
    "No database is set for pseudogate. Ask the user to set one in this server's settings in their MCP "
    f"client, never in this chat: {SOURCE_ENV} as duckdb:PATH, sqlite:PATH, bigquery:PROJECT, a postgresql:// URL or a mysql:// URL, "
    f"with a Postgres password in PGPASSWORD or a MySQL password in {MYSQL_PWD_ENV} marked secret, then restart "
    "this server. To try pseudogate on "
    f"a made-up shop first, they can set {SOURCE_ENV} to demo or start pseudogate with --demo."
)
NO_DATABASE_LOG = (
    f"no database is set: set {SOURCE_ENV} to {SOURCE_FORMS}, or pass {SOURCE_OPTIONS}; "
    "until then every tool answers with how to set one"
)


def not_serving(line: str, retry_seconds: float | None = None) -> str:
    """What every tool answers when the database is set but the server could not start serving it.

    ``line`` is the startup line the log shows, with the cause and the fix. It goes last and
    whole, as some lines end with a full sentence of their own. ``retry_seconds`` says the server
    tries again at a tool call, as it does when a secret saved in the system's store can fix the cause.
    """
    if retry_seconds is None:
        return (
            "pseudogate could not start serving its database, so every tool gives this answer until the cause "
            f"is fixed and this server restarts: {line}"
        )
    return (
        "pseudogate could not start serving its database, so every tool gives this answer until the cause is "
        f"fixed. It tries again at a tool call, at most once every {retry_seconds:g} seconds, so no restart is "
        f"needed: {line}"
    )


@dataclass(frozen=True)
class Source:
    kind: str  # duckdb, postgres, mysql, bigquery or demo
    target: str = ""  # path, connection string, URL, project or which demo; empty for Postgres from libpq variables
    origin: str = SOURCE_ENV  # where it was named, such as --duckdb, for messages


def from_args(args, environ: Mapping[str, str]) -> Source | None:
    """The database a command line option names, else the one PSEUDOGATE_SOURCE names, else None."""
    if getattr(args, "demo", None):
        return Source("demo", args.demo, "--demo")
    for kind in ("duckdb", "sqlite", "postgres", "mysql", "bigquery"):
        value = getattr(args, kind, None)
        if value is not None:
            return Source(kind, value, f"--{kind}")
    text = environ.get(SOURCE_ENV, "").strip()
    return parse(text) if text else None


def parse(text: str) -> Source:
    """Read a PSEUDOGATE_SOURCE value. The error never quotes it: it may hold a password."""
    lowered = text.lower()
    if lowered == "demo":
        return Source("demo", "shop")
    if lowered in ("postgres", "postgresql"):
        return Source("postgres")
    if lowered.startswith(("postgres://", "postgresql://")):
        return Source("postgres", text)
    if lowered.startswith(("mysql://", "mariadb://")):
        return Source("mysql", text)
    scheme, colon, rest = text.partition(":")
    if colon and scheme.lower() in ("duckdb", "sqlite", "bigquery") and rest.strip():
        target = rest.strip()
        # An MCP client passes the value as typed; no shell has expanded a leading ~.
        return Source(scheme.lower(), os.path.expanduser(target) if scheme.lower() in ("duckdb", "sqlite") else target)
    if parse_conninfo(text) is not None:
        return Source("postgres", text)
    raise ValueError(f"{SOURCE_ENV} is not in a form pseudogate reads; set it to {SOURCE_FORMS}")


@dataclass(frozen=True)
class PostgresTarget:
    user: str
    host: str
    port: str
    dbname: str

    @property
    def server(self) -> str:
        return f"{self.host}:{self.port}"


def postgres_target(dsn: str, environ: Mapping[str, str]) -> PostgresTarget:
    """The role, server and database libpq connects to for ``dsn``, filling gaps from its variables."""
    params = parse_conninfo(dsn) or {}
    user = params.get("user") or environ.get("PGUSER") or _login_name()
    return PostgresTarget(
        user=user,
        host=params.get("host") or params.get("hostaddr") or environ.get("PGHOST") or environ.get("PGHOSTADDR") or "localhost",
        port=params.get("port") or environ.get("PGPORT") or "5432",
        dbname=params.get("dbname") or environ.get("PGDATABASE") or user,
    )


@dataclass(frozen=True)
class MySQLTarget:
    product: str  # MySQL or MariaDB, as the URL's scheme names it
    user: str
    host: str
    port: str
    database: str  # empty when the URL names none

    @property
    def server(self) -> str:
        return f"{self.host}:{self.port}"


def mysql_target(url: str) -> MySQLTarget:
    """The user, server and database a MySQL URL names, with the client's defaults for the rest.

    A URL that cannot be read gives the defaults; opening the database then says what is wrong.
    """
    try:
        parts = parse_mysql_url(url) or {}
    except ValueError:
        parts = {}
    return MySQLTarget(
        product="MariaDB" if parts.get("scheme") == "mariadb" else "MySQL",
        user=parts.get("user") or _login_name(),
        host=parts.get("host") or "localhost",
        port=str(parts.get("port") or 3306),
        database=parts.get("database") or "",
    )


def _readable_mysql_url(url: str) -> bool:
    try:
        return parse_mysql_url(url) is not None
    except ValueError:
        return False


def _login_name() -> str:
    try:
        return getpass.getuser()
    except (OSError, KeyError):
        return ""


def describe(source: Source, environ: Mapping[str, str], product: str | None = None) -> str:
    """The source in words, with no password. ``product`` names the MySQL or MariaDB server that
    answered, which the URL's scheme may not."""
    if source.kind == "demo" and source.target == "clinic":
        text = "the demo clinic of made-up patients on DuckDB, served in PHI mode"
    elif source.kind == "demo":
        text = "the demo shop of made-up people on DuckDB"
    elif source.kind == "sqlite":
        text = "SQLite file, opened read-only"
    elif source.kind == "duckdb":
        text = f"DuckDB file {Path(source.target).absolute()}, opened read-only"
    elif source.kind == "postgres":
        target = postgres_target(source.target, environ)
        text = f"Postgres database {target.dbname} on {target.server} as role {target.user}"
    elif source.kind == "mysql" and not _readable_mysql_url(source.target):
        text = "a MySQL URL that cannot be read"
    elif source.kind == "mysql":
        found = mysql_target(source.target)
        product = product or found.product
        what = f"{product} database {found.database}" if found.database else f"{product} server"
        text = f"{what} on {found.server} as user {found.user}"
    else:
        text = f"BigQuery project {source.target}"
    return f"{text} (from {source.origin})"


def explain(error: BaseException, source: Source, environ: Mapping[str, str], connection: str | None = None) -> str | None:
    """One line with the cause and the fix for a failure to open or read the source, or None.

    None means the error is not a database driver's, so the caller decides how to show it.
    ``connection`` is the connection --connection names, whose saved password a refused or
    missing password's fix names when the address and the password variable give none.
    """
    module = type(error).__module__
    if module.startswith("psycopg"):
        return _postgres(error, source, environ, connection)
    if module.startswith("pymysql"):
        return _mysql(error, source, environ, connection)
    if module.startswith("google.auth"):
        return _google_auth(error, environ)
    if module.startswith("google.api_core"):
        return _bigquery_api(error, source)
    if source.kind == "sqlite" and (module == "sqlite3" or isinstance(error, OSError)):
        return "Could not read SQLite. Check the existing file, permissions and SQLite version (3.37 or later)."
    if source.kind in ("duckdb", "demo") and _is_duckdb_error(error):
        return _duckdb(error, source)
    return None


def _is_duckdb_error(error: BaseException) -> bool:
    import duckdb

    return isinstance(error, duckdb.Error)


def redact_diagnostic(
    text: str, source: Source | None, environ: Mapping[str, str], stored: str | None = None,
    connection_name: str | None = None,
) -> str:
    """``text`` with the token key, source connection string and passwords replaced by [hidden].

    Controlled diagnostics can include fields that match a credential. ``stored`` is a password
    read from the system's secret store.
    """
    if connection_name:
        for item in (keystore.TOKEN_KEY, keystore.DATABASE_PASSWORD):
            command = save_step(connection_name, item)
            if command in text:
                before, _, after = text.partition(command)
                hidden = redact_diagnostic(connection_name, source, environ, stored) != connection_name
                safe_command = save_step("YOUR_CONNECTION_NAME" if hidden else connection_name, item)
                result = redact_diagnostic(before, source, environ, stored) + safe_command + redact_diagnostic(after, source, environ, stored)
                if hidden:
                    result += "; replace YOUR_CONNECTION_NAME with the connection name from your settings (hidden here)"
                return result
    secrets = [environ.get(KEY_ENV), environ.get("PGPASSWORD"), environ.get(MYSQL_PWD_ENV), stored]
    if source is not None and source.kind == "postgres":
        params = postgres_parameters(source.target) or parse_conninfo(source.target) or {}
        secrets += [source.target, params.get("password")]
    if source is not None and source.kind == "mysql":
        secrets.append(source.target)
        if _readable_mysql_url(source.target):
            secrets.append(parse_mysql_url(source.target)["password"])
    for secret in sorted(filter(None, secrets), key=len, reverse=True):
        text = text.replace(secret, "[hidden]")
    return text


def sign_in_refused(error: BaseException) -> bool:
    """Whether the database refused the sign-in for a wrong or missing password, the failures a
    password saved in the system's secret store can fix."""
    module = type(error).__module__
    if module.startswith("psycopg"):
        return any(cause in str(error) for cause in ("password authentication failed", "no password supplied"))
    if module.startswith("pymysql"):
        return bool(error.args) and error.args[0] == MYSQL_ACCESS_DENIED
    return False


def _password_fix(source: Source, environ: Mapping[str, str], connection: str | None, right: str) -> str:
    """Where to put the password: the connection's saved database-password when the store is where
    pseudogate looked for it, else the password variable in the MCP client's settings. ``right`` is
    "it" for a missing password, "the right password" for a refused one."""
    if store_password_used(source.kind, source.target, environ, connection):
        return (
            f"save {right} in the system's secret store by running {save_step(connection, keystore.DATABASE_PASSWORD)} "
            "in your own terminal, never in chat"
        )
    return f"set {right} in {PASSWORD_ENV[source.kind]} {SECRET_SETTINGS}"


def _postgres(error: BaseException, source: Source, environ: Mapping[str, str], connection: str | None = None) -> str:
    target = postgres_target(source.target, environ)
    server, user = target.server, target.user
    text = str(error)
    client_side = type(error).__name__ == "ProgrammingError" and getattr(error, "sqlstate", None) is None
    if client_side or any(part in text for part in ("connection info string", "in URI", "percent-encoded", "connection option")):
        # libpq's parse errors quote the string, or the part of it near the mistake, which can hold the password.
        return (
            f"the Postgres connection string in {source.origin} could not be read; use "
            "postgresql://USER@HOST:PORT/DATABASE, or key=value pairs such as host=HOST dbname=DATABASE user=USER"
        )
    if "password authentication failed" in text:
        fix = _password_fix(source, environ, connection, "the right password")
        return f"Postgres at {server} refused the password for role {user}; {fix}"
    if "no password supplied" in text:
        return f"Postgres at {server} asks role {user} for a password and none is set; {_password_fix(source, environ, connection, 'it')}"
    if f'database "{target.dbname}" does not exist' in text:
        return f"Postgres at {server} has no database {target.dbname}; fix the database name in {source.origin}"
    if f'role "{user}" does not exist' in text:
        return f"Postgres at {server} has no role {user}; name a role that can only SELECT the tables to serve in {source.origin}"
    if "no pg_hba.conf entry" in text:
        return f"Postgres at {server} does not let role {user} connect from this computer (pg_hba.conf); ask the database's owner to allow it"
    if "failed to resolve host" in text or "could not translate host name" in text:
        return f"cannot reach Postgres at {server}: the host name {target.host} was not found; fix the host in {source.origin}"
    for cause in ("Connection refused", "No such file or directory", "timeout expired", "timed out", "Network is unreachable"):
        if cause in text:
            return (
                f"cannot reach Postgres at {server} ({cause.lower()}); start the database server, "
                f"or fix the host and port in {source.origin}"
            )
    return f"Postgres at {server} could not open the database for role {user}; check the connection settings and database permissions"


# MySQL and MariaDB error numbers: a refused sign-in, a user that may not use the database it
# named, an unknown database, a computer the server does not let in, and a server not reached,
# not found, gone away or lost during the sign-in.
MYSQL_ACCESS_DENIED = 1045
MYSQL_DATABASE_DENIED = 1044
MYSQL_UNKNOWN_DATABASE = 1049
MYSQL_HOST_NOT_ALLOWED = 1130
MYSQL_NOT_REACHED = frozenset({2003, 2005, 2006, 2013})
# How the operating system says a host name was not found, on macOS, Linux and Windows.
HOST_NOT_FOUND = ("nodename nor servname", "Name or service not known", "Temporary failure in name resolution",
                  "No address associated", "getaddrinfo failed")  # fmt: skip


def _mysql(error: BaseException, source: Source, environ: Mapping[str, str], connection: str | None = None) -> str:
    target = mysql_target(source.target)
    product, server, user = target.product, target.server, target.user
    code = error.args[0] if error.args else None
    text = str(error.args[1]) if len(error.args) > 1 else str(error)
    if code == MYSQL_ACCESS_DENIED and "using password: NO" in text:
        return f"{product} at {server} asks user {user} for a password and none is set; {_password_fix(source, environ, connection, 'it')}"
    if code == MYSQL_ACCESS_DENIED:
        fix = _password_fix(source, environ, connection, "the right password")
        return f"{product} at {server} refused the password for user {user}; {fix}"
    if code == MYSQL_DATABASE_DENIED:
        return (
            f"{product} at {server} does not let user {user} use database {target.database}; grant it SELECT on the "
            f"tables to serve there, or fix the database name in {source.origin}"
        )
    if code == MYSQL_UNKNOWN_DATABASE:
        return f"{product} at {server} has no database {target.database}; fix the database name in {source.origin}"
    if code == MYSQL_HOST_NOT_ALLOWED:
        return f"{product} at {server} does not let user {user} connect from this computer; ask the database's owner to allow it"
    if code in MYSQL_NOT_REACHED:
        if any(cause in text for cause in HOST_NOT_FOUND):
            return f"cannot reach {product} at {server}: the host name {target.host} was not found; fix the host in {source.origin}"
        for cause in ("Connection refused", "timed out", "Network is unreachable", "No route to host"):
            if cause in text:
                return (
                    f"cannot reach {product} at {server} ({cause.lower()}); start the database server, "
                    f"or fix the host and port in {source.origin}"
                )
    return f"{product} at {server} could not open the database for user {user}; check the connection settings and database permissions"


def _duckdb(error: BaseException, source: Source) -> str:
    path = Path(source.target).absolute()
    text = str(error)
    if "database does not exist" in text:
        relative = "" if Path(source.target).is_absolute() else " (a relative path is read from the folder pseudogate starts in)"
        return f"the DuckDB file {path} does not exist{relative}; give the full path of an existing file in {source.origin}"
    if "Is a directory" in text:
        return f"{path} is a folder, not a DuckDB file; give the path of the .duckdb file in {source.origin}"
    if "not a valid DuckDB database file" in text:
        return f"{path} is not a DuckDB database file; give the path of a .duckdb file in {source.origin}"
    if "Could not set lock" in text:
        return f"the DuckDB file {path} is open for writing in another program; close that program, or serve a copy of the file"
    return f"could not read the DuckDB file {path}; check that it is a readable DuckDB database"


def _google_auth(error: BaseException, environ: Mapping[str, str]) -> str:
    name = type(error).__name__
    named = environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    if name == "DefaultCredentialsError" and named and "was not found" in str(error):
        return (
            f"the key file GOOGLE_APPLICATION_CREDENTIALS names, {named}, does not exist; set it "
            "in this server's settings to the full path of a service account key outside the agent's folder"
        )
    if name == "DefaultCredentialsError":
        return (
            "no Google credentials for BigQuery; set GOOGLE_APPLICATION_CREDENTIALS in this server's settings to a "
            "service account key file outside the agent's folder, or run gcloud auth application-default login"
        )
    if name == "RefreshError":
        return (
            "Google refused the BigQuery credentials, which may have expired or been revoked; run gcloud auth "
            "application-default login again, or set GOOGLE_APPLICATION_CREDENTIALS to a working service account key"
        )
    return "Google sign-in for BigQuery failed; check the Google credentials and try again"


def _bigquery_api(error: BaseException, source: Source) -> str:
    project = source.target
    name = type(error).__name__
    if name == "Forbidden":
        return (
            f"BigQuery refused access in project {project}; give pseudogate's account the "
            "BigQuery Data Viewer and BigQuery Job User roles there"
        )
    if name == "NotFound":
        return (
            f"BigQuery could not find what pseudogate asked for in project {project}; check the project "
            f"in {source.origin} and the datasets in --schema or the config"
        )
    return f"BigQuery answered with an error in project {project}; check the project and account permissions"
