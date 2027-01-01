"""Trusted editor gateway interfaces. Not a Python sandbox."""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from collections.abc import Collection, Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from pathlib import Path
from threading import Event, Lock
from typing import Literal, TypedDict
from uuid import uuid4

from sqlglot.errors import TokenError

from . import _editor_receipt, cli as _cli
from .audit import Entry
from .backends import DatabaseError, PostgresLimitsError, UnsafeRoleError
from .config import Settings, load_settings
from .connection import ConnectionNameError as _ConnectionNameError
from .connection import InvalidStoredKey
from .detect import JSON_KEYS
from .diagnostics import ValidationError
from .extras import MissingExtra
from .freetext import DetectionError
from .gateway import Gateway as _Gateway
from .gateway import GatewayError as _GatewayError
from .server import _editor_tool_specs

__all__ = [
    "API_VERSION", "CAPABILITIES", "EditorGateway", "EditorStartupError", "ToolReply", "open_gateway",
    "PHASE1_PROFILE", "PHASE1_PROFILE_VERSION", "PHASE1_ENGINE", "PHASE1_CAPABILITIES",
    "Phase1Failure", "Phase1Session", "ProtectionState", "open_phase1",
]

API_VERSION = 1
CAPABILITIES = ("mcp_tools", "structured_refusals")
_CALLS = {
    "list_tables": _Gateway.list_tables,
    "schema": _Gateway.schema,
    "describe_table": _Gateway.describe_table,
    "run_query": _Gateway.run_query,
}
_logger = logging.getLogger("pseudogate")


class _Success(TypedDict):
    ok: Literal[True]
    text: str


class _Refusal(TypedDict):
    ok: Literal[False]
    reason: str | None
    message: str


ToolReply = _Success | _Refusal


class EditorStartupError(RuntimeError):
    """The configured gateway could not start. No direct connection should be tried."""


class EditorGateway:
    """Only sanitized MCP replies and tool definitions are public on this handle."""

    def __init__(self, gateway: _Gateway):
        self.__gateway: _Gateway | None = gateway

    async def tool_specs(self, *, schema_search: bool = False) -> list[dict]:
        """Keep the v1 argument list unless the client supports optional schema search."""
        if self.__gateway is None:
            raise RuntimeError("The editor gateway is closed.")
        return _editor_tool_specs(self.__gateway, schema_search=schema_search)

    def list_tables(self) -> ToolReply:
        return self._call("list_tables")

    def schema(
        self, search: str | list[str] = "", offset: int = 0, *, catalog: bool = False, version: str = "",
        protection: bool = False,
    ) -> ToolReply:
        if type(protection) is not bool:
            raise ValueError("protection requires a boolean")
        return self._call("schema", search, offset, catalog, version, "", protection)

    def describe_table(self, table: str) -> ToolReply:
        return self._call("describe_table", table)

    def run_query(self, sql: str, *, estimate_only: bool = False) -> ToolReply:
        if type(estimate_only) is not bool:
            raise ValueError("estimate_only requires a boolean")
        if estimate_only:
            return self._call("run_query", sql, None, None, True)
        return self._call("run_query", sql)

    def _call(self, tool: str, *args: str | list[str] | int | None) -> ToolReply:
        if self.__gateway is None:
            return {"ok": False, "reason": None, "message": "The editor gateway is closed."}
        try:
            return {"ok": True, "text": _CALLS[tool](self.__gateway, *args)}
        except _GatewayError as error:
            try:
                message = self.__gateway._checked(str(error))
            except _GatewayError as withheld:
                return {"ok": False, "reason": None, "message": str(withheld)}
            return {"ok": False, "reason": error.reason, "message": message}
        except Exception as error:
            # Unexpected engine or driver errors can include SQL or credentials.
            _logger.error("editor tool %s failed: %s", tool, type(error).__name__)
            return {"ok": False, "reason": None, "message": "The gateway could not complete this tool call."}

    def _close(self) -> None:
        gateway, self.__gateway = self.__gateway, None
        if gateway is not None:
            _cli._close(gateway, drain_workers=True)


@contextmanager
def open_gateway(*, config: str | Path | None = None) -> Iterator[EditorGateway]:
    """Open the configured gateway without starting an MCP transport."""
    args = _cli.parse_args([])
    if config is not None:
        args.config = str(config)
    try:
        source = _cli.apply_source(args, os.environ)
    except _ConnectionNameError:
        raise EditorStartupError("Set PSEUDOGATE_CONNECTION to a valid connection name or leave it unset.") from None
    except ValueError:
        raise EditorStartupError("Set PSEUDOGATE_SOURCE to a source pseudogate reads.") from None
    if source is None:
        raise EditorStartupError("No database is configured. Set PSEUDOGATE_SOURCE before starting the editor.")
    with ExitStack() as stack:
        try:
            demo_folder = None
            if args.demo:
                demo_folder = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="pseudogate-editor-demo-")))
            gateway = _cli.build_gateway(args, demo_folder=demo_folder)
        except Exception as error:
            _logger.error("editor gateway startup failed: %s", type(error).__name__)
            raise EditorStartupError("The configured gateway could not start. Run pseudogate check in your terminal.") from None
        editor = EditorGateway(gateway)
        stack.callback(editor._close)
        _cli._serving(gateway)
        yield editor


