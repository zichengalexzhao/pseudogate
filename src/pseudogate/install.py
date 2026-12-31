"""Write one user-level MCP client entry and print the one next step.

The entry is written here, not by shelling out to the client, so the command works
when that client's program is absent, every saved path is absolute, and a database
password never becomes a shell argument. The token key is written into the entry and
never printed, so it stays out of the chat transcript. Re-running keeps a key the
entry already holds: a new key would make every earlier token stop matching.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import tomllib
from pathlib import Path

from .connection import CONNECTION_ENV
from .credentials import MYSQL_PWD_ENV, parse_conninfo, parse_mysql_url
from .tokens import KEY_ENV

CLIENTS = ("claude-code", "codex", "gemini")
# The sentence documented in For AI agents and llms.txt. No client loads a server into
# the session that added it, so the printed step always includes this.
NEW_SESSION = (
    "A client does not load a server added during the session that added it. "
    "Start a new session."
)
_SESSION = {
    "claude-code": "Start a new Claude Code session.",
    "codex": "Start a new Codex session.",
    "gemini": "Start a new Gemini CLI session.",
}
# Claude Code's own docs call ~/.claude/settings.json its "user settings", and an env there
# reaches every command the agent runs, so the step names ~/.claude.json, which does not.
_SIGN_IN_STEP = {
    "claude-code": "Add {variable} to the env of the {name} entry in Claude Code's user config (~/.claude.json), then start a new Claude Code session.",
    "codex": "Add {variable} to the env of the {name} server in the Codex user config (~/.codex/config.toml), then start a new Codex session.",
    "gemini": "Add {variable} to the env of the {name} server in the Gemini CLI user settings (~/.gemini/settings.json), then start a new Gemini CLI session.",
}
_SIGN_IN_ENV = {"postgres": "PGPASSWORD", "mysql": MYSQL_PWD_ENV}
_PRODUCT = {"postgres": "Postgres", "mysql": "MySQL"}
_WROTE = {
    "claude-code": "Claude Code user config (~/.claude.json)",
    "codex": "Codex user config (~/.codex/config.toml)",
    "gemini": "Gemini CLI user settings (~/.gemini/settings.json)",
}
_NAMES = {"sqlite": "pseudogate-sqlite", "demo": "pseudogate", "duckdb": "pseudogate-duckdb", "postgres": "pseudogate-postgres", "mysql": "pseudogate-mysql"}
_NAME = re.compile(r"^[A-Za-z0-9_-]+$")
_HEADER = re.compile(r"^\s*\[\[?([^\[\]]+)\]\]?\s*(?:#.*)?$")
_KEY_BYTES = 32
# Passwords the database drivers read from the process environment itself: libpq reads the
# first two, and pseudogate passes MYSQL_PWD to PyMySQL, which reads no variable of its own.
_DRIVER_SECRETS = ("PGPASSWORD", "PGPASSFILE", MYSQL_PWD_ENV)


class InstallError(Exception):
    """A usage error. The message never quotes a connection string: it may hold a password."""


class _MachineParser(argparse.ArgumentParser):
    def error(self, message):
        raise InstallError("Invalid arguments. Run pseudogate install --help.")


def parse_install_args(argv: list[str]) -> argparse.Namespace:
    parser_type = _MachineParser if "--json" in argv else argparse.ArgumentParser
    parser = parser_type(
        allow_abbrev="--json" not in argv,
        prog="pseudogate install",
        description="Write a user-level MCP entry for Claude Code, Codex or Gemini CLI, run check, and print the "
        "one next step. Paths are saved absolute. A token key is written into the entry and not printed. A database "
        "password is not written into the entry or the shell. "
        + NEW_SESSION,
    )
    parser.add_argument("--json", action="store_true", help="report installation and readiness as JSON")
    parser.add_argument("--client", required=True, choices=CLIENTS, help="which client's user-level entry to write")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--demo", nargs="?", const="shop", choices=["shop"], help="the made-up demo shop")
    source.add_argument("--sqlite", metavar="PATH", help="SQLite file, saved as an absolute path")
    source.add_argument("--duckdb", metavar="PATH", help="DuckDB file, saved as an absolute path")
    source.add_argument("--postgres", metavar="DSN", help="Postgres address with no password in it")
    source.add_argument("--mysql", metavar="URL", help="MySQL or MariaDB URL with no password in it")
    parser.add_argument("--name", metavar="NAME", help="server name (default depends on the database)")
    parser.add_argument("--config", metavar="FILE", help="pseudogate.yaml, saved as an absolute path")
    return parser.parse_args(argv)


def next_step(client: str, sign_in_asked: bool, name: str, variable: str) -> str:
    """The one user action for this client, then the new-session sentence.

    The password step, naming the password variable ``variable``, is printed only when check
    says the database asked for a password: a Postgres trust or peer sign-in, a ~/.pgpass
    entry or a MySQL user with no password needs none.
    """
    action = _SIGN_IN_STEP[client].format(name=name, variable=variable) if sign_in_asked else _SESSION[client]
    return f"next: {action} {NEW_SESSION}"


def run_install(args: argparse.Namespace, environ: dict[str, str], cwd: Path, home: Path) -> int:
    """Write the entry, print check, print the next step. Returns 0 when check is ready, else 1."""
    kind, target, config = _source(args, cwd)
    name = args.name or _NAMES[kind]
    if not _NAME.fullmatch(name):
        raise InstallError("--name must be letters, digits, hyphens or underscores")
    uvx = _uvx()
    launch = _launch_args(kind, target, config)
    path = _entry_path(home, args.client)
    earlier = _existing_entry(path, args.client, name)
    key = _usable_key(earlier) or secrets.token_hex(_KEY_BYTES)
    # Env the user added, such as a password, belongs to the database it was added for.
    same_database = earlier is not None and _database_args(earlier.get("args")) == _database_args(launch)
    kept_env = _kept_env(earlier) if same_database else {}
    _write_entry(path, args.client, name, uvx, launch, key, kept_env)
    replaced = " (replaced an entry for another database; its extra settings were not kept)" if earlier is not None and not same_database else ""
    if not args.json:
        print(f"wrote: {_WROTE[args.client]}, server {name}{replaced}")
    report = _print_check(args, kind, target, config, key, environ, cwd, home)
    sign_in_asked = kind in _SIGN_IN_ENV and not report.ready and any(
        line.status == "problem" and line.item == "database" and "password" in line.text for line in report.lines
    )
    step = next_step(args.client, sign_in_asked, name, _SIGN_IN_ENV.get(kind, ""))
    if args.json:
        problems = sorted({line.item for line in report.lines if line.status == "problem"})
        if problems and not sign_in_asked:
            step = "Run pseudogate check --json with the same options in the owner's terminal."
        print(json.dumps(dict(ok=report.ready, installed=True, client=args.client, server=name,
                              replaced=bool(replaced), problems=problems, next=step.removeprefix("next: "))))
    else:
        print(step)
    return 0 if report.ready else 1


def _database_args(args) -> list | None:
    """The saved start line without --config and --python: a config file changes what is served, and
    the Python pin which interpreter serves it, not which database. Entries written before the pin
    still count as the same database."""
    if not isinstance(args, list):
        return None
    kept, skip = [], False
    for item in args:
        if skip:
            skip = False
        elif item in ("--config", "--python"):
            skip = True
        else:
            kept.append(item)
    return kept


def _source(args: argparse.Namespace, cwd: Path) -> tuple[str, str, Path | None]:
    config = _absolute_file(args.config, cwd, "config file") if args.config else None
    if args.demo:
        return "demo", args.demo, config
    if args.sqlite:
        return "sqlite", str(_absolute_file(args.sqlite, cwd, "SQLite file")), config
    if args.duckdb:
        return "duckdb", str(_absolute_file(args.duckdb, cwd, "DuckDB file")), config
    kind, target = ("mysql", args.mysql) if args.mysql is not None else ("postgres", args.postgres)
    if kind == "mysql":
        from .backends import mysql_connect_args

        try:
            mysql_connect_args(target, {})
        except ValueError as error:
            raise InstallError(str(error)) from None
    if _has_password(kind, target):
        raise InstallError(
            f"the {_PRODUCT[kind]} address contains a password; leave it out of this command and add "
            f"{_SIGN_IN_ENV[kind]} where the next step says"
        )
    return kind, target, config


def _has_password(kind: str, address: str) -> bool:
    params = parse_mysql_url(address) if kind == "mysql" else parse_conninfo(address)
    return bool(params and params.get("password"))


def _absolute_file(text: str, cwd: Path, what: str) -> Path:
    path = Path(text)
    if not path.is_absolute():
        path = cwd / path
    path = path.resolve()
    if not path.is_file():
        raise InstallError(f"{what} not found: {path.name}")
    return path


def _uvx() -> Path:
    found = shutil.which("uvx")
    if not found:
        raise InstallError("uvx is not on PATH; install uv, then run this command again")
    # Not resolved: a Homebrew uvx links to a versioned folder that brew upgrade deletes,
    # and a mise shim links to mise itself, which would not start as uvx.
    return Path(os.path.abspath(found))


def _launch_args(kind: str, target: str, config: Path | None) -> list[str]:
    # --python 3.12 keeps uvx from failing on a machine whose only Python is older than 3.11
    # (the postgres and mysql extras need it, and the plain package resolves the same way).
    args: list[str] = ["--python", "3.12"]
    if kind in ("postgres", "mysql"):
        args += ["--from", f"pseudogate[{kind}]"]
    args.append("pseudogate")
    if kind == "demo":
        args.append("--demo")
    else:
        args += [f"--{kind}", target]
    if config is not None:
        args += ["--config", str(config)]
    return args


def _entry_path(home: Path, client: str) -> Path:
    if client == "claude-code":
        return home / ".claude.json"
    if client == "codex":
        return home / ".codex" / "config.toml"
    return home / ".gemini" / "settings.json"


def _existing_entry(path: Path, client: str, name: str) -> dict | None:
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8")
        if client == "codex":
            found = (tomllib.loads(text).get("mcp_servers") or {}).get(name)
        else:
            found = (json.loads(text).get("mcpServers") or {}).get(name)
    except (OSError, json.JSONDecodeError, tomllib.TOMLDecodeError) as error:
        raise InstallError(f"cannot read {path.name}: {error.__class__.__name__}") from None
    return found if isinstance(found, dict) else None


def _usable_key(entry: dict | None) -> str | None:
    env = (entry or {}).get("env")
    key = env.get(KEY_ENV) if isinstance(env, dict) else None
    if isinstance(key, str) and len(key.encode("utf-8")) >= 16:
        return key
    return None


def _kept_env(entry: dict | None) -> dict[str, str]:
    env = (entry or {}).get("env")
    if not isinstance(env, dict):
        return {}
    return {k: v for k, v in env.items() if k != KEY_ENV and isinstance(v, str)}


def _write_entry(path: Path, client: str, name: str, uvx: Path, launch: list[str], key: str, kept_env: dict[str, str]) -> None:
    if client == "codex":
        text = _codex_text(path, name, uvx, launch, key, kept_env)
    else:
        text = _json_text(path, client, name, uvx, launch, key, kept_env)
    _replace(path, text)


def _json_text(path: Path, client: str, name: str, uvx: Path, launch: list[str], key: str, kept_env: dict[str, str]) -> str:
    data = _read_json(path)
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise InstallError(f"{path.name} has no mcpServers object")
    # A re-run for the same database keeps env keys the user already added, including a
    # password. The shell's password is never read here, so this command cannot copy it in.
    env = {**kept_env, KEY_ENV: key}
    entry = {"command": str(uvx), "args": launch, "env": env}
    if client == "claude-code":
        entry = {"type": "stdio", **entry}
    servers[name] = entry
    return json.dumps(data, indent=2) + "\n"


def _read_json(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        raise InstallError(f"cannot read {path.name}: invalid JSON") from None
    if not isinstance(data, dict):
        raise InstallError(f"{path.name} is not a JSON object")
    return data


def _codex_text(path: Path, name: str, uvx: Path, launch: list[str], key: str, kept_env: dict[str, str]) -> str:
    old: dict = {}
    if path.is_file():
        original = path.read_text(encoding="utf-8")
        try:
            old = tomllib.loads(original)
        except tomllib.TOMLDecodeError:
            raise InstallError(f"cannot read {path.name}: invalid TOML") from None
        body = _drop_server(original, name).rstrip()
    else:
        body = ""
    table = "\n".join([
        f"[mcp_servers.{_toml_key(name)}]",
        f"command = {_toml_string(str(uvx))}",
        f"args = {_toml_array(launch)}",
        "",
        f"[mcp_servers.{_toml_key(name)}.env]",
        f"{KEY_ENV} = {_toml_string(key)}",
        *[f"{_toml_key(k)} = {_toml_string(v)}" for k, v in kept_env.items()],
        "",
    ])
    text = f"{body}\n\n{table}" if body else table
    _assert_only_this_server_changed(path, old, text, name, kept_env, key)
    return text


def _assert_only_this_server_changed(path: Path, old: dict, text: str, name: str, kept_env: dict[str, str], key: str) -> None:
    """The line editor does not understand every TOML layout, so parse what it produced.

    Inline tables, dotted keys and [[array]] headers can leave the file invalid or lose
    another server's lines; in either case nothing is written.
    """
    try:
        new = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        raise InstallError(f"cannot add the server to {path.name} without breaking it; add it by hand") from None
    expected = {**old, "mcp_servers": {**(old.get("mcp_servers") or {})}}
    expected["mcp_servers"][name] = new.get("mcp_servers", {}).get(name)
    if new != expected or (new["mcp_servers"][name].get("env") or {}).get(KEY_ENV) != key:
        raise InstallError(f"cannot add the server to {path.name} without changing something else; add it by hand")


def _drop_server(text: str, name: str) -> str:
    """Remove this server's tables, leaving every other line, including comments."""
    kept = []
    skipping = False
    quoted = _toml_string(name)
    prefixes = (f"mcp_servers.{name}", f"mcp_servers.{quoted}")
    for line in text.splitlines(keepends=True):
        header = _HEADER.match(line)
        if header:
            bare = re.sub(r"\s+", "", header.group(1))
            skipping = any(bare == prefix or bare.startswith(prefix + ".") for prefix in prefixes)
        elif re.match(rf"^\s*mcp_servers\.(?:{re.escape(name)}|{re.escape(quoted)})\s*[.=]", line):
            continue
        if not skipping:
            kept.append(line)
    return "".join(kept)


