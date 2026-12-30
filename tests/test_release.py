"""The files that publish pseudogate agree with each other.

Intent: release pseudogate on PyPI and list it in the MCP server
registry. The registry accepts a version only when the PyPI package carries the
`mcp-name` line of the same server name, so a mismatch found after the PyPI upload is
public and cannot be undone. Expected values come from pyproject.toml, the one owner of
the version.
"""

import json
import re
import subprocess
import sys
from pathlib import Path

import pseudogate

import tomllib

ROOT = Path(__file__).resolve().parent.parent
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
SERVER = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))


USES_FILES = [
    ROOT / "action.yml",
    *sorted(p for ext in ("*.yml", "*.yaml") for p in (ROOT / ".github" / "workflows").glob(ext)),
]
USES_LINE = re.compile(r"^\s*(?:-\s+)?uses:\s+(\S+)[ \t]*(.*)$", re.MULTILINE)
PINNED_TO_COMMIT = re.compile(r"[\w.-]+/[\w.-]+(/[\w.-]+)*@[0-9a-f]{40}$")
VERSION_COMMENT = re.compile(r"#\s*v\d+(\.\d+)*$")
# A workflow of this repository, read at the same commit as the workflow that calls it.
LOCAL_WORKFLOW = re.compile(r"\./\.github/workflows/[\w.-]+\.ya?ml$")


def test_every_uses_is_pinned_to_a_full_commit_or_is_a_workflow_of_this_repository():
    # Intent: close release supply-chain gaps before publishing. A tag or branch can
    # move after review, so every action must name a commit.
    for path in USES_FILES:
        text = path.read_text(encoding="utf-8")
        matches = list(USES_LINE.finditer(text))
        assert len(matches) == text.count("uses:"), f"{path.name}: a uses line did not match"
        local = [m.group(1) for m in matches if LOCAL_WORKFLOW.match(m.group(1))]
        assert all((ROOT / name).is_file() for name in local), f"{path.name}: calls a missing workflow: {local}"
        bad = [m.group(0).strip() for m in matches if m.group(1) not in local
               and not (PINNED_TO_COMMIT.match(m.group(1)) and VERSION_COMMENT.match(m.group(2)))]
        assert bad == [], f"{path.name}: not pinned to a full commit with a version comment: {bad}"


def test_package_version_is_the_project_version():
    assert pseudogate.__version__ == PROJECT["version"]


def test_module_cli_reports_the_project_version():
    result = subprocess.run(
        [sys.executable, "-m", "pseudogate", "--version"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == f"pseudogate {PROJECT['version']}"


def test_registry_entry_names_the_pypi_package_at_this_version():
    (package,) = SERVER["packages"]
    assert SERVER["version"] == PROJECT["version"]
    assert package["version"] == PROJECT["version"]
    assert package["identifier"] == PROJECT["name"]
    assert package["registryType"] == "pypi"


def test_registry_entry_launches_with_python_312():
    # Intent: uvx fails on a machine whose only Python is older than 3.11 unless it is told 3.12.
    (package,) = SERVER["packages"]
    assert package["runtimeHint"] == "uvx"
    assert package["runtimeArguments"] == [{"type": "named", "name": "--python", "value": "3.12"}]


def test_registry_entry_starts_without_arguments_and_keeps_passwords_in_secret_variables():
    # Intent (agent-ready plan): a client installs from the registry with no required
    # argument, the database comes from PSEUDOGATE_SOURCE, and every variable that can hold
    # a password is marked secret so the client keeps it out of plain settings.
    from pseudogate.credentials import MYSQL_PWD_ENV
    from pseudogate.source import SOURCE_ENV
    from pseudogate.tokens import KEY_ENV

    (package,) = SERVER["packages"]
    assert [a for a in package.get("packageArguments", []) if a.get("isRequired")] == []
    variables = {v["name"]: v for v in package["environmentVariables"]}
    secret = {name for name, v in variables.items() if v.get("isSecret")}
    assert secret == {SOURCE_ENV, "PGPASSWORD", MYSQL_PWD_ENV, KEY_ENV}
    assert not any(v.get("isRequired") for v in variables.values())


def test_registry_description_names_all_five_databases_within_the_limit():
    # The registry schema caps description at 100 characters.
    description = SERVER["description"]
    assert len(description) <= 100
    assert all(name in description for name in ("DuckDB", "Postgres", "MySQL", "MariaDB", "BigQuery"))


def test_the_uvx_line_for_the_spacy_model_names_the_model_the_project_installs():
    # The model is not on PyPI, so the line pseudogate prints carries its URL; it must stay
    # the one the project's own environment is built and tested with.
    from pseudogate.extras import NLP_MODEL_URL

    sources = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["uv"]["sources"]
    assert NLP_MODEL_URL == sources["en-core-web-lg"]["url"]


def test_readme_carries_the_registry_ownership_line_for_the_server_name():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert re.search(rf"mcp-name: {re.escape(SERVER['name'])}(\s|-->)", readme)


def test_registry_repository_matches_the_project_url():
    assert SERVER["repository"]["url"] == PROJECT["urls"]["Repository"]
    assert SERVER["websiteUrl"] == PROJECT["urls"]["Homepage"]
    assert SERVER["name"] == "io.github." + PROJECT["urls"]["Repository"].split("/")[-2] + "/" + PROJECT["name"]



def test_project_is_named_pseudogate_with_its_console_script_and_tagline():
    # Intent: the project was renamed to pseudogate, tagline "agent data gateway".
    # The summary and registry description no longer open with that tagline: the registry
    # sentence is fixed, and the summary leads with the need words. The README keeps
    # the tagline as the small label under its first line, which the last assertion holds.
    assert PROJECT["name"] == "pseudogate"
    assert PROJECT["scripts"] == {"pseudogate": "pseudogate.cli:main"}
    assert SERVER["name"].endswith("/pseudogate")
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


CHANGELOG = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")


def _load_extractor():
    import importlib.util

    spec = importlib.util.spec_from_file_location("changelog_notes", ROOT / "scripts" / "changelog_notes.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_changelog_has_a_dated_section_for_the_project_version():
    # Intent: each version tag publishes a GitHub release page with its CHANGELOG notes,
    # and the release workflow stops before any upload when the section is missing.
    assert _load_extractor().notes(CHANGELOG, PROJECT["version"]).strip()


def test_extractor_returns_exactly_the_0_2_0_section():
    extractor = _load_extractor()
    expected = CHANGELOG.split("## [0.2.0] - 2026-12-21\n", 1)[1].split("\n## [0.1.0]", 1)[0].strip() + "\n"
    got = extractor.notes(CHANGELOG, "0.2.0")
    assert got == expected
    assert got.startswith("### Added\n\n- Personal columns are detected by name")
    assert "[0.1.0]" not in got and "Read-only MCP gateway" not in got and "PHI mode" not in got


def test_extractor_refuses_a_version_without_a_dated_section():
    import pytest

    extractor = _load_extractor()
    with pytest.raises(ValueError):
        extractor.notes(CHANGELOG, "9.9.9")
    with pytest.raises(ValueError):
        extractor.notes(CHANGELOG, "Unreleased")