PHASE1_PROFILE = "editor-postgres-phase1"
PHASE1_PROFILE_VERSION = 1
PHASE1_ENGINE = "postgres"
PHASE1_CAPABILITIES = (
    "configured_session", "protection_state", "protected_catalog", "protected_read",
    "structured_failure", "activity_receipts",
)

_NEXT_STEP = {
    "incompatible_profile": "install_compatible_build",
    "source_unavailable": "check_connection",
    "invalid_sql": "edit_select",
    "read_only": "use_select",
    "unknown_table": "refresh_catalog",
    "protection_unavailable": "restore_required_protection",
    "timeout": "narrow_query",
    "cancelled": "none",
    "session_closed": "reopen_session",
    "gateway_error": "check_gateway",
}
_REFUSAL_CODE = {"parse": "invalid_sql", "read-only": "read_only", "unknown-table": "unknown_table"}
_Operation = Literal["negotiate", "open", "close", "catalog", "read"]
_Detector = Literal["off", "patterns", "model"]


class _TextCleaning(TypedDict):
    detector: _Detector
    scope: Literal["none", "marked_columns", "all_returned_text"]


class _EmptyExemptions(TypedDict):
    state: Literal["available"]
    value: list[dict]


class ProtectionState(TypedDict):
    mode: Literal["standard", "strict"]
    detection: Literal["off", "names"]
    token_scope: Literal["configured_key", "session"]
    text_cleaning: _TextCleaning
    owner_exemptions: _EmptyExemptions


class _TableRef(TypedDict):
    schema: str
    table: str


class _Link(TypedDict):
    session_id: str | None
    turn_id: str | None
    action_id: str
    query_id: str | None


def _link(action_id: str, session_id: str | None = None, turn_id: str | None = None, *, read: bool = False) -> _Link:
    if not re.fullmatch(r"act_[0-9a-f]{32}", action_id) or (
        turn_id is not None and not re.fullmatch(r"trn_[0-9a-f]{32}", turn_id)
    ):
        raise ValueError("Use opaque action and turn IDs from the trusted caller.")
    return {"session_id": session_id, "turn_id": turn_id, "action_id": action_id,
            "query_id": f"qry_{uuid4().hex}" if read else None}


class Phase1Failure(RuntimeError):
    """A fixed contract failure. Driver and legacy tool messages are not part of the event."""

    def __init__(self, operation: _Operation, link: _Link, code: str, *, receipt: dict | None = None):
        code = code if code in _NEXT_STEP else "gateway_error"
        super().__init__(code)
        self.event = {"kind": "failed", "operation": operation, "link": link,
                      "failure": {"code": code, "next_step": _NEXT_STEP[code]}, "receipt": receipt}


def _protection(gateway: _Gateway, settings: Settings) -> ProtectionState:
    def detector(cleaner) -> _Detector:
        return "model" if cleaner.finds_names else "patterns"

    if gateway.cleaner is not None:
        cleaning: _TextCleaning = {"detector": detector(gateway.cleaner), "scope": "all_returned_text"}
    elif any(c.detected == JSON_KEYS for table in gateway.catalog.tables for c in table.columns):
        cleaning = {"detector": "patterns", "scope": "marked_columns"}
    else:
        cleaning = {"detector": "off", "scope": "none"}
    return {"mode": "strict" if settings.strict else "standard",
            "detection": "names" if settings.detect == "names" else "off",
            "token_scope": "session" if gateway.random_key else "configured_key",
            "text_cleaning": cleaning, "owner_exemptions": {"state": "available", "value": []}}


_suppress_parser_diagnostics = ContextVar("suppress_parser_diagnostics", default=False)


def _allow_parser_diagnostic(_record: logging.LogRecord) -> bool:
    return not _suppress_parser_diagnostics.get()


# SQLGlot can log raw SQL before a refusal. Keep the filter list stable during emission
# and scope suppression to the call so concurrent legacy tools still log as before.
logging.getLogger("sqlglot").addFilter(_allow_parser_diagnostic)


@contextmanager
def _without_parser_diagnostics() -> Iterator[None]:
    token = _suppress_parser_diagnostics.set(True)
    try:
        yield
    finally:
        _suppress_parser_diagnostics.reset(token)


