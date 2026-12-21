"""The files that publish veilsql agree with each other.

Intent: release veilsql 0.1.0 on PyPI and list it in the MCP server
registry. The registry accepts a version only when the PyPI package carries the
`mcp-name` line of the same server name, so a mismatch found after the PyPI upload is
public and cannot be undone. Expected values come from pyproject.toml, the one owner of
the version.
"""

import json
import re
import sys
from pathlib import Path

import veilsql

if sys.version_info >= (3, 11):
    import tomllib
else:  # pytest requires tomli below 3.11
    import tomli as tomllib

ROOT = Path(__file__).resolve().parent.parent
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
SERVER = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))


def test_package_version_is_the_project_version():
    assert veilsql.__version__ == PROJECT["version"]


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

