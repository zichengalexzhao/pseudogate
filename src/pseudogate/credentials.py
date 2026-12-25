"""Find the database credentials pseudogate uses in places an agent can read them.

pseudogate limits only what passes through it. If the agent's shell or working folder
holds the same credentials, the agent can connect to the database itself. This looks
where tools pick credentials up without being told: environment variables, .env files in
the working folder, ~/.pgpass, MySQL's ~/.my.cnf and ~/.mylogin.cnf, the Google
credentials file, and the DuckDB file itself. A finding names the place and the database
role or user, never the secret.
"""

from __future__ import annotations

import getpass
import json
import os
import re
import tomllib
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl, unquote

from .keystore import DATABASE_PASSWORD, TOKEN_KEY, check_connection

# Named, like KEY_ENV and SOURCE_ENV, for the variable it names: CodeQL reads any name holding
# "password" as a secret and fails a pull request that prints it, as the install step does.
MYSQL_PWD_ENV = "MYSQL_PWD"
# Variables pseudogate reads itself. At startup they may have been set for pseudogate alone
# (an MCP client's per-server env), so only `check-env`, run in the agent's shell, counts them.
OWN_VARIABLES = frozenset({
    "PGPASSWORD", "PGPASSFILE", "PGHOST", "PGHOSTADDR", "PGPORT", "PGUSER", "PGDATABASE",
    "PGSERVICE", "PGSERVICEFILE", "GOOGLE_APPLICATION_CREDENTIALS", "CLOUDSDK_CONFIG",
    "PSEUDOGATE_TOKEN_KEY", "PSEUDOGATE_SOURCE", MYSQL_PWD_ENV,
})
# Files that hold an MCP client's settings, including a copy kept in the project. The
# check looks only inside the agent's folder, the same boundary as the credential walk.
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
# An assignment of a value, not a mention. The repository's demo .mcp.json names no key.
# The value is captured so an empty one or a whole variable reference ("${NAME}",
# "${env:NAME}", "${input:id}") that holds no key is not reported as holding it.
_KEY_ASSIGNED = re.compile(
    r"""(?:"PSEUDOGATE_TOKEN_KEY"|'PSEUDOGATE_TOKEN_KEY')\s*:\s*(?:"([^"]*)"|'([^']*)')"""
    r"""|(?<![A-Za-z0-9_])PSEUDOGATE_TOKEN_KEY\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'#]*))"""
)
# Only a bare reference holds no key. "${NAME:-value}" has a default, which is a key in the file.
_VARIABLE_REFERENCE = re.compile(
    r"^\s*(?:\$\{(?:[A-Za-z_][A-Za-z0-9_]*|env:[A-Za-z_][A-Za-z0-9_]*|input:[A-Za-z0-9_.-]+)\}|\$[A-Za-z_][A-Za-z0-9_]*)?\s*$"
)
_HOME_ADVICE = (
    "it is in the home folder and sets PSEUDOGATE_TOKEN_KEY, and the agent works in the home folder, so it can read the key; "
    "start the agent in a project folder or keep the key in the client's secret settings for this server. "
    "This check does not move it"
)
_MOVE_ADVICE = (
    "it is in the agent's folder and sets PSEUDOGATE_TOKEN_KEY, so the agent can read the key; "
    "move PSEUDOGATE_TOKEN_KEY out of that file into the client's user-level or secret settings for this server. "
    "This check does not move it"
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
DEFAULT_MYSQL_PORT = 3306
# The spellings of a MySQL or MariaDB URL that programs read, such as SQLAlchemy's
# mysql+pymysql://, JDBC's jdbc:mysql:// and Rails' mysql2:// and trilogy://. pseudogate itself
# starts from mysql:// or mariadb://.
_MYSQL_URL = re.compile(r"^(?:jdbc:)?(?P<scheme>mysql2?|mariadb|trilogy)(?:\+\w+)?://", re.IGNORECASE)
# The option file the mysql and mariadb clients read in the home folder, and the login path file
# mysql_config_editor writes there. The latter's passwords are scrambled with a key kept in the
# same file, so whoever reads the file can read them.
MYSQL_OPTION_FILE = ".my.cnf"
MYSQL_LOGIN_FILE = ".mylogin.cnf"
# Option file groups only a server reads: [mysqld] and [mariadbd] with their suffixes, such as
# [mysqld_safe], and [server], [mariadb], [embedded] and [galera] with a version, such as
# [mariadb-10.6]. A password in any other group, such as [client], [mysql] or [mariadb-client],
# is one a client tool sends.
_MYSQL_SERVER_GROUP = re.compile(r"^(mysqld|mariadbd)([-_].*)?$|^(server|mariadb|embedded|galera)(-\d.*)?$")


@dataclass(frozen=True)
class Finding:
    where: str  # such as "environment variable DATABASE_URL" or ".env line 2 (DATABASE_URL)"
    what: str
    path: Path | None = None  # the file, resolved, when it is one


@dataclass(frozen=True)
class PlainSecret:
    """A secret an MCP client's user-level file holds in plain text for a pseudogate server."""

    where: str  # the file, with ~ for the home folder
    server: str  # the server's name in the file
    variable: str  # PSEUDOGATE_TOKEN_KEY, PGPASSWORD or MYSQL_PWD
    connection: str  # the server's --connection, else a name to give it
    path: Path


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


@dataclass(frozen=True)
class MySQLUser:
    """The MySQL or MariaDB user pseudogate signs in as, and its password when pseudogate can see it."""

    user: str
    server: tuple[str, str]  # (host, port), with every local host spelled localhost
    password: str | None

    @property
    def name(self) -> str:
        return f"user {self.user} on {self.server[0]}:{self.server[1]}"


def parse_mysql_url(text: str) -> dict | None:
    """A MySQL or MariaDB URL's parts, or None for other text.

    The parts are scheme (such as mysql or mariadb), host, port, user, password (None when the
    URL has none), database (None when it names none) and the names of its options. The user and
    password come from the options, where Connector/J writes them (?user=...&password=...), when
    the part before the host lacks them. A ValueError names the part that is wrong and never
    quotes the URL, which can hold a password.
    """
    text = text.strip()
    found = _MYSQL_URL.match(text)
    if not found:
        return None
    try:
        parts = urllib.parse.urlsplit("mysql://" + text[found.end():])
        port = parts.port
    except ValueError:
        # urllib's own message quotes the text it read as the port, which can be part of a
        # password holding a / or ? that was not percent-encoded.
        raise ValueError(
            "the MySQL URL could not be read: its port is not a number from 0 to 65535, or a character in "
            "the password, such as / ? # or @, is not percent-encoded"
        ) from None
    options = dict(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))
    return {
        "scheme": found["scheme"].lower(),
        "host": parts.hostname or "localhost",
        "port": port or DEFAULT_MYSQL_PORT,
        "user": unquote(parts.username or "") or options.get("user", ""),
        "password": options.get("password") if parts.password is None else unquote(parts.password),
        "database": unquote(parts.path.lstrip("/")) or None,
        "options": sorted(options),
    }