def _toml_key(name: str) -> str:
    return name if _NAME.fullmatch(name) else _toml_string(name)


def _toml_string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _toml_array(values: list[str]) -> str:
    return "[" + ", ".join(_toml_string(value) for value in values) + "]"


def _replace(path: Path, text: str) -> None:
    # Write through a symlinked config file instead of replacing the link with a regular file.
    path = Path(os.path.realpath(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    os.chmod(temporary, mode)
    os.replace(temporary, path)


def _print_check(args, kind: str, target: str, config: Path | None, key: str, environ, cwd: Path, home: Path):
    """Print check for the entry we wrote and return its report.

    The shell's password is not in the entry, so check must not see it either. libpq reads
    PGPASSWORD and PGPASSFILE, and pseudogate's MySQL connection MYSQL_PWD, from the process
    environment, not from the dict passed in, so they are removed there for the length of the
    check. A shell-only connection name is not part of the entry either.
    """
    from .cli import parse_args, run_check

    check_args = ["--demo"] if kind == "demo" else [f"--{kind}", target]
    if config is not None:
        check_args += ["--config", str(config)]
    parsed = parse_args(check_args, check=True)
    check_env = {k: v for k, v in environ.items() if k not in _DRIVER_SECRETS and k != CONNECTION_ENV}
    check_env[KEY_ENV] = key
    held = {k: os.environ.pop(k) for k in _DRIVER_SECRETS if k in os.environ}
    try:
        report = run_check(parsed, check_env, cwd, home)
    finally:
        os.environ.update(held)
    text = report.text()
    if key in text:
        raise InstallError("check printed the token key; nothing further was printed")
    if not args.json:
        print(text, end="" if text.endswith("\n") else "\n")
    return report
