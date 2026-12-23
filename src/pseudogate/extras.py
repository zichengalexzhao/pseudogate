"""The optional extras pseudogate can need, and the one line that installs them.

One server can need several: its database's driver and Presidio with its spaCy model. The
fix pseudogate prints names every extra the server uses, so following it does not drop one.
"""

from __future__ import annotations

from collections.abc import Iterable

NLP_MODEL = "en_core_web_lg"
# The model is not on PyPI, and `spacy download` needs pip, which a uvx environment lacks, so
# under uvx it is added by its release URL. The version must match the spaCy that presidio installs.
NLP_MODEL_URL = (
    "https://github.com/explosion/spacy-models/releases/download/en_core_web_lg-3.8.0/en_core_web_lg-3.8.0-py3-none-any.whl"
)


def install_fix(extras: Iterable[str]) -> str:
    """How to start pseudogate with these extras: a uvx command, or pip."""
    extras = set(extras)
    names = ",".join(sorted(extras))
    # uvx builds a fresh environment from its arguments on every start, so pip install alone
    # does not fix a server an MCP client starts with uvx.
    if "presidio" in extras:
        return (
            f"start pseudogate with uvx --python 3.12 --from 'pseudogate[{names}]' --with 'en-core-web-lg @ {NLP_MODEL_URL}' "
            f"pseudogate, or pip install 'pseudogate[{names}]' and python -m spacy download {NLP_MODEL}"
        )
    return f"start pseudogate with uvx --python 3.12 --from 'pseudogate[{names}]' pseudogate, or pip install 'pseudogate[{names}]'"


class MissingExtra(RuntimeError):
    """An extra is not installed. ``problem`` says what needs it; the message adds the fix."""

    def __init__(self, extra: str, problem: str, also: Iterable[str] = ()):
        self.extra = extra
        self.problem = problem
        self.extras = frozenset({extra, *also})
        super().__init__(f"{problem}: {install_fix(self.extras)}")

    def needing(self, also: Iterable[str]) -> MissingExtra:
        """The same error, its fix also installing ``also``, the other extras the server uses."""
        return MissingExtra(self.extra, self.problem, self.extras | set(also))
