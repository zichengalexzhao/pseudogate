"""pseudogate's public pages stay readable by everyone and reachable from every place they show.

Intent: the public pages are accessible and easy to find. The README is read on GitHub
and on PyPI, where a relative link or image address leads nowhere and an image without
alt text says nothing to a screen reader. The MCP registry and the clients that read it
show the first icon server.json names, fetched from this repository's main branch.
GitHub's link preview takes a picture only under 1 MB and shows 1280x640 best.

The one-page site in site/, published on GitHub Pages, keeps WCAG AA contrast in its
light and dark schemes, headings in order, alt text and no media that plays by itself;
its install line is the README's, and every file it names is published with it.

Each check is a function that lists what it finds; the planted cases show each one
catches the breach it is for.
"""

from __future__ import annotations

import importlib.util
import json
import re
import secrets
import struct
import tomllib
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

import anyio
import pytest
from markdown_it import MarkdownIt

from pseudogate.catalog import Catalog
from pseudogate.gateway import Gateway
from pseudogate.server import build_server, instructions
from pseudogate.tokens import TokenKey

ROOT = Path(__file__).resolve().parent.parent
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
REPOSITORY = PROJECT["urls"]["Repository"]
RAW_MAIN = REPOSITORY.replace("https://github.com/", "https://raw.githubusercontent.com/") + "/main/"
SOCIAL_PREVIEW = ROOT / "docs" / "brand" / "social-preview.png"
SITE = ROOT / "site"
# GitHub Pages serves a project repository at https://OWNER.github.io/REPOSITORY/.
_OWNER, _NAME = urlsplit(REPOSITORY).path.strip("/").split("/")
PAGES_URL = f"https://{_OWNER}.github.io/{_NAME}/"

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# GitHub's docs on the link preview: "a PNG, JPG, or GIF file under 1 MB in size", and
# "1280 by 640 pixels for best display". 1 MB is read as the smaller megabyte, so a file
# between 1,000,000 and 1,048,576 bytes is not left to how GitHub counts.
PREVIEW_MAX_BYTES = 1_000_000
PREVIEW_SIZE = (1280, 640)
# The 2025-12-11 server.json schema caps an icon's src at 255 characters.
ICON_SRC_MAX = 255
# WCAG 2.2 success criterion 1.4.3 (AA): text reads at 4.5:1 or more on its background.
AA_TEXT_CONTRAST = 4.5
# README sections about working on pseudogate itself rather than using it: llms.txt links
# the roadmap and changelog files instead, and leaves the rest out.
README_SECTIONS_NOT_IN_LLMS_TXT = {"development", "contributing-and-security", "roadmap", "changes", "license"}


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
    # A scan that found no image would pass on nothing.
    assert tags(readme()).images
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


def test_planted_preview_of_the_wrong_size_is_caught():
    assert preview_problems((ROOT / "docs" / "brand" / "mark-512.png").read_bytes())


def test_planted_preview_over_1_mb_is_caught():
    heavy = SOCIAL_PREVIEW.read_bytes() + bytes(PREVIEW_MAX_BYTES)
    assert png_size(heavy) == PREVIEW_SIZE
    assert preview_problems(heavy)


