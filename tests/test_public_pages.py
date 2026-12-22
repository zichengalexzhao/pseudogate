"""pseudogate's public pages stay readable by everyone and reachable from every place they show.

Intent: the public pages are accessible and easy to find. The README is read on GitHub
and on PyPI, where a relative link or image address leads nowhere and an image without
alt text says nothing to a screen reader. The MCP registry and the clients that read it
show the first icon server.json names, fetched from this repository's main branch.
GitHub's link preview takes a picture only under 1 MB and shows 1280x640 best.

Each check is a function that lists what it finds; the planted cases show each one
catches the breach it is for.
"""

from __future__ import annotations

import json
import struct
import sys
import zlib
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from markdown_it import MarkdownIt

if sys.version_info >= (3, 11):
    import tomllib
else:  # pytest requires tomli below 3.11
    import tomli as tomllib

ROOT = Path(__file__).resolve().parent.parent
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
REPOSITORY = PROJECT["urls"]["Repository"]
RAW_MAIN = REPOSITORY.replace("https://github.com/", "https://raw.githubusercontent.com/") + "/main/"
SOCIAL_PREVIEW = ROOT / "docs" / "brand" / "social-preview.png"

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# GitHub's docs on the link preview: "a PNG, JPG, or GIF file under 1 MB in size", and
# "1280 by 640 pixels for best display". 1 MB is read as the smaller megabyte, so a file
# between 1,000,000 and 1,048,576 bytes is not left to how GitHub counts.
PREVIEW_MAX_BYTES = 1_000_000
PREVIEW_SIZE = (1280, 640)
# The 2025-12-11 server.json schema caps an icon's src at 255 characters.
ICON_SRC_MAX = 255


