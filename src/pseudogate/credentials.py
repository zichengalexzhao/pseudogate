"""Find the database credentials pseudogate uses in places an agent can read them.

pseudogate limits only what passes through it. If the agent's shell or working folder
holds the same credentials, the agent can connect to the database itself. This looks
where tools pick credentials up without being told: environment variables, .env files in
the working folder, ~/.pgpass, the Google credentials file, and the DuckDB file itself.
A finding names the place and the database role, never the secret.
"""

from __future__ import annotations

import getpass
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl, unquote

# Variables pseudogate reads itself. At startup they may have been set for pseudogate alone
# (an MCP client's per-server env), so only `check-env`, run in the agent's shell, counts them.
OWN_VARIABLES = frozenset({
    "PGPASSWORD", "PGPASSFILE", "PGHOST", "PGHOSTADDR", "PGPORT", "PGUSER", "PGDATABASE",
    "PGSERVICE", "PGSERVICEFILE", "GOOGLE_APPLICATION_CREDENTIALS", "CLOUDSDK_CONFIG",
    "PSEUDOGATE_TOKEN_KEY", "PSEUDOGATE_TOKEN_KEY_FILE", "PSEUDOGATE_SOURCE",
})
KEY_FILE_ENV = "PSEUDOGATE_TOKEN_KEY_FILE"
# Project files the clients named in the README read. A user-level file outside the
# agent's folder is not this list: the check uses the same folder boundary as the
# credential walk, and it does not move files.
CLIENT_SETTINGS = (
    Path(".mcp.json"),
    Path("mcp.json"),
    Path(".cursor/mcp.json"),
    Path(".vscode/mcp.json"),
    Path(".gemini/settings.json"),
    Path(".claude/settings.json"),
    Path(".claude/settings.local.json"),
    Path(".codex/config.toml"),
    Path("claude_desktop_config.json"),
)
# An assignment, not a mention. The repository's demo .mcp.json names no key, and a
# warning there would say the key is exposed when it is not.
_KEY_ASSIGNED = re.compile(
    r"""(?:"PSEUDOGATE_TOKEN_KEY"|'PSEUDOGATE_TOKEN_KEY')\s*:|(?<![A-Za-z0-9_])PSEUDOGATE_TOKEN_KEY\s*="""
)
_KEY_FILE_ASSIGNED = re.compile(
    r"""(?:"PSEUDOGATE_TOKEN_KEY_FILE"|'PSEUDOGATE_TOKEN_KEY_FILE')\s*:\s*"([^"]*)"""
    r"""|(?<![A-Za-z0-9_])PSEUDOGATE_TOKEN_KEY_FILE\s*=\s*"?([^\s"'#]+)"""
)
ENV_FILE_NAME = re.compile(r"^(\.env(\..+)?|.+\.env|\.envrc)$")
# Folders of installed packages and build output; their .env files belong to other projects.
SKIPPED_FOLDERS = frozenset({
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv", "__pycache__", ".tox",
    ".mypy_cache", ".pytest_cache", "site-packages", "target", "dist", "build",
})
MAX_DEPTH = 3  # folders below the working folder
MAX_FOLDERS = 2000  # keeps startup quick in a very large folder
MAX_FILE_BYTES = 1_000_000
DEFAULT_PORT = "5432"
_LOCAL_HOSTS = frozenset({"", "localhost", "127.0.0.1", "::1"})
_CONNINFO_KEYS = frozenset({"host", "hostaddr", "port", "dbname", "user", "password", "service", "passfile"})
_CONNINFO_PAIR = re.compile(r"(\w+)\s*=\s*('(?:[^'\\]|\\.)*'|\S+)")
_DOTENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_.]*)\s*=\s*(.*?)\s*$")


@dataclass(frozen=True)
class Finding:
    where: str  # such as "environment variable DATABASE_URL" or ".env line 2 (DATABASE_URL)"
    what: str


