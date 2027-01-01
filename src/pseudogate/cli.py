"""Command line: start the MCP server over stdio or HTTP, the Postgres endpoint, and the helper commands."""

from __future__ import annotations

import argparse
import atexit
import hashlib
import importlib.util
import logging
import os
import secrets
import shutil
import sys
import tempfile
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path

from sqlglot import exp
from sqlglot.errors import SqlglotError

from . import __version__, connection, credentials, keystore, parts, phi
from .audit import AuditLog
from .backends import PostgresLimitsError, UnsafeRoleError
from .check import HOW, Report, tables_text
from .config import (
    DEFAULT_MAX_ROWS, DEFAULT_QUERY_TIMEOUT, ConfigReadError, ConfigSyntaxError, Settings, load_settings, positive_int, query_seconds,
)
from .diagnostics import ValidationError
from .detect import JSON_KEYS, NO_PERSONAL_WARNING, detect_columns, log_detected
from .extras import NLP_MODEL, MissingExtra, install_fix
from .fakes import Fakes
from .freetext import PATTERN_FINDS, Cleaner, DetectionError, Detector, PatternDetector, finds_names
from .gateway import Gateway
from .hints import ValueHints
from .catalog import Catalog
from .labels import GENERIC_KIND, Label, apply_labels, labels_from_config, read_dbt_manifest
from .pgwire import DEFAULT_HOST, DEFAULT_PORT, MIN_PASSWORD_CHARS, PASSWORD_ENV, ListenError, PgServer, TLSConfigError, open_tls
from .refresh import Refresh, Rules
from .search import OWNER_NAMES_WARNING, names_among
from .source import (
    NO_DATABASE_LOG,
    SOURCE_ENV,
    SOURCE_FORMS,
    SOURCE_OPTIONS,
    Source,
    describe,
    explain,
    from_args,
    redact_diagnostic,
    mysql_target,
    postgres_target,
    sign_in_refused,
)
from .suggest import DEFAULT_SAMPLE_ROWS, render, suggest
from .tokens import KEY_ENV, TOKEN_PATTERN, TokenKey, check_kind
from .valuescan import SAVED_FILE, ValueScan

logger = logging.getLogger("pseudogate")
CONFIG_ENV = "PSEUDOGATE_CONFIG"
# The same limits the README's Known limits section states. Check names them; it does not change logging.
POSTGRES_PAD_LIMIT = (
    "if Postgres logs statements with their parameters (log_statement or log_min_duration_statement), "
    "the pads are logged; set log_parameter_max_length = 0 for the pseudogate role. This check does not change logging"
)
BIGQUERY_PAD_LIMIT = (
    "BigQuery keeps query parameters in the job's metadata, so principals who can read the project's jobs can read "
    "the pads. This check does not change that"
)
MYSQL_PAD_LIMIT = (
    "the MySQL driver writes the pads into the statement text, so the process list (to users with PROCESS), "
    "performance_schema's statement history and the general and slow query logs can show them; grant PROCESS only "
    "to people who may hold the key and keep those logs off or private. This check does not change logging"
)
PHI_CLEANS_NO_TEXT = "PHI mode withholds text and JSON columns, so clean_free_text has nothing to clean"
PHI_CLEANS_TEXT_ITSELF = "PHI mode cleans text itself, so clean_free_text has nothing to clean"
PHI_SERVES_NO_PARTS = (
    "PHI mode serves no part, so parts: is not used: its years and 3-digit ZIPs already come back in place of "
    "their columns, and its emails as made-up stand-ins"
)


def _config_from_env() -> str | None:
    """The config path from PSEUDOGATE_CONFIG, so an MCP client can keep it in a plain setting."""
    return os.environ.get(CONFIG_ENV, "").strip() or None


def _add_source_options(parser: argparse.ArgumentParser) -> None:
    # Not required: without one, the database comes from PSEUDOGATE_SOURCE.
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--sqlite", metavar="PATH", help="SQLite database file (opened read-only)")
    source.add_argument("--duckdb", metavar="PATH", help="DuckDB database file (opened read-only)")
    source.add_argument(
        "--postgres",
        metavar="DSN",
        help="Postgres connection string; set the password in PGPASSWORD where pseudogate starts (for MCP, its "
        "user-level entry), not in the DSN or ~/.pgpass",
    )
    source.add_argument(
        "--mysql",
        metavar="URL",
        help="MySQL or MariaDB URL, mysql://USER@HOST:PORT/DATABASE or mariadb://...; set the password in MYSQL_PWD "
        "where pseudogate starts (for MCP, its user-level entry), not in the URL or ~/.my.cnf",
    )
    source.add_argument(
        "--bigquery",
        metavar="PROJECT",
        help="BigQuery project; signs in with the key file GOOGLE_APPLICATION_CREDENTIALS names, "
        "else with gcloud's application-default credentials",
    )
    source.add_argument(
        "--demo",
        nargs="?",
        const="shop",
        choices=["shop", "clinic"],
        help="serve a built-in demo of made-up people on DuckDB: the shop (default), or the clinic, served in PHI mode",
    )
    parser.add_argument(
        "--connection",
        metavar="NAME",
        help="read the token key and the database password saved for this connection with `pseudogate secret set` "
        f"from the system's secret store (default: the name {connection.CONNECTION_ENV} gives, if set); "
        f"{KEY_ENV}, PGPASSWORD, MYSQL_PWD or a password in the address still win when set",
    )
    parser.add_argument(
        "--config",
        metavar="FILE",
        default=_config_from_env(),
        help=f"pseudogate.yaml with personal columns, schemas and limits (default: the file {CONFIG_ENV} names, if set)",
    )
    parser.add_argument("--dbt-manifest", metavar="FILE", help="dbt manifest.json for column labels and descriptions")
    parser.add_argument("--schema", action="append", default=[], metavar="NAME", help="schema or dataset to serve; repeat for more")
    parser.add_argument("--max-rows", type=int, metavar="N", help=f"row cap per result (default {DEFAULT_MAX_ROWS})")
    parser.add_argument("--max-bytes", type=int, metavar="N", help="BigQuery bytes a query may scan (default 1000000000)")
    parser.add_argument(
        "--query-timeout",
        type=float,
        metavar="SECONDS",
        help=f"stop a query that runs longer than this (default {DEFAULT_QUERY_TIMEOUT:g})",
    )


def _add_gateway_options(parser: argparse.ArgumentParser) -> None:
    _add_source_options(parser)
    parser.add_argument(
        "--clean-free-text",
        action="store_true",
        help="tokenize personal data and secrets in returned text, including JSON; recognizes birth dates and IDs "
        "with explicit cues (needs the presidio extra; separate from startup value detection)",
    )
    parser.add_argument(
        "--phi",
        action="store_true",
        help="PHI mode: give the columns it classifies a change drawn from the Safe Harbor list, inside the database "
        "(identifiers it finds become made-up stand-ins, dates become years, ZIP codes 3 digits, places and pictures are removed, text and JSON are "
        "cleaned in this process with the phi extra and withheld without it); "
        "the same as phi: safe_harbor in the config file",
    )
    parser.add_argument(
        "--rescan",
        action="store_true",
        help="check column values again instead of reading pseudogate.detected.yaml",
    )
    parser.add_argument(
        "--detected-file",
        metavar="FILE",
        help=f"where to keep the columns found by value (default {SAVED_FILE} beside the config file, else in the current folder, else in the user cache folder)",
    )
    parser.add_argument(
        "--audit-log",
        metavar="FILE",
        help="append one JSON line per query to FILE: who asked, the SQL, the columns read and the row count, never a value",
    )


def parse_args(argv: list[str] | None, *, check: bool = False) -> argparse.Namespace:
    if check:
        parser = argparse.ArgumentParser(
            prog="pseudogate check",
            description="Run pseudogate's startup with the server's options and environment, without serving, and "
            "print one line per fact: the database, the tables served, each column that becomes a token and how it "
            "was labelled or detected, whether the token key is set, a client settings or .env file in the agent's "
            "folder that sets the key, the secrets saved for --connection in the system's secret store, a client's "
            "user-level file that holds the token key or a database password in plain text, the Postgres "
            "parameter-log, MySQL statement-text or BigQuery job-metadata limit, missing extras, and "
            "credentials an agent could read. It never prints a value, a password or the key, and it does not move a "
            "secret or change logging. Exit code 0 means ready, 1 a problem, 2 a usage error.",
        )
    else:
        parser = argparse.ArgumentParser(
            prog="pseudogate",
            description="MCP server that gives AI agents read-only SQL access with personal data "
            "returned as stable tokens computed in the database. "
            f"Without a database option it reads {SOURCE_ENV}: {SOURCE_FORMS}. "
            "Run `pseudogate agent --help` for terminal JSON queries. "
            "Run `pseudogate setup --help` for the local status page, `pseudogate check --help` to check in the terminal, "
            "`pseudogate install --help` to write a user-level client entry, "
            "`pseudogate serve-http --help` to serve it over HTTP with sign-in, "
            "`pseudogate serve-pg --help` to serve the same queries to Postgres clients, "
            "`pseudogate suggest --help` for the label suggestion command, "
            "`pseudogate flow --help` for the dbt check, "
            "`pseudogate reveal --help` to see the value behind a token in your own terminal, "
            "`pseudogate token --help` to get the token for a value you know, in your own terminal, "
            "`pseudogate secret --help` to keep a token key or database password in the system's secret store "
            "and `pseudogate check-env --help` for the credential check.",
        )
    _add_gateway_options(parser)
    if check:
        parser.add_argument("--json", action="store_true", help="print the lines as JSON")
    parser.add_argument("--version", action="version", version=f"pseudogate {__version__}")
    return parser.parse_args(argv)


def parse_setup_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="pseudogate setup",
        description="Open a read-only status page in your browser, on this computer only.",
    )
    _add_gateway_options(parser)
    parser.add_argument("--no-browser", action="store_true", help="do not open the browser automatically")
    return parser.parse_args(argv)


def parse_serve_pg_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="pseudogate serve-pg",
        description="Serve the same read-only, tokenized queries to any Postgres client (psql, psycopg, "
        "JDBC, a BI tool): give the client this address instead of the database's. Clients sign in with "
        f"SCRAM-SHA-256 and the password in {PASSWORD_ENV} (at least {MIN_PASSWORD_CHARS} characters), "
        "under any user name. In PHI mode, catalog queries list only the columns PHI mode serves, "
        "typed as they come back.",
    )
    _add_gateway_options(parser)
    parser.add_argument(
        "--host", default=DEFAULT_HOST, metavar="ADDRESS",
        help=f"address to listen on (default {DEFAULT_HOST}, this computer only)",
    )
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, metavar="N", help=f"port to listen on (default {DEFAULT_PORT})")
    parser.add_argument("--tls-cert", metavar="FILE", help="TLS certificate (PEM); with --tls-key, clients must connect with TLS")
    parser.add_argument("--tls-key", metavar="FILE", help="private key of the TLS certificate (PEM)")
    return parser.parse_args(argv)


