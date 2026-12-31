"""Keep a connection's token key and database password in the operating system's secret store.

Each secret is a password entry under service ``pseudogate`` and account ``CONNECTION/ITEM``,
kept by the keyring package in the macOS Keychain, Windows Credential Manager or a Linux desktop
session's secret store. There is no other place. When keyring finds no system store, or would
use any other backend, such as keyrings.alt's plain-text file, every call raises StoreError and
nothing is written. A StoreError's message never holds a secret.
"""

from __future__ import annotations

import re

SERVICE = "pseudogate"
TOKEN_KEY = "token-key"
DATABASE_PASSWORD = "database-password"
ITEMS = (TOKEN_KEY, DATABASE_PASSWORD)
# keyring's own backends for the system stores, by module and class, each with the name a
# person knows it by. keyring picks the backend with the highest priority it finds installed,
# so where no system store runs, a plain-text backend installed in the same Python, such as
# keyrings.alt's, would be picked; only these are used.
SYSTEM_STORES = {
    "keyring.backends.macOS.Keyring": "the macOS Keychain",
    "keyring.backends.Windows.WinVaultKeyring": "Windows Credential Manager",
    "keyring.backends.SecretService.Keyring": "the Secret Service",
    "keyring.backends.libsecret.Keyring": "the Secret Service",
    "keyring.backends.kwallet.DBusKeyring": "KWallet",
    "keyring.backends.kwallet.DBusKeyringKWallet4": "KWallet",
}
_STORES = "the macOS Keychain, Windows Credential Manager or, on Linux, a desktop session's Secret Service or KWallet"
_INSTEAD = (
    "pseudogate never saves a secret to a file or another store instead. Here, keep "
    "PSEUDOGATE_TOKEN_KEY and the database password variable in the environment pseudogate starts with"
)
NO_STORE = (
    f"no system secret store is available here: pseudogate keeps secrets only in {_STORES}, "
    f"and containers and sessions without a desktop have none. {_INSTEAD}"
)
_CONNECTION = re.compile(r"^[A-Za-z0-9_-]+$")


class StoreError(Exception):
    """The system secret store is missing or refused a call. The message never holds a secret."""


class ReadRefused(StoreError):
    """The system secret store is there but refused a read, as a locked keychain does; a later read can succeed."""


def check_connection(name: str) -> str:
    """The name, or ValueError; the message does not repeat the name, which may be a mistyped secret."""
    if not _CONNECTION.fullmatch(name or ""):
        raise ValueError("a connection name must be letters, digits, hyphens or underscores")
    return name


def check_item(item: str) -> str:
    """The item, or ValueError; the message does not repeat the item, which may be a mistyped secret."""
    if item not in ITEMS:
        raise ValueError(f"the item must be {TOKEN_KEY} or {DATABASE_PASSWORD}")
    return item


def account(connection: str, item: str) -> str:
    return f"{check_connection(connection)}/{check_item(item)}"


def store_name() -> str:
    """The system store in use, such as "the macOS Keychain", or StoreError."""
    return SYSTEM_STORES[_qualified(_backend())]


def save(connection: str, item: str, value: str) -> None:
    """Save one secret, replacing any earlier value of the same item."""
    where = account(connection, item)
    if not value:
        raise ValueError("an empty secret is not saved")
    backend = _backend()
    try:
        backend.set_password(SERVICE, where, value)
    except Exception as error:
        raise StoreError(_refused(backend, "save", where, error, value)) from None


def read(connection: str, item: str) -> str | None:
    """The secret, or None when it is not set."""
    where = account(connection, item)
    return _get(_backend(), where)


def delete(connection: str, item: str) -> bool:
    """Delete one secret; False when it was not set."""
    where = account(connection, item)
    backend = _backend()
    # keyring has no call that only tells whether an entry exists, and each backend reports a
    # missing one as a different error, so it is read first.
    current = _get(backend, where)
    if current is None:
        return False
    try:
        backend.delete_password(SERVICE, where)
    except Exception as error:
        raise StoreError(_refused(backend, "delete", where, error, current)) from None
    return True


def status(connection: str) -> dict[str, bool]:
    """Whether each item of the connection is set."""
    check_connection(connection)
    backend = _backend()
    return {item: _get(backend, account(connection, item)) is not None for item in ITEMS}


def _backend():
    """The system store keyring would use, or StoreError.

    A chain of backends, which keyring picks when it finds several, is narrowed to its system
    store, so a write never falls through to a backend after it and a read never finds an older
    copy there.
    """
    import keyring
    from keyring.backends.chainer import ChainerBackend
    from keyring.backends.fail import Keyring as NoBackend

    try:
        chosen = keyring.get_keyring()
        candidates = list(chosen.backends) if isinstance(chosen, ChainerBackend) else [chosen]
    except Exception as error:  # a PYTHON_KEYRING_BACKEND or keyringrc.cfg naming a backend that does not load
        raise StoreError(f"keyring could not load the backend it is set to use ({type(error).__name__}). {_INSTEAD}") from None
    for candidate in candidates:
        if _qualified(candidate) in SYSTEM_STORES:
            return candidate
    if all(isinstance(candidate, NoBackend) for candidate in candidates):
        raise StoreError(NO_STORE)
    raise StoreError(
        f"keyring would use {_qualified(chosen)}, which is not a system secret store: pseudogate keeps "
        f"secrets only in {_STORES}. {_INSTEAD}"
    )


def _get(backend, where: str) -> str | None:
    try:
        return backend.get_password(SERVICE, where)
    except Exception as error:
        message = _refused(backend, "read", where, error)
        raise (StoreError if message == NO_STORE else ReadRefused)(message) from None


def _refused(backend, verb: str, where: str, error: Exception, value: str | None = None) -> str:
    from keyring.errors import KeyringLocked, NoKeyringError

    if isinstance(error, NoKeyringError):
        return NO_STORE
    connection, item = where.split("/", 1)
    # A failed read cannot tell us the stored value, so the backend's error may quote it.
    if verb == "read":
        detail = "the store is locked" if isinstance(error, KeyringLocked) else type(error).__name__
    else:
        detail = _detail(error, value)
    return f"{SYSTEM_STORES[_qualified(backend)]} could not {verb} {item} for connection {connection}: {detail}"


def _detail(error: Exception, value: str | None = None) -> str:
    """The error's own words, or only its class when they could quote the secret: when they hold
    the value, or come from a text codec, whose words name one character of it and its position."""
    text = str(error).strip()
    if not text or isinstance(error, UnicodeError) or (value and value in text):
        return type(error).__name__
    return text


def _qualified(backend) -> str:
    return f"{type(backend).__module__}.{type(backend).__qualname__}"
