"""Fail when a commit in a range names an author or committer by a personal address.

Usage: python scripts/check_commit_identity.py BASE..HEAD (run from the repository root)

The address must be GitHub's noreply form, `ID+login@users.noreply.github.com` or
`login@users.noreply.github.com`, or `noreply@github.com`, which GitHub uses for commits it makes
in the browser. Checking the form, not a list of banned addresses, keeps every personal address
out of this file. Prints each failing commit's short id, its role and the subject, never the address.
Exits 1 when any commit fails.
"""

import re
import subprocess
import sys

ALLOWED = re.compile(r"^(\d+\+)?[A-Za-z0-9-]+(\[bot\])?@users\.noreply\.github\.com$|^noreply@github\.com$")
SEPARATOR = "\x1f"


def failures(log: str) -> list[str]:
    """One line per commit in `git log --format=%h<US>%ae<US>%ce<US>%s` text that fails."""
    found = []
    for line in log.splitlines():
        sha, author, committer, subject = line.split(SEPARATOR, 3)
        roles = [role for role, email in (("author", author), ("committer", committer)) if not ALLOWED.match(email)]
        if roles:
            found.append(f"{sha} {' and '.join(roles)}: {subject}")
    return found


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    log = subprocess.run(
        ["git", "log", f"--format=%h{SEPARATOR}%ae{SEPARATOR}%ce{SEPARATOR}%s", sys.argv[1]],
        check=True, capture_output=True, text=True,
    ).stdout
    bad = failures(log)
    for line in bad:
        print(line, file=sys.stderr)
    if bad:
        sys.exit(f"{len(bad)} commit(s) use an address that is not a GitHub noreply address. "
                 "Set user.email to your noreply address, then amend or rebase the commits.")
