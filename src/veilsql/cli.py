"""Command line: start the MCP server over stdio."""

from __future__ import annotations

import argparse
import atexit
import logging
import shutil
import sys
import tempfile
from pathlib import Path

from . import __version__
from .config import Settings, load_settings, positive_int
from .gateway import Gateway
from .labels import apply_labels, labels_from_config, read_dbt_manifest
from .tokens import KEY_ENV, TokenKey

logger = logging.getLogger("veilsql")


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="veilsql",
        description="MCP server that gives AI agents read-only SQL access with personal data "
        "returned as stable tokens computed in the database.",
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--duckdb", metavar="PATH", help="DuckDB database file (opened read-only)")
    source.add_argument("--postgres", metavar="DSN", help="Postgres connection string; keep passwords in PGPASSWORD or ~/.pgpass")
    source.add_argument("--bigquery", metavar="PROJECT", help="BigQuery project; uses Application Default Credentials")
    source.add_argument("--demo", action="store_true", help="serve the built-in demo shop of made-up people on DuckDB")
    parser.add_argument("--config", metavar="FILE", help="veilsql.yaml with personal columns, schemas and limits")
    parser.add_argument("--dbt-manifest", metavar="FILE", help="dbt manifest.json for column labels and descriptions")
    parser.add_argument("--schema", action="append", default=[], metavar="NAME", help="schema or dataset to serve; repeat for more")
    parser.add_argument("--max-rows", type=int, metavar="N", help="row cap per result (default 100)")
    parser.add_argument("--max-bytes", type=int, metavar="N", help="BigQuery bytes a query may scan (default 1000000000)")
    parser.add_argument("--version", action="version", version=f"veilsql {__version__}")
    return parser.parse_args(argv)


def build_gateway(args: argparse.Namespace) -> Gateway:
    if args.demo:
        from .demo import DEMO_CONFIG, build_demo_duckdb

        workdir = Path(tempfile.mkdtemp(prefix="veilsql-demo-"))
        atexit.register(shutil.rmtree, workdir, ignore_errors=True)
        args.duckdb = str(build_demo_duckdb(workdir / "shop.duckdb"))
        args.config = args.config or str(DEMO_CONFIG)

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

    key, generated = TokenKey.from_env()
    if generated:
        logger.warning("%s is not set; tokens stay the same only until this server restarts", KEY_ENV)
    personal = sum(len(t.personal) for t in catalog.tables)
    logger.info(
        "serving %d tables with %d personal columns from %s", len(catalog.tables), personal, backend.dialect
    )
    return Gateway(
        backend, catalog, key, max_rows=settings.max_rows, allow_functions=settings.allow_functions
    )


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="veilsql: %(message)s")
    # Library loggers can echo SQL or tool messages; veilsql logs only what it chooses.
    for name in ("sqlglot", "mcp", "httpx", "google"):
        logging.getLogger(name).setLevel(logging.WARNING)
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
        gateway.backend.close()