def mysql_user(url: str | None, environ: Mapping[str, str]) -> MySQLUser:
    """The user, server and password pseudogate signs in with for ``url`` in ``environ``.

    Like the mysql client, it takes the password from the URL, else MYSQL_PWD, and the user from
    the URL, else the operating system user.
    """
    try:
        parts = parse_mysql_url(url or "") or {}
    except ValueError:
        parts = {}
    server = (_host(parts.get("host", "")), str(parts.get("port") or DEFAULT_MYSQL_PORT))
    password = parts.get("password") or environ.get(MYSQL_PWD_ENV)
    return MySQLUser(parts.get("user") or _login_name(), server, password or None)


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

    ``source`` is duckdb, postgres, mysql or bigquery with ``target`` the path, connection string,
    URL or project, or None to count every database credential found. ``environ`` is the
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
    if source in (None, "mysql"):
        user = mysql_user(target, environ) if source else None
        findings += _mysql_findings(user, variables + file_entries)
        findings += _mysql_option_file_findings(user, home / MYSQL_OPTION_FILE, shown)
        # The mysql client reads the login path file MYSQL_TEST_LOGIN_FILE names instead, which
        # only the agent's own shell can set for it.
        login = environ.get("MYSQL_TEST_LOGIN_FILE") if agent_shell else None
        findings += _mysql_login_file_findings(Path(login) if login else home / MYSQL_LOGIN_FILE, shown)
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


def _mysql_findings(user: MySQLUser | None, entries: list[tuple[str, str, str]]) -> list[Finding]:
    findings = []
    for where, key, value in entries:
        if key == MYSQL_PWD_ENV and value:
            if user is None or user.password is None or value == user.password:
                findings.append(Finding(where, "a MySQL password that mysql and other MySQL and MariaDB tools send to any server they connect to"))
            continue
        try:
            parts = parse_mysql_url(value)
        except ValueError:
            continue
        if parts is None:
            if user is not None and user.password and value == user.password:
                findings.append(Finding(where, f"the password of {user.name}, the user pseudogate signs in as"))
            continue
        if not parts["password"]:
            continue
        server = (_host(parts["host"]), str(parts["port"]))
        if user is None:
            findings.append(Finding(where, f"a MySQL password for user {parts['user'] or '(default)'} on {server[0]}:{server[1]}"))
        elif parts["password"] == user.password or ((parts["user"] or _login_name()) == user.user and server == user.server):
            findings.append(Finding(where, f"a password for {user.name}, the user pseudogate signs in as"))
    return findings