def parse_serve_http_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="pseudogate serve-http",
        description="Serve the same read-only tools over MCP Streamable HTTP at /mcp, for clients that reach "
        "a server by URL, such as claude.ai custom connectors and ChatGPT developer mode. Every request needs "
        "an access token from your own identity provider; there is no API key and no unauthenticated mode. "
        "It listens without TLS, on 127.0.0.1 unless told otherwise: put a reverse proxy that terminates TLS "
        "in front of it.",
    )
    _add_gateway_options(parser)
    parser.add_argument(
        "--issuer", required=True, metavar="URL",
        help="your identity provider's issuer URL, exactly as its discovery document gives it",
    )
    parser.add_argument(
        "--public-url", required=True, metavar="URL",
        help="the address people enter in their MCP client, ending in /mcp, such as https://pseudogate.example.com/mcp",
    )
    parser.add_argument(
        "--audience", metavar="VALUE",
        help="the audience (aud) an access token must name (default: the public URL)",
    )
    parser.add_argument(
        "--scope", action="append", default=[], metavar="NAME",
        help="a scope every access token must carry; repeat for more",
    )
    parser.add_argument("--host", default="127.0.0.1", metavar="ADDRESS", help="address to listen on (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, metavar="N", help="port to listen on (default 8000)")
    return parser.parse_args(argv)


def parse_suggest_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="pseudogate suggest",
        description="Propose personal-column labels from column names and, with the presidio extra, from a few "
        "sample rows, and print them as pseudogate.yaml. Rows are read into memory only; "
        "no value is printed, logged or saved.",
    )
    _add_source_options(parser)
    parser.add_argument(
        "--rows", type=int, default=DEFAULT_SAMPLE_ROWS, metavar="N",
        help=f"rows to sample from each table (default {DEFAULT_SAMPLE_ROWS})",
    )
    return parser.parse_args(argv)


def parse_flow_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="pseudogate flow",
        description="Follow personal columns through a dbt project and fail when one reaches an AI-facing "
        "table unmasked. Needs a manifest.json from `dbt compile`. Exit code 1 means a column was found.",
    )
    parser.add_argument("--manifest", default="target/manifest.json", metavar="FILE", help="dbt manifest.json (default target/manifest.json)")
    parser.add_argument("--base-manifest", metavar="FILE", help="manifest of the base branch: report only columns that are new compared with it")
    parser.add_argument(
        "--config",
        metavar="FILE",
        default=_config_from_env(),
        help=f"pseudogate.yaml whose personal entries label columns as well as dbt meta (default: the file {CONFIG_ENV} names, if set)",
    )
    parser.add_argument("--ai-tag", action="append", default=[], metavar="TAG", help="tag marking an AI-facing model or exposure; repeat for more (default ai)")
    parser.add_argument("--mask-function", action="append", default=[], metavar="NAME", help="extra function that masks its input, such as a project macro's SQL function")
    parser.add_argument("--path-prefix", default="", metavar="DIR", help="folder of the dbt project inside the repository, put before file paths in reports")
    parser.add_argument("--strict", action="store_true", help="also fail when a model could not be followed")
    parser.add_argument("--what-if", metavar="MODEL_ID", help="read one model's proposed SQL from stdin and print a JSON preview without writing files")
    parser.add_argument("--sarif", metavar="FILE", help="write the findings as SARIF 2.1.0")
    parser.add_argument("--comment", metavar="FILE", help="write the findings as a pull request comment in markdown")
    parser.add_argument(
        "--graph",
        metavar="FILE",
        help="write every node, edge and personal column of --manifest as JSON, masked or not, with the nodes that could not be followed",
    )
    args = parser.parse_args(argv)
    if args.what_if is not None:
        for flag in ("base-manifest", "path-prefix", "strict", "sarif", "comment", "graph"):
            if getattr(args, flag.replace("-", "_")):
                parser.error(f"--what-if cannot be combined with --{flag}")
    return args


def parse_reveal_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="pseudogate reveal",
        usage="pseudogate reveal TOKEN [TOKEN ...] [the server's options]",
        description="Print the value behind each token, for a person in their own terminal. Give it the server's "
        f"database option, config and {KEY_ENV}, or the server's --connection when it reads its key from the "
        "system's secret store. For each token it searches the columns of the token's kind, "
        "with each value's token computed in the database, and prints TOKEN = value (schema.table.column), or that "
        "no column holds it. It refuses unless its input and output are a terminal, so an agent's shell tool cannot "
        f"run it, and it refuses in PHI mode and when there is no key: {KEY_ENV} is not set and none is saved for "
        "--connection. It keeps max_bytes and query_timeout, "
        "and writes one audit line per lookup with the token, never the value. Options that change only what the "
        "server serves, such as --rescan, have no effect. Exit code 0 means every token was found, 1 that one was "
        "not, 2 a refusal or an error.",
    )
    parser.add_argument("tokens", nargs="+", metavar="TOKEN", help="a token such as EMAIL_0123456789abcdef")
    _add_gateway_options(parser)
    # --demo takes an optional demo name, so argparse would read a token written right after it
    # as that name and stop with "invalid choice".
    normalized = []
    for i, arg in enumerate(argv):
        normalized.append(arg)
        if arg == "--demo" and i + 1 < len(argv) and TOKEN_PATTERN.match(argv[i + 1]):
            normalized.append("shop")
    return parser.parse_intermixed_args(normalized)


def parse_token_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="pseudogate token",
        usage="pseudogate token KIND [VALUE ...] [the server's options]",
        description="Print the token each value has under the server's key, for a person in their own terminal, "
        "such as the token of a customer's email from a support ticket. It is the token a query returns for that "
        "stored value, so a query can filter on it: WHERE email = 'EMAIL_...'. A match must be spelled the same as "
        "the stored value, as the database writes it as text: Kenji.Bauer@example.com and kenji.bauer@example.com "
        "get different tokens, and a date is written 1983-08-11. Give the values after KIND, or give none and type "
        f"them at the prompt, so they stay out of your shell history. Give it {KEY_ENV}, or the server's "
        "--connection when it reads its key from the system's secret store, and the server's config or PHI option. It refuses unless its input and output are a terminal, so an agent's shell tool cannot run "
        f"it, and it refuses in PHI mode and when there is no key: {KEY_ENV} is not set and none is saved for "
        "--connection. It never prints the key and opens no "
        "database, so other options have no effect. With an audit log set, it writes one line naming the kind and "
        "how many values, never a value. Exit code 0 means it printed every token, 2 a refusal or an error.",
    )
    parser.add_argument("kind", metavar="KIND", help="the token's kind as tokens name it, such as EMAIL or PERSON")
    parser.add_argument("values", nargs="*", metavar="VALUE", help="a value, such as kenji.bauer@example.com")
    _add_gateway_options(parser)
    # --demo takes an optional demo name, so argparse would read a value written right after it
    # as that name and stop with "invalid choice".
    normalized = []
    for i, arg in enumerate(argv):
        normalized.append(arg)
        following = argv[i + 1] if i + 1 < len(argv) else "-"
        if arg == "--demo" and following not in ("shop", "clinic") and not following.startswith("-"):
            normalized.append("shop")
    return parser.parse_intermixed_args(normalized)


def parse_check_env_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="pseudogate check-env",
        description="Look for the database credentials pseudogate uses where an agent can read them: this "
        "shell's environment, .env files in the folder, ~/.pgpass, ~/.my.cnf, ~/.mylogin.cnf, Google's credentials "
        "files and, for DuckDB, the database file itself. Run it in the shell and folder the agent works in. Without "
        "a database option, every "
        "database credential found counts. Prints where each one is, never its value. Exit code 1 means one was found.",
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--sqlite", metavar="PATH", help="SQLite database file (opened read-only)")
    source.add_argument("--duckdb", metavar="PATH", help="the DuckDB file pseudogate serves")
    source.add_argument("--postgres", metavar="DSN", help="the connection string pseudogate uses")
    source.add_argument("--mysql", metavar="URL", help="the MySQL or MariaDB URL pseudogate uses")
    source.add_argument("--bigquery", metavar="PROJECT", help="the BigQuery project pseudogate serves")
    parser.add_argument("--folder", default=".", metavar="DIR", help="the agent's working folder (default: the current folder)")
    return parser.parse_args(argv)


def _source(args: argparse.Namespace) -> tuple[str | None, str | None]:
    for name in ("duckdb", "sqlite", "postgres", "mysql", "bigquery"):
        # An empty --postgres connects with libpq's variables alone.
        if getattr(args, name, None) is not None:
            return name, getattr(args, name)
    return None, None


def apply_source(args: argparse.Namespace, environ) -> Source | None:
    """Set ``args.source``, and the option it stands for, from the options or else PSEUDOGATE_SOURCE,
    and ``args.connection`` from --connection or else PSEUDOGATE_CONNECTION.

    Raises ValueError when PSEUDOGATE_SOURCE is set but unreadable, and connection.ConnectionNameError,
    a ValueError, when the connection's name is not one.
    """
    args.connection = connection.name(getattr(args, "connection", None), environ)
    source = from_args(args, environ)
    args.source = source
    if source is not None and source.origin == SOURCE_ENV:
        if source.kind == "demo":
            args.demo = source.target
        else:
            setattr(args, source.kind, source.target)
    elif source is not None and environ.get(SOURCE_ENV, "").strip():
        logger.info("%s is set but %s names the database, so it is ignored", SOURCE_ENV, source.origin)
    return source


def startup_failure(error: BaseException, source: Source, args: argparse.Namespace, environ=os.environ) -> str | None:
    """The one line to print for an error found while opening the source, or None for an unexpected one."""
    if isinstance(error, MissingExtra):
        return str(error.needing(_extras_in_use(args)))
    name = getattr(args, "connection", None)
    if isinstance(error, keystore.StoreError):
        message = connection.unreadable(name, error)
    elif isinstance(error, (UnsafeRoleError, TLSConfigError, ListenError, ConfigReadError, ConfigSyntaxError, DetectionError, ValidationError, AuditOpenError)):
        message = error.diagnostic()
    elif isinstance(error, PostgresLimitsError):
        message = str(error)
    elif isinstance(error, connection.InvalidStoredKey):
        message = (
            f"the token-key saved for connection {name} is shorter than 16 bytes; save another with "
            f"{connection.save_step(name, keystore.TOKEN_KEY)}"
        )
    else:
        message = explain(error, source, environ, name)
    if message is None and isinstance(error, Exception):
        message = "pseudogate could not start; check the database connection and configuration settings"
    return None if message is None else redact_diagnostic(message, source, environ, getattr(args, "database_password", None), name)


def store_can_fix(error: BaseException, source: Source, args: argparse.Namespace, environ=os.environ) -> bool:
    """Whether the person can fix this failure to start in the system's store while the server runs:
    the store refused a read, as a locked keychain does, or the database refused a missing or wrong
    password that pseudogate looked for in the store. A missing store, or a refused password from
    the address or a variable, needs a change to the server's settings and a restart."""
    name = getattr(args, "connection", None)
    if name is None:
        return False
    if isinstance(error, keystore.ReadRefused):
        return True
    return sign_in_refused(error) and connection.store_password_used(source.kind, source.target, environ, name)


