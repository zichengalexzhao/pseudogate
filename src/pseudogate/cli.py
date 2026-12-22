"""Command line: start the MCP server over stdio or HTTP, and the helper commands."""

from __future__ import annotations

import argparse
import atexit
import hashlib
import logging
import os
import secrets
import shutil
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

from . import __version__, credentials, phi
from .audit import AuditLog
from .backends import DatabaseError
from .config import Settings, load_settings, positive_int
from .detect import NO_PERSONAL_WARNING, detect_columns
from .fakes import Fakes
from .freetext import Cleaner, Detector
from .gateway import Gateway
from .catalog import Catalog
from .labels import apply_labels, labels_from_config, read_dbt_manifest
from .suggest import DEFAULT_SAMPLE_ROWS, render, suggest
from .tokens import KEY_ENV, TokenKey
from .valuescan import SAVED_FILE, ValueScan

logger = logging.getLogger("pseudogate")


def _add_source_options(parser: argparse.ArgumentParser) -> None:
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--duckdb", metavar="PATH", help="DuckDB database file (opened read-only)")
    source.add_argument(
        "--postgres",
        metavar="DSN",
        help="Postgres connection string; set the password in PGPASSWORD in pseudogate's user-level MCP entry, "
        "not in the DSN or ~/.pgpass",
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
    parser.add_argument("--config", metavar="FILE", help="pseudogate.yaml with personal columns, schemas and limits")
    parser.add_argument("--dbt-manifest", metavar="FILE", help="dbt manifest.json for column labels and descriptions")
    parser.add_argument("--schema", action="append", default=[], metavar="NAME", help="schema or dataset to serve; repeat for more")
    parser.add_argument("--max-rows", type=int, metavar="N", help="row cap per result (default 100)")
    parser.add_argument("--max-bytes", type=int, metavar="N", help="BigQuery bytes a query may scan (default 1000000000)")


def _add_gateway_options(parser: argparse.ArgumentParser) -> None:
    _add_source_options(parser)
    parser.add_argument(
        "--clean-free-text",
        action="store_true",
        help="replace names, emails, phone numbers, addresses, card numbers, IP addresses and secrets "
        "inside text cells, JSON text included, with tokens (needs the presidio extra)",
    )
    parser.add_argument(
        "--phi",
        action="store_true",
        help="PHI mode: give every column a Safe Harbor change inside the database (identifiers become made-up "
        "stand-ins, dates become years, ZIP codes 3 digits, places and pictures are removed, text is withheld); "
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


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="pseudogate",
        description="MCP server that gives AI agents read-only SQL access with personal data "
        "returned as stable tokens computed in the database. "
        "Run `pseudogate serve-http --help` to serve it over HTTP with sign-in, "
        "`pseudogate suggest --help` for the label suggestion command, "
        "`pseudogate flow --help` for the dbt check "
        "and `pseudogate check-env --help` for the credential check.",
    )
    _add_gateway_options(parser)
    parser.add_argument("--version", action="version", version=f"pseudogate {__version__}")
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
    parser.add_argument("--config", metavar="FILE", help="pseudogate.yaml whose personal entries label columns as well as dbt meta")
    parser.add_argument("--ai-tag", action="append", default=[], metavar="TAG", help="tag marking an AI-facing model or exposure; repeat for more (default ai)")
    parser.add_argument("--mask-function", action="append", default=[], metavar="NAME", help="extra function that masks its input, such as a project macro's SQL function")
    parser.add_argument("--path-prefix", default="", metavar="DIR", help="folder of the dbt project inside the repository, put before file paths in reports")
    parser.add_argument("--strict", action="store_true", help="also fail when a model could not be followed")
    parser.add_argument("--sarif", metavar="FILE", help="write the findings as SARIF 2.1.0")
    parser.add_argument("--comment", metavar="FILE", help="write the findings as a pull request comment in markdown")
    return parser.parse_args(argv)


def parse_check_env_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="pseudogate check-env",
        description="Look for the database credentials pseudogate uses where an agent can read them: this "
        "shell's environment, .env files in the folder, ~/.pgpass, Google's credentials files and, for DuckDB, the "
        "database file itself. Run it in the shell and folder the agent works in. Without a database option, every "
        "database credential found counts. Prints where each one is, never its value. Exit code 1 means one was found.",
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--duckdb", metavar="PATH", help="the DuckDB file pseudogate serves")
    source.add_argument("--postgres", metavar="DSN", help="the connection string pseudogate uses")
    source.add_argument("--bigquery", metavar="PROJECT", help="the BigQuery project pseudogate serves")
    parser.add_argument("--folder", default=".", metavar="DIR", help="the agent's working folder (default: the current folder)")
    return parser.parse_args(argv)


def _source(args: argparse.Namespace) -> tuple[str | None, str | None]:
    for name in ("duckdb", "postgres", "bigquery"):
        if getattr(args, name, None):
            return name, getattr(args, name)
    return None, None


def run_check_env(args: argparse.Namespace) -> tuple[str, int]:
    """The check-env report and its exit code (1 when a credential was found)."""
    folder = Path(args.folder)
    if not folder.is_dir():
        raise ValueError(f"--folder {args.folder} is not a folder")
    source, target = _source(args)
    found = credentials.check(source, target, os.environ, folder, Path.home(), agent_shell=True)
    return credentials.report(found, folder.resolve(), source), int(bool(found))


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
    """The text report and the exit code (1 when a personal column reaches an AI-facing table)."""
    from . import flow, flow_report

    labels = labels_from_config(load_settings(args.config).personal)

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
    if args.path_prefix:
        prefix = args.path_prefix.strip("/")
        shown = [replace(f, file=f"{prefix}/{f.file}") for f in shown]
    if args.sarif:
        Path(args.sarif).write_text(flow_report.sarif(shown), encoding="utf-8")
    if args.comment:
        Path(args.comment).write_text(flow_report.comment(result, shown, diff=diff), encoding="utf-8")
    failed = bool(shown) or (args.strict and bool(result.not_followed))
    return flow_report.text(result, shown, diff=diff), int(failed)


def _prepare(
    args: argparse.Namespace, *, demo_labels: bool = True, detect: bool = True, serve: bool = True
) -> tuple[Settings, object, Catalog]:
    """Settings, an open backend and its catalog with every label applied.

    ``serve`` is False for ``suggest``, which reads rows only to propose labels and returns
    no value, so it may connect as any role.
    """
    if args.demo:
        from .demo import DEMO_CONFIGS, build_demo_duckdb

        workdir = Path(tempfile.mkdtemp(prefix="pseudogate-demo-"))
        atexit.register(shutil.rmtree, workdir, ignore_errors=True)
        args.duckdb = str(build_demo_duckdb(workdir / f"{args.demo}.duckdb", args.demo))
        if demo_labels:
            args.config = args.config or str(DEMO_CONFIGS[args.demo])

    settings: Settings = load_settings(args.config)
    if args.max_rows is not None:
        settings.max_rows = positive_int(args.max_rows, "--max-rows")
    if args.max_bytes is not None:
        settings.max_bytes = positive_int(args.max_bytes, "--max-bytes")
    schemas = args.schema or settings.schemas

    if args.duckdb:
        from .backends import DuckDBBackend

        backend = DuckDBBackend(args.duckdb)
    elif args.postgres:
        from .backends import PostgresBackend

        backend = PostgresBackend(args.postgres)
        if serve:
            try:
                backend.refuse_powerful_role()
            except RuntimeError:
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
            )
        )

    catalog = backend.load_catalog(schemas)
    labels = labels_from_config(settings.personal)
    docs = None
    manifest = args.dbt_manifest or settings.dbt_manifest
    if manifest:
        docs = read_dbt_manifest(manifest)
        labels += docs.labels
    apply_labels(catalog.tables, labels, docs)
    if detect:
        detect_columns(catalog.tables, _public_labels(settings), settings.detect or "names", settings.strict)
    return settings, backend, catalog


