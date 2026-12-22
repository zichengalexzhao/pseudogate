"""The refusal every check on an agent's SQL raises."""

from __future__ import annotations


class Refused(Exception):
    """A query pseudogate will not run. ``message`` is written for the agent."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason
        self.message = message
