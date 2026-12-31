"""Non-finite temporal results that Python date and datetime cannot represent."""

from enum import Enum


class TemporalInfinity(Enum):
    NEGATIVE = "-infinity"
    POSITIVE = "infinity"

    def __str__(self) -> str:
        return self.value
