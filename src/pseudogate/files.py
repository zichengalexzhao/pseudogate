"""Serve one folder of exports through the DuckDB backend."""

from __future__ import annotations

import errno
import hashlib
import io
import logging
import os
import re
import stat
from collections.abc import Callable
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import NoReturn

from fsspec import AbstractFileSystem

from .backends import HINT_SECONDS, DatabaseError, DuckDBBackend, QueryTimeout, _Deadline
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
_BLOCK_SIZE = 1024 * 1024


def _identity(status: os.stat_result) -> tuple[int, ...]:
    return (status.st_dev, status.st_ino, status.st_mode, status.st_size, status.st_mtime_ns, status.st_ctime_ns)


@dataclass
class _Export:
    path: Path
    identity: tuple[int, ...]
    fingerprints: tuple[bytes, ...] = ()
    changed: bool = False

    def refuse(self) -> NoReturn:
        self.changed = True
        raise OSError(_CHANGED) from None

    def check(self) -> os.stat_result:
        if self.changed:
            raise OSError(_CHANGED)
        try:
            status = self.path.lstat()
        except OSError:
            self.refuse()
        if _identity(status) != self.identity:
            self.refuse()
        return status


def _open_readonly(path: str, flags: int) -> int:
    # A replaced file must not turn the open into a symlink traversal or a blocking pipe open.
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))


def _read_exact(read: Callable[[int], bytes], size: int) -> bytes:
    data = read(size)
    if len(data) != size:
        raise OSError("Could not read a complete block from the export.")
    return data