class _Tags(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.images: list[dict[str, str | None]] = []
        self.addresses: list[str] = []

    def handle_starttag(self, tag, attrs):
        found = dict(attrs)
        if tag == "img":
            self.images.append(found)
        for name in ("href", "src"):
            if found.get(name) is not None:
                self.addresses.append(found[name])
        if found.get("srcset"):
            self.addresses += [part.split()[0] for part in found["srcset"].split(",") if part.strip()]


def tags(markdown: str) -> _Tags:
    """The tags of the README as GitHub and PyPI draw it: Markdown, tables and raw HTML."""
    html = MarkdownIt("commonmark", {"html": True}).enable("table").render(markdown)
    parser = _Tags()
    parser.feed(html)
    return parser


def images_without_alt(markdown: str) -> list[str]:
    return [str(image.get("src")) for image in tags(markdown).images if not (image.get("alt") or "").strip()]


def addresses_that_do_not_travel(markdown: str) -> list[str]:
    """Link and image addresses that break once the README is shown away from the repository."""
    return [
        address for address in tags(markdown).addresses
        if not address.startswith("#") and urlsplit(address).scheme not in ("https", "http", "mailto")
    ]


def png_size(data: bytes) -> tuple[int, int] | None:
    if data[:8] != PNG_SIGNATURE or data[12:16] != b"IHDR":
        return None
    return struct.unpack(">II", data[16:24])


def icon_problems(server: dict) -> list[str]:
    problems = []
    for icon in server.get("icons", []):
        src = icon["src"]
        if len(src) > ICON_SRC_MAX:
            problems.append(f"{src}: longer than {ICON_SRC_MAX} characters")
        if not src.startswith(RAW_MAIN):
            problems.append(f"{src}: not a file on this repository's main branch")
            continue
        path = ROOT / src[len(RAW_MAIN):]
        if not path.is_file():
            problems.append(f"{src}: no such file in the repository")
            continue
        data = path.read_bytes()
        if icon.get("mimeType") == "image/png":
            size = png_size(data)
            if size is None:
                problems.append(f"{src}: not a PNG file")
            elif icon.get("sizes") != [f"{size[0]}x{size[1]}"]:
                problems.append(f"{src}: sizes {icon.get('sizes')} but the file is {size[0]}x{size[1]}")
        elif icon.get("mimeType") == "image/svg+xml":
            if b"<svg" not in data[:1024]:
                problems.append(f"{src}: not an SVG file")
            elif icon.get("sizes") != ["any"]:
                problems.append(f"{src}: an SVG scales to any size, but sizes is {icon.get('sizes')}")
        else:
            problems.append(f"{src}: mimeType {icon.get('mimeType')} is not image/png or image/svg+xml")
    return problems


def preview_problems(data: bytes) -> list[str]:
    problems = []
    size = png_size(data)
    if size != PREVIEW_SIZE:
        problems.append(f"size {size}, not {PREVIEW_SIZE}")
    if len(data) >= PREVIEW_MAX_BYTES:
        problems.append(f"{len(data):,} bytes, not under {PREVIEW_MAX_BYTES:,}")
    return problems


def readme() -> str:
    return (ROOT / "README.md").read_text(encoding="utf-8")


def server() -> dict:
    return json.loads((ROOT / "server.json").read_text(encoding="utf-8"))


def test_every_readme_image_has_alt_text():
    found = tags(readme())
    # The heading, four badges and the demo: a scan that saw none would pass on nothing.
    assert len(found.images) >= 6
    assert images_without_alt(readme()) == []


def test_every_readme_link_and_image_address_is_absolute_or_an_anchor():
    assert tags(readme()).addresses
    assert addresses_that_do_not_travel(readme()) == []


def test_registry_icons_name_repository_files_of_their_stated_size():
    assert server()["icons"]
    assert icon_problems(server()) == []


def test_social_preview_is_1280_by_640_and_under_1_mb():
    assert preview_problems(SOCIAL_PREVIEW.read_bytes()) == []


@pytest.mark.parametrize(
    "markdown",
    [
        "![](https://raw.githubusercontent.com/zichengalexzhao/pseudogate/main/docs/demo-no-config.gif)",
        '<img src="https://raw.githubusercontent.com/zichengalexzhao/pseudogate/main/docs/brand/wordmark-light.svg">',
        '<picture><img alt=" " src="https://img.shields.io/pypi/v/pseudogate"></picture>',
    ],
)
def test_planted_image_without_alt_text_is_caught(markdown):
    assert images_without_alt(markdown)


@pytest.mark.parametrize(
    "markdown",
    [
        "serves. [docs/read-only-bypass-tests.md](docs/read-only-bypass-tests.md) lists the",
        "Read [the security\npolicy](SECURITY.md) before you report.",
        '<img alt="pseudogate" src="docs/brand/wordmark-light.svg">',
        '<picture><source media="(prefers-color-scheme: dark)" srcset="docs/brand/wordmark-dark.svg">'
        '<img alt="pseudogate" src="https://example.com/a.svg"></picture>',
    ],
)
def test_planted_relative_address_is_caught(markdown):
    assert addresses_that_do_not_travel(markdown)


def test_anchors_and_absolute_addresses_pass():
    markdown = "[Tokens](#tokens), [MCP](https://modelcontextprotocol.io) and ![demo](https://example.com/d.gif)"
    assert addresses_that_do_not_travel(markdown) == []


def _icons(*icons: dict) -> dict:
    return {**server(), "icons": list(icons)}


@pytest.mark.parametrize(
    ("icon", "problem"),
    [
        ({"src": RAW_MAIN + "docs/brand/mark-1024.png", "mimeType": "image/png", "sizes": ["1024x1024"]},
         "no such file"),
        ({"src": RAW_MAIN + "docs/brand/mark-512.png", "mimeType": "image/png", "sizes": ["400x400"]},
         "but the file is 512x512"),
        ({"src": RAW_MAIN + "docs/brand/mark-400.png", "mimeType": "image/png", "sizes": ["512x512"]},
         "but the file is 400x400"),
        ({"src": RAW_MAIN + "docs/brand/mark.svg", "mimeType": "image/png", "sizes": ["512x512"]},
         "not a PNG file"),
        ({"src": RAW_MAIN + "docs/brand/mark.svg", "mimeType": "image/svg+xml", "sizes": ["512x512"]},
         "scales to any size"),
        ({"src": RAW_MAIN + "docs/brand/mark.svg", "sizes": ["any"]},
         "is not image/png or image/svg+xml"),
        ({"src": REPOSITORY + "/blob/main/docs/brand/mark-512.png", "mimeType": "image/png",
          "sizes": ["512x512"]},
         "not a file on this repository's main branch"),
        ({"src": RAW_MAIN + "docs/brand/" + "pseudogate-registry-icon-" * 8 + "512.png",
          "mimeType": "image/png", "sizes": ["512x512"]},
         "longer than 255 characters"),
    ],
)
def test_planted_icon_breach_is_caught(icon, problem):
    assert any(problem in found for found in icon_problems(_icons(icon)))


def _uncompressed(png: bytes) -> bytes:
    """The same picture with its pixel data stored without compression, as some exporters write it."""
    chunks, at = [], 8
    while at < len(png):
        (length,) = struct.unpack(">I", png[at:at + 4])
        chunks.append((png[at + 4:at + 8], png[at + 8:at + 8 + length]))
        at += 12 + length
    pixels = zlib.compress(zlib.decompress(b"".join(data for kind, data in chunks if kind == b"IDAT")), 0)
    out = PNG_SIGNATURE
    for kind, data in chunks:
        if kind == b"IDAT":
            if pixels is None:
                continue
            data, pixels = pixels, None
        out += struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return out


def test_planted_preview_of_the_wrong_size_is_caught():
    assert preview_problems((ROOT / "docs" / "brand" / "mark-512.png").read_bytes())


def test_planted_preview_over_1_mb_is_caught():
    heavy = _uncompressed(SOCIAL_PREVIEW.read_bytes())
    assert png_size(heavy) == PREVIEW_SIZE
    assert preview_problems(heavy)
