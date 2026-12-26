"""``pseudogate serve-pg``: the gateway at an address any Postgres client can connect to.

This speaks version 3 of the PostgreSQL wire protocol: the startup and SSL handshake,
SCRAM-SHA-256 password authentication, and the simple and extended query protocols. What
each statement does is pgsession's business; this module moves messages.

The server listens on 127.0.0.1 unless told otherwise. It offers SCRAM-SHA-256 and no
other method, so the password never crosses the connection; with a certificate and key it
also offers TLS and then refuses connections that do not use it.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import logging
import secrets
import socket
import ssl
import stringprep
import struct
import threading
import unicodedata

from .gateway import Gateway
from .pgcatalog import CatalogCopy
from .fakes import shown_tokens
from .pgsession import (
    SERVER_VERSION,
    Notice,
    Outcome,
    PgError,
    Portal,
    Session,
    encode_fields,
    split_statements,
)
from .pgtypes import TEXT, UnsupportedBinary, binary_value, text_value, type_name
from .phi import STAND_IN_RULE

logger = logging.getLogger("pseudogate")

PASSWORD_ENV = "PSEUDOGATE_PG_PASSWORD"
MIN_PASSWORD_CHARS = 16
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 5433  # beside, not on, a Postgres that may be running on 5432

PROTOCOL_3 = 3 << 16
SSL_REQUEST = 80877103
GSS_REQUEST = 80877104
CANCEL_REQUEST = 80877102
MAX_STARTUP_BYTES = 10_000
MAX_MESSAGE_BYTES = 16 * 1024 * 1024
AUTH_SECONDS = 30  # a client that has not signed in by then is dropped, however it paces its bytes
MAX_CONNECTIONS = 64
SCRAM_ITERATIONS = 4096
SEND_BUFFER_BYTES = 64 * 1024


class ProtocolViolation(Exception):
    """The client broke the protocol; the connection is closed after a FATAL error."""


class _Closed(Exception):
    pass


# ---- SCRAM-SHA-256 (RFC 5802 and RFC 7677) ----------------------------------------------


def saslprep(password: str) -> str:
    """SASLprep (RFC 4013) as Postgres applies it: a password it rejects is used as is."""
    mapped = "".join(
        " " if stringprep.in_table_c12(c) else c for c in password if not stringprep.in_table_b1(c)
    )
    normalized = unicodedata.normalize("NFKC", mapped)
    if not normalized:
        return password
    prohibited = (
        stringprep.in_table_c12, stringprep.in_table_c21_c22, stringprep.in_table_c3, stringprep.in_table_c4,
        stringprep.in_table_c5, stringprep.in_table_c6, stringprep.in_table_c7, stringprep.in_table_c8,
        stringprep.in_table_c9, stringprep.in_table_a1,
    )
    if any(check(c) for c in normalized for check in prohibited):
        return password
    if any(stringprep.in_table_d1(c) for c in normalized):
        if not (stringprep.in_table_d1(normalized[0]) and stringprep.in_table_d1(normalized[-1])):
            return password
        if any(stringprep.in_table_d2(c) for c in normalized):
            return password
    return normalized


class ScramVerifier:
    """What the server keeps of the password: a salt and two keys, never the password."""

    def __init__(self, password: str, *, iterations: int = SCRAM_ITERATIONS):
        self.salt = secrets.token_bytes(16)
        self.iterations = iterations
        salted = hashlib.pbkdf2_hmac("sha256", saslprep(password).encode("utf-8"), self.salt, iterations)
        self.stored_key = hashlib.sha256(_hmac(salted, b"Client Key")).digest()
        self.server_key = _hmac(salted, b"Server Key")


def _hmac(key: bytes, message: bytes) -> bytes:
    return hmac.new(key, message, hashlib.sha256).digest()


def _scram_attributes(text: str) -> dict[str, str]:
    attributes = {}
    for part in text.split(","):
        if len(part) < 2 or part[1] != "=":
            raise ProtocolViolation("malformed SCRAM message")
        attributes.setdefault(part[0], part[2:])
    return attributes


# ---- the server -------------------------------------------------------------------------


class TLSConfigError(ValueError):
    """A certificate and key could not be loaded for the Postgres endpoint."""

    def __init__(self, cert: str, key: str):
        self.cert, self.key = cert, key
        super().__init__(self.diagnostic())

    def diagnostic(self) -> str:
        return f"could not load the TLS certificate {self.cert} and key {self.key}; check that both files are readable and match"


class ListenError(OSError):
    """The Postgres endpoint could not bind its requested address."""

    def __init__(self, host: str, port: int):
        self.host, self.port = host, port
        super().__init__(self.diagnostic())

    def diagnostic(self) -> str:
        return f"could not listen on {self.host} port {self.port}; check the address and whether the port is already in use"


def open_tls(cert: str, key: str) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        context.load_cert_chain(cert, key)
    except (ssl.SSLError, OSError):
        raise TLSConfigError(cert, key) from None
    return context


def is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


class PgServer:
    """Listens for Postgres clients and serves each in its own thread."""

    def __init__(
        self,
        gateway: Gateway,
        *,
        password: str,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        tls: ssl.SSLContext | None = None,
        max_connections: int = MAX_CONNECTIONS,
    ):
        if len(password) < MIN_PASSWORD_CHARS:
            raise ValueError(f"the endpoint password must be at least {MIN_PASSWORD_CHARS} characters")
        self.gateway = gateway
        self.verifier = ScramVerifier(password)
        self.tls = tls
        self.max_connections = max_connections
        catalog = gateway.catalog
        self.copy = CatalogCopy(
            lambda: gateway.catalog,
            waiting=lambda: gateway.scan.waiting() if gateway.scan else frozenset(),
            dialect=catalog.dialect,
            database=catalog.database or "pseudogate",
            version=f"PostgreSQL {SERVER_VERSION} (pseudogate)",
            phi=gateway.phi,
            names_in_text=gateway.names_in_text,
        )
        try:
            info = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)[0]
            self._socket = socket.create_server(info[4][:2], family=info[0])
        except OSError:
            raise ListenError(host, port) from None
        self.host, self.port = self._socket.getsockname()[:2]
        self._lock = threading.Lock()
        self._connections: set[socket.socket] = set()
        self._closed = threading.Event()

    def serve_forever(self) -> None:
        if not is_loopback(self.host):
            logger.warning(
                "listening on %s, which other computers can reach%s",
                self.host,
                "" if self.tls else "; without --tls-cert, queries and results cross the network unencrypted",
            )
        logger.info("serving Postgres clients on %s port %d", self.host, self.port)
        while not self._closed.is_set():
            try:
                client, _ = self._socket.accept()
            except OSError:
                if self._closed.is_set():
                    return
                raise
            with self._lock:
                full = len(self._connections) >= self.max_connections
                if not full:
                    self._connections.add(client)
            if full:
                _refuse(client, "53300", "sorry, too many clients already")
                continue
            threading.Thread(target=self._serve, args=(client,), daemon=True, name="pseudogate-pg").start()

    def start(self) -> threading.Thread:
        """Serve in a background thread."""
        thread = threading.Thread(target=self.serve_forever, daemon=True, name="pseudogate-pg-listen")
        thread.start()
        return thread

    def close(self) -> None:
        self._closed.set()
        self._socket.close()
        with self._lock:
            for client in list(self._connections):
                try:
                    client.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def _serve(self, client: socket.socket) -> None:
        connection = Connection(self, client)
        try:
            connection.run()
        except (_Closed, ConnectionError, ssl.SSLError, TimeoutError, OSError):
            pass
        except Exception:
            logger.exception("Postgres connection failed")
        finally:
            connection.close()
            with self._lock:
                self._connections.discard(client)


def _refuse(client: socket.socket, code: str, message: str) -> None:
    try:
        client.sendall(_message(b"E", _error_fields("FATAL", code, message)))
    except OSError:
        pass
    client.close()


# ---- messages ---------------------------------------------------------------------------


def _message(kind: bytes, body: bytes = b"") -> bytes:
    return kind + struct.pack("!I", len(body) + 4) + body


def _cstring(text: str) -> bytes:
    return text.encode("utf-8").replace(b"\x00", b"") + b"\x00"


def _error_fields(
    severity: str, code: str, message: str, hint: str | None = None, routine: str | None = None
) -> bytes:
    body = b"S" + _cstring(severity) + b"V" + _cstring(severity) + b"C" + _cstring(code) + b"M" + _cstring(message)
    if hint:
        body += b"H" + _cstring(hint)
    if routine:
        body += b"R" + _cstring(routine)
    return body + b"\x00"


class _Reader:
    def __init__(self, data: bytes):
        self.data, self.at = data, 0

    def int16(self) -> int:
        return self._unpack("!h", 2)

    def int32(self) -> int:
        return self._unpack("!i", 4)

    def _unpack(self, fmt: str, size: int) -> int:
        if self.at + size > len(self.data):
            raise ProtocolViolation("message too short")
        (value,) = struct.unpack_from(fmt, self.data, self.at)
        self.at += size
        return value

    def bytes(self, size: int) -> bytes:
        if size < 0 or self.at + size > len(self.data):
            raise ProtocolViolation("message too short")
        value = self.data[self.at:self.at + size]
        self.at += size
        return value

    def cstring(self) -> str:
        end = self.data.find(b"\x00", self.at)
        if end < 0:
            raise ProtocolViolation("unterminated string in message")
        raw = self.data[self.at:end]
        self.at = end + 1
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            raise PgError("22021", "invalid byte sequence for encoding \"UTF8\"") from None


class Connection:
    def __init__(self, server: PgServer, client: socket.socket):
        self.server = server
        self.sock: socket.socket | ssl.SSLSocket = client
        self.out = bytearray()
        self.shown: set[str] = set()
        self.session: Session | None = None
        self.skipping = False  # after an error in the extended protocol, until Sync

    # ---- bytes ----

    def _recv(self, size: int) -> bytes:
        chunks, remaining = [], size
        while remaining:
            chunk = self.sock.recv(min(remaining, 1 << 16))
            if not chunk:
                raise _Closed
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def send(self, kind: bytes, body: bytes = b"", *, shown=()) -> None:
        self.out += _message(kind, body)
        if self.session is not None and self.session.gateway.phi:
            self.shown.update(shown)
        if len(self.out) >= SEND_BUFFER_BYTES:
            self.flush()

    def flush(self) -> None:
        if self.out:
            self.sock.sendall(self.out)
            self.out.clear()
            # A portal can hold rows that never reach the client, and a buffered send can fail.
            if self.session is not None and self.shown:
                self.session.gateway.show_stand_ins(self.shown)
                self.shown.clear()

    def close(self) -> None:
        try:
            self.flush()
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass

    def fatal(self, code: str, message: str) -> None:
        self.send(b"E", _error_fields("FATAL", code, message))
        self.flush()
        raise _Closed

    # ---- startup and authentication ----

    def run(self) -> None:
        # A deadline for the whole sign-in, not a timeout per read: a client that sends a
        # byte every few seconds would otherwise hold a connection slot without a password.
        deadline = threading.Timer(AUTH_SECONDS, self._drop)
        deadline.daemon = True
        deadline.start()
        try:
            params = self._startup()
            user = params.get("user")
            if not user:
                self.fatal("28000", "no PostgreSQL user name specified in startup packet")
            if params.get("replication", "false").lower() not in ("false", "off", "no", "0"):
                self.fatal("28000", "pseudogate does not accept replication connections")
            if self.server.tls and not isinstance(self.sock, ssl.SSLSocket):
                self.fatal("28000", "pseudogate requires an encrypted connection here: connect with sslmode=require")
            self._authenticate(user)
        finally:
            deadline.cancel()
        pid = secrets.randbelow(2**31 - 1) + 1
        self.session = Session(
            self.server.gateway, self.server.copy, user=user,
            application_name=params.get("application_name", ""), pid=pid,
        )
        self.send(b"R", struct.pack("!i", 0))
        for key, label in Session.REPORTED.items():
            self.send(b"S", _cstring(label) + _cstring(self.session.settings[key]))
        self.send(b"K", struct.pack("!ii", pid, secrets.randbits(31)))
        if self.server.gateway.phi:
            self._notice(Notice("NOTICE", "00000", f"pseudogate serves this database in PHI mode. {STAND_IN_RULE}"))
        self._ready()
        self._loop()

    def _drop(self) -> None:
        """End a connection that is still signing in; its blocked read then fails."""
        try:
            # The plain socket's shutdown: SSLSocket's own would drop the TLS state under a
            # read in progress on another thread.
            socket.socket.shutdown(self.sock, socket.SHUT_RDWR)
        except OSError:
            pass

    def _startup(self) -> dict[str, str]:
        while True:
            length = struct.unpack("!i", self._recv(4))[0]
            if length < 8 or length > MAX_STARTUP_BYTES:
                raise _Closed  # no protocol to answer in yet
            body = self._recv(length - 4)
            code = struct.unpack_from("!i", body)[0]
            if code == SSL_REQUEST:
                if isinstance(self.sock, ssl.SSLSocket):
                    raise _Closed
                if self.server.tls is None:
                    self.sock.sendall(b"N")
                    continue
                self.sock.sendall(b"S")
                # Handshake after self.sock is the TLS socket, so the sign-in deadline can end it.
                self.sock = self.server.tls.wrap_socket(self.sock, server_side=True, do_handshake_on_connect=False)
                self.sock.do_handshake()
                continue
            if code == GSS_REQUEST:
                self.sock.sendall(b"N")
                continue
            if code == CANCEL_REQUEST:
                # Queries are not cancelled: each runs to its end, or to query_timeout.
                raise _Closed
            if code >> 16 != 3:
                self.fatal("0A000", f"unsupported frontend protocol {code >> 16}.{code & 0xFFFF}: server supports 3.0")
            reader = _Reader(body[4:])
            params, unknown = {}, []
            while reader.at < len(reader.data) and reader.data[reader.at] != 0:
                key = reader.cstring()
                value = reader.cstring()
                if key.startswith("_pq_."):
                    unknown.append(key)
                else:
                    params[key] = value
            if code & 0xFFFF or unknown:
                body = struct.pack("!ii", 0, len(unknown)) + b"".join(_cstring(k) for k in unknown)
                self.send(b"v", body)
            return params

    def _read_sasl_message(self) -> bytes:
        kind = self._recv(1)
        length = struct.unpack("!i", self._recv(4))[0]
        if kind != b"p" or length < 4 or length > MAX_STARTUP_BYTES:
            raise _Closed
        return self._recv(length - 4)

    def _authenticate(self, user: str) -> None:
        verifier = self.server.verifier
        self.send(b"R", struct.pack("!i", 10) + _cstring("SCRAM-SHA-256") + b"\x00")
        self.flush()
        reader = _Reader(self._read_sasl_message())
        mechanism = reader.cstring()
        if mechanism != "SCRAM-SHA-256":
            self.fatal("28000", "the client chose a SASL mechanism the server did not offer")
        size = reader.int32()
        client_first = reader.bytes(size).decode("utf-8", "replace")
        if not client_first.startswith(("n,", "y,")):
            self.fatal("28000", "channel binding is not supported; connect with channel_binding=disable or prefer")
        header_end = client_first.find(",", 2)
        if header_end < 0 or client_first[2:header_end]:
            self.fatal("28000", "SCRAM authorization identities are not supported")
        gs2_header = client_first[:header_end + 1]
        client_first_bare = client_first[header_end + 1:]
        attributes = _scram_attributes(client_first_bare)
        client_nonce = attributes.get("r", "")
        if not client_nonce or "m" in attributes:
            self.fatal("28000", "malformed SCRAM message")
        nonce = client_nonce + base64.b64encode(secrets.token_bytes(18)).decode()
        server_first = f"r={nonce},s={base64.b64encode(verifier.salt).decode()},i={verifier.iterations}"
        self.send(b"R", struct.pack("!i", 11) + server_first.encode())
        self.flush()

        client_final = self._read_sasl_message().decode("utf-8", "replace")
        without_proof, _, proof_part = client_final.rpartition(",p=")
        final = _scram_attributes(without_proof) if without_proof else {}
        expected_binding = base64.b64encode(gs2_header.encode()).decode()
        try:
            proof = base64.b64decode(proof_part, validate=True)
        except ValueError:
            proof = b""
        auth_message = f"{client_first_bare},{server_first},{without_proof}".encode()
        signature = _hmac(verifier.stored_key, auth_message)
        client_key = bytes(a ^ b for a, b in zip(proof, signature)) if len(proof) == len(signature) else b""
        if (
            final.get("c") != expected_binding
            or final.get("r") != nonce
            or not hmac.compare_digest(hashlib.sha256(client_key).digest(), verifier.stored_key)
        ):
            logger.info("Postgres client refused: wrong password")
            self.fatal("28P01", f'password authentication failed for user "{user}"')
        server_signature = base64.b64encode(_hmac(verifier.server_key, auth_message)).decode()
        self.send(b"R", struct.pack("!i", 12) + f"v={server_signature}".encode())

    # ---- queries ----

    def _ready(self) -> None:
        self.send(b"Z", self.session.status.encode())
        self.flush()

    def _loop(self) -> None:
        while True:
            kind = self._recv(1)
            length = struct.unpack("!i", self._recv(4))[0]
            if length < 4 or length > MAX_MESSAGE_BYTES:
                self.fatal("08P01", f"invalid message length {length}")
            body = self._recv(length - 4)
            if kind == b"X":
                raise _Closed
            if kind == b"S":
                self.skipping = False
                if self.session.status == "I":
                    self.session.portals.clear()
                self._ready()
                continue
            if kind == b"H":
                self.flush()
                continue
            if self.skipping and kind in b"PBDECd":
                continue
            self.session.in_hand = None
            try:
                handler = {
                    b"Q": self._query, b"P": self._parse, b"B": self._bind, b"D": self._describe,
                    b"E": self._execute, b"C": self._close_message, b"F": self._function_call,
                }.get(kind)
                if handler is None:
                    self.fatal("08P01", f"invalid frontend message type {kind[0]}")
                handler(_Reader(body))
            except ProtocolViolation as error:
                self.fatal("08P01", str(error))
            except PgError as error:
                self.session.fail()
                self.session.refused(error)
                self._error(error)
                if kind in b"QF":
                    self._ready()
                else:
                    self.skipping = True

    def _error(self, error: PgError) -> None:
        self.send(b"E", _error_fields(error.severity, error.code, error.message, error.hint, error.routine), shown=error.shown)

    def _notice(self, notice: Notice) -> None:
        self.send(b"N", _error_fields(notice.severity, notice.code, notice.message))

    def _query(self, reader: _Reader) -> None:
        text = reader.cstring()
        statements = split_statements(text)
        if not statements:
            self.send(b"I")
        for sql in statements:
            prepared = self.session.prepare(sql)
            outcome = self.session.run(prepared, sql)
            if outcome.fields is not None:
                self._row_description(outcome.fields, [])
            self._send_outcome(outcome, [], 0, 0)
        self._ready()

    def _function_call(self, reader: _Reader) -> None:
        self.session.in_hand = f"-- function call message for the function with oid {reader.int32()}"
        raise PgError(
            "0A000", "pseudogate does not accept function calls; send them as SELECT statements", reason="function-call"
        )

    def _parse(self, reader: _Reader) -> None:
        name = reader.cstring()
        sql = reader.cstring()
        count = reader.int16()
        oids = [reader.int32() for _ in range(count)]
        self.session.in_hand = sql
        if name and name in self.session.statements:
            raise PgError("42P05", f'prepared statement "{name}" already exists')
        self.session.statements[name] = self.session.prepare(sql, oids, extended=True)
        self.send(b"1")

    def _bind(self, reader: _Reader) -> None:
        portal_name = reader.cstring()
        statement_name = reader.cstring()
        param_formats = [reader.int16() for _ in range(reader.int16())]
        values = []
        for _ in range(reader.int16()):
            size = reader.int32()
            values.append(None if size == -1 else reader.bytes(size))
        result_formats = [reader.int16() for _ in range(reader.int16())]
        prepared = self.session.statements.get(statement_name)
        if prepared is None:
            raise PgError("26000", f'prepared statement "{statement_name}" does not exist')
        self.session.in_hand = prepared.sql
        if portal_name and portal_name in self.session.portals:
            raise PgError("42P03", f'cursor "{portal_name}" already exists')
        if len(param_formats) > 1 and len(param_formats) != len(values):
            raise ProtocolViolation(f"bind message has {len(param_formats)} parameter formats but {len(values)} parameters")
        if any(f not in (0, 1) for f in param_formats + result_formats):
            raise ProtocolViolation("unsupported format code")
        sql = self.session.bind(prepared, values, param_formats)
        self.session.portals[portal_name] = Portal(prepared, sql, result_formats)
        self.send(b"2")

    def _describe(self, reader: _Reader) -> None:
        target = reader.bytes(1)
        name = reader.cstring()
        if target == b"S":
            prepared = self.session.statements.get(name)
            if prepared is None:
                raise PgError("26000", f'prepared statement "{name}" does not exist')
            self.send(b"t", struct.pack("!h", len(prepared.param_oids)) + b"".join(
                struct.pack("!i", oid or TEXT) for oid in prepared.param_oids
            ))
            fields = self.session.describe(prepared)
            if fields is None:
                self.send(b"n")
            else:
                self._row_description(fields, [])
            return
        if target != b"P":
            raise ProtocolViolation("invalid DESCRIBE message subtype")
        portal = self._portal(name)
        self._run_portal(portal)
        if portal.outcome.fields is None:
            self.send(b"n")
        else:
            self._row_description(portal.outcome.fields, portal.formats)
        portal.described = True

    def _execute(self, reader: _Reader) -> None:
        name = reader.cstring()
        limit = reader.int32()
        portal = self._portal(name)
        self._run_portal(portal)
        portal.sent = self._send_outcome(portal.outcome, portal.formats, portal.sent, limit)

    def _close_message(self, reader: _Reader) -> None:
        target = reader.bytes(1)
        name = reader.cstring()
        if target == b"S":
            self.session.statements.pop(name, None)
        elif target == b"P":
            self.session.portals.pop(name, None)
        else:
            raise ProtocolViolation("invalid CLOSE message subtype")
        self.send(b"3")

    def _portal(self, name: str) -> Portal:
        portal = self.session.portals.get(name)
        if portal is None:
            raise PgError("34000", f'portal "{name}" does not exist')
        return portal

    def _run_portal(self, portal: Portal) -> None:
        if portal.outcome is None:
            portal.outcome = self.session.run(portal.statement, portal.sql)

    def _row_description(self, fields: list[tuple[str, int]], formats: list[int]) -> None:
        described = encode_fields(fields, formats)
        body = struct.pack("!h", len(described))
        for name, oid, length, fmt in described:
            body += _cstring(name) + struct.pack("!ihihih", 0, 0, oid, length, -1, fmt)
        self.send(b"T", body, shown=shown_tokens(fields))

    def _send_outcome(self, outcome: Outcome, formats: list[int], start: int, limit: int) -> int:
        """Send the rows from ``start`` (up to ``limit``, 0 for all) and the completion; return rows sent so far."""
        for notice in outcome.notices if start == 0 else []:
            self._notice(notice)
        for key, value in outcome.changed.items():
            self.send(b"S", _cstring(key) + _cstring(value))
        if outcome.empty:
            self.send(b"I")
            return start
        if outcome.fields is None:
            self.send(b"C", _cstring(outcome.tag))
            return start
        described = encode_fields(outcome.fields, formats)
        end = len(outcome.rows) if limit <= 0 else min(len(outcome.rows), start + limit)
        for row in outcome.rows[start:end]:
            self.send(b"D", _data_row(row, described), shown=shown_tokens(row))
        if end < len(outcome.rows):
            self.send(b"s")
        else:
            self.send(b"C", _cstring(outcome.tag))
        return end


def _data_row(row: tuple, described) -> bytes:
    body = struct.pack("!h", len(row))
    for value, (_, oid, _, fmt) in zip(row, described):
        if value is None:
            body += struct.pack("!i", -1)
            continue
        if fmt == 1:
            try:
                data = binary_value(value, oid)
            except UnsupportedBinary:
                raise PgError("0A000", f"binary results are not supported for type {type_name(oid)}; ask for text results") from None
        else:
            try:
                data = text_value(value, oid).encode("utf-8")
            except (TypeError, ValueError):
                data = str(value).encode("utf-8")
        body += struct.pack("!i", len(data)) + data
    return body