def _extras_in_use(args: argparse.Namespace) -> set[str]:
    """The extras this command uses: its database's, and presidio when it is asked for or installed,
    except in PHI mode, which uses the phi extra when it is installed and never the presidio one.

    A missing extra's fix names them all; naming one alone would drop another, such as
    presidio for a server that checks values without being asked to.
    """
    extras = {kind for kind in ("postgres", "mysql", "bigquery") if getattr(args, kind, None) is not None}
    readable = _readable_settings(args)
    if _phi_mode(args, readable):
        from . import phitext

        return extras | {"phi"} if phitext.available() else extras
    settings = readable or Settings()
    asked = getattr(args, "clean_free_text", False) or settings.clean_free_text or settings.detect == "values"
    if asked or importlib.util.find_spec("presidio_analyzer") is not None:
        extras.add("presidio")
    return extras


def _phi_fix(args: argparse.Namespace) -> str:
    """The one fix for a missing phi extra: it names the source's extra too, so following it drops nothing."""
    return install_fix({"phi", *_extras_in_use(args)})


def _phi_mode(args: argparse.Namespace, settings: Settings | None) -> bool:
    return bool(getattr(args, "phi", False) or (settings is not None and settings.phi))


def _readable_settings(args: argparse.Namespace) -> Settings | None:
    """The config's settings, or None when the config cannot be read."""
    try:
        return load_settings(getattr(args, "config", None))
    except (ValueError, OSError):
        return None


def run_check_env(args: argparse.Namespace) -> tuple[str, int]:
    """The check-env report and its exit code (1 when a credential was found)."""
    folder = Path(args.folder)
    if not folder.is_dir():
        raise ValueError(f"--folder {args.folder} is not a folder")
    source, target = _source(args)
    found = credentials.check(source, target, os.environ, folder, Path.home(), agent_shell=True)
    return credentials.report(found, folder.resolve(), source), int(bool(found))


def run_check(
    args: argparse.Namespace, environ, folder: Path, home: Path, *, demo_folder: Path | None = None,
) -> Report:
    """What the server would do with these options and this environment, as report lines.

    It runs the server's own startup steps, so a failure here is the one the server would
    print, and it serves nothing. Value detection runs as at startup, but the saved file is
    only read, never written.
    """
    report = Report()
    try:
        source = apply_source(args, environ)
    except connection.ConnectionNameError as error:
        report.add("problem", "secrets", str(error))
        args.connection = None
        source = None
    except ValueError as error:
        report.add("problem", "source", str(error))
        source = None
    else:
        if source is None:
            report.add(
                "problem", "source",
                f"no database is set; set {SOURCE_ENV} in this server's settings to {SOURCE_FORMS}, or pass {SOURCE_OPTIONS}",
            )
        else:
            report.add("ok", "source", describe(source, environ), backend=source.kind, origin=source.origin)

    settings = backend = catalog = None
    if source is not None:
        report.password_in_settings = _check_password_presence(source, environ)
        try:
            settings, backend, catalog = _prepare(args, environ=environ, demo_folder=demo_folder)
            if source.kind == "postgres":
                pooler = "pooler detected" if backend.pooler else "no pooler detected"
                report.add("ok", "pooler", f"Postgres {pooler}; read-only and statement timeout are set per transaction.",
                           detected=backend.pooler)
            elif source.kind == "mysql":
                # A mysql:// URL reaches MariaDB too, so the source line names what answered.
                report.lines[0].text = describe(source, environ, backend.product)
        except Exception as error:
            message = startup_failure(error, source, args, environ)
            if message is None:
                raise
            if isinstance(error, MissingExtra):
                report.add("problem", "extras", message, missing=error.extra)
            elif isinstance(error, keystore.StoreError):
                report.add("problem", "secrets", message, fix=_store_read_fix(error))
            elif isinstance(error, (PostgresLimitsError, RuntimeError)) or explain(error, source, environ) is not None:
                report.add("problem", "database", message)
            else:
                report.add("problem", "config", message)
    try:
        readable = settings if settings is not None else _readable_settings(args)
        if catalog is not None:
            _check_tables(report, args, settings, backend, catalog)
        else:
            # No database means no settings from _prepare, but the config still says whether
            # the server would stop without presidio.
            if _phi_mode(args, readable):
                _check_phi_extra(report, args)
            else:
                _check_value_extras(report, args, readable, args.clean_free_text or bool(readable and readable.clean_free_text))
        phi_mode = _phi_mode(args, readable)
        if phi_mode:
            report.add("ok", "key", f"PHI mode draws a key of its own for each run, so {KEY_ENV} is not used",
                       set=bool(environ.get(KEY_ENV)))
        else:
            _check_key(report, args, source, environ)
        plain = credentials.plain_client_secrets(home)
        named_key_paths = {found.path for found in plain if found.variable == KEY_ENV}
        for finding in credentials.key_exposure(folder, home):
            if finding.path not in named_key_paths:
                report.add("warn", "key", f"{finding.where}: {finding.what}", where=finding.where)
        _check_secrets(report, args, source, environ, phi_mode, plain)
        # The pads are bind parameters on Postgres and BigQuery, and statement text on MySQL,
        # even when PHI mode draws its own key, so the limit is named for the database in use.
        # The check does not read or change that database's logging.
        if source is not None and source.kind == "postgres":
            report.add("warn", "logging", POSTGRES_PAD_LIMIT, limit="postgres-parameter-log")
        elif source is not None and source.kind == "mysql":
            report.add("warn", "logging", MYSQL_PAD_LIMIT, limit="mysql-statement-text")
        elif source is not None and source.kind == "bigquery":
            report.add("warn", "logging", BIGQUERY_PAD_LIMIT, limit="bigquery-job-metadata",
                       fix="Limit who can read the project’s jobs to people who may hold the key.")
        if settings is not None:
            _check_audit(report, args, settings)
        if source is not None:
            _check_credentials(report, args, source, environ, folder, home)
    finally:
        if backend is not None:
            backend.close()
    return report


def _check_password_presence(source: Source, environ) -> bool | None:
    variable = connection.PASSWORD_ENV.get(source.kind)
    if variable is None:
        return None
    if environ.get(variable):
        return True
    if source.kind == "postgres":
        if not source.target:
            return False
        params = credentials.parse_conninfo(source.target)
    else:
        try:
            params = credentials.parse_mysql_url(source.target)
        except ValueError:
            return None
    return None if params is None else bool(params.get("password"))


def _global_clean_state(type_name: str, dialect: str) -> str:
    """How the result cleaner treats this declared type, without assuming a shape for mixed cells."""
    def state(data_type: exp.DataType) -> str:
        kind = data_type.this
        if kind in exp.DataType.TEXT_TYPES or kind in (exp.DType.ENUM, exp.DType.JSON, exp.DType.JSONB):
            return "text"
        if kind in exp.DataType.NUMERIC_TYPES or kind in exp.DataType.TEMPORAL_TYPES or kind in (
            exp.DType.BOOLEAN, exp.DType.BINARY, exp.DType.VARBINARY, exp.DType.UUID, exp.DType.INTERVAL,
        ):
            return "raw"
        if kind in (exp.DType.ARRAY, exp.DType.STRUCT, exp.DType.MAP):
            children = [part.kind if isinstance(part, exp.ColumnDef) else part for part in data_type.expressions]
            if children and all(isinstance(child, exp.DataType) for child in children):
                states = {state(child) for child in children}
                if states == {"raw"}:
                    return "raw"
                if kind == exp.DType.ARRAY and states == {"text"}:
                    return "text"
        return "mixed"

    try:
        return state(exp.DataType.build(type_name, dialect=dialect))
    except (SqlglotError, ValueError):
        return "mixed"


def _check_tables(report: Report, args, settings: Settings, backend, catalog: Catalog) -> None:
    names = [t.display_name for t in catalog.tables]
    report.add("ok" if names else "problem", "tables",
               tables_text(names, catalog.search_schemas) if names else
               f"none served from {', '.join(catalog.search_schemas) or 'the default schema'}; check --schema or schemas "
               "in the config, and that pseudogate's role can read the tables",
               tables=names)
    wanted = args.clean_free_text or settings.clean_free_text
    if _phi_mode(args, settings):
        _check_phi(report, args, settings, backend, catalog, wanted)
        return
    detector = _check_value_extras(report, args, settings, wanted)
    if detector is not None and settings.detect not in ("off", "names"):
        _check_scan(report, args, settings, backend, catalog, detector)
    for table in catalog.tables:
        for column in table.columns:
            name = f"{table.display_name}.{column.name}"
            how = column.labelled or column.detected
            if column.hidden:
                state = "hidden"
                report.add("ok", "hidden", f"{name} is hidden by its name; the owner hid it",
                           column=name, how=column.hidden)
            elif column.kind:
                state = "token"
                report.add("ok", "token", f"{name} becomes {column.kind} tokens, {HOW.get(how, how)}",
                           column=name, kind=column.kind, how=how)
            elif how == JSON_KEYS:
                state = "text"
                report.add("ok", "text", f"{name}: values matching JSON key rules or text patterns become tokens",
                           column=name, how=how)
            elif column.clean_text:
                state = "text"
                if detector is not None and not finds_names(detector):
                    report.add("ok", "text", f"{name}: {PATTERN_FINDS} inside the text become tokens, {HOW['values']}; "
                               "names inside it come back as stored, as they are found only with the presidio extra",
                               column=name, how=how)
                else:
                    report.add("ok", "text", f"{name}: personal data inside the text becomes tokens, {HOW['values']}",
                               column=name, how=how)
            else:
                state = _global_clean_state(column.type, catalog.dialect) if wanted and detector is not None else "raw"
                report.add("ok", "raw", f"{name} comes back as stored", column=name)
            if table.display_name not in report.closed_tables:
                report.column_counts[state] += 1
    for table in catalog.tables:
        for column in table.parts:
            name = f"{table.display_name}.{column.part_name}"
            small = (
                f"; a domain that fewer than {column.part_min_rows} different addresses share comes back as {parts.OTHER}"
                if column.part == parts.DOMAIN
                else ""
            )
            report.add("ok", "part", f"{name} serves the {parts.HOLDS[column.part]} of {column.name}, worked out in the "
                       f"database, to a query that names it; SELECT * leaves it out{small}",
                       column=name, part=column.part, part_of=column.name)
    for problem in parts.problems(catalog.tables, parts.rules_from_config(settings.parts)):
        report.add("warn", "part", problem,
                   fix="Choose a served column of the expected type with no part-name conflict, or remove the unused parts: entry.")
    if wanted and detector is not None:
        report.add("ok", "text", "personal data inside every text cell becomes tokens (free-text cleaning is on)")
    if not any(c.kind or c.clean_text for t in catalog.tables for c in t.columns):
        report.add("warn", "token", NO_PERSONAL_WARNING)


