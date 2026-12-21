"""The files that publish pseudogate agree with each other.

Intent: release pseudogate 0.1.0 on PyPI and list it in the MCP server
registry. The registry accepts a version only when the PyPI package carries the
`mcp-name` line of the same server name, so a mismatch found after the PyPI upload is
public and cannot be undone. Expected values come from pyproject.toml, the one owner of
the version.
"""

import json
import re
import sys
from pathlib import Path

import yaml

import pseudogate

if sys.version_info >= (3, 11):
    import tomllib
else:  # pytest requires tomli below 3.11
    import tomli as tomllib

ROOT = Path(__file__).resolve().parent.parent
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
SERVER = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))


USES_FILES = [ROOT / "action.yml", *sorted((ROOT / ".github" / "workflows").glob("*.yml"))]
USES_LINE = re.compile(r"^\s*(?:-\s+)?uses:\s+(\S+)[ \t]*(.*)$", re.MULTILINE)
PINNED_TO_COMMIT = re.compile(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}$")
VERSION_COMMENT = re.compile(r"#\s*v\d+(\.\d+)*$")


def test_every_uses_is_pinned_to_a_full_commit_with_a_version_comment():
    # Intent: the captain's rule to close release supply-chain gaps before publishing.
    # A tag or branch can be moved after review, so every action must name a commit.
    for path in USES_FILES:
        text = path.read_text(encoding="utf-8")
        matches = list(USES_LINE.finditer(text))
        assert len(matches) == text.count("uses:"), f"{path.name}: a uses line did not match"
        bad = [m.group(0).strip() for m in matches
               if not (PINNED_TO_COMMIT.match(m.group(1)) and VERSION_COMMENT.match(m.group(2)))]
        assert bad == [], f"{path.name}: not pinned to a full commit with a version comment: {bad}"


def test_dependabot_updates_actions_and_pip_weekly():
    # Intent: pinned commits stay current, so Dependabot proposes each upgrade weekly.
    config = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
    updates = {u["package-ecosystem"]: u["schedule"]["interval"] for u in config["updates"]}
    assert updates == {"github-actions": "weekly", "pip": "weekly"}


def test_package_version_is_the_project_version():
    assert pseudogate.__version__ == PROJECT["version"]


def test_registry_entry_names_the_pypi_package_at_this_version():
    (package,) = SERVER["packages"]
    assert SERVER["version"] == PROJECT["version"]
    assert package["version"] == PROJECT["version"]
    assert package["identifier"] == PROJECT["name"]
    assert package["registryType"] == "pypi"


def test_readme_carries_the_registry_ownership_line_for_the_server_name():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert re.search(rf"mcp-name: {re.escape(SERVER['name'])}(\s|-->)", readme)


def test_registry_repository_matches_the_project_url():
    assert SERVER["repository"]["url"] == PROJECT["urls"]["Homepage"]
    assert SERVER["name"] == "io.github." + PROJECT["urls"]["Homepage"].split("/")[-2] + "/" + PROJECT["name"]



def test_project_is_named_pseudogate_with_its_console_script_and_tagline():
    # Intent: the project was renamed to pseudogate, tagline "agent data gateway".
    assert PROJECT["name"] == "pseudogate"
    assert PROJECT["scripts"] == {"pseudogate": "pseudogate.cli:main"}
    assert SERVER["name"].endswith("/pseudogate")
    for text in (PROJECT["description"], SERVER["description"]):
        assert text.lower().startswith("agent data gateway")
    assert "agent data gateway" in (ROOT / "README.md").read_text(encoding="utf-8").lower()


def test_no_file_in_the_repository_still_uses_the_old_name():
    import subprocess

    old = "veil" + "sql"
    tracked = subprocess.run(
        ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.split()
    hits = [
        f for f in tracked
        if old in f.lower() or old in (ROOT / f).read_text(encoding="utf-8", errors="ignore").lower()
    ]
    assert hits == []
