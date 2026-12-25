"""The refusal every check on an agent's SQL raises."""

from __future__ import annotations


class Refused(Exception):
    """A query pseudogate will not run. ``message`` is written for the agent.

    ``token_kind`` is set when the query would run with a token of that kind in place of a value
    it typed, as in ``email = 'a@b.com'``. Whether the user can get that token with
    ``pseudogate token`` depends on the server's key and mode, which only the gateway knows.
    """

    def __init__(self, reason: str, message: str, *, token_kind: str | None = None):
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.token_kind = token_kind