def _check_scan(
    report: Report, args, settings: Settings, backend, catalog: Catalog, detector, on_kind=None, numbers: bool = False
) -> None:
    """Run value detection as at startup, reading the saved file but never writing it."""
    saved = _detected_path(args)
    try:
        scan = ValueScan(
            backend,
            catalog,
            detector,
            _public_labels(settings),
            saved,
            rescan=args.rescan,
            save=False,
            on_kind=on_kind,
            numbers=numbers,
        )
    except (ValueError, OSError) as error:
        report.add("problem", "detected", str(error), path=str(saved),
                   fix="Check the detected-column file or point --detected-file to a readable file.")
        return
    scan.start()
    scan.join()
    report.closed_tables = scan.waiting()
    for name in sorted(report.closed_tables):
        report.add("warn", "tables", f"{name} could not be checked for personal data, so the server closes it", table=name,
                   fix="Check the pseudogate log for the scan failure, address it, and rerun with --rescan.")
    for name in sorted(scan.unreadable):
        if numbers:
            report.add("warn", "phi", phi.unread_warning(name), table=name)
        else:
            report.add("warn", "tables", f"{name}'s rows could not be read, so it is served on column names alone", table=name,
                       fix="Check the table or view and its query timeout, then retry with --rescan or label its personal columns explicitly.")
    for name in scan.measures:
        report.add("warn", "phi", phi.measure_warning(name), column=name,
                   fix="If this measure should not identify an individual, serve a rounded or aggregated version instead.")
    for finding in scan.singling:
        where = {"column": finding.column} if finding.column else {"tables": list(finding.tables)}
        fix = ("Remove the column from public: if it should not identify an individual." if finding.column else
               "Keep small groups out of the schema the agent can read, or serve an aggregated view instead.")
        report.add("warn", "phi", finding.text, fix=fix, **where)


def _check_phi_extra(report: Report, args) -> bool:
    """Add the line about the phi extra; return whether PHI mode would clean text and JSON."""
    from . import phitext

    if phitext.available():
        report.add("ok", "extras", "the phi extra is installed, so PHI mode cleans text and JSON in this process")
        return True
    report.add(
        "warn",
        "extras",
        f"PHI mode withholds text and JSON columns without the phi extra; to clean them, {_phi_fix(args)}",
        missing="phi",
    )
    return False


def _check_phi(report: Report, args, settings: Settings, backend, catalog: Catalog, wanted: bool) -> None:
    """One line per column PHI mode changes or passes as public, decided as at startup."""
    clean_text = _check_phi_extra(report, args)
    if wanted:
        report.add("warn", "text", PHI_CLEANS_TEXT_ITSELF if clean_text else PHI_CLEANS_NO_TEXT,
                   fix="Leave out --clean-free-text or clean_free_text for a PHI-only configuration.")
    if settings.parts:
        report.add("warn", "part", PHI_SERVES_NO_PARTS,
                   fix="Remove parts: from a PHI-only configuration; PHI mode sets its own transformations.")
    report.add("ok", "phi", phi.NOTICE_CLEAN if clean_text else phi.notice(_phi_fix(args)))
    backend.load_keys(catalog)
    phi.classify(catalog.tables, _public_labels(settings), clean_text=clean_text, fix=_phi_fix(args))
    detector = None
    if clean_text:
        # Loaded as at startup, where a model that cannot load stops the server.
        from . import phitext

        try:
            finder = phitext.load_finder()
        except RuntimeError as error:
            report.add("problem", "extras", str(error), missing="phi",
                       browser_text="The PHI text finder could not load.",
                       fix="Check that the phi extra and its model are installed and that the model cache is readable. Then rerun setup.")
        else:
            if settings.detect not in ("off", "names"):
                detector = phitext.AsDetector(finder)
    _check_scan(report, args, settings, backend, catalog, detector, _apply_phi_detected, numbers=True)
    cutoff = phi.birth_cutoff()
    states = {phi.VALUE: "raw", phi.PUBLIC: "raw", phi.CLEAN: "text", phi.FAKE: "stand_in",
              **dict.fromkeys(phi.HIDDEN, "hidden")}
    for table in catalog.tables:
        for column in table.columns:
            name = f"{table.display_name}.{column.name}"
            if table.display_name not in report.closed_tables:
                report.column_counts[states.get(column.change, "reduced")] += 1
            if column.change == phi.PUBLIC:
                report.add("warn", "phi", f"{name} is listed under public:, so its values reach the agent unchanged; "
                           "make sure it holds no PHI", column=name, change=column.change)
            elif column.change != phi.VALUE:
                how = column.labelled or column.detected
                by = f", {HOW.get(how, how)}" if column.change == phi.FAKE and how else ""
                # A record number is a guess from sampled values, which the owner may need to correct.
                record = column.kind == phi.RECORD_NUMBER and how == "values" and phi.type_class(column.type) == "number"
                fix = "; list it under public: if it holds no identifier" if record else ""
                status = "warn" if record or column.why == phi.UNREAD_NUMBER else "ok"
                report.add(status, "phi", f"{name}: {phi.describe(column, cutoff)}{by}{fix}",
                           column=name, change=column.change, kind=column.kind, how=how)


def _apply_phi_detected(column, kind: str) -> None:
    """What the value scan found, as PHI mode applies it: a record number's stand-ins for a number
    column, and phitext.apply_detected for a cleaned text column."""
    from . import phitext

    if not phi.apply_record_number(column, kind):
        phitext.apply_detected(column, kind)


def _check_value_extras(report: Report, args: argparse.Namespace, settings: Settings | None, wanted: bool):
    """Add the line about Presidio and its spaCy model; return a detector when the server would use one."""
    detect = settings.detect if settings is not None else None
    if detect in ("off", "names") and not wanted:
        report.add("ok", "extras", f"value detection is {detect} in the config, so presidio is not needed")
        return None
    try:
        detector = Detector()
    except RuntimeError as error:
        if isinstance(error, MissingExtra):
            error = error.needing(_extras_in_use(args))
        if wanted or detect == "values":
            report.add("problem", "extras", str(error), missing="presidio")
            return None
        report.add("warn", "extras", _patterns_only(args), missing="presidio")
        return PatternDetector()
    report.add("ok", "extras", "presidio and its spaCy model are installed, so column values are checked too")
    return detector


def _patterns_only(args: argparse.Namespace) -> str:
    """What a server without the presidio extra checks text for, and the one line that adds names."""
    return (
        "text columns are checked for email addresses and phone numbers by fixed patterns, and names inside "
        f"text are found only with the presidio extra and the spaCy model {NLP_MODEL}; to find them, "
        + install_fix({"presidio", *_extras_in_use(args)})
    )


def _store_read_fix(error: keystore.StoreError) -> str | None:
    if isinstance(error, keystore.ReadRefused):
        return "Unlock the system secret store or allow pseudogate to read the entry, then run setup again."
    return None


def _check_key(report: Report, args, source: Source | None, environ) -> None:
    name = args.connection
    stored = getattr(args, "database_password", None)
    safe_name = redact_diagnostic(name, source, environ, stored) if name is not None else None
    try:
        _, generated = connection.token_key(environ, name)
    except ValueError as error:
        report.add("problem", "key", redact_diagnostic(str(error), source, environ, stored, name), set=True)
        return
    except keystore.StoreError as error:
        text = redact_diagnostic(connection.unreadable(name, error), source, environ, getattr(args, "database_password", None))
        if not any(line.item == "secrets" and line.text == text for line in report.lines):
            report.add("problem", "secrets", text, connection=safe_name, fix=_store_read_fix(error))
        return
    if generated and name is not None:
        text = (
            f"{KEY_ENV} is not set and connection {name} has no token-key saved, so tokens change each time the server "
            f"restarts; save a key with {connection.save_step(name, keystore.TOKEN_KEY)} in your own terminal"
        )
        report.add("warn", "key", redact_diagnostic(text, source, environ, stored, name), set=False)
    elif generated:
        report.add(
            "warn", "key",
            f"{KEY_ENV} is not set, so tokens change each time the server restarts; set it in this server's settings "
            "to a secret of at least 16 bytes, marked secret",
            set=False,
        )
    elif environ.get(KEY_ENV):
        report.add("ok", "key", f"{KEY_ENV} is set", set=True)
    else:
        report.add("ok", "key", f"the token key is the one saved for connection {safe_name}", set=True, origin="store")


def _check_secrets(
    report: Report, args, source: Source | None, environ, phi_mode: bool, plain: list[credentials.PlainSecret]
) -> None:
    """One line per item saved for the connection, and one per secret a client's user-level file
    holds in plain text for a pseudogate server. No line holds a secret."""
    name = args.connection
    if name is not None:
        safe_name = redact_diagnostic(name, source, environ, getattr(args, "database_password", None))
        try:
            store = keystore.store_name()
            saved = keystore.status(name)
        except keystore.StoreError as error:
            text = redact_diagnostic(connection.unreadable(name, error), source, environ, getattr(args, "database_password", None))
            # The startup checks already report failures to read items the server actually needs.
            if not any(line.item == "secrets" and line.text == text for line in report.lines):
                report.add("warn", "secrets", text, connection=safe_name, fix=_store_read_fix(error))
            saved = dict.fromkeys(keystore.ITEMS)
        report.saved_secrets = saved
        for item, is_set in saved.items():
            if is_set:
                text = f"{item} for connection {safe_name} is saved in {store}{_why_not_read(item, source, environ, phi_mode)}"
                report.add("ok", "secrets", text, connection=safe_name, secret=item)
    for found in plain:
        report.add(
            "warn", "secrets",
            f"{found.where} holds {found.variable} in plain text for the pseudogate server {found.server}, where any "
            "program that reads the file can read it. See Secret store in the pseudogate README before changing this entry. "
            "This check does not move it",
            where=found.where, server=found.server, variable=found.variable,
        )


def _why_not_read(item: str, source: Source | None, environ, phi_mode: bool) -> str:
    """Why a saved item is not read with these settings, or nothing when it is."""
    if item == keystore.TOKEN_KEY:
        if phi_mode:
            return ", but PHI mode draws a key of its own for each run, so it is not read"
        if environ.get(KEY_ENV):
            return f", but {KEY_ENV} is set and wins, so it is not read"
        return ""
    if source is None or source.kind not in connection.PASSWORD_ENV:
        return ", but this database takes no password, so it is not read"
    if connection.address_password(source.kind, source.target):
        return f", but the address in {source.origin} holds a password, which wins, so it is not read"
    variable = connection.PASSWORD_ENV[source.kind]
    if environ.get(variable):
        return f", but {variable} is set and wins, so it is not read"
    return ""


def _random_key_warning(name: str | None) -> str:
    if name is None:
        return f"{KEY_ENV} is not set; tokens stay the same only until this server restarts"
    return (
        f"{KEY_ENV} is not set and connection {name} has no token-key saved; tokens stay the same only until this "
        f"server restarts. To keep them, save a key with {connection.save_step(name, keystore.TOKEN_KEY)} in your own terminal"
    )


def _check_audit(report: Report, args, settings: Settings) -> None:
    path = Path(args.audit_log) if args.audit_log else settings.audit_log
    if not path:
        return
    folder = path.parent if str(path.parent) else Path(".")
    writable = os.access(path, os.W_OK) if path.exists() else folder.is_dir() and os.access(folder, os.W_OK)
    if writable:
        report.add("ok", "audit", f"one line per query goes to {path}", path=str(path))
    else:
        report.add("problem", "audit", f"cannot write the audit log {path}; give a path in a folder pseudogate can write", path=str(path))