@dataclass(frozen=True)
class PostgresRole:
    """The role pseudogate signs in as, and its password when pseudogate can see it."""

    user: str
    servers: frozenset[tuple[str, str]]  # (host, port), with every local host spelled localhost
    password: str | None

    @property
    def name(self) -> str:
        host, port = sorted(self.servers)[0]
        return f"role {self.user} on {host}:{port}"


def check(
    source: str | None,
    target: str | None,
    environ: Mapping[str, str],
    folder: Path,
    home: Path,
    *,
    agent_shell: bool,
) -> list[Finding]:
    """Places outside pseudogate that hold the credentials it uses.

    ``source`` is duckdb, postgres or bigquery with ``target`` the path, connection string or
    project, or None to count every database credential found. ``environ`` is the
    environment to read: the agent's shell for ``check-env`` (``agent_shell`` true), or
    pseudogate's own at startup, where the variables pseudogate reads itself are left out.
    """
    folder = folder.resolve()
    shown = _shown_path(folder, home)
    # An MCP client may start pseudogate in / (Claude Desktop on macOS) or the home folder,
    # not in a project. Walking those reads Desktop, Documents and Downloads, which makes
    # macOS ask for access on every start, so startup reads only their own .env files.
    depth = 0 if not agent_shell and folder in (Path(folder.anchor), home.resolve()) else MAX_DEPTH
    variables = [
        (f"environment variable {k}", k, v) for k, v in sorted(environ.items()) if agent_shell or k not in OWN_VARIABLES
    ]
    file_entries = [
        (f"{shown(path)} line {number} ({key})", key, value)
        for path in _env_files(folder, depth)
        for number, key, value in _dotenv_entries(path)
    ]

    findings: list[Finding] = []
    if source in (None, "postgres"):
        role = _postgres_role(target, environ, home) if source else None
        findings += _postgres_findings(role, variables + file_entries)
        passfile = Path(environ.get("PGPASSFILE") or home / ".pgpass") if agent_shell else home / ".pgpass"
        findings += _passfile_findings(role, passfile, shown)
    if source in (None, "bigquery"):
        findings += _google_findings(environ, file_entries, folder, home, shown, agent_shell)
    if source == "duckdb" and target and _inside(Path(target).resolve(), folder):
        findings.append(
            Finding(
                f"the database file {shown(Path(target).resolve())}",
                "it is the DuckDB file pseudogate serves, inside the working folder, "
                "so the agent can open it with duckdb or Python",
            )
        )
    return findings


def _postgres_findings(role: PostgresRole | None, entries: list[tuple[str, str, str]]) -> list[Finding]:
    findings = []
    for where, key, value in entries:
        if key == "PGPASSWORD" and value:
            if role is None or role.password is None or value == role.password:
                findings.append(Finding(where, "a Postgres password that psql and other Postgres tools send to any server they connect to"))
            continue
        params = parse_conninfo(value)
        if params is not None:
            password = params.get("password")
            if not password:
                continue
            user = params.get("user", "")
            servers = _servers(params.get("host", ""), params.get("port", ""))
            if role is None:
                host, port = sorted(servers)[0]
                findings.append(Finding(where, f"a Postgres password for role {user or '(default)'} on {host}:{port}"))
            elif password == role.password or (user == role.user and servers & role.servers):
                findings.append(Finding(where, f"a password for {role.name}, the role pseudogate signs in as"))
        elif role is not None and role.password and value == role.password:
            findings.append(Finding(where, f"the password of {role.name}, the role pseudogate signs in as"))
    return findings


def _passfile_findings(role: PostgresRole | None, passfile: Path, shown) -> list[Finding]:
    """Entries libpq would use for the role's servers (for any role on them: its password is not compared)."""
    findings = []
    for number, host, port, user in _passfile_entries(passfile):
        if role is None:
            whose = f"role {user} on {host}:{port}"
        elif (
            any((host == "*" or _host(host) == h) and (port == "*" or port == p) for h, p in role.servers)
            and user in ("*", role.user)
        ):
            whose = f"{role.name}, the role pseudogate signs in as"
        else:
            continue
        findings.append(Finding(f"{shown(passfile)} line {number}", f"a password for {whose}, which psql reads without asking"))
    return findings