def _mysql_option_file_findings(user: MySQLUser | None, path: Path, shown) -> list[Finding]:
    """Passwords in the client groups of an option file; the mysql client sends one to whatever server it connects to."""
    findings = []
    for number, group, entry_user, host, password in _mysql_option_passwords(path):
        where = f"{shown(path)} line {number} ([{group}])"
        if user is None or user.password is None:
            whose = f" for user {entry_user}" if entry_user else ""
            findings.append(Finding(where, f"a MySQL password{whose} that mysql and other MySQL and MariaDB tools read without asking"))
        elif password == user.password or (
            (entry_user or _login_name()) == user.user and (not host or _host(host) == user.server[0])
        ):
            findings.append(Finding(where, f"a password for {user.name}, the user pseudogate signs in as, which mysql reads without asking"))
    return findings


def _mysql_option_passwords(path: Path) -> list[tuple[int, str, str, str, str]]:
    """(line number, group, user, host, password) for each password a client group of an option file sets.

    The user and host are the group's own, else [client]'s, wherever they stand in the group.
    """
    settings: dict[str, dict[str, str]] = {}
    passwords: list[tuple[int, str, str]] = []
    group = None
    for number, raw in enumerate(_read(path).splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith(("#", ";", "!")):  # comments, and !include directives
            continue
        if line.startswith("[") and line.endswith("]"):
            group = line[1:-1].strip().lower()
            continue
        if group is None or _MYSQL_SERVER_GROUP.match(group):
            continue
        key, has_value, value = line.partition("=")
        key = key.strip().lower().replace("_", "-")
        value = _option_value(value)
        if key in ("user", "host"):
            settings.setdefault(group, {})[key] = value
        elif key == "password" and has_value and value:
            passwords.append((number, group, value))
    found = []
    for number, group, password in passwords:
        own, client = settings.get(group, {}), settings.get("client", {})
        found.append((number, group, own.get("user") or client.get("user", ""), own.get("host") or client.get("host", ""), password))
    return found


def _option_value(text: str) -> str:
    """An option file value as the mysql client reads it: quotes removed, else cut at a # comment."""
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        return text[1:-1]
    return re.split(r"\s#", text, maxsplit=1)[0].strip()


def _mysql_login_file_findings(path: Path, shown) -> list[Finding]:
    try:
        present = path.is_file() and path.stat().st_size > 0
    except OSError:
        present = False
    if not present:
        return []
    return [
        Finding(
            f"the login path file {shown(path)}",
            "it holds MySQL sign-ins that mysql uses without asking, with passwords scrambled by a key kept in the "
            "same file, so whoever reads it can read them",
        )
    ]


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


def _read(path: Path, whole: bool = False) -> str:
    """The file's text, or empty when it is missing, unreadable or too large to be a credentials file.

    ``whole`` reads an MCP client's settings file at any size: Claude Code's ~/.claude.json keeps
    its history and grows past the limit, and it still holds each server's env.
    """
    try:
        if not path.is_file() or (not whole and path.stat().st_size > MAX_FILE_BYTES):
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


def key_exposure(folder: Path, home: Path) -> list[Finding]:
    """Client settings files and .env files in the agent's folder that set the token key.

    A finding names the place, never the key. Nothing is written or moved. ``folder`` is
    the folder the agent works in, the same boundary ``check`` uses.
    """
    folder = folder.resolve()
    shown = _shown_path(folder, home)
    advice = _HOME_ADVICE if folder == home.resolve() else _MOVE_ADVICE
    found: list[Finding] = []
    seen: set[str] = set()

    def add(where: str, what: str, path: Path) -> None:
        if where not in seen:
            seen.add(where)
            found.append(Finding(where, what, path.resolve()))

    for relative in CLIENT_SETTINGS:
        path = folder / relative
        text = _read(path, whole=True)
        if text and _sets_key(text):
            add(f"the client settings file {shown(path)}", advice, path)
    # The credential walk leaves PSEUDOGATE_TOKEN_KEY out: an MCP client may set it for
    # pseudogate alone. A .env file in the agent's folder is not that. The agent reads it.
    depth = 0 if folder in (Path(folder.anchor), home.resolve()) else MAX_DEPTH
    for path in _env_files(folder, depth):
        for _number, key, value in _dotenv_entries(path):
            if key == "PSEUDOGATE_TOKEN_KEY" and value and not _VARIABLE_REFERENCE.match(value):
                add(f"the file {shown(path)}", advice, path)
    return found


# MCP clients' user-level files, which a client reads at its start and which hold each server's env
# in plain text: Claude Code's (whose project servers sit under projects in the same file), Codex's,
# Gemini CLI's, Cursor's, and Claude Desktop's on macOS and Windows.
USER_CLIENT_FILES = (
    Path(".claude.json"),
    Path(".codex/config.toml"),
    Path(".gemini/settings.json"),
    Path(".cursor/mcp.json"),
    Path("Library/Application Support/Claude/claude_desktop_config.json"),
    Path("AppData/Roaming/Claude/claude_desktop_config.json"),
)
# The secrets pseudogate reads from a server's env, by the item the system's secret store keeps each as.
SECRET_VARIABLES = {"PSEUDOGATE_TOKEN_KEY": TOKEN_KEY, "PGPASSWORD": DATABASE_PASSWORD, MYSQL_PWD_ENV: DATABASE_PASSWORD}
# pseudogate as a word of a server's command line: uvx pseudogate, pseudogate[postgres], .venv/bin/pseudogate
# or python -m pseudogate, and not a name that only starts with it.
_PSEUDOGATE_WORD = re.compile(r"(?<![A-Za-z0-9_-])pseudogate(?![A-Za-z0-9_-])", re.IGNORECASE)


def plain_client_secrets(home: Path) -> list[PlainSecret]:
    """Each secret a client's user-level file gives a pseudogate server in plain text. None is read
    out of a file that cannot be parsed; a value that is a variable reference holds no secret."""
    found: list[PlainSecret] = []
    for relative in USER_CLIENT_FILES:
        path = home / relative
        servers = _client_servers(path)
        for server, entry in servers:
            args = entry.get("args") or []
            words = [entry.get("command"), *(args if isinstance(args, list) else [])]
            if not any(isinstance(word, str) and _PSEUDOGATE_WORD.search(word) for word in words):
                continue
            env = entry.get("env")
            if not isinstance(env, dict):
                continue
            for variable in SECRET_VARIABLES:
                value = env.get(variable)
                if isinstance(value, str) and value and not _VARIABLE_REFERENCE.match(value):
                    found.append(PlainSecret(f"~/{relative.as_posix()}", server, variable, _connection_for(server, words), path.resolve()))
    return found


def _client_servers(path: Path) -> list[tuple[str, dict]]:
    """The (name, entry) of every MCP server the file holds: mcpServers, Claude Code's projects'
    mcpServers, or Codex's mcp_servers."""
    text = _read(path, whole=True)
    if not text:
        return []
    try:
        data = tomllib.loads(text) if path.suffix == ".toml" else json.loads(text)
    except (tomllib.TOMLDecodeError, json.JSONDecodeError):
        return []
    if not isinstance(data, dict):
        return []
    tables = [data.get("mcp_servers" if path.suffix == ".toml" else "mcpServers")]
    projects = data.get("projects")
    if isinstance(projects, dict):
        tables += [project.get("mcpServers") for project in projects.values() if isinstance(project, dict)]
    return [
        (name, entry)
        for table in tables
        if isinstance(table, dict)
        for name, entry in table.items()
        if isinstance(entry, dict)
    ]


def _connection_for(server: str, words: list) -> str:
    """The server's --connection when its args give one, else its name when that is a connection name, else NAME."""
    given = None
    for i, word in enumerate(words):
        if word == "--connection" and i + 1 < len(words):
            given = words[i + 1]
        elif isinstance(word, str) and word.startswith("--connection="):
            given = word.partition("=")[2]
    for candidate in (given, server):
        if isinstance(candidate, str):
            try:
                return check_connection(candidate)
            except ValueError:
                pass
    return "NAME"


def _sets_key(text: str) -> bool:
    """True when the text gives PSEUDOGATE_TOKEN_KEY a value that is not empty or a variable reference."""
    for match in _KEY_ASSIGNED.finditer(text):
        value = next((g for g in match.groups() if g is not None), "")
        if not _VARIABLE_REFERENCE.match(value):
            return True
    return False


def report(findings: list[Finding], folder: Path, source: str | None) -> str:
    """The text `pseudogate check-env` prints."""
    if not findings:
        places = {
            "postgres": f"this shell's environment, .env files in {folder} or ~/.pgpass",
            "mysql": f"this shell's environment, .env files in {folder}, ~/.my.cnf or ~/.mylogin.cnf",
            "bigquery": f"this shell's environment, .env files in {folder} or gcloud's credentials folder",
            "duckdb": f"{folder}",
        }.get(
            source,
            f"this shell's environment, .env files in {folder}, ~/.pgpass, ~/.my.cnf, ~/.mylogin.cnf or gcloud's credentials folder",
        )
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
