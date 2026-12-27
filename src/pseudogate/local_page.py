"""Version 1 of the protected loopback page interface for local editors."""

from importlib.resources import files

from .setup import LocalPage, _serve_local

API_VERSION = 1
CAPABILITIES = frozenset({"guarded_routes", "terminal_launcher", "tab_session", "lineage_renderer"})
_ASSETS = {
    "local_session.js": "text/javascript",
    "lineage_renderer.js": "text/javascript",
    "lineage_renderer.css": "text/css",
}


class LocalPageCompatibilityError(RuntimeError):
    """The installed local page contract is not compatible with the editor."""


def require_compatibility(version: int, capabilities=()) -> None:
    """Refuse an incompatible contract before starting the local listener."""
    if type(version) is not int or version != API_VERSION:
        raise LocalPageCompatibilityError("This editor needs a pseudogate installation supporting local page API v1.")
    if not set(capabilities).issubset(CAPABILITIES):
        raise LocalPageCompatibilityError("This editor needs a pseudogate installation with the required local page API v1 capabilities.")


def serve_local(*, version: int, capabilities, assets=None, routes=None, no_browser: bool = False) -> None:
    """Check the requested contract before starting a terminal-only local listener."""
    require_compatibility(version, capabilities)
    _serve_local(assets=assets, routes=routes, no_browser=no_browser)


def shared_asset(name: str) -> tuple[bytes, str]:
    """Return a versioned browser asset and its media type."""
    if name not in _ASSETS:
        raise ValueError("Unknown shared local page asset.")
    return files("pseudogate").joinpath("setup_page", name).read_bytes(), _ASSETS[name]
