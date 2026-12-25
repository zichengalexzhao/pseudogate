"""scripts/check_commit_identity.py: a commit passes only with GitHub noreply addresses.

Intent: every pseudogate commit uses the owner's GitHub noreply address as author and committer.
"""

import importlib.util
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("check_commit_identity", ROOT / "scripts" / "check_commit_identity.py")
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

NOREPLY = "180324936+example-owner@users.noreply.github.com"
PERSONAL = "someone@example.com"


def commit(repo: Path, subject: str, author: str, committer: str) -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "A", "GIT_AUTHOR_EMAIL": author,
        "GIT_COMMITTER_NAME": "A", "GIT_COMMITTER_EMAIL": committer,
    }
    subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", subject], cwd=repo, env=env, check=True)


def run(repo: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["python", str(ROOT / "scripts" / "check_commit_identity.py"), "HEAD"],
        cwd=repo, capture_output=True, text=True,
    )


def test_noreply_commits_pass(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    commit(tmp_path, "ok", NOREPLY, NOREPLY)
    commit(tmp_path, "web edit", NOREPLY, "noreply@github.com")
    assert run(tmp_path).returncode == 0


def test_personal_author_or_committer_fails_without_printing_the_address(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    commit(tmp_path, "fine", NOREPLY, NOREPLY)
    commit(tmp_path, "bad author", PERSONAL, NOREPLY)
    commit(tmp_path, "bad committer", NOREPLY, PERSONAL)
    result = run(tmp_path)
    assert result.returncode == 1
    assert "author: bad author" in result.stderr
    assert "committer: bad committer" in result.stderr
    assert "fine" not in result.stderr
    assert PERSONAL not in result.stderr + result.stdout


def test_similar_looking_addresses_fail():
    sep = check.SEPARATOR
    for email in ("a@users.noreply.github.com.example.com", "a@noreply.github.com", "x@users.noreply.github.org"):
        assert check.failures(f"abc{sep}{email}{sep}{email}{sep}s")
