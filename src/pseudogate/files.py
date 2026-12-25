"""Serve one folder of exports through the DuckDB backend."""

from __future__ import annotations

import io
import logging
import os
import re
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from fsspec import AbstractFileSystem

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
_CHANGED = "A served file changed or went away. Restart pseudogate to check it again."


def _identity(status: os.stat_result) -> tuple[int, ...]:
    return (status.st_dev, status.st_ino, status.st_mode, status.st_size, status.st_mtime_ns, status.st_ctime_ns)


@dataclass(frozen=True)
class _Export:
    path: Path
    identity: tuple[int, ...]

    def check(self) -> os.stat_result:
        try:
            status = self.path.lstat()
        except OSError:
            raise OSError(_CHANGED) from None
        if _identity(status) != self.identity:
            raise OSError(_CHANGED)
        return status


def _open_readonly(path: str, flags: int) -> int:
    # A replaced file must not turn the open into a symlink traversal or a blocking pipe open.
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))


class _ExportFile(io.FileIO):
    def __init__(self, export: _Export):
        self._export = export
        super().__init__(export.path, "r", opener=_open_readonly)
        try:
            self._check()
        except BaseException:
            self.close()
            raise

    def _check(self) -> None:
        # A pathname check alone cannot tell which file the open actually got.
        if _identity(os.fstat(self.fileno())) != self._export.identity:
            raise OSError(_CHANGED)
        self._export.check()

    def read(self, size: int = -1) -> bytes:
        self._check()
        data = super().read(size)
        self._check()
        return data


class _ExportReader(AbstractFileSystem):
    protocol = "pseudogate-export"
    cachable = False  # Each locked connection owns a different set of file identities.

    def __init__(self, exports: dict[str, _Export]):
        super().__init__()
        self._exports = exports

    def _export(self, path: str) -> _Export:
        try:
            return self._exports[path]
        except KeyError:
            raise FileNotFoundError("Export is not served.") from None

    def info(self, path: str, **kwargs) -> dict:
        status = self._export(path).check()
        return {"name": path, "type": "file", "size": status.st_size, "mtime": status.st_mtime}

    def glob(self, path: str, **kwargs) -> list[str]:
        self._export(path).check()
        return [path]

    def open(self, path: str, mode: str = "rb", **kwargs) -> _ExportFile:
        if mode != "rb":
            raise PermissionError("Exports are read-only.")
        export = self._export(path)
        export.check()
        return _ExportFile(export)

    def modified(self, path: str) -> datetime:
        return datetime.fromtimestamp(self._export(path).check().st_mtime, timezone.utc)


class FilesBackend(DuckDBBackend):
    """One view per supported file directly in the folder, with no rescan after startup."""

    def load_catalog(self, schemas: list[str]) -> Catalog:
        catalog = super().load_catalog(schemas)
        for table in catalog.tables:
            for column in table.columns:
                column.sample_as_json = is_nested_type(column.type) and not is_json_type(column.type)
        return catalog

    def _database_error(self, error, *, query: bool = False) -> DatabaseError:
        if _CHANGED in str(error):
            return DatabaseError(_CHANGED)
        # Conversion and read errors can quote the file's raw rows, even in names-only mode.
        return DatabaseError(
            "File query details were withheld. Check the query and the served files.",
            type_error=query and isinstance(error, self._duckdb.BinderException) and self._type_error(error),
        )

    def _connect(self, path: str):
        folder = Path(path).resolve()
        candidates: dict[str, _Export] = {}
        for file in sorted(folder.iterdir()):
            if file.suffix.lower() not in _READERS:
                continue
            try:
                status = file.lstat()
            except OSError as error:
                logger.warning("Skipping %r: file could not be opened (%s)", file.name, type(error).__name__)
                continue
            if stat.S_ISLNK(status.st_mode):
                logger.warning("Skipping %r: symbolic links are not served", file.name)
                continue
            if not stat.S_ISREG(status.st_mode):
                continue
            table = re.sub(r"[^a-z0-9_]", "_", file.stem.lower())
            if table in candidates:
                raise ValueError(f"Files {candidates[table].path.name!r} and {file.name!r} both map to table {table!r}")
            candidates[table] = _Export(file, _identity(status))

        con = self._duckdb.connect(
            ":memory:",
            config={"autoinstall_known_extensions": False, "autoload_known_extensions": False, "temp_directory": ""},
        )
        try:
            # DuckDB gets exact reader addresses, not pathname patterns it could expand.
            addresses = {
                table: f"{_ExportReader.protocol}://{index}{export.path.suffix.lower()}"
                for index, (table, export) in enumerate(candidates.items())
            }
            con.register_filesystem(_ExportReader({uri: candidates[table] for table, uri in addresses.items()}))
            if con.execute("SELECT 1 FROM duckdb_settings() WHERE name = 'enable_external_file_cache'").fetchone():
                con.execute("SET enable_external_file_cache = false")
            self.served_files: dict[str, Path] = {}
            for table, export in candidates.items():
                reader, options = _READERS[export.path.suffix.lower()]
                source = f"{reader}('{addresses[table]}'{options})"
                try:
                    # Count each column so binding alone does not accept an export whose later rows fail.
                    con.execute(f"SELECT count(COLUMNS(*)) FROM {source}")
                    con.execute(f'CREATE VIEW "{table}" AS SELECT * FROM {source}')
                except self._duckdb.Error as error:
                    # Reader errors can quote rows from the file; only log the filename and error class.
                    logger.warning("Skipping %r: DuckDB could not read it (%s)", export.path.name, type(error).__name__)
                else:
                    self.served_files[table] = export.path
            con.execute("SET allowed_paths = $1", [[addresses[table] for table in self.served_files]])
            con.execute("SET enable_external_access = false")
            con.execute("SET lock_configuration = true")
        except BaseException:
            con.close()
            raise
        return con
