"""pseudogate reveal: a person looks up the value behind a token, in their own terminal.

For each column of the token's kind, the database computes every value's token as a query
does, with the key's pads as bind parameters, and returns a value whose token matches. The
terminal check keeps an agent's shell tool, which has no terminal, from running it. It is
no boundary against someone who holds the key and the database password: they can read
raw values anyway.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlglot import exp

from .audit import AuditLog, Entry
from .backends import DatabaseError, QueryTimeout
from .catalog import Catalog, Column, Table
from .refusal import Refused
from .rewrite import Rewritten
from .tokens import KEY_ENV, TOKEN_HEX_DIGITS, TOKEN_PATTERN, TokenKey, hashed_text_sql, token_sql

TOOL = "reveal"
# Two rows tell one value from two values that share a token; a third adds nothing.
LOOKUP_ROWS = 2
NO_TERMINAL = (
    "pseudogate reveal prints real values, so it runs only when its input and output are a terminal: "
    "run it yourself in a terminal, not through an agent's shell tool or a pipe"
)
PHI_MODE = (
    "PHI mode draws a new key and new stand-ins for each server run, so a stand-in or token from PHI mode "
    "cannot be looked up; pseudogate reveal works only for a server in normal mode with a fixed key"
)


def key_unset(connection: str | None) -> str:
    """Why there is no key to use: PSEUDOGATE_TOKEN_KEY is unset and, when ``connection`` names a
    connection, the system's secret store holds no token-key for it."""
    if connection is None:
        return (
            f"{KEY_ENV} is not set: set it in this terminal to the key the server uses, or give the server's "
            "--connection when it reads its key from the system's secret store. A server without a key "
            "draws a new key at each start, and its tokens cannot be looked up"
        )
    return (
        f"{KEY_ENV} is not set and connection {connection} has no token-key saved: a server with these settings "
        "draws a new key at each start, and its tokens cannot be looked up"
    )


AUDIT_FAILED = "could not write the audit log, so the value was withheld; check the audit_log path"


@dataclass
class Lookup:
    """What one token's lookup found: its values and their column, or the columns searched."""

    token: str
    values: list[str] = field(default_factory=list)
    where: str = ""  # schema.table.column of the values
    searched: list[str] = field(default_factory=list)  # columns searched, whether or not one held it
    unsearched: list[str] = field(default_factory=list)  # why each column that could not be searched was not


class AuditFailed(Exception):
    """The audit line for a lookup could not be written, so its value is withheld."""


def check_tokens(tokens: list[str]) -> list[str]:
    """The tokens, or ValueError naming one that is not a token."""
    for token in tokens:
        if not TOKEN_PATTERN.match(token):
            raise ValueError(
                f"{token!r} is not a token: a token is its kind, an underscore and {TOKEN_HEX_DIGITS} "
                "hex digits, such as EMAIL_0123456789abcdef"
            )
    return tokens


def kind_of(token: str) -> str:
    return token[: -TOKEN_HEX_DIGITS - 1]


def columns_of_kind(catalog: Catalog, kind: str) -> list[tuple[Table, Column]]:
    return [(table, column) for table in catalog.tables for column in table.columns if column.kind == kind]


def lookup_sql(catalog: Catalog, table: Table, column: Column, token: str) -> str:
    """One column's distinct values whose token is ``token``, as the text the token is computed from."""
    dialect = catalog.dialect
    ref = exp.column(column.name, quoted=True)
    matches = exp.EQ(
        this=token_sql(ref.copy(), kind_of(token), dialect, column.type), expression=exp.Literal.string(token)
    )
    query = (
        exp.select(hashed_text_sql(ref.copy(), dialect, column.type))
        .distinct()
        .from_(catalog.table_ref(table))
        .where(matches)
        .limit(LOOKUP_ROWS)
    )
    return query.sql(dialect=dialect)


def look_up(backend, catalog: Catalog, key: TokenKey, token: str, audit: AuditLog | None = None) -> Lookup:
    """Search the columns of the token's kind, in catalog order, until one holds it.

    Each column searched writes one audit line, and a token with no column of its kind writes
    one line of its own. Raises AuditFailed before a value is returned without its line.
    """
    found = Lookup(token)
    columns = columns_of_kind(catalog, kind_of(token))
    if not columns:
        _write(audit, Entry(TOOL, None, outcome="ok", token=token))
        return found
    for table, column in columns:
        where = f"{table.display_name}.{column.name}"
        query = Rewritten(lookup_sql(catalog, table, column, token), [table], uses_key=True, columns=[(table, column)])
        entry = Entry(TOOL, None, query=query, token=token, kinds=set())
        try:
            result = backend.execute(query, key, LOOKUP_ROWS)
        except QueryTimeout as stopped:
            entry.reason = "timeout"
            _write(audit, entry)
            found.unsearched.append(
                f"{where} was not searched: the lookup ran longer than {stopped.seconds:g} s (query_timeout) and was stopped"
            )
            continue
        except Refused as refusal:
            entry.outcome, entry.reason = "refused", refusal.reason
            _write(audit, entry)
            found.unsearched.append(f"{where} was not searched: {refusal.message}")
            continue
        except DatabaseError as error:
            _write(audit, entry)
            found.unsearched.append(f"{where} was not searched: {error}")
            continue
        entry.outcome, entry.result = "ok", result
        _write(audit, entry)
        found.searched.append(where)
        if result.rows:
            found.values = [shown(row[0]) for row in result.rows]
            found.where = where
            return found
    return found


def lines(found: Lookup) -> list[str]:
    """The lines a person reads for one lookup: each value, or what was searched."""
    if found.values:
        return [f"{found.token} = {value} ({found.where})" for value in found.values]
    if not found.searched and not found.unsearched:
        return [f"{found.token}: no column holds it; no column is served as {kind_of(found.token)} tokens"]
    searched = f" (searched {', '.join(found.searched)})" if found.searched else ""
    if not found.unsearched:
        return [f"{found.token}: no column holds it{searched}"]
    return [f"{found.token}: not found{searched}", *(f"  {why}" for why in found.unsearched)]


def _write(audit: AuditLog | None, entry: Entry) -> None:
    if audit is None:
        return
    try:
        audit.write(entry)
    except (OSError, ValueError):
        raise AuditFailed(AUDIT_FAILED) from None


def shown(value) -> str:
    """The value as text, with control characters escaped, so stored text cannot move the
    cursor or change the terminal it is printed to."""
    if isinstance(value, (bytes, bytearray, memoryview)):
        text = bytes(value).decode("utf-8", "backslashreplace")
    else:
        text = str(value)
    return "".join(ch if ch.isprintable() else ch.encode("unicode_escape").decode("ascii") for ch in text)
