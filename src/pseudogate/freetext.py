"""Find names, emails and phone numbers in free text with Presidio.

The gateway uses it to give each one the token the same value gets in a labeled
column; ``pseudogate suggest`` uses it to propose labels. Presidio runs in this
process on rows already read, so no text goes to a service.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .backends import Result
from .tokens import TOKEN_IN_TEXT, TokenKey

NLP_MODEL = "en_core_web_lg"
# Presidio entity name -> token kind, the kinds the demo labels use.
ENTITY_KINDS = {"PERSON": "PERSON", "EMAIL_ADDRESS": "EMAIL", "PHONE_NUMBER": "PHONE"}
# Presidio scores a phone number without a country code 0.4; this floor keeps those and drops weaker guesses.
MIN_SCORE = 0.35
# The spaCy model takes a cell at a time; a cell this long is withheld rather than guessed at.
MAX_CELL_CHARS = 20_000
WITHHELD = "[withheld: text too long to clean]"


class DetectionError(RuntimeError):
    """Presidio failed on a text; the message never quotes the text."""


@dataclass(frozen=True)
class Span:
    start: int
    end: int
    kind: str


class Detector:
    def __init__(self, analyzer=None):
        self._analyzer = analyzer or _load_analyzer()

    def find(self, text: str) -> list[Span]:
        """Non-overlapping spans of personal data, leaving out anything inside an existing token."""
        try:
            found = self._analyzer.analyze(
                text=text, language="en", entities=list(ENTITY_KINDS), score_threshold=MIN_SCORE
            )
        except Exception as error:
            raise DetectionError(f"Presidio failed with {type(error).__name__}") from None
        protected = [m.span() for m in TOKEN_IN_TEXT.finditer(text)]
        spans = sorted(
            (Span(r.start, r.end, ENTITY_KINDS[r.entity_type]) for r in found),
            key=lambda s: (s.start, s.start - s.end),
        )
        kept: list[Span] = []
        for span in spans:
            if kept and span.start < kept[-1].end:
                continue
            if any(span.start < end and start < span.end for start, end in protected):
                continue
            kept.append(span)
        return kept


def _load_analyzer():
    try:
        from presidio_analyzer import AnalyzerEngine
        from presidio_analyzer.nlp_engine import NlpEngineProvider
    except ImportError:
        raise RuntimeError(
            "free-text cleaning needs the presidio extra: pip install 'pseudogate[presidio]' "
            f"and python -m spacy download {NLP_MODEL}"
        ) from None
    import spacy.util

    if not spacy.util.is_package(NLP_MODEL):
        # Presidio would download the model itself, writing pip output to the MCP channel.
        raise RuntimeError(
            f"the spaCy model {NLP_MODEL} is not installed: python -m spacy download {NLP_MODEL}"
        )
    configuration = {
        "nlp_engine_name": "spacy",
        "models": [{"lang_code": "en", "model_name": NLP_MODEL}],
    }
    nlp_engine = NlpEngineProvider(nlp_configuration=configuration).create_engine()
    return AnalyzerEngine(nlp_engine=nlp_engine, supported_languages=["en"])


def _text_size(value) -> int:
    """Characters of text in a cell, counting nested values and dict keys."""
    if isinstance(value, str):
        return len(value)
    if isinstance(value, (list, tuple)):
        return sum(_text_size(v) for v in value)
    if isinstance(value, dict):
        return sum(_text_size(k) + _text_size(v) for k, v in value.items())
    return 0


class Cleaner:
    """Replaces personal data inside text cells with tokens from the server's key."""

    def __init__(self, key: TokenKey, detector: Detector):
        self.key = key
        self.detector = detector

    def clean_text(self, text: str) -> str:
        if len(text) > MAX_CELL_CHARS:
            return WITHHELD
        return self._replace(text)

    def _replace(self, text: str) -> str:
        out, last = [], 0
        for span in self.detector.find(text):
            out.append(text[last : span.start])
            out.append(self.key.token(span.kind, text[span.start : span.end]))
            last = span.end
        out.append(text[last:])
        return "".join(out)

    def clean_value(self, value):
        """A cell with its text, nested text and dict keys cleaned; a cell over the size limit is withheld whole."""
        if _text_size(value) > MAX_CELL_CHARS:
            return WITHHELD
        return self._walk(value)

    def _walk(self, value):
        if isinstance(value, str):
            return self._replace(value)
        if isinstance(value, (list, tuple)):
            return type(value)(self._walk(v) for v in value)
        if isinstance(value, dict):
            return {self._walk(k): self._walk(v) for k, v in value.items()}
        return value

    def clean(self, result: Result, only: frozenset[int] | None = None) -> Result:
        """Clean every column, or only the columns at the positions in ``only``."""
        rows = [
            tuple(self.clean_value(v) if only is None or i in only else v for i, v in enumerate(row))
            for row in result.rows
        ]
        return Result(result.columns, rows, result.truncated, result.bytes_scanned)
