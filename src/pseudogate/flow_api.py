"""Version 1 of the offline flow interface for trusted local editors."""

from .flow import FlowError, check, follow, graph, read_manifest
from .flow_inline import inline_model_sources
from .flow_preview import what_if
from .flow_sql import resolve_bound_model_sql, resolve_model_dependencies, resolve_model_sql
from .labels import dbt_docs, labels_from_config

API_VERSION = 1
CAPABILITIES = frozenset({
    "manifest", "labels", "graph", "all_columns", "not_followed", "what_if",
    "model_resolver", "bound_occurrences", "source_expansion", "typed_errors",
})


def require_compatibility(version: int, capabilities=()) -> None:
    """Refuse an incompatible editor contract before starting its page or agent."""
    if type(version) is not int or version != API_VERSION:
        raise FlowError("This editor needs a pseudogate installation supporting flow API v1.")
    if not set(capabilities).issubset(CAPABILITIES):
        raise FlowError("This editor needs a pseudogate installation with the required flow API v1 capabilities.")
