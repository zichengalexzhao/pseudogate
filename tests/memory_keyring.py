"""keyring backends that keep entries in memory or a scratch file, so no test reads or writes a real secret store."""

from __future__ import annotations

import json
from pathlib import Path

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


class FileKeyring(MemoryKeyring):
    """A store kept in a JSON file, so a test can change what a running server's store holds, as a
    person does with pseudogate secret set in another terminal. While the file holds "locked": true,
    every read fails, as a locked or refused system store does."""

    def __init__(self, path):
        super().__init__()
        self.path = Path(path)

    def _held(self) -> dict:
        return json.loads(self.path.read_text()) if self.path.exists() else {}

    def get_password(self, service, username):
        held = self._held()
        if held.get("locked"):
            raise KeyringLocked("the store is locked")
        return held.get("entries", {}).get(f"{service}/{username}")


def hold(path, entries: dict[str, str], *, locked: bool = False) -> None:
    """Write what a FileKeyring at ``path`` holds: account (CONNECTION/ITEM) to value, under service pseudogate."""
    held = {"locked": locked, "entries": {f"pseudogate/{account}": value for account, value in entries.items()}}
    Path(path).write_text(json.dumps(held))
