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

from .credentials import parse_conninfo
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
_PASSWORD = {
    "claude-code": "Add PGPASSWORD to the {name} entry in Claude Code user settings, then start a new Claude Code session.",
    "codex": "Add PGPASSWORD to the {name} server in the Codex user config, then start a new Codex session.",
    "gemini": "Add PGPASSWORD to the {name} server in Gemini CLI user settings, then start a new Gemini CLI session.",
}
_WROTE = {
    "claude-code": "Claude Code user settings (~/.claude.json)",
    "codex": "Codex user config (~/.codex/config.toml)",
    "gemini": "Gemini CLI user settings (~/.gemini/settings.json)",
}
_NAMES = {"demo": "pseudogate", "duckdb": "pseudogate-duckdb", "postgres": "pseudogate-postgres"}
_NAME = re.compile(r"^[A-Za-z0-9_-]+$")
_HEADER = re.compile(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$")
_KEY_BYTES = 32


class InstallError(Exception):
    """A usage error. The message never quotes a connection string: it may hold a password."""


def parse_install_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="pseudogate install",
        description="Write a user-level MCP entry for Claude Code, Codex or Gemini CLI, run check, and print the "
        "one next step. Paths are saved absolute. A token key is written into the entry and not printed. A database "
        "password is not written into the entry or the shell. "
        + NEW_SESSION,
    )
    parser.add_argument("--client", required=True, choices=CLIENTS, help="which client's user-level entry to write")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--demo", nargs="?", const="shop", choices=["shop"], help="the made-up demo shop")
    source.add_argument("--duckdb", metavar="PATH", help="DuckDB file, saved as an absolute path")
    source.add_argument("--postgres", metavar="DSN", help="Postgres address with no password in it")
    parser.add_argument("--name", metavar="NAME", help="server name (default depends on the database)")
    parser.add_argument("--config", metavar="FILE", help="pseudogate.yaml, saved as an absolute path")
    return parser.parse_args(argv)


def next_step(client: str, kind: str, name: str) -> str:
    """The one user action for this client, then the new-session sentence."""
    action = _PASSWORD[client].format(name=name) if kind == "postgres" else _SESSION[client]
    return f"next: {action} {NEW_SESSION}"


def run_install(args: argparse.Namespace, environ: dict[str, str], cwd: Path, home: Path) -> int:
    """Write the entry, print check, print the next step. Returns 0 when check is ready, else 1."""
    kind, target, config = _source(args, cwd)
    name = args.name or _NAMES[kind]
    if not _NAME.fullmatch(name):
        raise InstallError("--name must be letters, digits, hyphens or underscores")
    uvx = _uvx()
    launch = _launch_args(kind, target, config)
    _assert_absolute(uvx, launch, kind)
    path = _entry_path(home, args.client)
    key = _existing_key(path, args.client, name) or secrets.token_hex(_KEY_BYTES)
    _write_entry(path, args.client, name, uvx, launch, key)
    print(f"wrote: {_WROTE[args.client]}, server {name}")
    ready = _print_check(args, kind, target, config, key, environ, cwd, home)
    print(next_step(args.client, kind, name))
    return 0 if ready else 1


def _source(args: argparse.Namespace, cwd: Path) -> tuple[str, str, Path | None]:
    config = _absolute_file(args.config, cwd, "config file") if args.config else None
    if args.demo:
        return "demo", args.demo, config
    if args.duckdb:
        return "duckdb", str(_absolute_file(args.duckdb, cwd, "DuckDB file")), config
    if _has_password(args.postgres):
        raise InstallError(
            "the Postgres address contains a password; leave it out of this command and add PGPASSWORD "
            "where the next step says"
        )
    return "postgres", args.postgres, config


def _has_password(dsn: str) -> bool:
    params = parse_conninfo(dsn)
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
    path = Path(found).resolve()
    if not path.is_absolute():
        raise InstallError("uvx did not resolve to an absolute path; install uv, then run this command again")
    return path


