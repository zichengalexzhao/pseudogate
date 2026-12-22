"""Assemble pseudogate's one-page site into a folder that GitHub Pages publishes.

    python scripts/build_site.py _site

It copies every file in site/ and the brand and demo files the page names, so the link
preview, the icons and the demo are the same files the README and the MCP registry use.
It needs only the standard library, so the Pages workflow runs it without installing
anything. site/demo-last-frame.png is the last frame of docs/demo-no-config.gif, saved
as a PNG with the same pixels.
"""

from __future__ import annotations

import argparse
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SITE = ROOT / "site"
SHARED = [
    ROOT / "docs" / "brand" / "mark.svg",
    ROOT / "docs" / "brand" / "mark-512.png",
    ROOT / "docs" / "brand" / "social-preview.png",
    ROOT / "docs" / "demo-no-config.gif",
]


def build(out: Path) -> list[Path]:
    """Copy the site's files into `out`, which must not exist yet, and return them."""
    out.mkdir(parents=True)
    sources = sorted(path for path in SITE.iterdir() if path.is_file()) + SHARED
    names = [source.name for source in sources]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise SystemExit(f"two files would publish as {', '.join(duplicates)}")
    for source in sources:
        shutil.copyfile(source, out / source.name)
    return [out / name for name in names]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("out", type=Path, help="folder to create, such as _site")
    for path in build(parser.parse_args().out):
        print(f"{path.name}  {path.stat().st_size:,} bytes")


if __name__ == "__main__":
    main()
