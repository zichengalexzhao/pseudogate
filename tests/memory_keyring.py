"""keyring backends that keep entries in memory, so no test reads or writes a real secret store."""

from __future__ import annotations

from keyring.backend import KeyringBackend
from keyring.errors import PasswordDeleteError, PasswordSetError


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
