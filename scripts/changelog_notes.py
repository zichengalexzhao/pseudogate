"""Print the CHANGELOG.md section for one version, for a GitHub release page.

Usage: python scripts/changelog_notes.py 0.2.0 [CHANGELOG.md]
Exits 1 with a message on stderr when the version has no dated section.
"""

import re
import sys
from pathlib import Path


def notes(changelog: str, version: str) -> str:
    """The text under `## [version] - date`, up to the next `## ` heading."""
    heading = re.compile(rf"^## \[{re.escape(version)}\] - \d{{4}}-\d{{2}}-\d{{2}}[ \t]*$", re.MULTILINE)
    start = heading.search(changelog)
    if start is None:
        raise ValueError(f"CHANGELOG.md has no dated section for version {version}")
    rest = changelog[start.end():]
    following = re.search(r"^## ", rest, re.MULTILINE)
    return rest[: following.start() if following else len(rest)].strip() + "\n"


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3):
        sys.exit(__doc__)
    path = Path(sys.argv[2] if len(sys.argv) == 3 else "CHANGELOG.md")
    try:
        sys.stdout.write(notes(path.read_text(encoding="utf-8"), sys.argv[1]))
    except ValueError as error:
        sys.exit(str(error))
