"""The local, read-only setup page. The HTTP server never receives a database connection."""

from __future__ import annotations

import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from importlib.resources import files

import uvicorn
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from . import connection, keystore
from .check import Report
from .catalog import ascii_lower
from .labels import dbt_docs

LOOPBACK = "127.0.0.1"
IDLE_SECONDS = 15 * 60
SAFE_METHODS = ("GET", "HEAD")
TAB_HEADER = "x-pseudogate-tab"
TAB_FORMAT = re.compile(r"[a-f0-9]{64}")
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}
ASSETS = {
    "/": ("index.html", "text/html"),
    "/setup.css": ("setup.css", "text/css"),
    "/lineage_renderer.css": ("lineage_renderer.css", "text/css"),
    "/setup.js": ("setup.js", "text/javascript"),
    "/local_session.js": ("local_session.js", "text/javascript"),
    "/lineage_renderer.js": ("lineage_renderer.js", "text/javascript"),
}
BROWSER_ENV = frozenset({
    "BROWSER", "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TMP", "TEMP",
    "SYSTEMROOT", "WINDIR", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
    "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS", "DESKTOP_SESSION", "XDG_CURRENT_DESKTOP",
    "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_DATA_DIRS", "XDG_DATA_HOME",
})


def status_payload(report: Report, safe: Callable[[str], str]) -> dict:
    """Project explicitly named metadata from check, not check's CLI renderings or raw line data."""
    database = None
    tables = None
    uses_password = False
    counts = {name: report.column_counts[name] for name in ("token", "hidden", "raw", "text", "mixed", "stand_in", "reduced")}
    token_key = "Unknown"
    findings = []
    for line in report.lines:
        if line.item == "source" and line.status == "ok":
            database = safe(line.text)
            uses_password = line.data["backend"] in connection.PASSWORD_ENV
        elif line.item == "tables" and "tables" in line.data:
            tables = [safe(name) for name in line.data["tables"] if name not in report.closed_tables]
        elif line.item == "key" and "set" in line.data:
            token_key = "Set, but invalid" if line.status == "problem" else _presence(line.data["set"])
        if line.status in ("warn", "problem"):
            findings.append({"level": line.status, "item": line.item, "text": safe(line.browser_text or line.text),
                             "fix": safe(line.fix) if line.fix is not None else None})
    password = "Not applicable"
    if uses_password:
        choices = (report.password_in_settings, report.saved_secrets.get(keystore.DATABASE_PASSWORD, False))
        password = _presence(True if any(choices) else None if None in choices else False)
    return {
        "ready": report.ready and bool(tables),
        "database": database,
        "tables": tables,
        "counts": counts if tables is not None else None,
        "secrets": {
            "Token key": token_key,
            "Database password": password,
            **{f"Saved {item}": _presence(present) for item, present in report.saved_secrets.items()},
        },
        "findings": findings,
    }


def _presence(value: bool | None) -> str:
    if value is None:
        return "Unknown"
    return "Set" if value else "Not set"