def _public_labels(settings: Settings) -> list:
    return labels_from_config({k: "PII" for k in settings.public}, "public")


def _value_detector(settings: Settings, wanted: bool):
    """A Presidio detector when it is needed or installed, else None.

    ``detect: values`` needs it and fails without it; with no ``detect`` setting, values are
    checked when Presidio and its model are installed and names alone otherwise.
    """
    if settings.detect in ("off", "names") and not wanted:
        return None
    try:
        return Detector()
    except RuntimeError:
        if wanted or settings.detect == "values":
            raise
        return None


def build_gateway(args: argparse.Namespace) -> Gateway:
    settings, backend, catalog = _prepare(args)
    if args.phi or settings.phi:
        # A key of its own for every run, never PSEUDOGATE_TOKEN_KEY: with the key a server in
        # normal mode uses, an agent could match a stand-in column against a keyed token that
        # server showed, as in mrn = (SELECT 'MRN_...'), and link the row to its exact values.
        try:
            return _build_phi_gateway(args, settings, backend, catalog, TokenKey(secrets.token_bytes(32)))
        except Exception:
            backend.close()
            raise
    key, generated = TokenKey.from_env()
    if generated:
        logger.warning("%s is not set; tokens stay the same only until this server restarts", KEY_ENV)
    cleaner = column_cleaner = scan = None
    wanted = args.clean_free_text or settings.clean_free_text
    try:
        detector = _value_detector(settings, wanted)
    except RuntimeError:
        backend.close()
        raise
    if detector is not None:
        column_cleaner = Cleaner(key, detector)
        if wanted:
            cleaner = column_cleaner
    if detector is not None and settings.detect != "off" and settings.detect != "names":
        if args.detected_file:
            saved = Path(args.detected_file)
        elif args.demo:
            saved = Path(args.duckdb).parent / SAVED_FILE  # the demo's scratch folder, removed at exit
        else:
            saved = Path(args.config).parent / SAVED_FILE if args.config else _default_detected_file(args)
        try:
            scan = ValueScan(backend, catalog, detector, _public_labels(settings), saved, rescan=args.rescan)
            scan.start()
        except (ValueError, OSError):
            backend.close()
            raise
    _warn_about_credentials(args)
    personal = sum(len(t.personal) for t in catalog.tables)
    scan_pending = bool(scan and scan.waiting())
    _log_detected(catalog)
    if not personal and not scan_pending:
        logger.warning(NO_PERSONAL_WARNING)
    logger.info(
        "serving %d tables with %d personal columns from %s%s",
        len(catalog.tables),
        personal,
        backend.dialect,
        ", cleaning free text" if cleaner else "",
    )
    try:
        audit = _open_audit(args, settings)
    except OSError:
        backend.close()
        raise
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
    )
    return gateway