def _check_credentials(report: Report, args, source: Source, environ, folder: Path, home: Path) -> None:
    kind, target = _source(args)
    if kind is None:  # the demo failed before its file was made; it has no credentials
        return
    if kind in ("duckdb", "sqlite") and not Path(target).exists():  # the database line says so; no agent can open a missing file
        return
    found = credentials.check(kind, target, environ, folder, home, agent_shell=False)
    for finding in found:
        report.add("problem", "credentials",
                   f"{finding.where}: {finding.what}; an agent that reads it can reach the database without pseudogate",
                   where=finding.where,
                   fix="Keep the database and its credentials outside the agent’s reach. See Credential check in the README.")
    if found:
        return
    if kind == "sqlite":
        report.add("ok", "credentials", "the SQLite file is outside this folder")
        return
    if kind == "duckdb":
        report.add("ok", "credentials", "the DuckDB file is outside this folder, so an agent working here does not find it")
        return
    if kind == "postgres":
        places = "environment variables pseudogate does not read itself, this folder's .env files or ~/.pgpass"
    elif kind == "mysql":
        places = "environment variables pseudogate does not read itself, this folder's .env files, ~/.my.cnf or ~/.mylogin.cnf"
    elif environ.get("GOOGLE_APPLICATION_CREDENTIALS"):
        places = "this folder's .env files, and the key file GOOGLE_APPLICATION_CREDENTIALS names is outside this folder"
    else:
        places = "this folder's .env files or gcloud's application-default credentials"
    report.add("ok", "credentials", f"none found in {places}; run pseudogate check-env in the agent's shell to check its environment too")


def _warn_about_credentials(args: argparse.Namespace) -> None:
    """Warn when the agent's working folder or environment holds the credentials pseudogate uses.

    An MCP client usually starts pseudogate in the agent's project folder, with its own
    environment, so pseudogate looks there.
    """
    source, target = _source(args)
    found = credentials.check(source, target, os.environ, Path.cwd(), Path.home(), agent_shell=False)
    for finding in found:
        logger.warning("%s: %s; an agent that reads it can reach the database without pseudogate", finding.where, finding.what)
    if found:
        logger.warning(
            "run `pseudogate check-env` with the same database option in the agent's shell to check its environment too"
        )


def run_flow(args: argparse.Namespace) -> tuple[str, int]:
    """The flow report and exit code, or an unsaved model's preview as JSON."""
    import json

    from . import flow, flow_report

    labels = labels_from_config(load_settings(args.config).personal)
    if args.what_if is not None:
        from .flow_preview import what_if

        preview = what_if(
            flow.read_manifest(args.manifest), args.what_if, sys.stdin.read(), labels=labels,
            ai_tags=tuple(args.ai_tag) or flow.DEFAULT_AI_TAGS,
            masking_functions=frozenset(args.mask_function),
        )
        return json.dumps(preview, indent=2), 0

    def check(path: str) -> flow.Result:
        manifest = flow.read_manifest(path)
        return flow.check(
            manifest,
            labels + read_dbt_manifest(path).labels,
            ai_tags=tuple(args.ai_tag) or flow.DEFAULT_AI_TAGS,
            masking_functions=frozenset(args.mask_function),
        )

    result = check(args.manifest)
    diff = bool(args.base_manifest)
    shown = flow.new_findings(result, check(args.base_manifest)) if diff else result.findings
    prefix = f"{args.path_prefix.strip('/')}/" if args.path_prefix else ""
    shown = [replace(f, file=prefix + f.file) for f in shown] if prefix else shown
    if args.graph:
        graph = flow.graph(result.lineage)
        for node in graph["nodes"]:
            node["file"] = prefix + node["file"]
        Path(args.graph).write_text(json.dumps(graph, indent=2) + "\n", encoding="utf-8")
    if args.sarif:
        Path(args.sarif).write_text(flow_report.sarif(shown), encoding="utf-8")
    if args.comment:
        Path(args.comment).write_text(flow_report.comment(result, shown, diff=diff), encoding="utf-8")
    failed = bool(shown) or (args.strict and bool(result.not_followed))
    return flow_report.text(result, shown, diff=diff), int(failed)


class _UnchangedStorePassword(Exception):
    """Carry the earlier, redacted refusal when the store still holds the same value."""


def _prepare(
    args: argparse.Namespace, *, demo_labels: bool = True, detect: bool = True, serve: bool = True,
    environ=os.environ, demo_folder: Path | None = None, settings: Settings | None = None,
    postgres_reconnect: bool = True,
) -> tuple[Settings, object, Catalog]:
    """Settings, an open backend and its catalog with every label applied.

    ``serve`` is False for ``suggest``, which reads rows only to propose labels and returns
    no value, so it may connect as any role. ``environ`` decides whether a password variable
    is set, so that the connection's saved password is not read.
    """
    if args.demo and args.duckdb is None:
        from .demo import DEMO_CONFIGS, build_demo_duckdb

        if demo_folder is None:
            demo_folder = Path(tempfile.mkdtemp(prefix="pseudogate-demo-"))
            atexit.register(shutil.rmtree, demo_folder, ignore_errors=True)
        args.duckdb = str(build_demo_duckdb(demo_folder / f"{args.demo}.duckdb", args.demo))
        if demo_labels:
            args.config = args.config or str(DEMO_CONFIGS[args.demo])

    if _source(args) == (None, None):
        raise ValueError(f"no database is set: pass {SOURCE_OPTIONS}, or set {SOURCE_ENV}")
    if settings is None:
        settings = load_settings(args.config)
    if args.max_rows is not None:
        settings.max_rows = positive_int(args.max_rows, "--max-rows")
    if args.max_bytes is not None:
        settings.max_bytes = positive_int(args.max_bytes, "--max-bytes")
    if args.query_timeout is not None:
        settings.query_timeout = query_seconds(args.query_timeout, "--query-timeout")
    schemas = args.schema or settings.schemas

    if getattr(args, "sqlite", None) is not None:
        from .sqlite_backend import SQLiteBackend

        backend = SQLiteBackend(args.sqlite, timeout=settings.query_timeout)
    elif args.duckdb is not None:
        from .backends import DuckDBBackend

        backend = DuckDBBackend(args.duckdb, timeout=settings.query_timeout)
    elif args.postgres is not None or args.mysql is not None:
        from .backends import MySQLBackend, PostgresBackend

        kind, target = ("postgres", args.postgres) if args.postgres is not None else ("mysql", args.mysql)
        # Use the same value for the retry decision, the driver and error redaction.
        args.database_password = None
        args.database_password = connection.database_password(kind, target, environ, getattr(args, "connection", None))
        refused = getattr(args, "refused_password", None)
        if refused is not None and args.database_password == refused[0]:
            raise _UnchangedStorePassword(refused[1])
        if kind == "postgres":
            backend = PostgresBackend(
                target, timeout=settings.query_timeout, password=args.database_password, reconnect=postgres_reconnect,
                agent_role=settings.postgres_agent_role,
            )
        else:
            backend = MySQLBackend(target, timeout=settings.query_timeout, password=args.database_password)
        if serve:
            try:
                backend.refuse_powerful_role()
            except BaseException:
                backend.close()
                raise
    else:
        from .backends import BigQueryBackend, BigQuerySettings

        backend = BigQueryBackend(
            BigQuerySettings(
                project=args.bigquery,
                datasets=settings.bigquery_datasets,
                location=settings.bigquery_location,
                max_bytes=settings.max_bytes,
                policy_tag_kinds=settings.bigquery_policy_tags,
                query_timeout=settings.query_timeout,
            )
        )

    try:
        catalog = backend.load_catalog(schemas)
        labels = labels_from_config(settings.personal)
        docs = None
        manifest = args.dbt_manifest or settings.dbt_manifest
        if manifest:
            docs = read_dbt_manifest(manifest)
            labels += docs.labels
        apply_labels(catalog.tables, labels, docs)
        phi_mode = _phi_mode(args, settings)
        # PHI mode serves no part: each of its columns already comes back as its own change.
        if settings.parts and not phi_mode:
            parts.apply_parts(catalog.tables, parts.rules_from_config(settings.parts), min_rows=settings.parts_min_rows)
        if detect:
            detect_columns(catalog.tables, _public_labels(settings), settings.detect, settings.strict, phi_mode=phi_mode)
    except BaseException:
        backend.close()
        raise
    return settings, backend, catalog


def _public_labels(settings: Settings) -> list:
    return labels_from_config({k: "PII" for k in settings.public}, "public")


def _value_detector(settings: Settings, wanted: bool):
    """A Presidio detector when it is needed or installed, else the fixed patterns, or None.

    ``detect: values`` needs Presidio and fails without it, and so does free-text cleaning;
    with no ``detect`` setting, values are checked with Presidio and its model when they are
    installed and with fixed patterns otherwise. ``detect: names`` and ``detect: off`` check none.
    """
    if settings.detect in ("off", "names") and not wanted:
        return None
    try:
        return Detector()
    except RuntimeError:
        if wanted or settings.detect == "values":
            raise
        return PatternDetector()


def build_gateway(
    args: argparse.Namespace, *, value_hints: bool = True, demo_folder: Path | None = None,
    settings: Settings | None = None, postgres_reconnect: bool = True,
) -> Gateway:
    """The gateway the arguments describe. ``value_hints`` False skips schema's value hints, for
    serve-pg, which has no schema tool; ``value_hints: false`` in the config skips them too.
    A caller that supplies a demo folder owns its cleanup after the database closes.
    The trusted editor can pass the same settings it checked for session admission."""
    settings, backend, catalog = _prepare(
        args, demo_folder=demo_folder, settings=settings, postgres_reconnect=postgres_reconnect,
    )
    with ExitStack() as startup:
        startup.callback(backend.close)
        value_hints = value_hints and settings.value_hints
        named = names_among(settings.search_words)
        if named:
            logger.warning(OWNER_NAMES_WARNING, ", ".join(named))
        if args.phi or settings.phi:
            # A fixed key would let a normal-mode token link a stand-in to the exact same value.
            gateway = _build_phi_gateway(
                args, settings, backend, catalog, TokenKey(secrets.token_bytes(32)),
                value_hints=value_hints, startup=startup,
            )
        else:
            gateway = _build_normal_gateway(args, settings, backend, catalog, value_hints=value_hints, startup=startup)
        startup.pop_all()
    return gateway


