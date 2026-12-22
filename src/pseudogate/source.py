"""Which database pseudogate serves, and one-line messages for when it cannot open it.

The database comes from a command line option or, when none is given, from
PSEUDOGATE_SOURCE, so an MCP client can keep it, password included, in the server's
secret settings instead of in its arguments. Nothing here prints a password: a source is
described by its role, host, port and database, and a driver's message is replaced by
pseudogate's own wording wherever it could quote the connection string.
"""

from __future__ import annotations

import getpass
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .credentials import parse_conninfo

SOURCE_ENV = "PSEUDOGATE_SOURCE"
SOURCE_FORMS = (
    "demo, duckdb:PATH, bigquery:PROJECT, a postgresql:// URL, "
    "or postgres to connect with the PGHOST, PGUSER, PGDATABASE and other libpq variables"
)
SOURCE_OPTIONS = "--duckdb, --postgres, --bigquery or --demo"
SECRET_SETTINGS = "in this server's settings in the MCP client, marked secret, never in chat or a project file"

# What every tool answers when no database is set. The agent reads it, so it says what to
# ask the user for and where the user should put it.
NO_DATABASE = (
    "No database is set for pseudogate. Ask the user to set one in this server's settings in their MCP "
    f"client, never in this chat: {SOURCE_ENV} as duckdb:PATH, bigquery:PROJECT or a postgresql:// URL, "
    "with a Postgres password in PGPASSWORD marked secret, then restart this server. To try pseudogate on "
    f"a made-up shop first, they can set {SOURCE_ENV} to demo or start pseudogate with --demo."
)
NO_DATABASE_LOG = (
    f"no database is set: set {SOURCE_ENV} to {SOURCE_FORMS}, or pass {SOURCE_OPTIONS}; "
    "until then every tool answers with how to set one"
)


def not_serving(line: str) -> str:
    """What every tool answers when the database is set but the server could not start serving it.

    ``line`` is the startup line the log shows, with the cause and the fix. It goes last and
    whole, as some lines end with a full sentence of their own.
    """
    return (
        "pseudogate could not start serving its database, so every tool gives this answer until the cause "
        f"is fixed and this server restarts: {line}"
    )


@dataclass(frozen=True)
class Source:
    kind: str  # duckdb, postgres, bigquery or demo
    target: str = ""  # path, connection string, project or which demo; empty for Postgres from libpq variables
    origin: str = SOURCE_ENV  # where it was named, such as --duckdb, for messages


def from_args(args, environ: Mapping[str, str]) -> Source | None:
    """The database a command line option names, else the one PSEUDOGATE_SOURCE names, else None."""
    if getattr(args, "demo", None):
        return Source("demo", args.demo, "--demo")
    for kind in ("duckdb", "postgres", "bigquery"):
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
    scheme, colon, rest = text.partition(":")
    if colon and scheme.lower() in ("duckdb", "bigquery") and rest.strip():
        target = rest.strip()
        # An MCP client passes the value as typed; no shell has expanded a leading ~.
        return Source(scheme.lower(), os.path.expanduser(target) if scheme.lower() == "duckdb" else target)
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


def _login_name() -> str:
    try:
        return getpass.getuser()
    except (OSError, KeyError):
        return ""


def describe(source: Source, environ: Mapping[str, str]) -> str:
    """The source in words, with no password."""
    if source.kind == "demo" and source.target == "clinic":
        text = "the demo clinic of made-up patients on DuckDB, served in PHI mode"
    elif source.kind == "demo":
        text = "the demo shop of made-up people on DuckDB"
    elif source.kind == "duckdb":
        text = f"DuckDB file {Path(source.target).absolute()}, opened read-only"
    elif source.kind == "postgres":
        target = postgres_target(source.target, environ)
        text = f"Postgres database {target.dbname} on {target.server} as role {target.user}"
    else:
        text = f"BigQuery project {source.target}"
    return f"{text} (from {source.origin})"


def explain(error: BaseException, source: Source, environ: Mapping[str, str]) -> str | None:
    """One line with the cause and the fix for a failure to open or read the source, or None.

    None means the error is not a database driver's, so the caller decides how to show it.
    """
    module = type(error).__module__
    if module.startswith("psycopg"):
        return _postgres(error, source, environ)
    if module.startswith("google.auth"):
        return _google_auth(error, environ)
    if module.startswith("google.api_core"):
        return _bigquery_api(error, source)
    if source.kind in ("duckdb", "demo") and _is_duckdb_error(error):
        return _duckdb(error, source)
    return None


def _is_duckdb_error(error: BaseException) -> bool:
    import duckdb

    return isinstance(error, duckdb.Error)


def hide_secrets(text: str, source: Source, environ: Mapping[str, str]) -> str:
    """``text`` with the source's connection string and every password it can carry replaced by [hidden].

    A driver's error can quote the string it was given, so a line built from an error passes
    through here before it is logged.
    """
    secrets = [environ.get("PGPASSWORD")]
    if source.kind == "postgres":
        secrets += [source.target, (parse_conninfo(source.target) or {}).get("password")]
    for secret in sorted(filter(None, secrets), key=len, reverse=True):
        text = text.replace(secret, "[hidden]")
    return text


def _first_line(text: str) -> str:
    return next((line.strip() for line in str(text).splitlines() if line.strip()), "")


def _postgres(error: BaseException, source: Source, environ: Mapping[str, str]) -> str:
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
        return f"Postgres at {server} refused the password for role {user}; set the right password in PGPASSWORD {SECRET_SETTINGS}"
    if "no password supplied" in text:
        return f"Postgres at {server} asks role {user} for a password and none is set; set it in PGPASSWORD {SECRET_SETTINGS}"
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
    detail = hide_secrets(_first_line(text.rpartition(" failed: ")[2] if " failed: " in text else text), source, environ)
    return f"Postgres at {server} as role {user} failed: {detail}"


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
    return f"could not read the DuckDB file {path}: {_first_line(text).removeprefix('IO Error: ')}"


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
    return f"Google sign-in for BigQuery failed: {_first_line(error)}"


def _bigquery_api(error: BaseException, source: Source) -> str:
    project = source.target
    message = _first_line(getattr(error, "message", None) or error)
    name = type(error).__name__
    if name == "Forbidden":
        return (
            f"BigQuery refused access in project {project}: {message}; give pseudogate's account the "
            "BigQuery Data Viewer and BigQuery Job User roles there"
        )
    if name == "NotFound":
        return (
            f"BigQuery could not find what pseudogate asked for in project {project}: {message}; check the project "
            f"in {source.origin} and the datasets in --schema or the config"
        )
    return f"BigQuery answered with an error in project {project}: {message}"