def _open_audit(args: argparse.Namespace, settings: Settings) -> AuditLog | None:
    audit_path = Path(args.audit_log) if args.audit_log else settings.audit_log
    if not audit_path:
        return None
    try:
        audit = AuditLog(audit_path)
    except OSError as error:
        raise OSError(f"audit_log: could not open {audit_path}: {error.strerror}") from None
    logger.info("writing one audit line per query to %s", audit_path)
    return audit


def _build_phi_gateway(args: argparse.Namespace, settings: Settings, backend, catalog: Catalog, key: TokenKey) -> Gateway:
    """A gateway in PHI mode: every column gets its Safe Harbor change (phi.py).

    ``key`` is drawn for this run alone: stand-ins are drawn anew each run, so keyed tokens never
    need to stay the same across restarts. Text and JSON are withheld, so free-text cleaning and
    the value scan have nothing to do.
    """
    logger.warning(phi.NOTICE)
    if args.clean_free_text or settings.clean_free_text:
        logger.warning("PHI mode withholds text and JSON columns, so clean_free_text has nothing to clean")
    backend.load_keys(catalog)
    phi.classify(catalog.tables, _public_labels(settings))
    phi.log_changes(catalog.tables)
    _warn_about_credentials(args)
    logger.info("serving %d tables in PHI mode from %s", len(catalog.tables), backend.dialect)
    return Gateway(
        backend,
        catalog,
        key,
        max_rows=settings.max_rows,
        allow_functions=settings.allow_functions,
        audit=_open_audit(args, settings),
        phi=phi.Mode(Fakes(key)),
    )


