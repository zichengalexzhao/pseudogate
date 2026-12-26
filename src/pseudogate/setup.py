"""The local, read-only setup page. The HTTP server never receives a database connection."""

from __future__ import annotations

import os
import secrets
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from importlib.resources import files
from threading import Thread

import uvicorn
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from . import keystore, phi
from .check import Report

LOOPBACK = "127.0.0.1"
IDLE_SECONDS = 15 * 60
SAFE_METHODS = ("GET", "HEAD")
HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "Cross-Origin-Resource-Policy": "same-origin",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}
ASSETS = {
    "/": ("index.html", "text/html"),
    "/setup.css": ("setup.css", "text/css"),
    "/setup.js": ("setup.js", "text/javascript"),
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
    counts = dict(token=0, hidden=0, raw=report.phi_unchanged, text=0, stand_in=0, reduced=0)
    token_key = "Unknown"
    findings = []
    for line in report.lines:
        if line.item == "source" and line.status == "ok":
            database = safe(line.text)
        elif line.item == "tables" and "tables" in line.data:
            tables = [safe(name) for name in line.data["tables"]]
        elif line.item in ("token", "hidden", "raw", "text") and "column" in line.data:
            counts[line.item] += 1
        elif line.item == "phi" and (change := line.data.get("change")):
            if change in phi.HIDDEN:
                counts["hidden"] += 1
            elif change == phi.PUBLIC:
                counts["raw"] += 1
            elif change == phi.CLEAN:
                counts["text"] += 1
            elif change == phi.FAKE:
                counts["stand_in"] += 1
            else:
                counts["reduced"] += 1
        elif line.item == "key" and "set" in line.data:
            token_key = "Set, but invalid" if line.status == "problem" else _presence(line.data["set"])
        if line.status in ("warn", "problem"):
            fix = {
                "credentials": "Keep the database and its credentials outside the agent’s reach. See Credential check in the README.",
                "detected": "Check the detected-column file or point --detected-file to a readable file.",
            }.get(line.item)
            if line.item == "tables" and "table" in line.data:
                fix = "Check that pseudogate’s database role can read this table, then run setup again."
            findings.append({"level": line.status, "item": line.item, "text": safe(line.text), "fix": fix})
    password = "Not applicable"
    if report.password_in_settings is not None:
        saved = report.saved_secrets.get(keystore.DATABASE_PASSWORD, False)
        password = _presence(True if report.password_in_settings else saved)
    return {
        "ready": report.ready,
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


class SetupPage:
    def __init__(self, port: int, status: dict):
        self.hosts = {f"{name}:{port}" for name in (LOOPBACK, "localhost")}
        self.launch_token: str | None = secrets.token_urlsafe(32)
        self.session = secrets.token_urlsafe(32)
        # Cookies are shared across ports. A per-instance name avoids replacing another setup session.
        self.cookie = f"pseudogate_setup_{secrets.token_hex(8)}"
        self.status = status
        self.last_request = time.monotonic()
        self.assets = {
            path: (files("pseudogate").joinpath("setup_page", name).read_bytes(), media_type)
            for path, (name, media_type) in ASSETS.items()
        }

    def idle(self) -> bool:
        return time.monotonic() - self.last_request >= IDLE_SECONDS

    async def __call__(self, scope, receive, send) -> None:
        response = self.respond(Request(scope, receive))
        response.headers.update(HEADERS)
        await response(scope, receive, send)

    def respond(self, request: Request) -> Response:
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
            return Response(status_code=405)
        cookie = request.cookies.get(self.cookie, "")
        # The generated cookie is ASCII; untrusted headers need not be.
        if cookie.isascii() and secrets.compare_digest(cookie, self.session):
            self.last_request = time.monotonic()
            if path == "/status":
                return JSONResponse(self.status)
        elif path == "/status":
            return Response(status_code=401)
        if path in self.assets:
            body, media_type = self.assets[path]
            return Response(body, media_type=media_type)
        return Response(status_code=404)

    def exchange(self, request: Request) -> Response:
        tokens = request.headers.getlist("x-pseudogate-launch")
        if (self.launch_token is None or len(tokens) != 1 or not tokens[0].isascii()
                or not secrets.compare_digest(tokens[0], self.launch_token)):
            return Response(status_code=401)
        # No await between checking and consuming the token, so two requests cannot redeem it.
        self.launch_token = None
        self.last_request = time.monotonic()
        response = Response(status_code=204)
        response.set_cookie(self.cookie, self.session, httponly=True, samesite="strict", path="/")
        return response


class SetupServer(uvicorn.Server):
    def __init__(self, page: SetupPage, port: int, *, no_browser: bool):
        super().__init__(uvicorn.Config(
            page, host=LOOPBACK, port=port, interface="asgi3", lifespan="off", ws="none",
            proxy_headers=False, access_log=False, log_config=None, timeout_graceful_shutdown=1,
        ))
        self.page = page
        self.port = port
        self.no_browser = no_browser

    async def startup(self, sockets=None) -> None:
        await super().startup(sockets=sockets)
        if not self.started:
            return
        # Fragments never reach an HTTP request. The page sends the token only to the exchange endpoint.
        address = f"http://{LOOPBACK}:{self.port}/#{self.page.launch_token}"
        if sys.stdout.isatty():
            print(address, flush=True)
        if not self.no_browser:
            Thread(target=_open_browser, args=(address,), daemon=True).start()

    async def on_tick(self, counter: int) -> bool:
        return self.page.idle() or await super().on_tick(counter)


def _open_browser(address: str) -> None:
    # The default browser helper can spawn other programs. Don't give them database settings
    # or let a custom BROWSER command echo the one-time address into redirected output.
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-c", "import sys, webbrowser; sys.exit(not webbrowser.open(sys.stdin.read()))"],
            input=address, text=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env={name: value for name, value in os.environ.items() if name.upper() in BROWSER_ENV},
        )
        if result.returncode == 0:
            return
    except OSError:
        pass
    print("Could not open a browser. Run setup in a terminal to see its address.", file=sys.stderr)


def serve_setup(status: dict, *, no_browser: bool) -> None:
    # Keep the OS-assigned socket open through startup, rather than re-binding a freed port.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind((LOOPBACK, 0))
        port = listener.getsockname()[1]
        try:
            SetupServer(SetupPage(port, status), port, no_browser=no_browser).run(sockets=[listener])
        except KeyboardInterrupt:
            pass