def _google_findings(environ, file_entries, folder: Path, home: Path, shown, agent_shell: bool) -> list[Finding]:
    findings = []
    named = environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    if named and agent_shell:
        findings.append(
            Finding(
                "environment variable GOOGLE_APPLICATION_CREDENTIALS",
                "names a Google credentials file that the bq tool and Google client libraries run from this shell sign in with",
            )
        )
    for where, key, value in file_entries:
        if key == "GOOGLE_APPLICATION_CREDENTIALS" and value:
            findings.append(Finding(where, "names a Google credentials file for the programs that load this file"))
    if named:
        used = Path(named).expanduser()
        if _inside(used.resolve(), folder):
            findings.append(Finding(f"the credentials file {shown(used.resolve())}", "pseudogate signs in to BigQuery with it, and it lies inside the working folder"))
    else:
        config = Path(environ["CLOUDSDK_CONFIG"]) if environ.get("CLOUDSDK_CONFIG") else _gcloud_folder(environ, home)
        default = config / "application_default_credentials.json"
        if default.is_file():
            findings.append(
                Finding(
                    f"gcloud application-default credentials ({shown(default)})",
                    "pseudogate signs in to BigQuery with them when GOOGLE_APPLICATION_CREDENTIALS is not set, "
                    "and so does any Google client library a program run as you uses",
                )
            )
    return findings


def _gcloud_folder(environ: Mapping[str, str], home: Path) -> Path:
    if os.name == "nt" and environ.get("APPDATA"):
        return Path(environ["APPDATA"]) / "gcloud"
    return home / ".config" / "gcloud"


def _postgres_role(dsn: str | None, environ: Mapping[str, str], home: Path) -> PostgresRole:
    """The role, servers and password libpq would use for ``dsn`` in ``environ``."""
    params = parse_conninfo(dsn or "") or {}
    user = params.get("user") or environ.get("PGUSER") or environ.get("USER") or environ.get("LOGNAME") or _login_name()
    servers = _servers(
        params.get("host") or params.get("hostaddr") or environ.get("PGHOST", ""),
        params.get("port") or environ.get("PGPORT", ""),
    )
    password = params.get("password") or environ.get("PGPASSWORD")
    if not password:
        passfile = Path(params.get("passfile") or environ.get("PGPASSFILE") or home / ".pgpass")
        password = _passfile_password(passfile, servers, params.get("dbname") or environ.get("PGDATABASE") or user, user)
    return PostgresRole(user, frozenset(servers), password or None)


def _login_name() -> str:
    """The operating system user, as libpq's default role; empty when it has no name, as in some containers."""
    try:
        return getpass.getuser()
    except (OSError, KeyError):
        return ""


def _servers(hosts: str, ports: str) -> set[tuple[str, str]]:
    host_list = hosts.split(",") if hosts else [""]
    port_list = ports.split(",") if ports else [""]
    if len(port_list) == 1:
        port_list *= len(host_list)
    return {(_host(h), (p.strip() or DEFAULT_PORT)) for h, p in zip(host_list, port_list)}


def _host(host: str) -> str:
    host = host.strip().lower()
    return "localhost" if host in _LOCAL_HOSTS or host.startswith("/") else host


def parse_conninfo(text: str) -> dict[str, str] | None:
    """A Postgres connection string as libpq reads it (URI or key=value), or None for other text."""
    text = text.strip()
    if text.startswith("jdbc:postgresql://"):
        text = text[len("jdbc:"):]
    if text.startswith(("postgres://", "postgresql://")):
        return _parse_uri(text)
    pairs = _CONNINFO_PAIR.findall(text)
    if not pairs or not any(key in _CONNINFO_KEYS for key, _ in pairs):
        return None
    params = {}
    for key, value in pairs:
        if value.startswith("'") and value.endswith("'") and len(value) >= 2:
            value = re.sub(r"\\(.)", r"\1", value[1:-1])
        params[key] = value
    return params


