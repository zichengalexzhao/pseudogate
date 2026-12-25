"""Keyring backends that keep disposable entries in memory, without accessing a real secret store."""

from __future__ import annotations

import json
import socket
import socketserver
import threading

from keyring.backend import KeyringBackend
from keyring.errors import KeyringLocked, PasswordDeleteError, PasswordSetError


class MemoryKeyring(KeyringBackend):
    # Below every real backend's, so keyring's own detection never picks it; a test sets it.
    priority = -10

    def __init__(self):
        super().__init__()
        self.entries: dict[tuple[str, str], str] = {}

    def get_password(self, service, username):
        return self.entries.get((service, username))

    def set_password(self, service, username, password):
        self.entries[(service, username)] = password

    def delete_password(self, service, username):
        if self.entries.pop((service, username), None) is None:
            raise PasswordDeleteError("no such entry")


class RefusingKeyring(MemoryKeyring):
    """A store that refuses every write, naming the value in its error, as a careless backend could."""

    def set_password(self, service, username, password):
        raise PasswordSetError(f"cannot store {password!r} for {username}")


class RemoteKeyring(MemoryKeyring):
    """Read the parent test's in-memory entries from its scoped loopback endpoint."""

    def __init__(self, port):
        super().__init__()
        self.port = int(port)

    def get_password(self, service, username):
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as connection:
            with connection.makefile("rwb") as stream:
                stream.write((json.dumps([service, username]) + "\n").encode())
                stream.flush()
                held = json.loads(stream.readline())
        if held["locked"]:
            raise KeyringLocked("the store is locked")
        return held["value"]


class _Handler(socketserver.StreamRequestHandler):
    def handle(self):
        service, username = json.loads(self.rfile.readline())
        held = self.server.held
        value = None if held["locked"] else held["entries"].get(f"{service}/{username}")
        self.wfile.write((json.dumps({"locked": held["locked"], "value": value}) + "\n").encode())


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


_stores = {}
_servers = {}


def hold(path, entries: dict[str, str], *, locked: bool = False) -> None:
    """Change the parent-owned in-memory values available to the subprocess."""
    held = {"locked": locked, "entries": {f"pseudogate/{account}": value for account, value in entries.items()}}
    _stores[path] = held
    if path in _servers:
        _servers[path].held = held


def endpoint(path) -> str:
    if path not in _servers:
        server = _Server(("127.0.0.1", 0), _Handler)
        server.held = _stores.get(path, {"locked": False, "entries": {}})
        _servers[path] = server
        threading.Thread(target=server.serve_forever, daemon=True).start()
    return str(_servers[path].server_address[1])


def close_all() -> None:
    for server in _servers.values():
        server.shutdown()
        server.server_close()
    _servers.clear()
    _stores.clear()
