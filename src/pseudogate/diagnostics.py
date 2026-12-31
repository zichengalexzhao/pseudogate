"""Controlled first-party validation errors used by startup diagnostics."""


class ValidationError(ValueError):
    """A validation error with a separate safe message for startup output."""

    def __init__(self, message: str, *, safe: str | None = None):
        super().__init__(message)
        self._safe = message if safe is None else safe

    def diagnostic(self) -> str:
        return self._safe