class _ExportFile(io.FileIO):
    def __init__(self, export: _Export, check_deadline: Callable[[], None] | None = None):
        self._export = export
        self._check_deadline = check_deadline
        export.check()
        try:
            super().__init__(export.path, "r", opener=_open_readonly)
        except OSError as error:
            if error.errno in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP}:
                export.refuse()
            export.check()
            raise
        try:
            self._check()
        except BaseException:
            self.close()
            raise

    def _check(self) -> int:
        if self._check_deadline is not None:
            self._check_deadline()
        # A pathname check alone cannot tell which file the open actually got.
        status = os.fstat(self.fileno())
        if _identity(status) != self._export.identity:
            self._export.refuse()
        self._export.check()
        return status.st_size

    def _block(self, start: int, end: int) -> bytes:
        if self._check_deadline is not None:
            self._check_deadline()
        super().seek(start)
        # DuckDB 1.2 does not check the positional read's count. Do not give it a
        # partial block that should be present within the checked file.
        return _read_exact(super().read, min(_BLOCK_SIZE, end - start))

    def fingerprints(self) -> tuple[bytes, ...]:
        end = self._check()
        fingerprints = tuple(
            hashlib.sha256(self._block(start, end)).digest() for start in range(0, end, _BLOCK_SIZE)
        )
        self._check()
        return fingerprints

    def read(self, size: int = -1) -> bytes:
        end = self._check()
        offset = self.tell()
        remaining = max(0, end - offset)
        count = remaining if size < 0 else min(size, remaining)
        if not count:
            return b""
        stop = offset + count
        blocks = []
        # The check at binding cannot vouch for bytes a writer changes afterwards.
        # Verify blocks on this descriptor and return slices of those same bytes.
        for index in range(offset // _BLOCK_SIZE, (stop - 1) // _BLOCK_SIZE + 1):
            start = index * _BLOCK_SIZE
            data = self._block(start, end)
            if hashlib.sha256(data).digest() != self._export.fingerprints[index]:
                self._export.refuse()
            blocks.append(data[max(offset - start, 0):stop - start])
        super().seek(stop)
        self._check()
        return b"".join(blocks)


class _ExportReader(AbstractFileSystem):
    protocol = "pseudogate-export"
    cachable = False  # Each connection has a separate active statement deadline.

    def __init__(self, exports: dict[str, _Export]):
        super().__init__()
        self._exports = exports
        self.deadline: _Deadline | None = None

    @contextmanager
    def query_scope(self, deadline: _Deadline):
        self.deadline = deadline
        try:
            with deadline:
                yield deadline
        finally:
            self.deadline = None

    def _check_deadline(self) -> None:
        # DuckDB's interrupt flag cannot stop the Python filesystem callback.
        deadline = self.deadline
        if deadline is not None and deadline.fired:
            raise TimeoutError("The export read ran past the query deadline.")

    def _export(self, path: str) -> _Export:
        try:
            return self._exports[path]
        except KeyError:
            raise FileNotFoundError("Export is not served.") from None

    def info(self, path: str, **kwargs) -> dict:
        status = self._export(path).check()
        return {"name": path, "type": "file", "size": status.st_size, "mtime": status.st_mtime}

    def glob(self, path: str, **kwargs) -> list[str]:
        export = self._export(path)
        # Bind against the whole checked input, including blocks a filtered query will not read.
        with _ExportFile(export, self._check_deadline) as file:
            if file.fingerprints() != export.fingerprints:
                export.refuse()
        return [path]

    def open(self, path: str, mode: str = "rb", **kwargs) -> _ExportFile:
        if mode != "rb":
            raise PermissionError("Exports are read-only.")
        return _ExportFile(self._export(path), self._check_deadline)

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

    def _query_scope(self, deadline: _Deadline):
        return self._reader.query_scope(deadline)

    def hint_rows(self, sql: str, rows: int) -> list[tuple]:
        seconds = min(HINT_SECONDS, self.timeout)
        deadline = _Deadline(self._hint_con, seconds)
        with self._hint_lock:
            try:
                with self._hint_reader.query_scope(deadline):
                    return self._fetch_result(self._hint_con, sql, None, rows).rows
            except self._duckdb.Error as error:
                if deadline.fired:
                    raise QueryTimeout(seconds) from None
                raise self._database_error(error) from None

    def close(self) -> None:
        with self._hint_lock:
            try:
                self._hint_con.close()
            finally:
                self._con.close()

    def _database_error(self, error, *, query: bool = False) -> DatabaseError:
        if _CHANGED in str(error):
            return DatabaseError(_CHANGED)
        # Conversion and read errors can quote the file's raw rows, even in names-only mode.
        return DatabaseError(
            "File query details were withheld. Check the query and the served files.",
            type_error=query and isinstance(error, self._duckdb.BinderException) and self._type_error(error),
        )

    def _add_lane(self, stack: ExitStack, exports: dict[str, _Export]):
        con = stack.enter_context(closing(self._duckdb.connect(
            ":memory:",
            config={"autoinstall_known_extensions": False, "autoload_known_extensions": False, "temp_directory": ""},
        )))
        reader = _ExportReader(exports)
        con.register_filesystem(reader)
        if con.execute("SELECT 1 FROM duckdb_settings() WHERE name = 'enable_external_file_cache'").fetchone():
            con.execute("SET enable_external_file_cache = false")
        return con, reader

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

        with ExitStack() as stack:
            # Each in-memory database owns its filesystem, but both consult the same startup checks and refusal state.
            exports: dict[str, _Export] = {}
            con, self._reader = self._add_lane(stack, exports)
            self._hint_con, self._hint_reader = self._add_lane(stack, exports)
            self.served_files: dict[str, Path] = {}
            for index, (table, export) in enumerate(candidates.items()):
                suffix = export.path.suffix.lower()
                # DuckDB gets exact reader addresses, not pathname patterns it could expand.
                address = f"{_ExportReader.protocol}://{index}{suffix}"
                reader, options = _READERS[suffix]
                source = f"{reader}('{address}'{options})"
                agent_view_created = False
                try:
                    with _ExportFile(export) as file:
                        export.fingerprints = file.fingerprints()
                    exports[address] = export
                    # Count each column so binding alone does not accept an export whose later rows fail.
                    con.execute(f"SELECT count(COLUMNS(*)) FROM {source}")
                    view = f'CREATE VIEW "{table}" AS SELECT * FROM {source}'
                    con.execute(view)
                    agent_view_created = True
                    self._hint_con.execute(view)
                except (OSError, self._duckdb.Error) as error:
                    exports.pop(address, None)
                    if agent_view_created:
                        con.execute(f'DROP VIEW main."{table}"')
                    # Reader errors can quote rows from the file; only log the filename and error class.
                    logger.warning("Skipping %r: DuckDB could not read it (%s)", export.path.name, type(error).__name__)
                else:
                    self.served_files[table] = export.path
            for lane in (con, self._hint_con):
                lane.execute("SET allowed_paths = $1", [list(exports)])
                lane.execute("SET enable_external_access = false")
                lane.execute("SET lock_configuration = true")
            stack.pop_all()
        return con