def _close_phase1_gateway(gateway: _Gateway) -> None:
    try:
        _cli._close(gateway, drain_workers=True)
    except Exception as error:
        _logger.error("Phase 1 editor cleanup failed: %s", type(error).__name__)
        raise RuntimeError("The Phase 1 editor could not finish cleanup.") from None


class Phase1Session:
    """A configured, serial trusted handle. Close waits for an admitted call; it is not cancel."""

    def __init__(
        self, gateway: _Gateway, settings: Settings, protection: ProtectionState, action_id: str,
        receipt_log: str | Path | None,
    ):
        self.__gateway: _Gateway | None = gateway
        self.__settings = settings
        self.__protection = protection
        self.__action_id = action_id
        self.__session_id = f"ses_{uuid4().hex}"
        self.__lock = Lock()
        self.__closing = Event()
        self.__receipt_log = None if receipt_log is None else _editor_receipt.ReceiptLog(receipt_log)

    @property
    def opened(self) -> dict:
        return {"kind": "session_opened", "link": _link(self.__action_id, self.__session_id),
                "source": {"engine": PHASE1_ENGINE, "state": "configured"},
                "protection": {**self.__protection, "text_cleaning": self.__protection["text_cleaning"].copy(),
                               "owner_exemptions": {"state": "available", "value": []}}}

    def schema(self, *, action_id: str, turn_id: str | None = None) -> dict:
        return self._call("catalog", "schema", action_id, turn_id)

    def describe_table(self, table: str | _TableRef, *, action_id: str, turn_id: str | None = None) -> dict:
        ref: str | tuple[str, str] = ""
        if isinstance(table, str):
            ref = table
        elif (isinstance(table, dict) and table.keys() == {"schema", "table"}
              and isinstance(table["schema"], str) and isinstance(table["table"], str)):
            ref = (table["schema"], table["table"])
        return self._call("read", "describe_table", action_id, turn_id, table=ref)

    def run_query(self, sql: str, *, action_id: str, turn_id: str | None = None) -> dict:
        return self._call("read", "run_query", action_id, turn_id, sql=sql)

    def _call(
        self, operation: _Operation, tool: str, action_id: str, turn_id: str | None, *,
        sql: str = "", table: str | tuple[str, str] = "",
    ) -> dict:
        with self.__lock:
            gateway = self.__gateway
            if gateway is None or self.__closing.is_set():
                raise Phase1Failure(operation, _link(action_id, self.__session_id, turn_id), "session_closed")
            link = _link(action_id, self.__session_id, turn_id, read=operation == "read")
            if gateway.audit is not None:
                raise Phase1Failure(operation, link, "protection_unavailable")
            entry = Entry(tool, sql if tool == "run_query" else None, executions=[])
            code = None
            unsafe_metadata = False
            try:
                if _protection(gateway, self.__settings) != self.__protection:
                    code = "protection_unavailable"
                elif operation == "catalog":
                    # The cached catalog must not survive a lost PostgreSQL session.
                    gateway.backend.check_connection()
                    payload = {"kind": "catalog", "tables": _editor_receipt.catalog_tables(
                        gateway.catalog, clean_text=gateway.cleaner is not None,
                    )}
                else:
                    with _without_parser_diagnostics():
                        if tool == "run_query":
                            reply = gateway.run_query(sql, entry=entry)
                        else:
                            reply = gateway.describe_table(table, clean_table_notes=True, entry=entry)
                    payload = {"kind": "protected_read", "reply": {"ok": True, "text": reply}}
                if code is None and _protection(gateway, self.__settings) != self.__protection:
                    code = "protection_unavailable"
            except TokenError:
                code = "invalid_sql"
            except _editor_receipt.ReceiptUnavailable:
                unsafe_metadata = True
            except _GatewayError as error:
                code = error.editor_code or _REFUSAL_CODE.get(error.reason, "gateway_error")
            except DatabaseError as error:
                code = error.editor_code or "gateway_error"
            except Exception:
                _logger.error("Phase 1 editor %s failed", tool)
                code = "gateway_error"
            if unsafe_metadata:
                raise Phase1Failure(operation, link, "protection_unavailable")
            if code == "source_unavailable" or gateway.backend.connection_closed:
                self.__closing.set()
                code = "source_unavailable"

            try:
                receipt = _editor_receipt.make_receipt(
                    entry, catalog=operation == "catalog", code=code, cleans_all_text=gateway.cleaner is not None,
                )
                if not receipt:
                    raise _editor_receipt.ReceiptUnavailable("A receipt is required.")
                failure = Phase1Failure(operation, link, code, receipt=receipt) if code is not None else None
                event = failure.event if failure is not None else {**payload, "link": link, "receipt": receipt}
                metadata = {key: value for key, value in event.items() if key != "reply"}
                gateway._checked(json.dumps(metadata, allow_nan=False, ensure_ascii=False))
                if self.__receipt_log is not None:
                    self.__receipt_log.write_event(event)
            except Exception:
                _logger.error("Phase 1 editor could not complete a safe activity receipt")
                event = None
            if event is None:
                raise Phase1Failure(operation, link, "gateway_error")
            if failure is not None:
                raise failure
            return event

    def close(self, *, action_id: str) -> dict:
        link = _link(action_id, self.__session_id)
        self.__closing.set()
        with self.__lock:
            if self.__gateway is None and self.__receipt_log is None:
                raise Phase1Failure("close", link, "session_closed")
            try:
                self._close_locked()
            except RuntimeError:
                raise Phase1Failure("close", link, "gateway_error") from None
        return {"kind": "session_closed", "link": link}

    def _close_locked(self) -> None:
        try:
            if self.__gateway is not None:
                _close_phase1_gateway(self.__gateway)
                self.__gateway = None
        finally:
            if self.__receipt_log is not None:
                log, self.__receipt_log = self.__receipt_log, None
                try:
                    log.close()
                except OSError:
                    raise RuntimeError("The Phase 1 editor could not close its receipt log.") from None

    def _cleanup(self) -> None:
        self.__closing.set()
        with self.__lock:
            self._close_locked()