def _build_normal_gateway(
    args: argparse.Namespace, settings: Settings, backend, catalog: Catalog, *, value_hints: bool, startup: ExitStack,
) -> Gateway:
    # schema reports these keys. column.key is read only when PHI mode classifies columns,
    # which this path does not, so loading them does not change what a query returns.
    backend.load_keys(catalog)
    key, generated = connection.token_key(os.environ, args.connection)
    if generated:
        logger.warning("%s", _random_key_warning(args.connection))
    cleaner = column_cleaner = scan = None
    hints = ValueHints(backend, catalog) if value_hints else None
    wanted = args.clean_free_text or settings.clean_free_text
    detector = _value_detector(settings, wanted)
    if detector is not None:
        column_cleaner = Cleaner(key, detector)
        if wanted:
            cleaner = column_cleaner
        if not finds_names(detector):
            logger.info("%s", _patterns_only(args))
    _warn_about_credentials(args)
    audit = _open_audit(args, settings)
    if audit is not None:
        startup.callback(audit.close)
    if detector is not None and settings.detect != "off" and settings.detect != "names":
        saved = _detected_path(args)
        scan = ValueScan(backend, catalog, detector, _public_labels(settings), saved, rescan=args.rescan)
        # Hints are read once the scan has decided which columns are personal.
        scan.start(then=hints.run if hints else None)
        startup.callback(_stop_checks, scan, hints, drain_workers=True)
    personal = sum(len(t.personal) for t in catalog.tables)
    scan_pending = bool(scan and scan.waiting())
    log_detected(catalog.tables)
    parts.log_parts(catalog.tables, parts.rules_from_config(settings.parts))
    if not personal and not scan_pending and not any(c.clean_text for t in catalog.tables for c in t.columns):
        logger.warning(NO_PERSONAL_WARNING)
    logger.info(
        "serving %d tables with %d personal columns from %s%s",
        len(catalog.tables),
        personal,
        backend.dialect,
        ", cleaning free text" if cleaner else "",
    )
    if hints is not None and scan is None:
        hints.start()
        startup.callback(_stop_checks, None, hints, drain_workers=True)
    gateway = Gateway(
        backend,
        catalog,
        key,
        max_rows=settings.max_rows,
        allow_functions=settings.allow_functions,
        cleaner=cleaner,
        column_cleaner=column_cleaner,
        scan=scan,
        audit=audit,
        random_key=generated,
        connection=args.connection,
        hints=hints,
        search_words=settings.search_words,
        search_rows=settings.search_rows,
        search_columns=_search_columns(settings),
        strict=settings.strict,
        block_sensitive_output=settings.block_sensitive_output,
        clean_text_configured=wanted,
        detection=settings.detect,
        catalog_metadata=settings.catalog_metadata,
    )
    gateway.refresh = _refresh(gateway, args, settings)
    return gateway


def _refresh(
    gateway: Gateway, args: argparse.Namespace, settings: Settings, *, phi_clean_text: bool = False, phi_fix: str = phi.PHI_EXTRA
):
    """What reloads the gateway's catalog while the server runs, or None with refresh_minutes: 0.

    DuckDB has none: no other process can change a file pseudogate holds open. Its rules are
    the ones _prepare applied at startup.
    """
    if settings.refresh_minutes == 0 or gateway.backend.dialect in ("duckdb", "sqlite"):
        return None
    manifest = args.dbt_manifest or settings.dbt_manifest
    rules = Rules(
        schemas=args.schema or settings.schemas,
        labels=labels_from_config(settings.personal),
        public=_public_labels(settings),
        detect=settings.detect,
        strict=settings.strict,
        manifest=Path(manifest) if manifest else None,
        phi_clean_text=phi_clean_text,
        phi_fix=phi_fix,
        parts=parts.rules_from_config(settings.parts),
        parts_min_rows=settings.parts_min_rows,
    )
    return Refresh(gateway, rules, settings.refresh_minutes)


class AuditOpenError(OSError):
    """The requested audit log could not be opened."""

    def __init__(self, path: Path):
        self.path = path
        super().__init__(self.diagnostic())

    def diagnostic(self) -> str:
        return f"audit_log: could not open {self.path}; give a path in a folder pseudogate can write"


def _open_audit(args: argparse.Namespace, settings: Settings) -> AuditLog | None:
    audit_path = Path(args.audit_log) if args.audit_log else settings.audit_log
    if not audit_path:
        return None
    try:
        audit = AuditLog(audit_path)
    except OSError:
        raise AuditOpenError(audit_path) from None
    logger.info("writing one audit line per query to %s", audit_path)
    return audit


def _build_phi_gateway(
    args: argparse.Namespace, settings: Settings, backend, catalog: Catalog, key: TokenKey, *,
    value_hints: bool, startup: ExitStack,
) -> Gateway:
    """A gateway in PHI mode: columns it classifies get a change drawn from the Safe Harbor list (phi.py).

    ``key`` is drawn for this run alone: stand-ins are drawn anew each run, so keyed tokens never
    need to stay the same across restarts. Text and JSON are cleaned in this process when the
    phi extra is installed, and withheld otherwise.
    """
    from . import phitext

    clean_text = phitext.available()
    fix = _phi_fix(args)
    logger.warning(phi.NOTICE_CLEAN if clean_text else phi.notice(fix))
    if args.clean_free_text or settings.clean_free_text:
        logger.warning(PHI_CLEANS_TEXT_ITSELF if clean_text else PHI_CLEANS_NO_TEXT)
    if settings.parts:
        logger.warning(PHI_SERVES_NO_PARTS)
    backend.load_keys(catalog)
    phi.classify(catalog.tables, _public_labels(settings), clean_text=clean_text, fix=fix)
    phi.log_changes(catalog.tables)
    fakes = Fakes(key)
    tools = settings.phi_tool_names
    if settings.strict and tools is None:
        tools = frozenset()
    mode = phi.Mode(fakes, fix=fix, trace_labels=clean_text and tools is None)
    finder = phitext.load_finder() if clean_text else None
    cleaner = phitext.Cleaner(fakes, finder, cutoff=mode.cutoff, tool_names=tools) if finder else None
    hints = ValueHints(backend, catalog, phi=True) if value_hints else None
    _warn_about_credentials(args)
    audit = _open_audit(args, settings)
    if audit is not None:
        startup.callback(audit.close)
    # The scan always runs in PHI mode, for the number columns no rule names; it checks text
    # columns by value only with the phi extra's finder.
    detector = phitext.AsDetector(finder) if finder is not None and settings.detect not in ("off", "names") else None
    scan = ValueScan(
        backend,
        catalog,
        detector,
        _public_labels(settings),
        _detected_path(args),
        rescan=args.rescan,
        on_kind=_apply_phi_detected,
        numbers=True,
    )
    scan.start(then=hints.run if hints else None)
    startup.callback(_stop_checks, scan, hints, drain_workers=True)
    logger.info("serving %d tables in PHI mode from %s", len(catalog.tables), backend.dialect)
    gateway = Gateway(
        backend,
        catalog,
        key,
        max_rows=settings.max_rows,
        allow_functions=settings.allow_functions,
        audit=audit,
        phi=mode,
        phi_cleaner=cleaner,
        scan=scan,
        hints=hints,
        search_words=settings.search_words,
        search_rows=settings.search_rows,
        search_columns=_search_columns(settings),
        strict=settings.strict,
        block_sensitive_output=settings.block_sensitive_output,
        clean_text_configured=args.clean_free_text or settings.clean_free_text,
        detection=settings.detect,
        catalog_metadata=settings.catalog_metadata,
    )
    gateway.refresh = _refresh(gateway, args, settings, phi_clean_text=clean_text, phi_fix=fix)
    return gateway


def _search_columns(settings: Settings) -> list[Label] | None:
    """The columns search: in pseudogate.yaml lists, none for false, or None when it is left out or true."""
    if settings.search is None:
        return None
    return labels_from_config(dict.fromkeys(settings.search, GENERIC_KIND), "search")


def _cache_folder() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "pseudogate"
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "pseudogate" / "Cache"
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "pseudogate"


def _detected_path(args: argparse.Namespace) -> Path:
    if args.detected_file:
        return Path(args.detected_file)
    if args.demo:
        return Path(args.duckdb).parent / SAVED_FILE  # the demo's scratch folder, removed at exit
    if getattr(args, "sqlite", None) is not None:
        # Two databases in one working directory can have identical column
        # names and completely different values. Keep scan decisions separate.
        cached = _cached_detected_file(args)
        try:
            cached.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass  # ValueScan can still run without a writable cache.
        return cached
    return Path(args.config).parent / SAVED_FILE if args.config else _default_detected_file(args)


def _default_detected_file(args: argparse.Namespace) -> Path:
    """The current folder's file, else a per-database file in the user's cache folder.

    Claude Desktop on macOS starts servers in /, which cannot be written, so the file would
    never be saved and every start would scan again.
    """
    here = Path.cwd() / SAVED_FILE
    if here.exists() or os.access(here.parent, os.W_OK):
        return here
    cached = _cached_detected_file(args)
    try:
        cached.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return here
    return cached


def _cached_detected_file(args: argparse.Namespace) -> Path:
    """The database's file in the user's cache folder. Its name is a hash of the source, so a
    DSN's password never appears in a path."""
    if getattr(args, "sqlite", None) is not None:
        source = "sqlite:" + str(Path(args.sqlite).resolve())
    elif args.duckdb is not None:
        source = str(Path(args.duckdb).resolve())
    elif args.postgres is not None:
        # Connecting with libpq's variables alone: they say which database it is.
        target = postgres_target(args.postgres, os.environ)
        source = args.postgres or f"postgres:{target.user}@{target.server}/{target.dbname}"
    elif args.mysql is not None:
        # Named by user, server and database, so the password, in the URL or not, changes no file name.
        found = mysql_target(args.mysql)
        source = f"mysql:{found.user}@{found.server}/{found.database}"
    else:
        source = f"bigquery:{args.bigquery}"
    return _cache_folder() / f"{hashlib.sha256(source.encode()).hexdigest()[:16]}.detected.yaml"


def _reveal_detected_file(args: argparse.Namespace) -> Path:
    """Where the server saved the columns it found by values.

    Without --detected-file or --config, a person runs reveal in their own folder, while a
    server started in an unwritable folder, as Claude Desktop starts it in /, saved to the cache
    folder; so reveal reads the cache folder's file when its own folder has none.
    """
    if args.detected_file or args.demo or args.config or getattr(args, "sqlite", None) is not None:
        return _detected_path(args)
    here = Path.cwd() / SAVED_FILE
    if here.exists():
        return here
    cached = _cached_detected_file(args)
    return cached if cached.exists() else here


def endpoint_password(environ=os.environ) -> str:
    password = environ.get(PASSWORD_ENV, "")
    if len(password) < MIN_PASSWORD_CHARS:
        raise ValidationError(
            f"set {PASSWORD_ENV} to the password Postgres clients will sign in with, "
            f"at least {MIN_PASSWORD_CHARS} characters" + (" (it is shorter)" if password else "")
        )
    return password


def build_endpoint(args: argparse.Namespace) -> PgServer:
    """The Postgres endpoint for the arguments, listening but not yet serving."""
    password = endpoint_password()
    if bool(args.tls_cert) != bool(args.tls_key):
        raise ValidationError("give --tls-cert and --tls-key together")
    tls = open_tls(args.tls_cert, args.tls_key) if args.tls_cert else None
    gateway = build_gateway(args, value_hints=False)
    try:
        return PgServer(gateway, password=password, host=args.host, port=args.port, tls=tls)
    except (OSError, ValueError):
        _close(gateway)
        raise


def run_serve_pg(args: argparse.Namespace) -> None:
    server = build_endpoint(args)
    _serving(server.gateway)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.close()
        _close(server.gateway)


def run_suggest(args: argparse.Namespace) -> str:
    """The suggestion text for the database the arguments name."""
    rows = positive_int(args.rows, "--rows")
    # Name rules are the proposals here, so they are not applied to the catalog first.
    _, backend, catalog = _prepare(args, demo_labels=False, detect=False, serve=False)
    try:
        try:
            detector = Detector()
        except RuntimeError:
            detector = None
        suggestions, skipped = suggest(backend, catalog, detector, rows)
        return render(suggestions, skipped, rows, values_checked=detector is not None)
    finally:
        backend.close()


