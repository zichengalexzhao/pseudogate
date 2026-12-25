"""pseudogate token: a person gets the token of a value they already know, in their own terminal.

A support ticket names a customer by email, but a filter on that email is refused, since the
column comes back as tokens. This prints the token the email has under the server's key, which
a query can filter on. The token is computed here, as free-text cleaning computes one, from the
value's text in UTF-8, so it equals the token the database computes for a stored value whose
text form is spelled the same. No database is opened.

It runs only for a person at a terminal. An agent that could run it would turn any value it
guesses into a token and learn whether that value is in the database, or try every value a
column can hold, such as each date of birth in a century, until a token matches. The terminal
check is no boundary against someone who holds the key and the database password, who can read
raw values anyway.
"""

from __future__ import annotations

from .audit import AuditLog, Entry
from .backends import Result
from .reveal import shown
from .tokens import KEY_ENV, TokenKey

TOOL = "token"
NO_TERMINAL = (
    "pseudogate token turns values into tokens a query can filter on, so it runs only when its input and output "
    "are a terminal: run it yourself in a terminal, not through an agent's shell tool or a pipe"
)
PHI_MODE = (
    "PHI mode draws a new key and new stand-ins for each server run, so no token or stand-in can be worked out "
    "outside the server; pseudogate token works only for a server in normal mode with a fixed key"
)


def key_unset(connection: str | None) -> str:
    """Why there is no key to use: PSEUDOGATE_TOKEN_KEY is unset and, when ``connection`` names a
    connection, the system's secret store holds no token-key for it."""
    if connection is None:
        return (
            f"{KEY_ENV} is not set: set it in this terminal to the key the server uses, or give the server's "
            "--connection when it reads its key from the system's secret store. A server without a key "
            "draws a new key at each start, so no token of its can be worked out"
        )
    return (
        f"{KEY_ENV} is not set and connection {connection} has no token-key saved: a server with these settings "
        "draws a new key at each start, so no token of its can be worked out"
    )


NO_VALUES = "no value was given: give values after the kind, or type them at the prompt"
AUDIT_FAILED = "could not write the audit log, so the tokens were withheld; check the audit_log path"
EDGE_SPACE = "  the value above starts or ends with a space, which its token includes"


class AuditFailed(Exception):
    """The audit line could not be written, so the tokens are withheld."""


def read_values(kind: str, stdin, stdout) -> list[str]:
    """Values typed at a prompt, one per line, until an empty line or the end of input."""
    values = []
    while True:
        stdout.write(f"{kind} value (an empty line ends): ")
        stdout.flush()
        line = stdin.readline()
        if not line:
            stdout.write("\n")  # end of input leaves the cursor after the prompt
            return values
        value = line.removesuffix("\n").removesuffix("\r")
        if not value:
            return values
        values.append(value)


def tokens(key: TokenKey, kind: str, values: list[str]) -> list[str]:
    return [key.token(kind, value) for value in values]


def lines(found: list[str], values: list[str]) -> list[str]:
    """``TOKEN = value`` for each value, and a note under one whose edges are spaces, which
    the terminal does not show."""
    out = []
    for token, value in zip(found, values, strict=True):
        out.append(f"{token} = {shown(value)}")
        if value != value.strip():
            out.append(EDGE_SPACE)
    return out


def write_audit(audit: AuditLog | None, kind: str, found: list[str]) -> None:
    """One line for the run: tool token, the kind in token_kinds and the count in rows, never a
    value or a token. Raises AuditFailed, so a caller that writes it first prints no token
    without its line."""
    if audit is None:
        return
    entry = Entry(TOOL, None, outcome="ok", kinds={kind})
    entry.result = Result(columns=["token"], rows=[(token,) for token in found], truncated=False)
    try:
        audit.write(entry)
    except (OSError, ValueError):
        raise AuditFailed(AUDIT_FAILED) from None


def filter_note(kind: str, *, http: bool) -> str:
    """The fact a typed-filter refusal adds where pseudogate token works. People who sign in over
    HTTP have no terminal holding the server's key, so there it names whoever runs the server."""
    command = f"pseudogate token {kind}"
    if http:
        return (
            f"Whoever runs this server can get the token for a value the user already knows by running {command} "
            "in their own terminal."
        )
    return f"The user can get the token for a value they already know by running {command} in their own terminal."
