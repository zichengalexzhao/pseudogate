"""Serve one folder of exports through the DuckDB backend."""

from __future__ import annotations

import logging
import re
from pathlib import Path

from .backends import DatabaseError, DuckDBBackend
from .catalog import Catalog
from .detect import is_json_type, is_nested_type

logger = logging.getLogger("pseudogate")

_READERS = {
    ".csv": ("read_csv", ""),
    ".tsv": ("read_csv", ", delim = '\t'"),
    ".parquet": ("read_parquet", ""),
    ".json": ("read_json_auto", ""),
    ".jsonl": ("read_json_auto", ""),
    ".ndjson": ("read_json_auto", ""),
}


class FilesBackend(DuckDBBackend):
    """One view per supported file directly in the folder, with no rescan after startup."""

    def load_catalog(self, schemas: list[str]) -> Catalog:
        catalog = super().load_catalog(schemas)
        for table in catalog.tables:
            for column in table.columns:
                column.sample_as_json = is_nested_type(column.type) and not is_json_type(column.type)
        return catalog

    def _database_error(self, error, *, query: bool = False) -> DatabaseError:
        # Conversion and read errors can quote the file's raw rows, even in names-only mode.
        return DatabaseError("File query details were withheld. Check the query and the served files.")

    def _connect(self, path: str):
        folder = Path(path).resolve()
        candidates: dict[str, Path] = {}
        for file in sorted(folder.iterdir()):
            if file.suffix.lower() not in _READERS:
                continue
            if file.is_symlink():
                logger.warning("Skipping %r: symbolic links are not served", file.name)
                continue
            if not file.is_file():
                continue
            # DuckDB's readers expand these characters even inside a quoted SQL string.
            if any(char in str(file) for char in "*?["):
                logger.warning("Skipping %r: rename the file and its parent folders to remove glob characters", file.name)
                continue
            table = re.sub(r"[^a-z0-9_]", "_", file.stem.lower())
            if table in candidates:
                raise ValueError(f"Files {candidates[table].name!r} and {file.name!r} both map to table {table!r}")
            candidates[table] = file

        con = self._duckdb.connect(
            ":memory:",
            config={"autoinstall_known_extensions": False, "autoload_known_extensions": False, "temp_directory": ""},
        )
        try:
            self.served_files: dict[str, Path] = {}
            for table, file in candidates.items():
                reader, options = _READERS[file.suffix.lower()]
                literal = "'" + str(file).replace("'", "''") + "'"
                source = f"{reader}({literal}{options})"
                try:
                    # Count each column so binding alone does not accept an export whose later rows fail.
                    con.execute(f"SELECT count(COLUMNS(*)) FROM {source}")
                    con.execute(f'CREATE VIEW "{table}" AS SELECT * FROM {source}')
                except self._duckdb.Error as error:
                    # Reader errors can quote rows from the file; only log the filename and error class.
                    logger.warning("Skipping %r: DuckDB could not read it (%s)", file.name, type(error).__name__)
                else:
                    self.served_files[table] = file
            # A directory grant would also permit access to unserved files and new writes there.
            con.execute("SET allowed_paths = $1", [[str(file) for file in self.served_files.values()]])
            con.execute("SET enable_external_access = false")
            con.execute("SET lock_configuration = true")
        except BaseException:
            con.close()
            raise
        return con
