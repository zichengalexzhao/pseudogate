"""The Claude Code, Codex and Gemini CLI plugin files agree with each other and with PyPI.

Intent (the plugin task's words): the plugin starts pseudogate with `uv run --locked` from a
lockfile that pins one released version, the manifests of the three clients name that same
version, the marketplaces point at the plugin folder, secrets are asked for as secret
settings and never written in a file, the README is 40 words or more with the LICENSE beside
it, and the skills are the same files wherever a client reads them. The released version is
the one pinned in the plugin's own pyproject.toml, not the project's version on main, so
the pin moves only when a release is published.
"""

import json
import re
import sys
from pathlib import Path

import pytest

if sys.version_info >= (3, 11):
    import tomllib
else:  # pytest requires tomli below 3.11
    import tomli as tomllib

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "plugins" / "pseudogate"
SECRETS = {"PSEUDOGATE_TOKEN_KEY", "PGPASSWORD"}


def load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def pinned_version() -> str:
    dependencies = tomllib.loads((PLUGIN / "pyproject.toml").read_text(encoding="utf-8"))["project"]["dependencies"]
    [pin] = [d for d in dependencies if d.startswith("pseudogate")]
    match = re.fullmatch(r"pseudogate(?:\[[a-z,]+\])?==(\d+\.\d+\.\d+)", pin)
    assert match, f"the plugin must pin an exact release, not {pin!r}"
    return match.group(1)


def test_lockfile_locks_exactly_the_pinned_release_from_pypi():
    lock = tomllib.loads((PLUGIN / "uv.lock").read_text(encoding="utf-8"))
    [package] = [p for p in lock["package"] if p["name"] == "pseudogate"]
    assert package["version"] == pinned_version()
    assert package["source"] == {"registry": "https://pypi.org/simple"}


def test_pin_is_not_ahead_of_the_project_version():
    # The project's version may be ahead on main; the pin may never be ahead of it.
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    as_tuple = lambda v: tuple(int(n) for n in v.split("."))
    assert as_tuple(pinned_version()) <= as_tuple(project)


@pytest.mark.parametrize(
    "path",
    [
        PLUGIN / ".claude-plugin" / "plugin.json",
        PLUGIN / ".codex-plugin" / "plugin.json",
        ROOT / "gemini-extension.json",
        ROOT / ".claude-plugin" / "marketplace.json",
    ],
    ids=lambda p: p.relative_to(ROOT).as_posix(),
)
def test_every_manifest_names_the_pinned_release(path):
    data = load(path)
    version = data["plugins"][0]["version"] if "plugins" in data else data["version"]
    assert version == pinned_version()


def test_claude_plugin_starts_the_locked_server_and_keeps_secrets_in_secret_settings():
    manifest = load(PLUGIN / ".claude-plugin" / "plugin.json")
    server = manifest["mcpServers"]["pseudogate"]
    assert server["command"] == "uv"
    assert server["args"][:2] == ["run", "--locked"]
    options = manifest["userConfig"]
    assert options["source"]["default"] == "demo"
    by_variable = {variable: re.fullmatch(r"\$\{user_config\.(\w+)\}", ref).group(1) for variable, ref in server["env"].items() if ref.startswith("${user_config.")}
    for variable in SECRETS:
        assert options[by_variable[variable]]["sensitive"] is True, variable
    assert all(len(option["description"]) > 20 for option in options.values())
    # PSEUDOGATE_CONFIG is a path, so a plain file setting and never a secret.
    assert options[by_variable["PSEUDOGATE_CONFIG"]]["type"] == "file"
    assert "sensitive" not in options[by_variable["PSEUDOGATE_CONFIG"]]


def test_gemini_extension_stores_secrets_in_the_keychain_and_reads_the_same_variables():
    settings = {s["envVar"]: s for s in load(ROOT / "gemini-extension.json")["settings"]}
    assert {v for v, s in settings.items() if s["sensitive"]} == SECRETS
    assert set(settings) == {"PSEUDOGATE_SOURCE", "PGPASSWORD", "PSEUDOGATE_TOKEN_KEY", "GOOGLE_APPLICATION_CREDENTIALS", "PSEUDOGATE_CONFIG"}


def test_codex_server_takes_its_variables_from_the_environment_and_starts_from_the_plugin_folder():
    server = load(PLUGIN / "codex-mcp.json")["mcpServers"]["pseudogate"]
    assert {"PSEUDOGATE_SOURCE", "PGPASSWORD", "PSEUDOGATE_TOKEN_KEY", "GOOGLE_APPLICATION_CREDENTIALS", "PSEUDOGATE_CONFIG", "PGHOST", "PGUSER", "PGDATABASE"} <= set(server["env_vars"])
    assert not (PLUGIN / ".mcp.json").exists()  # Claude Code reads that path by default
    assert server["cwd"] == "./"
    assert load(PLUGIN / ".codex-plugin" / "plugin.json")["mcpServers"] == "./codex-mcp.json"


def test_launch_script_defaults_to_the_demo_and_runs_the_locked_server():
    script = (PLUGIN / "serve.sh").read_text(encoding="utf-8")
    assert '${PSEUDOGATE_SOURCE:-demo}' in script
    assert "exec uv run --locked pseudogate" in script
    assert (PLUGIN / "serve.sh").stat().st_mode & 0o111