def lineage_payload(manifest: dict, labels: list, safe: Callable[[str], str]) -> dict:
    from . import flow

    labels = labels + dbt_docs(manifest).labels
    result = flow.check(manifest, labels, _trace=True)
    data = flow.graph(result.lineage)
    known = {node.unique_id for node in result.lineage.nodes}
    incomplete = {item["node"] for item in data["not_followed"]}
    data["incomplete"] = []
    for node in result.lineage.nodes:
        if node.unique_id in incomplete:
            continue
        columns = data["columns"][node.unique_id]
        unknown_inputs = not columns or any(column["from"] is None for column in columns)
        unknown_parent = any(parent not in known or parent in incomplete for parent in node.depends_on)
        if unknown_inputs or unknown_parent:
            incomplete.add(node.unique_id)
            data["incomplete"].append({"node": node.unique_id, "reason": "some inputs could not be followed"})
    next_id = 0

    def opaque():
        nonlocal next_id
        next_id += 1
        return f"id-{next_id}"

    ids = {node.unique_id: opaque() for node in result.lineage.nodes}
    origins = {}
    outputs = {}

    def output_key(node_id, name):
        key = (node_id, ascii_lower(name))
        if key not in outputs:
            outputs[key] = opaque()
        return outputs[key]

    def origin_key(origin):
        key = (origin.ids[0], ascii_lower(origin.column))
        if key not in origins:
            origins[key] = opaque()
        return origins[key]

    names = [safe(node.name) for node in result.lineage.nodes]
    labels_by_id = {}
    for node in result.lineage.nodes:
        name = safe(node.name)
        if names.count(name) > 1:
            name = safe(".".join(part for part in (node.database, node.schema, node.name) if part))
        labels_by_id[node.unique_id] = name
    duplicates = {}
    for node in result.lineage.nodes:
        name = labels_by_id[node.unique_id]
        duplicates[name] = duplicates.get(name, 0) + 1
    seen = {}
    for node in result.lineage.nodes:
        name = labels_by_id[node.unique_id]
        if duplicates[name] > 1:
            seen[name] = seen.get(name, 0) + 1
            labels_by_id[node.unique_id] = f"{name} ({seen[name]})"

    def column(name, origin, node_id, *, counted=False):
        return {"column": safe(name), "output_key": output_key(node_id, name),
                "from": {"node": ids[origin.ids[0]], "key": origin_key(origin),
                                               "column": safe(origin.column), "kind": safe(origin.kind)},
                "path": [ids[item] for item in origin.ids] if origin.proven else [],
                "proven": origin.proven,
                "edges": [[ids[a], ids[b]] for a, b in sorted(origin.edges)],
                "masked": origin.path_masked if origin.proven else origin.masked,
                "leak": not counted and result.lineage.is_leak(node_id, origin)}

    nodes = []
    for node in result.lineage.nodes:
        nodes.append({"id": ids[node.unique_id], "name": labels_by_id[node.unique_id],
                      "kind": safe(node.resource_type), "is_model": node.resource_type == "model", "file": safe(node.file),
                      "ai_facing": node.unique_id in result.lineage.ai,
                      "why_ai_facing": safe(result.lineage.ai[node.unique_id]) if node.unique_id in result.lineage.ai else None,
                      "personal_columns": [column(name, origin, node.unique_id)
                                           for name, origin in result.lineage.carried[node.unique_id]]})
    counted = {ids[node.unique_id]: [column(name, origin, node.unique_id, counted=True)
                                    for name, origin in result.lineage.counted[node.unique_id]]
               for node in result.lineage.nodes}
    columns = {
        ids[node_id]: [{"column": safe(item["column"]), "from": None if item["from"] is None else [
            {"node": ids[parent["node"]], "column": safe(parent["column"])} for parent in item["from"]
        ]} for item in entries]
        for node_id, entries in data["columns"].items()
    }
    return {"version": data["version"], "nodes": nodes, "columns": columns,
            "edges": [{"from": ids[e["from"]], "to": ids[e["to"]]} for e in data["edges"]],
            "not_followed": [{"node": ids[item["node"]], "reason": safe(item["reason"])}
                             for item in data["not_followed"]],
            "incomplete": [{"node": ids[item["node"]], "reason": safe(item["reason"])}
                           for item in data["incomplete"]],
            "counted_columns": counted,
            "findings": [{"node": ids[f.node_id], "table": labels_by_id[f.node_id],
                          "column": safe(f.column), "output_key": output_key(f.node_id, f.column),
                          "source_key": origin_key(f.origin),
                          "file": safe(f.file), "line": f.line} for f in result.findings]}