def _parse_uri(text: str) -> dict[str, str]:
    rest = text.split("://", 1)[1]
    rest, _, query = rest.partition("?")
    netloc, _, path = rest.partition("/")
    params: dict[str, str] = {}
    if "@" in netloc:
        userinfo, _, netloc = netloc.rpartition("@")
        user, has_password, password = userinfo.partition(":")
        if user:
            params["user"] = unquote(user)
        if has_password:
            params["password"] = unquote(password)
    hosts, ports = [], []
    for part in netloc.split(","):
        if part.startswith("["):
            host, _, after = part[1:].partition("]")
            port = after[1:] if after.startswith(":") else ""
        else:
            host, _, port = part.partition(":")
        hosts.append(unquote(host))
        ports.append(port)
    if any(hosts):
        params["host"] = ",".join(hosts)
    if any(ports):
        params["port"] = ",".join(ports)
    if path:
        params["dbname"] = unquote(path)
    params.update(parse_qsl(query, keep_blank_values=True))
    return params


def _passfile_entries(path: Path):
    """(line number, host, port, user) of each entry; the password is not returned."""
    for number, fields in _passfile_lines(path):
        yield number, fields[0], fields[1], fields[3]


def _passfile_password(path: Path, servers, dbname: str, user: str) -> str | None:
    """The password libpq takes from a passfile: the first entry matching the connection."""
    for _, fields in _passfile_lines(path):
        host, port, db, entry_user, password = fields
        if (
            any((host == "*" or _host(host) == h) and (port == "*" or port == p) for h, p in servers)
            and db in ("*", dbname)
            and entry_user in ("*", user)
        ):
            return password
    return None


def _passfile_lines(path: Path):
    for number, line in enumerate(_read(path).splitlines(), start=1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        fields = [re.sub(r"\\(.)", r"\1", f) for f in re.split(r"(?<!\\):", line, maxsplit=4)]
        if len(fields) == 5:
            yield number, fields


def _env_files(folder: Path, max_depth: int) -> list[Path]:
    found: list[Path] = []
    visited = 0
    for root, dirs, files in os.walk(folder):
        visited += 1
        depth = len(Path(root).relative_to(folder).parts)
        dirs[:] = sorted(d for d in dirs if d not in SKIPPED_FOLDERS) if depth < max_depth and visited < MAX_FOLDERS else []
        found += [Path(root) / name for name in sorted(files) if ENV_FILE_NAME.match(name)]
    return found


def _dotenv_entries(path: Path):
    for number, line in enumerate(_read(path).splitlines(), start=1):
        match = _DOTENV_LINE.match(line)
        if not match or line.lstrip().startswith("#"):
            continue
        key, value = match.groups()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0]
        yield number, key, value


def _read(path: Path) -> str:
    """The file's text, or empty when it is missing, unreadable or too large to be a credentials file."""
    try:
        if not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
            return ""
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _inside(path: Path, folder: Path) -> bool:
    return path == folder or folder in path.parents


def _shown_path(folder: Path, home: Path):
    """How a path is printed: relative inside the working folder, with ~ inside the home folder."""
    home = home.resolve()

    def shown(path: Path) -> str:
        if _inside(path, folder) and path != folder:
            return str(path.relative_to(folder))
        if _inside(path, home):
            return str(Path("~") / path.relative_to(home))
        return str(path)

    return shown