@contextmanager
def open_phase1(
    *, action_id: str, required_protection: ProtectionState, required_capabilities: Collection[str],
    config: str | Path | None = None, profile: str = PHASE1_PROFILE, profile_version: int = PHASE1_PROFILE_VERSION,
    editor_api_version: int = API_VERSION, engine: str = PHASE1_ENGINE, receipt_log: str | Path | None = None,
) -> Iterator[Phase1Session]:
    """Admit the PostgreSQL profile and require the owner's exact effective protection.

    Configuration comes from the same trusted inputs as open_gateway. For a refusal's
    connection or configuration details, use the existing terminal `pseudogate check`.
    """
    link = _link(action_id)
    if (
        profile != PHASE1_PROFILE or engine != PHASE1_ENGINE
        or type(profile_version) is not int or profile_version != PHASE1_PROFILE_VERSION
        or type(editor_api_version) is not int or editor_api_version != API_VERSION
        or not set(required_capabilities).issubset(PHASE1_CAPABILITIES)
    ):
        raise Phase1Failure("negotiate", link, "incompatible_profile")
    args = _cli.parse_args([])
    if config is not None:
        args.config = str(config)
    try:
        source = _cli.apply_source(args, os.environ)
    except ValueError:
        raise Phase1Failure("open", link, "source_unavailable") from None
    if source is None:
        raise Phase1Failure("open", link, "source_unavailable")
    if source.kind != PHASE1_ENGINE:
        raise Phase1Failure("open", link, "incompatible_profile")
    try:
        settings = load_settings(args.config)
    except (ValueError, OSError):
        raise Phase1Failure("open", link, "protection_unavailable") from None
    # Value scans can fall back to name detection after an unreadable sample. The legacy audit
    # retains SQL. Neither is compatible with asserting this slice's effective policy.
    if settings.phi or settings.public or settings.audit_log is not None or settings.detect not in ("off", "names"):
        raise Phase1Failure("open", link, "protection_unavailable")
    try:
        gateway = _cli.build_gateway(args, settings=settings, postgres_reconnect=False, value_hints=False)
    except MissingExtra as error:
        code = "incompatible_profile" if error.extra == "postgres" else "protection_unavailable"
        raise Phase1Failure("open", link, code) from None
    except (PostgresLimitsError, UnsafeRoleError, InvalidStoredKey, DetectionError, ValidationError):
        raise Phase1Failure("open", link, "protection_unavailable") from None
    except Exception as error:
        _logger.error("Phase 1 editor startup failed: %s", type(error).__name__)
        code = "source_unavailable" if type(error).__module__.startswith("psycopg") else "gateway_error"
        raise Phase1Failure("open", link, code) from None
    session = None
    failed = False
    try:
        protection = _protection(gateway, settings)
        if protection != required_protection:
            raise Phase1Failure("open", link, "protection_unavailable")
        try:
            _cli._serving(gateway)
        except Exception as error:
            _logger.error("Phase 1 editor startup failed: %s", type(error).__name__)
            raise Phase1Failure("open", link, "gateway_error") from None
        try:
            session = Phase1Session(gateway, settings, protection, action_id, receipt_log)
        except (OSError, ValueError):
            raise Phase1Failure("open", link, "gateway_error") from None
        yield session
    except BaseException:
        failed = True
        raise
    finally:
        try:
            if session is None:
                _close_phase1_gateway(gateway)
            else:
                session._cleanup()
        except RuntimeError:
            if not failed:
                raise