class LocalPage:
    """A loopback session whose registered routes share the setup page's guards."""

    def __init__(self, port: int, *, assets=None, routes=None):
        self.hosts = {f"{name}:{port}" for name in (LOOPBACK, "localhost")}
        self.launch_token: str | None = secrets.token_urlsafe(32)
        self.session = secrets.token_urlsafe(32)
        self.tab: str | None = None
        # Cookies are shared across ports. The tab proof stays with the exact origin in sessionStorage.
        self.cookie = f"pseudogate_setup_{secrets.token_hex(8)}"
        self.last_request = time.monotonic()
        self.assets = dict(assets or {})
        self.routes = dict(routes or {})
        if any(method not in ("GET", "POST") or not path.startswith("/") or path == "/session"
               or path in self.assets for method, path in self.routes):
            raise ValueError("Invalid or reserved local page route.")

    def idle(self) -> bool:
        return time.monotonic() - self.last_request >= IDLE_SECONDS

    async def __call__(self, scope, receive, send) -> None:
        request = Request(scope, receive)
        response = self.respond(request)
        if response is None:
            try:
                method = "GET" if request.method == "HEAD" else request.method
                response = await self.routes[(method, request.scope["path"])](request)
            except Exception:
                response = Response("The local page could not complete this request.", status_code=500)
        response.headers.update(HEADERS)
        await response(scope, receive, send)

    def respond(self, request: Request) -> Response | None:
        hosts = request.headers.getlist("host")
        if len(hosts) != 1 or hosts[0].lower() not in self.hosts:
            return Response(status_code=403)
        if self.idle():
            return Response(status_code=410)
        method, path = request.method, request.scope["path"]
        if method not in SAFE_METHODS:
            if request.headers.getlist("origin") != [f"http://{hosts[0].lower()}"]:
                return Response(status_code=403)
            if method == "POST" and path == "/session":
                return self.exchange(request)
        route_method = "GET" if method == "HEAD" else method
        if (route_method, path) in self.routes:
            if not self.authenticated(request):
                return Response(status_code=401)
            self.last_request = time.monotonic()
            return None
        if self.authenticated(request):
            self.last_request = time.monotonic()
        if method in SAFE_METHODS and path in self.assets:
            body, media_type = self.assets[path]
            return Response(body, media_type=media_type)
        if method not in SAFE_METHODS:
            return Response(status_code=405)
        return Response(status_code=404)

    def authenticated(self, request: Request) -> bool:
        cookie = request.cookies.get(self.cookie, "")
        proof = request.headers.getlist(TAB_HEADER)
        return bool(self.tab is not None and len(proof) == 1 and proof[0].isascii()
                    and secrets.compare_digest(proof[0], self.tab)
                    and cookie.isascii() and secrets.compare_digest(cookie, self.session))

    def exchange(self, request: Request) -> Response:
        tokens = request.headers.getlist("x-pseudogate-launch")
        proof = request.headers.getlist(TAB_HEADER)
        if len(proof) != 1 or TAB_FORMAT.fullmatch(proof[0]) is None:
            return Response(status_code=401)
        if (self.launch_token is None or len(tokens) != 1 or not tokens[0].isascii()
                or not secrets.compare_digest(tokens[0], self.launch_token)):
            return Response(status_code=401)
        # No await between checking and consuming the token, so two requests cannot redeem it.
        self.launch_token = None
        self.tab = proof[0]
        self.last_request = time.monotonic()
        response = Response(status_code=204)
        response.set_cookie(self.cookie, self.session, httponly=True, samesite="strict", path="/")
        return response


class SetupPage(LocalPage):
    def __init__(self, port: int, status: dict, *, labels=None, safe=lambda text: text, manifest=None, labels_error=False):
        self.status = status
        self.labels = labels or []
        self.labels_error = labels_error
        self.safe = safe
        self.manifest = manifest
        assets = {path: (files("pseudogate").joinpath("setup_page", name).read_bytes(), media_type)
                  for path, (name, media_type) in ASSETS.items()}
        super().__init__(port, assets=assets, routes={
            ("GET", "/status"): self.read_status,
            ("GET", "/lineage"): self.read_configured_lineage,
            ("POST", "/lineage"): self.read_lineage,
        })

    async def read_status(self, request: Request) -> Response:
        return JSONResponse(self.status)

    async def read_configured_lineage(self, request: Request) -> Response:
        return JSONResponse(self.manifest)

    async def read_lineage(self, request: Request) -> Response:
        if self.labels_error:
            return JSONResponse({"error": "Could not load lineage labels. Check the configuration and run setup again."}, status_code=400)
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > MAX_MANIFEST_BYTES:
                return JSONResponse({"error": "Manifest is too large."}, status_code=413)
        try:
            manifest = json.loads(body)
            if not isinstance(manifest, dict) or not isinstance(manifest.get("nodes"), dict):
                raise ValueError
            data = lineage_payload(manifest, self.labels, self.safe)
        except Exception:
            return JSONResponse({"error": "Could not read this manifest. Run dbt compile and choose manifest.json."}, status_code=400)
        return JSONResponse(data)