def _launch_args(kind: str, target: str, config: Path | None) -> list[str]:
    # Postgres needs the postgres extra, and an extra needs --python 3.12 or uvx fails
    # on a machine whose only Python is older than 3.11. The demo and a DuckDB file do not.
    args: list[str] = []
    if kind == "postgres":
        args += ["--python", "3.12", "--from", "pseudogate[postgres]"]
    args.append("pseudogate")
    if kind == "demo":
        args.append("--demo")
    elif kind == "duckdb":
        args += ["--duckdb", target]
    else:
        args += ["--postgres", target]
    if config is not None:
        args += ["--config", str(config)]
    return args


def _assert_absolute(uvx: Path, launch: list[str], kind: str) -> None:
    """The saved command and every saved filesystem path are absolute. A relative one is not written."""
    paths = [uvx]
    if kind == "duckdb":
        paths.append(Path(launch[launch.index("--duckdb") + 1]))
    if "--config" in launch:
        paths.append(Path(launch[launch.index("--config") + 1]))
    if any(not path.is_absolute() for path in paths):
        raise InstallError("refusing to save a relative path")


def _entry_path(home: Path, client: str) -> Path:
    if client == "claude-code":
        return home / ".claude.json"
    if client == "codex":
        return home / ".codex" / "config.toml"
    return home / ".gemini" / "settings.json"


def _existing_key(path: Path, client: str, name: str) -> str | None:
    if not path.is_file():
        return None
    try:
        if client == "codex":
            data = tomllib.loads(path.read_text(encoding="utf-8"))
            env = ((data.get("mcp_servers") or {}).get(name) or {}).get("env") or {}
        else:
            data = json.loads(path.read_text(encoding="utf-8"))
            env = ((data.get("mcpServers") or {}).get(name) or {}).get("env") or {}
    except (OSError, json.JSONDecodeError, tomllib.TOMLDecodeError) as error:
        raise InstallError(f"cannot read {path.name}: {error.__class__.__name__}") from None
    key = env.get(KEY_ENV) if isinstance(env, dict) else None
    if isinstance(key, str) and len(key.encode("utf-8")) >= 16:
        return key
    return None


def _write_entry(path: Path, client: str, name: str, uvx: Path, launch: list[str], key: str) -> None:
    if client == "codex":
        text = _codex_text(path, name, uvx, launch, key)
    else:
        text = _json_text(path, client, name, uvx, launch, key)
    _replace(path, text)


def _json_text(path: Path, client: str, name: str, uvx: Path, launch: list[str], key: str) -> str:
    data = _read_json(path)
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise InstallError(f"{path.name} has no mcpServers object")
    current = servers.get(name) if isinstance(servers.get(name), dict) else {}
    # A re-run keeps env keys the user already added, including a password. The shell's
    # password is never read here, so this command cannot copy it in.
    env = dict(current.get("env") or {})
    env[KEY_ENV] = key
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


def _codex_text(path: Path, name: str, uvx: Path, launch: list[str], key: str) -> str:
    kept_env = {}
    if path.is_file():
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError:
            raise InstallError(f"cannot read {path.name}: invalid TOML") from None
        env = ((data.get("mcp_servers") or {}).get(name) or {}).get("env") or {}
        if isinstance(env, dict):
            kept_env = {k: v for k, v in env.items() if k != KEY_ENV and isinstance(v, str)}
        body = _drop_server(path.read_text(encoding="utf-8"), name).rstrip()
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
    return f"{body}\n\n{table}" if body else table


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
        elif re.match(rf"^\s*mcp_servers\.(?:{re.escape(name)}|{re.escape(quoted)})\b", line):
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
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    os.chmod(temporary, mode)
    os.replace(temporary, path)


def _print_check(args, kind: str, target: str, config: Path | None, key: str, environ, cwd: Path, home: Path) -> bool:
    """Print check for the entry we wrote. The shell's password is not copied in, so the report matches the entry."""
    from .cli import parse_args, run_check

    check_args = ["--demo"] if kind == "demo" else [f"--{kind}", target]
    if config is not None:
        check_args += ["--config", str(config)]
    parsed = parse_args(check_args, check=True)
    check_env = dict(environ)
    check_env.pop("PGPASSWORD", None)
    check_env.pop("PGPASSFILE", None)
    check_env[KEY_ENV] = key
    report = run_check(parsed, check_env, cwd, home)
    text = report.text()
    if key in text:
        raise InstallError("check printed the token key; nothing further was printed")
    print(text, end="" if text.endswith("\n") else "\n")
    return report.ready