class _Page(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.headings: list[int] = []
        self.images: list[dict[str, str | None]] = []
        self.autoplay: list[str] = []
        self.addresses: list[str] = []
        self.meta: dict[str, str] = {}
        self.install: list[str] = []
        self.style = ""
        self._install_tag: str | None = None
        self._install_depth = 0
        self._in_style = False

    def handle_starttag(self, tag, attrs):
        found = dict(attrs)
        if self._install_depth and tag == self._install_tag:
            self._install_depth += 1
        elif not self._install_depth and found.get("id") == "install-command":
            self._install_tag, self._install_depth = tag, 1
        self._in_style = self._in_style or tag == "style"
        if re.fullmatch(r"h[1-6]", tag):
            self.headings.append(int(tag[1]))
        if tag == "img":
            self.images.append(found)
        if "autoplay" in found:
            self.autoplay.append(tag)
        if tag == "meta" and found.get("content") is not None:
            self.meta[found.get("property") or found.get("name") or ""] = found["content"]
        for name in ("href", "src"):
            if found.get(name) is not None:
                self.addresses.append(found[name])
        if found.get("srcset"):
            self.addresses += [part.split()[0] for part in found["srcset"].split(",") if part.strip()]

    def handle_endtag(self, tag):
        if self._install_depth and tag == self._install_tag:
            self._install_depth -= 1
        if tag == "style":
            self._in_style = False

    def handle_data(self, data):
        if self._install_depth:
            self.install.append(data)
        if self._in_style:
            self.style += data


def page(html: str) -> _Page:
    parser = _Page()
    parser.feed(html)
    return parser


def page_html() -> str:
    return (SITE / "index.html").read_text(encoding="utf-8")


def heading_problems(html: str) -> list[str]:
    levels = page(html).headings
    problems = []
    if not levels or levels[0] != 1:
        problems.append(f"the first heading is h{levels[0] if levels else '-'}, not h1")
    if levels.count(1) > 1:
        problems.append(f"{levels.count(1)} h1 headings")
    for before, after in zip(levels, levels[1:]):
        if after > before + 1:
            problems.append(f"h{after} follows h{before}")
    return problems


def page_images_without_alt(html: str) -> list[str]:
    # An empty alt marks an image as decorative, such as the mark beside the name; an image
    # with no alt at all is read out by its file name.
    return [str(image.get("src")) for image in page(html).images if image.get("alt") is None]


def media_that_plays_by_itself(html: str) -> list[str]:
    found = page(html)
    return [f"<{tag} autoplay>" for tag in found.autoplay] + [
        str(image.get("src")) for image in found.images
        if urlsplit(image.get("src") or "").path.lower().endswith(".gif")
    ]


def _luminance(color: str) -> float:
    channels = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    r, g, b = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(foreground: str, background: str) -> float:
    lighter, darker = sorted((_luminance(foreground), _luminance(background)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


def color_schemes(css: str) -> list[dict[str, str]]:
    """The page's color variables: the light scheme, then the dark one over it."""
    blocks = [dict(re.findall(r"(--[\w-]+)\s*:\s*(#[0-9a-fA-F]{6})\s*;", body))
              for body in re.findall(r":root\s*\{([^}]*)\}", css)]
    return blocks[:1] + [{**blocks[0], **block} for block in blocks[1:]]


def contrast_problems(css: str) -> list[str]:
    """Each --fg color on --bg and each --term-fg color on --term-bg, in every scheme."""
    problems = []
    for scheme, colors in zip(("light", "dark"), color_schemes(css)):
        for name, foreground in colors.items():
            match = re.fullmatch(r"--(term-)?fg(-[\w-]+)?", name)
            if not match:
                continue
            background_name = f"--{match.group(1) or ''}bg"
            background = colors[background_name]
            ratio = contrast(foreground, background)
            if ratio < AA_TEXT_CONTRAST:
                problems.append(f"{scheme}: {name} {foreground} on {background_name} {background}"
                                f" is {ratio:.2f}:1")
    return problems


def readme_install_line(markdown: str) -> str:
    """The first shell command under the README's Install heading."""
    tokens = MarkdownIt("commonmark").parse(markdown)
    in_install = False
    for index, token in enumerate(tokens):
        if token.type == "heading_open" and token.tag == "h2":
            in_install = tokens[index + 1].content == "Install"
        elif in_install and token.type == "fence" and token.info == "sh":
            return token.content.strip()
    raise AssertionError("no sh block under the README's Install heading")


def page_install_line(html: str) -> str:
    return "".join(page(html).install).strip()


def github_slugs(markdown: str) -> dict[str, int]:
    """The anchors GitHub gives the README's headings, with each heading's level: lower
    case, punctuation dropped, spaces as hyphens, and -1, -2 after a repeated one."""
    tokens = MarkdownIt("commonmark").parse(markdown)
    slugs: dict[str, int] = {}
    for index, token in enumerate(tokens):
        if token.type != "heading_open":
            continue
        base = re.sub(r"[^\w\- ]", "", tokens[index + 1].content.strip().lower()).replace(" ", "-")
        slug, repeat = base, 0
        while slug in slugs:
            repeat += 1
            slug = f"{base}-{repeat}"
        slugs[slug] = int(token.tag[1])
    return slugs


def dead_readme_anchors(addresses: list[str], markdown: str) -> list[str]:
    # #readme is the anchor GitHub gives the README itself on the repository page.
    slugs = set(github_slugs(markdown)) | {"readme"}
    return [
        address for address in addresses
        if address.startswith(REPOSITORY + "#") and address.split("#", 1)[1] not in slugs
    ]


def llms_addresses(text: str) -> list[str]:
    return re.findall(r"\]\((\S+?)\)", text)


def readme_sections_missing_from_llms_txt(markdown: str, llms: str) -> list[str]:
    linked = {address.split("#", 1)[1] for address in llms_addresses(llms) if address.startswith(REPOSITORY + "#")}
    return [
        slug for slug, level in github_slugs(markdown).items()
        if level == 2 and slug not in README_SECTIONS_NOT_IN_LLMS_TXT and slug not in linked
    ]


def unpublished_references(html: str, published: set[str]) -> list[str]:
    """Files the page names, by a relative address or one under the Pages address, that
    the site does not publish."""
    found = page(html)
    references = found.addresses + [
        found.meta[key] for key in found.meta if key in ("og:image", "og:url", "twitter:image")
    ]
    missing = []
    for address in references:
        if address.startswith(PAGES_URL):
            path = address[len(PAGES_URL):]
        elif not urlsplit(address).scheme and not address.startswith("#"):
            path = address
        else:
            continue
        if (urlsplit(path).path or "index.html") not in published:
            missing.append(address)
    return missing


def _build_site(out: Path) -> list[Path]:
    spec = importlib.util.spec_from_file_location("build_site", ROOT / "scripts" / "build_site.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.build(out)


def test_page_headings_are_in_order():
    assert page(page_html()).headings
    assert heading_problems(page_html()) == []


def test_every_page_image_has_alt_text():
    assert page(page_html()).images
    assert page_images_without_alt(page_html()) == []


def test_nothing_on_the_page_plays_by_itself():
    assert media_that_plays_by_itself(page_html()) == []


def test_page_text_colors_meet_wcag_aa_in_both_schemes():
    schemes = color_schemes(page(page_html()).style)
    assert len(schemes) == 2
    assert {"--fg", "--term-fg"} <= schemes[0].keys()
    assert contrast_problems(page(page_html()).style) == []


def test_page_install_line_is_the_readmes():
    # Intent: the page's install line stays equal to the README's, the one owner of it.
    assert page_install_line(page_html()) == readme_install_line(readme())


def test_page_and_llms_txt_link_only_to_readme_sections_that_exist():
    addresses = page(page_html()).addresses + llms_addresses((SITE / "llms.txt").read_text(encoding="utf-8"))
    assert any(address.startswith(REPOSITORY + "#") for address in addresses)
    assert dead_readme_anchors(addresses, readme()) == []


def test_llms_txt_links_every_readme_section_for_people_using_pseudogate():
    # Intent: llms.txt points at the README's sections, so a new section is linked there too.
    llms = (SITE / "llms.txt").read_text(encoding="utf-8")
    assert readme_sections_missing_from_llms_txt(readme(), llms) == []


def test_planted_readme_section_missing_from_llms_txt_is_caught():
    llms = (SITE / "llms.txt").read_text(encoding="utf-8")
    grown = readme() + "\n## A planted section\n\nNo link to it in llms.txt.\n"
    assert readme_sections_missing_from_llms_txt(grown, llms) == ["a-planted-section"]


PRIVACY_PAGE = "docs/privacy-law.md"


def addresses_to_page_missing(page_path: str, markdown_or_llms: str) -> bool:
    """True when no link in the text points at the repository file page_path on main."""
    return not any(
        address.endswith("/main/" + page_path) for address in llms_addresses(markdown_or_llms)
    )


def test_llms_txt_and_readme_link_the_privacy_law_page():
    # Intent: the page that says what the output is under HIPAA, GDPR, UK GDPR and the CCPA
    # is reachable from the README and from llms.txt, and the file exists.
    assert (ROOT / PRIVACY_PAGE).is_file()
    llms = (SITE / "llms.txt").read_text(encoding="utf-8")
    assert not addresses_to_page_missing(PRIVACY_PAGE, llms)
    assert not addresses_to_page_missing(PRIVACY_PAGE, readme())


def test_llms_txt_without_the_privacy_law_link_is_caught():
    llms = (SITE / "llms.txt").read_text(encoding="utf-8")
    cut = "\n".join(line for line in llms.splitlines() if PRIVACY_PAGE not in line)
    assert addresses_to_page_missing(PRIVACY_PAGE, cut)


def test_privacy_law_page_keeps_its_required_statements():
    # Intent: the page says token output is pseudonymised personal data and PHI mode is a
    # minimisation step, names each duty, and says it is not legal advice.
    text = re.sub(r"\s+", " ", (ROOT / PRIVACY_PAGE).read_text(encoding="utf-8"))
    for needed in (
        "pseudonymised personal data", "not anonymous", "not de-identified", "minimisation step",
        "not a determination that the output is de-identified", "not legal advice",
        "Business associate terms", "Article 28 terms", "A transfer tool", "A service-provider contract",
        "Notices", "## HIPAA", "## GDPR and UK GDPR", "## California",
    ):
        assert needed in text, needed


def test_site_publishes_every_file_the_page_names(tmp_path):
    published = {path.name for path in _build_site(tmp_path / "_site")}
    assert unpublished_references(page_html(), published) == []


def test_page_link_preview_is_the_brand_picture_at_an_absolute_address(tmp_path):
    preview = page(page_html()).meta["og:image"]
    assert preview == PAGES_URL + SOCIAL_PREVIEW.name
    built = tmp_path / "_site"
    _build_site(built)
    assert (built / SOCIAL_PREVIEW.name).read_bytes() == SOCIAL_PREVIEW.read_bytes()


@pytest.mark.parametrize(
    "html",
    [
        "<h2>Install</h2><h1>pseudogate</h1>",
        "<h1>pseudogate</h1><h3>Install</h3>",
        "<h1>pseudogate</h1><h2>Install</h2><h1>Read more</h1>",
    ],
)
def test_planted_heading_out_of_order_is_caught(html):
    assert heading_problems(html)


def test_headings_that_step_down_one_level_and_back_pass():
    assert heading_problems("<h1>a</h1><h2>b</h2><h3>c</h3><h2>d</h2>") == []


def test_planted_page_image_without_alt_is_caught():
    assert page_images_without_alt('<img src="demo-last-frame.png">')
    assert page_images_without_alt('<img src="mark.svg" alt="">') == []


@pytest.mark.parametrize(
    "html",
    [
        '<img alt="The demo" src="demo-no-config.gif">',
        '<video src="demo.mp4" autoplay muted></video>',
    ],
)
def test_planted_media_that_plays_by_itself_is_caught(html):
    assert media_that_plays_by_itself(html)


@pytest.mark.parametrize(
    ("css", "scheme"),
    [
        # #777777 on white is 4.48:1, just under AA.
        (":root { --bg: #ffffff; --fg: #1f2328; --fg-muted: #777777; }", "light"),
        (":root { --bg: #ffffff; --fg: #1f2328; --term-bg: #12151c; --term-fg: #d3d4da; }"
         " @media (prefers-color-scheme: dark) { :root { --term-bg: #1b1f27; --term-fg-label: #5c6370; } }",
         "dark"),
    ],
)
def test_planted_low_contrast_color_is_caught(css, scheme):
    problems = contrast_problems(css)
    assert problems and all(problem.startswith(scheme) for problem in problems)


def test_contrast_matches_wcag_reference_values():
    # Black on white is the 21:1 maximum; #767676 on white is the lightest grey at 4.5:1.
    assert round(contrast("#000000", "#ffffff"), 2) == 21.0
    assert round(contrast("#767676", "#ffffff"), 2) == 4.54


def test_page_install_line_is_the_whole_text_of_the_install_element():
    html = '<pre><code id="install-command">uvx <b>pseudogate</b> --demo</code></pre><code>other</code>'
    assert page_install_line(html) == "uvx pseudogate --demo"


@pytest.mark.parametrize(
    "address",
    [
        REPOSITORY + "#where-the-gateway-stop",
        REPOSITORY + "#the-demo-shop,-with-its-packaged-labels",
        REPOSITORY + "#Install",
    ],
)
def test_planted_dead_readme_anchor_is_caught(address):
    assert dead_readme_anchors([address], readme()) == [address]


def test_readme_anchors_github_gives_pass():
    addresses = [REPOSITORY + "#readme", REPOSITORY + "#the-demo-shop-with-its-packaged-labels",
                 REPOSITORY + "#your-own-database-what-is-tokenized-with-no-config"]
    assert dead_readme_anchors(addresses, readme()) == []


@pytest.mark.parametrize(
    "html",
    [
        '<img alt="The demo" src="demo-still.png">',
        f'<meta property="og:image" content="{PAGES_URL}preview.png">',
        '<link rel="icon" href="favicon.ico">',
    ],
)
def test_planted_reference_to_an_unpublished_file_is_caught(html, tmp_path):
    published = {path.name for path in _build_site(tmp_path / "_site")}
    assert unpublished_references(html, published)


def test_readme_size_facts_match_what_the_server_sends():
    """The README's plain facts about the tool text (4 tools, tokens of definitions, characters
    of instructions) are what the server sends, so they cannot drift from it."""
    key = TokenKey(secrets.token_bytes(32))
    gateway = Gateway(None, Catalog("postgres", [], ["public"]), key)
    tools = anyio.run(build_server(gateway).list_tools)
    # Only the words the server wrote: the MCP SDK adds schema titles, and its versions differ in them.
    definitions = "".join(
        t.name + t.description + "".join(n + p.get("description", "") for n, p in t.input_schema["properties"].items())
        for t in tools
    )
    text = readme()
    assert len(tools) == 4 and "- 4 tools, all read-only." in text
    assert all(t.annotations.read_only_hint for t in tools)
    stated_characters = int(re.search(r"([\d,]+)\s+characters\s+of\s+tool\s+names", text).group(1).replace(",", ""))
    assert stated_characters == len(definitions)
    stated_tokens = int(re.search(r"About (\d+) tokens of tool definitions", text).group(1))
    assert abs(stated_tokens - len(definitions) / 4) <= 10
    stated_instructions = int(re.search(r"About (\d+) characters of server instructions", text).group(1))
    assert abs(stated_instructions - len(instructions("postgres"))) <= 10


# The README and the site show one demo-shop run with this fixed key as their before and after.
# The tokens are typed from that run, so a change to token making fails here.
FIRST_SCREEN_KEY = "sample-key-for-the-readme-0123"
FIRST_SCREEN_QUESTION = (
    "SELECT full_name, email, city, COUNT(*) AS orders FROM customers c "
    "JOIN orders o ON o.customer_id = c.id GROUP BY full_name, email, city "
    "ORDER BY orders DESC LIMIT 3"
)
FIRST_SCREEN_TOKEN_ROWS = [
    ("PERSON_eceb0ea326370c7e", "EMAIL_46f07896c99f4c28", "Milltown", "12"),
    ("PERSON_5f8307e627109c17", "EMAIL_55a772f1cb5c0049", "Milltown", "10"),
    ("PERSON_07f0aaa04682305c", "EMAIL_9cc81d6b17a55ee6", "Lakeview", "9"),
]
FIRST_SCREEN_RAW_ROWS = [
    ("Kenji Bauer", "kenji.bauer@example.com", "Milltown", "12"),
    ("Amara Lee", "amara.lee@example.net", "Milltown", "10"),
    ("Mo Mensah", "mo.mensah@example.net", "Lakeview", "9"),
]


def test_first_screen_tables_are_one_demo_run_with_the_fixed_key(monkeypatch, tmp_path):
    from conftest import expected_token, table_rows
    from pseudogate.cli import build_gateway, parse_args

    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", FIRST_SCREEN_KEY)
    gateway = build_gateway(parse_args(["--demo", "--detected-file", str(tmp_path / "detected.json")]))
    if gateway.scan:
        gateway.scan.join()
    reply = gateway.run_query(FIRST_SCREEN_QUESTION)
    rows = [tuple(row) for row in table_rows(reply)]
    assert rows == FIRST_SCREEN_TOKEN_ROWS
    # Each before row's name and email give, under the key, the tokens of the same row after;
    # its city and count are the ones the agent receives unchanged.
    for (name, email, *rest), (person, mail, *received) in zip(FIRST_SCREEN_RAW_ROWS, rows):
        assert (person, mail) == (
            expected_token("PERSON", name, FIRST_SCREEN_KEY),
            expected_token("EMAIL", email, FIRST_SCREEN_KEY),
        )
        assert rest == received

    for page in (readme(), (SITE / "index.html").read_text(encoding="utf-8")):
        for row in FIRST_SCREEN_TOKEN_ROWS + FIRST_SCREEN_RAW_ROWS:
            assert row[0] in page and row[1] in page
        assert FIRST_SCREEN_KEY in page
        assert "sample data" in page
        # A reader meets what is enforced, a guess and not covered before the first command.
        assert page.index("Not covered") < page.index("claude mcp add")