def _cache_folder() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "pseudogate"
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "pseudogate" / "Cache"
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "pseudogate"


def _default_detected_file(args: argparse.Namespace) -> Path:
    """The current folder's file, else a per-database file in the user's cache folder.

    Claude Desktop on macOS starts servers in /, which cannot be written, so the file would
    never be saved and every start would scan again. The cache name is a hash of the source,
    so a DSN's password never appears in a path.
    """
    here = Path.cwd() / SAVED_FILE
    if here.exists() or os.access(here.parent, os.W_OK):
        return here
    source = str(Path(args.duckdb).resolve()) if args.duckdb else args.postgres or f"bigquery:{args.bigquery}"
    folder = _cache_folder()
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError:
        return here
    return folder / f"{hashlib.sha256(source.encode()).hexdigest()[:16]}.detected.yaml"


def _log_detected(catalog: Catalog) -> None:
    """Column names and kinds only, never a value."""
    for how, text in (
        ("name", "detected by name"),
        ("values", "detected by values"),
        ("strict", "tokenized by strict mode"),
    ):
        found = [
            f"{t.display_name}.{c.name} ({c.kind or 'free text'})" for t in catalog.tables for c in t.columns if c.detected == how
        ]
        if found:
            logger.info("%s: %s", text, ", ".join(found))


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


def serve_http(gateway: Gateway, checker, host: str, port: int) -> None:
    import uvicorn

    from .oauth import is_loopback
    from .server import http_app

    app = http_app(gateway, checker, host)
    sign_in = checker.sign_in
    logger.info("serving MCP at %s through http://%s:%d; sign-in through %s", sign_in.public_url, host, port, sign_in.issuer)
    if not is_loopback(host):
        logger.warning("listening on %s without TLS; let only a reverse proxy that terminates TLS reach this port", host)
    uvicorn.run(app, host=host, port=port, log_config=None, access_log=False, server_header=False)


def _close(gateway: Gateway) -> None:
    gateway.backend.close()
    if gateway.audit:
        gateway.audit.close()


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="pseudogate: %(message)s")
    # Library loggers can echo SQL or tool messages; pseudogate logs only what it chooses.
    for name in ("sqlglot", "mcp", "httpx", "google", "uvicorn"):
        logging.getLogger(name).setLevel(logging.WARNING)
    # Presidio warns about every language-specific recognizer it skips.
    logging.getLogger("presidio-analyzer").setLevel(logging.ERROR)
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "suggest":
        try:
            print(run_suggest(parse_suggest_args(argv[1:])))
        except (ValueError, RuntimeError, OSError, DatabaseError) as error:
            logger.error("%s", error)
            raise SystemExit(2) from None
        return
    if argv and argv[0] == "check-env":
        try:
            report, code = run_check_env(parse_check_env_args(argv[1:]))
        except ValueError as error:
            logger.error("%s", error)
            raise SystemExit(2) from None
        print(report)
        raise SystemExit(code)
    if argv and argv[0] == "flow":
        from .flow import FlowError

        try:
            report, code = run_flow(parse_flow_args(argv[1:]))
        except (ValueError, OSError, FlowError) as error:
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
            gateway = build_gateway(args)
        except (ValueError, RuntimeError, OSError, SignInError) as error:
            logger.error("%s", error)
            raise SystemExit(2) from None
        try:
            serve_http(gateway, checker, args.host, args.port)
        finally:
            _close(gateway)
        return
    args = parse_args(argv)
    try:
        gateway = build_gateway(args)
    except (ValueError, RuntimeError, OSError) as error:
        logger.error("%s", error)
        raise SystemExit(2) from None
    from .server import build_server

    try:
        build_server(gateway).run("stdio")
    finally:
        _close(gateway)