class SetupServer(uvicorn.Server):
    def __init__(self, page: LocalPage, port: int, *, no_browser: bool):
        super().__init__(uvicorn.Config(
            page, host=LOOPBACK, port=port, interface="asgi3", lifespan="off", ws="none",
            proxy_headers=False, access_log=False, log_config=None, timeout_graceful_shutdown=1,
        ))
        self.page = page
        self.port = port
        self.no_browser = no_browser
        self.browser: subprocess.Popen[str] | None = None

    async def startup(self, sockets=None) -> None:
        await super().startup(sockets=sockets)
        if not self.started:
            return
        # Fragments never reach an HTTP request. The page sends the token only to the exchange endpoint.
        address = f"http://{LOOPBACK}:{self.port}/#{self.page.launch_token}"
        if sys.stdout.isatty():
            print(address, flush=True)
        if not self.no_browser:
            self.browser = _start_browser(address)

    async def on_tick(self, counter: int) -> bool:
        if self.browser is not None and (code := self.browser.poll()) is not None:
            if code:
                _browser_failed()
            self.browser = None
        return self.page.idle() or await super().on_tick(counter)

    def stop_browser_helper(self) -> None:
        if self.browser is None or self.browser.poll() is not None:
            return
        # The browser belongs to the person. Stop only the Python helper waiting for the opener.
        self.browser.terminate()
        try:
            self.browser.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self.browser.kill()
            self.browser.wait()


def _start_browser(address: str) -> subprocess.Popen[str] | None:
    # The default browser helper can spawn other programs. Don't give them database settings
    # or let a custom BROWSER command echo the one-time address into redirected output.
    try:
        helper = subprocess.Popen(
            [sys.executable, "-I", "-c", "import sys, webbrowser; sys.exit(not webbrowser.open(sys.stdin.read()))"],
            stdin=subprocess.PIPE, text=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env={name: value for name, value in os.environ.items() if name.upper() in BROWSER_ENV},
            start_new_session=os.name == "posix",
        )
    except OSError:
        _browser_failed()
        return None
    try:
        with helper.stdin as stream:
            stream.write(address)
    except BrokenPipeError:
        pass
    return helper


def _browser_failed() -> None:
    print("Could not open a browser. Run setup in a terminal to see its address.", file=sys.stderr)


def _serve_local(*, assets=None, routes=None, no_browser: bool = False) -> None:
    """Serve trusted local routes from a terminal on an OS-assigned loopback port."""
    if not (sys.stdin and sys.stdin.isatty() and sys.stdout and sys.stdout.isatty()):
        raise RuntimeError("Start the local page from a terminal.")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind((LOOPBACK, 0))
        port = listener.getsockname()[1]
        server = SetupServer(LocalPage(port, assets=assets, routes=routes), port, no_browser=no_browser)
        try:
            server.run(sockets=[listener])
        except KeyboardInterrupt:
            pass
        finally:
            server.stop_browser_helper()


def serve_setup(status: dict, *, no_browser: bool, labels=None, safe=lambda text: text, manifest=None, labels_error=False) -> None:
    # Keep the OS-assigned socket open through startup, rather than re-binding a freed port.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind((LOOPBACK, 0))
        port = listener.getsockname()[1]
        server = SetupServer(SetupPage(port, status, labels=labels, safe=safe, manifest=manifest,
                                       labels_error=labels_error), port, no_browser=no_browser)
        try:
            server.run(sockets=[listener])
        except KeyboardInterrupt:
            pass
        finally:
            server.stop_browser_helper()