def _is_terminal(stream) -> bool:
    try:
        return stream is not None and stream.isatty()
    except ValueError:  # a closed stream
        return False


def _terminal_error(error: Exception, source: Source | None, environ, args: argparse.Namespace) -> str:
    if isinstance(error, (ConfigReadError, ConfigSyntaxError, ValidationError)):
        return redact_diagnostic(error.diagnostic(), source, environ, getattr(args, "database_password", None), getattr(args, "connection", None))
    return str(error)


def run_reveal(args: argparse.Namespace, environ, stdin, stdout) -> int:
    """Print the value behind each token and return the exit code: 0 when every token was found,
    1 when one was not, 2 for a refusal or an error, which one logged line explains."""
    from . import reveal
    from .demo import DEMO_CONFIGS

    # Checked first, so a run without a terminal reads no key and opens no database.
    if not (_is_terminal(stdin) and _is_terminal(stdout)):
        logger.error("%s", reveal.NO_TERMINAL)
        return 2
    source = None
    try:
        tokens = reveal.check_tokens(args.tokens)
        source = apply_source(args, environ)
        if source is None:
            raise ValueError(f"no database is set: pass {SOURCE_OPTIONS}, or set {SOURCE_ENV}")
        # Decided before the database opens. A demo's own config is the one _prepare loads.
        config = args.config or (str(DEMO_CONFIGS[args.demo]) if args.demo else None)
        if _phi_mode(args, load_settings(config)):
            raise ValueError(reveal.PHI_MODE)
        key, generated = connection.token_key(environ, args.connection)
        if generated:
            raise ValueError(reveal.key_unset(args.connection))
    except keystore.StoreError as error:
        logger.error("%s", connection.unreadable(args.connection, error))
        return 2
    except (ValueError, OSError) as error:
        logger.error("%s", _terminal_error(error, source, environ, args))
        return 2
    try:
        settings, backend, catalog = _prepare(args, environ=environ)
    except Exception as error:
        message = startup_failure(error, source, args, environ)
        if message is None:
            raise
        logger.error("%s", message)
        return 2
    audit = None
    try:
        if settings.detect not in ("off", "names"):
            # The columns the server found by values, as it saved them; reveal samples nothing.
            ValueScan(backend, catalog, None, _public_labels(settings), _reveal_detected_file(args), save=False).apply_saved()
        audit = _open_audit(args, settings)
        missing = False
        for token in tokens:
            found = reveal.look_up(backend, catalog, key, token, audit)
            missing = missing or not found.values
            for line in reveal.lines(found):
                print(line, file=stdout, flush=True)
        return int(missing)
    except (ValueError, OSError, reveal.AuditFailed) as error:
        logger.error("%s", error)
        return 2
    finally:
        backend.close()
        if audit is not None:
            audit.close()


def run_token(args: argparse.Namespace, environ, stdin, stdout) -> int:
    """Print the token of each value and return the exit code: 0 when every token was printed,
    2 for a refusal or an error, which one logged line explains, and 130 when the person stops
    the prompt with Ctrl-C."""
    from . import knowntoken
    from .demo import DEMO_CONFIGS

    # Checked first, so a run without a terminal reads no key and no value.
    if not (_is_terminal(stdin) and _is_terminal(stdout)):
        logger.error("%s", knowntoken.NO_TERMINAL)
        return 2
    source = None
    try:
        kind = check_kind(args.kind)
        # Read as the server reads it, so a demo PSEUDOGATE_SOURCE names loads that demo's config.
        source = apply_source(args, environ)
        # A demo's own config is the one the server loads; the clinic's sets PHI mode.
        config = args.config or (str(DEMO_CONFIGS[args.demo]) if args.demo else None)
        settings = load_settings(config)
        if _phi_mode(args, settings):
            raise ValueError(knowntoken.PHI_MODE)
        key, generated = connection.token_key(environ, args.connection)
        if generated:
            raise ValueError(knowntoken.key_unset(args.connection))
        values = args.values or knowntoken.read_values(kind, stdin, stdout)
        if not values:
            raise ValueError(knowntoken.NO_VALUES)
        found = knowntoken.tokens(key, kind, values)
        audit = _open_audit(args, settings)
    except KeyboardInterrupt:
        print(file=stdout)
        return 130
    except keystore.StoreError as error:
        logger.error("%s", connection.unreadable(args.connection, error))
        return 2
    except (ValueError, OSError) as error:
        logger.error("%s", _terminal_error(error, source, environ, args))
        return 2
    try:
        knowntoken.write_audit(audit, kind, found)
    except knowntoken.AuditFailed as error:
        logger.error("%s", error)
        return 2
    finally:
        if audit is not None:
            audit.close()
    for line in knowntoken.lines(found, values):
        print(line, file=stdout, flush=True)
    return 0


# set keeps a secret from passing through an agent; remove keeps an agent's shell tool from
# deleting a token key through pseudogate, since tokens made with a deleted key match no new key.
# A program run as the same user can still delete the entry through the store itself.
TERMINAL_ONLY = {
    "set": "pseudogate secret set reads a secret",
    "remove": "pseudogate secret remove deletes a secret for good",
}
_NEEDS_TERMINAL = (
    ", so it runs only when its input and output are a terminal: "
    "run it yourself in a terminal, not through an agent's shell tool or a pipe"
)
# The extra words are not repeated: they may be the secret, typed where it does not belong.
EXTRA_WORDS_REFUSED = (
    "pseudogate secret {command} takes only --connection NAME and an item; a secret is never given on the "
    "command line, where shell history and an agent's transcript keep it, so set reads it from the terminal. "
    "Nothing was changed"
)
_ECHO_ON = "this terminal cannot hide what is typed, so the secret was not read. Nothing was saved"
_STOPPED = "stopped at the prompt, so nothing was saved"
_NOT_TEXT = "what was typed could not be read as text, so nothing was saved"
_OTHER_KEY = "tokens made with the earlier key will not match tokens made with another key"