def key_exposure(environ: Mapping[str, str], folder: Path, home: Path) -> list[Finding]:
    """The key file or a client settings file in the agent's folder.

    A finding names the place, never the key. Nothing is written or moved. ``folder`` is
    the folder the agent works in, the same boundary ``check`` uses.
    """
    folder = folder.resolve()
    shown = _shown_path(folder, home)
    found: list[Finding] = []
    seen: set[str] = set()

    def add(where: str, what: str) -> None:
        if where not in seen:
            seen.add(where)
            found.append(Finding(where, what))

    named = environ.get(KEY_FILE_ENV, "")
    _add_key_file(add, named, folder, shown, "the server's environment")
    for relative in CLIENT_SETTINGS:
        path = folder / relative
        text = _read(path)
        if not text:
            continue
        place = shown(path)
        if _KEY_ASSIGNED.search(text):
            add(
                f"the client settings file {place}",
                "it is in the agent's folder and sets PSEUDOGATE_TOKEN_KEY, so the agent can read the key; "
                "keep that file outside the agent's folder. This check does not move it",
            )
        for raw in _KEY_FILE_ASSIGNED.findall(text):
            _add_key_file(add, raw[0] or raw[1], folder, shown, place)
    # The credential walk leaves PSEUDOGATE_TOKEN_KEY out: an MCP client may set it for
    # pseudogate alone. A .env file in the agent's folder is not that. The agent reads it.
    depth = 0 if folder in (Path(folder.anchor), home.resolve()) else MAX_DEPTH
    for path in _env_files(folder, depth):
        place = shown(path)
        for _number, key, value in _dotenv_entries(path):
            if key == "PSEUDOGATE_TOKEN_KEY" and value:
                add(
                    f"the file {place}",
                    "it is in the agent's folder and sets PSEUDOGATE_TOKEN_KEY, so the agent can read the key; "
                    "keep that file outside the agent's folder. This check does not move it",
                )
            elif key == KEY_FILE_ENV and value:
                _add_key_file(add, value, folder, shown, place)
    return found


def _add_key_file(add, raw: str, folder: Path, shown, named_in: str) -> None:
    path = _key_file_in_folder(raw, folder)
    if path is None:
        return
    add(
        f"the key file {shown(path)}",
        f"it is named in {named_in} and is in the agent's folder, so the agent can read it; "
        "keep the file outside that folder. This check does not move it",
    )


def _key_file_in_folder(raw: str, folder: Path) -> Path | None:
    """The key file when its path is inside ``folder``, else None.

    A value with no path separator that names no file is not a path. Printing it would
    put the key in the warning if someone set the file variable to the key itself.
    """
    text = raw.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        text = text[1:-1]
    if not text or "\n" in text or "\x00" in text:
        return None
    path = Path(text).expanduser()
    looks_like_path = path.is_absolute() or "/" in text or "\\" in text
    if not path.is_absolute():
        path = folder / path
    try:
        resolved = path.resolve()
    except OSError:
        return None
    if not _inside(resolved, folder):
        return None
    if not looks_like_path and not resolved.is_file():
        return None
    return resolved


def report(findings: list[Finding], folder: Path, source: str | None) -> str:
    """The text `pseudogate check-env` prints."""
    if not findings:
        places = {
            "postgres": f"this shell's environment, .env files in {folder} or ~/.pgpass",
            "bigquery": f"this shell's environment, .env files in {folder} or gcloud's credentials folder",
            "duckdb": f"{folder}",
        }.get(source, f"this shell's environment, .env files in {folder}, ~/.pgpass or gcloud's credentials folder")
        return (
            f"No credentials for the database pseudogate serves were found in {places}.\n"
            "This checks the places tools read by themselves; a program running as you can still read any file you can."
        )
    lines = [f"FOUND {f.where}: {f.what}." for f in findings]
    places = f"{len(findings)} place{'s' if len(findings) != 1 else ''}"
    lines.append(
        f"Credentials for the database pseudogate serves are in {places} above. An agent that reads them can connect "
        "to the database itself, where pseudogate cannot limit it. Remove them from the agent's shell and folder, and "
        "give the credentials to pseudogate alone, such as in the env of its user-level MCP entry."
    )
    return "\n".join(lines)