def test_marketplaces_point_at_the_plugin_folder():
    claude = load(ROOT / ".claude-plugin" / "marketplace.json")
    codex = load(ROOT / ".agents" / "plugins" / "marketplace.json")
    assert [(p["name"], p["source"]) for p in claude["plugins"]] == [
        ("pseudogate", "./plugins/pseudogate"),
        ("pseudogate-skills", "./plugins/pseudogate-skills"),
    ]
    assert [(p["name"], p["source"]["path"]) for p in codex["plugins"]] == [("pseudogate", "./plugins/pseudogate")]
    assert (ROOT / "plugins" / "pseudogate").is_dir()


def test_readme_has_forty_words_outside_code_and_the_licence_is_the_projects():
    text = re.sub(r"```.*?```", "", (PLUGIN / "README.md").read_text(encoding="utf-8"), flags=re.S)
    assert len(text.split()) >= 40
    assert (PLUGIN / "LICENSE").read_bytes() == (ROOT / "LICENSE").read_bytes()


def test_no_plugin_file_holds_a_database_password_or_a_config_file_that_changes_uv():
    for path in PLUGIN.rglob("*"):
        if not path.is_file() or ".venv" in path.parts or path.suffix == ".png":
            continue
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"postgres(?:ql)?://[^\s:@]+:[^\s@]+@", text), path
    assert not any(p.name in {".DS_Store", ".npmrc", "uv.toml"} for p in PLUGIN.rglob("*"))


def test_skills_are_the_same_files_for_every_client():
    top = {p.parent.name: p.read_bytes() for p in (ROOT / "skills").glob("*/SKILL.md")}
    inside = {p.parent.name: p.read_bytes() for p in (PLUGIN / "skills").glob("*/SKILL.md")}
    assert set(top) == {"pseudogate", "pseudogate-setup"}
    assert top == inside


def test_setup_skill_acts_on_what_the_user_said_and_asks_only_for_a_secret():
    # Intent: the install-command part reverses the explain-and-ask skill. The skill
    # uses the database and client the user already named, runs install, and asks only
    # for a secret. A password still never goes in the chat.
    text = (ROOT / "skills" / "pseudogate-setup" / "SKILL.md").read_text(encoding="utf-8")
    assert "Explain, then ask" not in text
    assert "Ask only for a secret" in text
    assert "pseudogate install" in text
    assert "pseudogate check" in text
    assert "A client does not load a server added during the session that added it." in text
    assert re.search(r"[Nn]ever ask for a password or key in the chat", text)
    assert "AGENTS.md" in text


def test_every_eval_case_has_a_prompt_and_a_grader():
    cases = [p for p in (PLUGIN / "evals").iterdir() if p.is_dir() and p.name != "mocks"]
    assert {p.name for p in cases} >= {"queries-through-gateway", "opens-no-direct-connection", "no-password-in-chat"}
    for case in cases:
        assert (case / "prompt.md").is_file(), case
        assert list((case / "graders").glob("*.md")), case


def test_root_mcp_json_runs_the_demo_server_for_directories_that_read_it():
    server = load(ROOT / ".mcp.json")["mcpServers"]["pseudogate"]
    assert (server["command"], server["args"]) == ("uvx", ["pseudogate", "--demo"])


SKILLS_ONLY = ROOT / "plugins" / "pseudogate-skills"


def test_skills_only_plugin_holds_nothing_the_directory_reserves_for_verified_organizations():
    # The directory takes a local server, scripts and package-manager files only from
    # Verified organizations, so this plugin is text, JSON and one image.
    manifest = load(SKILLS_ONLY / ".claude-plugin" / "plugin.json")
    assert not {"mcpServers", "hooks", "userConfig", "network"} & manifest.keys()
    assert manifest["version"] == pinned_version()
    allowed = {".md", ".json", ".png"}
    files = [p for p in SKILLS_ONLY.rglob("*") if p.is_file()]
    assert files and all(p.suffix in allowed or p.name == "LICENSE" for p in files), files
    assert not any(p.read_bytes().startswith(b"#!") for p in files)
    assert (SKILLS_ONLY / "LICENSE").read_bytes() == (ROOT / "LICENSE").read_bytes()


def test_skills_only_plugin_has_the_tokens_skill_unchanged_and_a_setup_skill_without_a_launcher():
    same = (ROOT / "skills" / "pseudogate" / "SKILL.md").read_bytes()
    assert (SKILLS_ONLY / "skills" / "pseudogate" / "SKILL.md").read_bytes() == same
    setup = (SKILLS_ONLY / "skills" / "pseudogate-setup" / "SKILL.md").read_text(encoding="utf-8")
    assert not re.search(r"\buvx?\b", setup)
    assert "Explain, then ask" not in setup
    assert "pseudogate install" in setup
    assert re.search(r"[Nn]ever ask for a password or key in the chat", setup)
    words = re.sub(r"```.*?```", "", (SKILLS_ONLY / "README.md").read_text(encoding="utf-8"), flags=re.S)
    assert len(words.split()) >= 40
