"""A named connection's secrets: its token key and database password, from the environment or the system store.

``--connection NAME``, or PSEUDOGATE_CONNECTION, names the connection whose items
``pseudogate secret set`` saved (keystore.py). A secret the person already gave pseudogate
another way wins, so a setup that worked before works the same: PSEUDOGATE_TOKEN_KEY for the
key, and for the password one written in the address, then PGPASSWORD or MYSQL_PWD. The store
is read only when none of those is set. A password read from it goes to the database driver as
an argument and never into os.environ, which every program pseudogate starts would inherit.
"""

from __future__ import annotations

import secrets
from collections.abc import Mapping

from . import keystore
from .credentials import MYSQL_PWD_ENV, parse_mysql_url
from .tokens import KEY_ENV, TokenKey

CONNECTION_ENV = "PSEUDOGATE_CONNECTION"
PASSWORD_ENV = {"postgres": "PGPASSWORD", "mysql": MYSQL_PWD_ENV}


class InvalidStoredKey(ValueError):
    """A saved token key does not meet the minimum length."""


class ConnectionNameError(ValueError):
    """--connection or PSEUDOGATE_CONNECTION is not a connection name."""


def name(option: str | None, environ: Mapping[str, str]) -> str | None:
    """The connection --connection names, else PSEUDOGATE_CONNECTION, else None.

    The error does not repeat the name, which may be a secret typed in the wrong place.
    """
    origin, value = ("--connection", option) if option is not None else (CONNECTION_ENV, environ.get(CONNECTION_ENV, ""))
    value = value.strip()
    if not value:
        if origin == "--connection":
            raise ConnectionNameError("--connection is empty; give the connection's name")
        return None
    try:
        return keystore.check_connection(value)
    except ValueError as error:
        raise ConnectionNameError(f"{origin}: {error}") from None


def save_step(connection: str, item: str) -> str:
    """The command a person runs in their own terminal to save one item."""
    return f"pseudogate secret set --connection {connection} {item}"


def unreadable(connection: str, error: keystore.StoreError) -> str:
    """The line for a store that could not be read. A StoreError's message holds no secret."""
    return f"could not read the secrets of connection {connection}: {error}"


def token_key(environ: Mapping[str, str], connection: str | None) -> tuple[TokenKey, bool]:
    """PSEUDOGATE_TOKEN_KEY's key, else the connection's saved token-key, else a random one; the
    flag says it is random. Raises keystore.StoreError when the store cannot be read."""
    value = environ.get(KEY_ENV)
    if value:
        return TokenKey(value.encode("utf-8")), False
    if connection is not None:
        saved = keystore.read(connection, keystore.TOKEN_KEY)
        if saved:
            try:
                return TokenKey(saved.encode("utf-8")), False
            except ValueError:
                # pseudogate secret set refuses a key this short; another program saved it.
                raise InvalidStoredKey(
                    f"the token-key saved for connection {connection} is shorter than 16 bytes; save another with "
                    f"{save_step(connection, keystore.TOKEN_KEY)}"
                ) from None
    return TokenKey(secrets.token_bytes(32)), True


def postgres_parameters(target: str) -> dict[str, str] | None:
    """Use libpq's parsing rules so escaped values do not look like separate parameters."""
    try:
        from psycopg import ProgrammingError
        from psycopg.conninfo import conninfo_to_dict
    except ImportError:
        return None
    try:
        return conninfo_to_dict(target)
    except ProgrammingError:
        return None


def address_password(kind: str, target: str) -> bool:
    """Whether the Postgres address or MySQL URL carries a password of its own."""
    if kind == "postgres":
        return bool((postgres_parameters(target) or {}).get("password"))
    if kind == "mysql":
        try:
            return bool((parse_mysql_url(target) or {}).get("password"))
        except ValueError:
            return False
    return False


def store_password_used(kind: str, target: str, environ: Mapping[str, str], connection: str | None) -> bool:
    """Whether the database's password comes from the store: a connection is named, the database
    takes one, and neither the address nor the password variable gives it."""
    if connection is None or kind not in PASSWORD_ENV or environ.get(PASSWORD_ENV[kind]):
        return False
    if kind == "postgres":
        params = postgres_parameters(target)
        # An invalid address or a missing driver must report its own error without opening the store.
        return params is not None and not params.get("password")
    return not address_password(kind, target)


def database_password(kind: str, target: str, environ: Mapping[str, str], connection: str | None) -> str | None:
    """The connection's saved database-password when it is the one to use, else None.

    Raises keystore.StoreError when the store cannot be read.
    """
    if not store_password_used(kind, target, environ, connection):
        return None
    return keystore.read(connection, keystore.DATABASE_PASSWORD)