def parse_secret_args(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    """The command's arguments, and any words left over, which run_secret refuses without repeating."""
    from .keystore import DATABASE_PASSWORD, SERVICE, TOKEN_KEY

    parser = argparse.ArgumentParser(
        prog="pseudogate secret",
        description="Keep a connection's token key and database password in the operating system's secret store: "
        "the macOS Keychain, Windows Credential Manager or a Linux desktop session's Secret Service or KWallet. Each is saved "
        f"under service {SERVICE} and account CONNECTION/ITEM. Where there is no such store, as in a container, each "
        "command stops with an error; a secret is never saved to a file instead. No command prints a secret.",
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="{set,remove,list}")
    item_help = f"{TOKEN_KEY} or {DATABASE_PASSWORD}"
    for name, help_text in (
        ("set", "read a secret from the terminal, with no echo, and save it; runs only when input and output are a terminal"),
        ("remove", "delete a saved secret; runs only when input and output are a terminal"),
        ("list", "name each item and whether it is set, never its value"),
    ):
        command = commands.add_parser(name, help=help_text, description=help_text[0].upper() + help_text[1:] + ".")
        command.add_argument("--connection", required=True, metavar="NAME", help="the connection's name: letters, digits, hyphens or underscores")
        # Checked by run_secret rather than with choices, whose error would repeat a mistyped word.
        command.add_argument("item", nargs="?" if name == "list" else None, metavar="ITEM", help=item_help)
    return parser.parse_known_args(argv)


def run_secret(args: argparse.Namespace, extra: list[str], stdin, stdout) -> int:
    """Run `pseudogate secret set|remove|list` and return the exit code: 0 done, 1 nothing to remove,
    2 a refusal or an error, which one logged line explains. No output holds a secret."""
    from . import keystore

    if extra:
        logger.error("%s", EXTRA_WORDS_REFUSED.format(command=args.command))
        return 2
    # Checked first, so a run without a terminal asks for nothing and opens no store.
    if args.command in TERMINAL_ONLY and not (_is_terminal(stdin) and _is_terminal(stdout)):
        logger.error("%s", TERMINAL_ONLY[args.command] + _NEEDS_TERMINAL)
        return 2
    connection, item = args.connection, args.item
    try:
        keystore.check_connection(connection)
        if item is not None:
            keystore.check_item(item)
        # Before the prompt, so a person does not type a secret only to learn there is no store.
        store = keystore.store_name()
        if args.command == "list":
            print(f"connection {connection} in {store}", file=stdout)
            for name, is_set in keystore.status(connection).items():
                if item in (None, name):
                    print(f"{name:<18} {'set' if is_set else 'not set'}", file=stdout)
            return 0
        if args.command == "remove":
            if not keystore.delete(connection, item):
                print(f"{item} for connection {connection} is not set in {store}; nothing was removed", file=stdout)
                return 1
            note = f"; {_OTHER_KEY}" if item == keystore.TOKEN_KEY else ""
            print(f"removed {item} for connection {connection} from {store}{note}", file=stdout)
            return 0
        value = _read_hidden(f"{item} for connection {connection} (typing is hidden): ")
        if value is None:
            return 2
        if item == keystore.TOKEN_KEY:
            TokenKey(value.encode("utf-8"))  # the server's own length rule
        replaced = keystore.read(connection, item) is not None
        keystore.save(connection, item, value)
    except (ValueError, keystore.StoreError) as error:
        logger.error("%s", error)
        return 2
    if replaced:
        note = f"; {_OTHER_KEY}" if item == keystore.TOKEN_KEY else ""
        print(f"replaced {item} for connection {connection} in {store}{note}", file=stdout)
    else:
        print(f"saved {item} for connection {connection} in {store}", file=stdout)
    return 0


def _read_hidden(prompt: str) -> str | None:
    """What the person types, with echo off and encodable as UTF-8, or None after logging why
    nothing was read. No message quotes what was typed."""
    import getpass
    import warnings

    # Where getpass cannot turn echo off it warns, then reads with echo on; the warning stops it first.
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            value = getpass.getpass(prompt)
        except getpass.GetPassWarning:
            logger.error("%s", _ECHO_ON)
            return None
        # A byte the terminal's encoding cannot read raises an error that names the byte and its
        # position in the secret.
        except (UnicodeError, EOFError, KeyboardInterrupt) as stopped:
            print(file=sys.stderr)  # getpass ends the prompt's line only after it read a value
            logger.error("%s", _NOT_TEXT if isinstance(stopped, UnicodeError) else _STOPPED)
            return None
    # Read through stdin's surrogateescape, as in a C locale, such a byte arrives as a character
    # that encoding the value later would name in the same way.
    try:
        value.encode("utf-8")
    except UnicodeError:
        logger.error("%s", _NOT_TEXT)
        return None
    return value


def prepare_sign_in(args: argparse.Namespace):
    """The token checker for serve-http, after reading the identity provider's metadata and keys."""
    from urllib.parse import urlsplit

    from .oauth import Keys, SignIn, SignInError, TokenChecker, check_url, discover
    from .server import MCP_PATH

    if not 0 < args.port < 65536:
        raise SignInError("--port must be between 1 and 65535")
    check_url(args.public_url, "--public-url")
    if urlsplit(args.public_url).path != MCP_PATH:
        raise SignInError(
            f"--public-url must end in {MCP_PATH} at the root of its host, such as https://pseudogate.example.com{MCP_PATH}"
        )
    metadata = discover(args.issuer)
    sign_in = SignIn(
        issuer=args.issuer,
        public_url=args.public_url,
        audience=args.audience or args.public_url,
        scopes=tuple(args.scope),
    )
    return TokenChecker(sign_in, Keys(metadata["jwks_uri"]))


def serve_http(gateway: Gateway, checker, host: str, port: int, *, demo: str | None = None) -> None:
    import uvicorn

    from .oauth import is_loopback
    from .server import http_app

    app = http_app(gateway, checker, host, demo=demo)
    sign_in = checker.sign_in
    logger.info("serving MCP at %s through http://%s:%d; sign-in through %s", sign_in.public_url, host, port, sign_in.issuer)
    if not is_loopback(host):
        logger.warning("listening on %s without TLS; let only a reverse proxy that terminates TLS reach this port", host)
    uvicorn.run(app, host=host, port=port, log_config=None, access_log=False, server_header=False)


def _try_gateway(args: argparse.Namespace, source: Source) -> tuple[Gateway | None, str | None, bool]:
    """The gateway over ``source``, or None, the logged line that says what failed and how to fix it,
    and whether a secret saved in the system's store can fix it, so trying again can help."""
    try:
        return build_gateway(args), None, False
    except _UnchangedStorePassword as error:
        return None, str(error), True
    except Exception as error:
        message = startup_failure(error, source, args)
        if message is None:
            raise
        logger.error("%s", message)
        retryable = store_can_fix(error, source, args)
        # A store read can fail between attempts without changing the last password the database refused.
        if retryable and sign_in_refused(error):
            args.refused_password = (args.database_password, message)
        return None, message, retryable


def _open_gateway(args: argparse.Namespace, source: Source) -> Gateway:
    """The gateway over ``source``, or exit 2 after the one line that says what failed and how to fix it."""
    gateway, _, _ = _try_gateway(args, source)
    if gateway is None:
        raise SystemExit(2)
    return gateway


def _serving(gateway: Gateway) -> Gateway:
    """Start reloading the catalog, once the gateway is about to serve."""
    if gateway.refresh is not None:
        gateway.refresh.start()
    return gateway


def _stop_checks(scan: ValueScan | None, hints: ValueHints | None, *, drain_workers: bool) -> None:
    if hints is not None:
        hints.stop()
    # Hints can wait for a scan, or run as its completion callback.
    if scan is not None:
        scan.stop(all_workers=drain_workers)
    if drain_workers and hints is not None:
        hints.join()


def _close(gateway: Gateway, *, drain_workers: bool = False) -> None:
    # Attempt to close the backend and audit even if a worker fails to drain.
    with ExitStack() as cleanup:
        if gateway.audit:
            cleanup.callback(gateway.audit.close)
        cleanup.callback(gateway.backend.close)
        cleanup.callback(_stop_checks, gateway.scan, gateway.hints, drain_workers=drain_workers)
        if gateway.refresh is not None:
            gateway.refresh.stop()
            if drain_workers:
                gateway.refresh.join()


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="pseudogate: %(message)s")
    # Library loggers can echo SQL or tool messages; pseudogate logs only what it chooses.
    for name in ("sqlglot", "mcp", "httpx", "uvicorn"):
        logging.getLogger(name).setLevel(logging.WARNING)
    # google.auth warns once per sign-in method it tries before failing; pseudogate's own line
    # for the failure says what to do.
    logging.getLogger("google").setLevel(logging.ERROR)
    # Presidio warns about every language-specific recognizer it skips.
    logging.getLogger("presidio-analyzer").setLevel(logging.ERROR)
    # With the phi extra installed, importing presidio imports torch, which on macOS warns that it
    # cannot redirect a child process's output, a line that has nothing to do with pseudogate.
    logging.getLogger("torch.distributed.elastic.multiprocessing.redirects").setLevel(logging.ERROR)
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "agent":
        from .agent_cli import run

        raise SystemExit(run(argv[1:], sys.stdin, sys.stdout))
    if argv and argv[0] == "install":
        from .install import InstallError, parse_install_args, run_install

        try:
            code = run_install(parse_install_args(argv[1:]), os.environ, Path.cwd(), Path.home())
        except InstallError as error:
            if "--json" in argv:
                import json

                print(json.dumps({"ok": False, "error": {"code": "install", "message": str(error),
                                                         "next": "Run pseudogate install --help."}}))
                raise SystemExit(2) from None
            logger.error("%s", error)
            raise SystemExit(2) from None
        raise SystemExit(code)
    if argv and argv[0] == "check":
        args = parse_args(argv[1:], check=True)
        # The report holds what the startup log would say; the log would only repeat it.
        level = logger.level
        logger.setLevel(logging.ERROR)
        try:
            report = run_check(args, os.environ, Path.cwd(), Path.home())
        finally:
            logger.setLevel(level)
        print(report.json() if args.json else report.text())
        raise SystemExit(0 if report.ready else 1)
    if argv and argv[0] == "setup":
        from .setup import MAX_MANIFEST_BYTES, lineage_payload, serve_setup, status_payload

        args = parse_setup_args(argv[1:])
        level = logger.level
        logger.setLevel(logging.CRITICAL + 1)
        try:
            with tempfile.TemporaryDirectory(prefix="pseudogate-setup-") as folder:
                report = run_check(args, os.environ, Path.cwd(), Path.home(), demo_folder=Path(folder))
        except KeyboardInterrupt:
            return
        except Exception:
            # A provider or driver may put credentials or sampled data in an exception.
            report = Report()
            report.add("problem", "check", "Startup could not be checked. Verify the database and settings, then run setup again.")
        finally:
            logger.setLevel(level)

        def safe(text: str) -> str:
            return redact_diagnostic(text, getattr(args, "source", None), os.environ,
                                     getattr(args, "database_password", None), args.connection)

        settings = _readable_settings(args)
        labels_error = settings is None
        try:
            labels = labels_from_config(settings.personal) if settings else []
        except ValueError:
            labels = []
            labels_error = True
        manifest_path = args.dbt_manifest or (settings.dbt_manifest if settings else None)
        lineage = {"error": "Could not load lineage labels. Check the configuration and run setup again."} if labels_error else None
        if manifest_path and not labels_error:
            try:
                import json

                with Path(manifest_path).open("rb") as stream:
                    content = stream.read(MAX_MANIFEST_BYTES + 1)
                if len(content) > MAX_MANIFEST_BYTES:
                    raise ValueError
                manifest = json.loads(content)
                if not isinstance(manifest, dict) or not isinstance(manifest.get("nodes"), dict):
                    raise ValueError
                lineage = lineage_payload(manifest, labels, safe)
            except Exception:
                lineage = {"error": "Could not read the configured manifest. Run dbt compile or choose manifest.json."}
        serve_setup(status_payload(report, safe), no_browser=args.no_browser, labels=labels, safe=safe,
                    manifest=lineage, labels_error=labels_error)
        return
    if argv and argv[0] == "suggest":
        args = parse_suggest_args(argv[1:])
        try:
            if apply_source(args, os.environ) is None:
                raise ValueError(f"no database is set: pass {SOURCE_OPTIONS}, or set {SOURCE_ENV}")
        except ValueError as error:
            logger.error("%s", error)
            raise SystemExit(2) from None
        try:
            print(run_suggest(args))
        except Exception as error:
            message = startup_failure(error, args.source, args)
            if message is None:
                raise
            logger.error("%s", message)
            raise SystemExit(2) from None
        return
    if argv and argv[0] == "reveal":
        raise SystemExit(run_reveal(parse_reveal_args(argv[1:]), os.environ, sys.stdin, sys.stdout))
    if argv and argv[0] == "token":
        raise SystemExit(run_token(parse_token_args(argv[1:]), os.environ, sys.stdin, sys.stdout))
    if argv and argv[0] == "secret":
        args, extra = parse_secret_args(argv[1:])
        raise SystemExit(run_secret(args, extra, sys.stdin, sys.stdout))
    if argv and argv[0] == "check-env":
        try:
            report, code = run_check_env(parse_check_env_args(argv[1:]))
        except ValueError as error:
            logger.error("%s", error)
            raise SystemExit(2) from None
        print(report)
        raise SystemExit(code)
    if argv and argv[0] == "serve-pg":
        args = parse_serve_pg_args(argv[1:])
        try:
            # Like serve-http, it does not start without a database: a person runs it and reads this line.
            source = apply_source(args, os.environ)
            if source is None:
                raise ValueError(f"no database is set: pass {SOURCE_OPTIONS}, or set {SOURCE_ENV}")
        except ValueError as error:
            logger.error("%s", error)
            raise SystemExit(2) from None
        try:
            run_serve_pg(args)
        except Exception as error:
            message = startup_failure(error, source, args)
            if message is None:
                raise
            logger.error("%s", message)
            raise SystemExit(2) from None
        return
    if argv and argv[0] == "flow":
        from .flow import FlowError

        args = parse_flow_args(argv[1:])
        try:
            report, code = run_flow(args)
        except (ValueError, OSError, FlowError) as error:
            if isinstance(error, (ConfigReadError, ConfigSyntaxError, ValidationError)):
                try:
                    source = from_args(args, os.environ)
                except ValueError:
                    source = None
                logger.error("%s", _terminal_error(error, source, os.environ, args))
            else:
                logger.error("%s", error)
            raise SystemExit(2) from None
        print(report)
        raise SystemExit(code)
    if argv and argv[0] == "serve-http":
        from .oauth import SignInError

        args = parse_serve_http_args(argv[1:])
        try:
            # The identity provider is read first, so a wrong --issuer fails before the database opens.
            checker = prepare_sign_in(args)
            # Unlike stdio, serve-http does not start without a database: the person who runs
            # it sees this line, and no agent installs it.
            source = apply_source(args, os.environ)
            if source is None:
                raise ValueError(f"no database is set: pass {SOURCE_OPTIONS}, or set {SOURCE_ENV}")
        except (ValueError, RuntimeError, OSError, SignInError) as error:
            logger.error("%s", error)
            raise SystemExit(2) from None
        gateway = _serving(_open_gateway(args, source))
        try:
            serve_http(gateway, checker, args.host, args.port, demo=args.demo)
        finally:
            _close(gateway)
        return
    args = parse_args(argv)
    # An agent cannot see a server that exits, but it reads what the tools answer. So without a
    # database it can serve, the server still starts and every tool answers why.
    gateway = failure = retry = None
    opened: list[Gateway] = []
    try:
        source = apply_source(args, os.environ)
    except ValueError as error:
        failure = str(error)
        logger.error("%s", failure)
    else:
        if source is None:
            logger.warning("%s", NO_DATABASE_LOG)
        else:
            gateway, failure, retryable = _try_gateway(args, source)
            if gateway is not None:
                opened.append(_serving(gateway))
            elif retryable:
                # The person saves the secret in their own terminal while the agent's session goes on.
                def retry():
                    later, line, again = _try_gateway(args, source)
                    if later is not None:
                        opened.append(_serving(later))
                    return later, line, again

    from .server import build_server

    try:
        build_server(gateway, demo=args.demo, failure=failure, retry=retry).run("stdio")
    finally:
        for served in opened:
            _close(served)
