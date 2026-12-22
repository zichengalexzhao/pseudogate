"""Rebuild pseudogate's mark, wordmarks, icons and link-preview picture in docs/brand.

    uv run --no-project --with fonttools --with uharfbuzz --with resvg-py \\
        python scripts/build_brand.py FONT_DIR

FONT_DIR holds five files from two fonts under the SIL Open Font License 1.1:
JetBrainsMono-Bold.ttf, JetBrainsMono-SemiBold.ttf and JetBrainsMono-Regular.ttf from
JetBrains Mono 2.304 (github.com/JetBrains/JetBrainsMono, fonts/ttf), and
Inter-SemiBold.ttf and Inter-Regular.ttf from Inter 4.1 (github.com/rsms/inter,
extras/ttf). Every letter is written into the SVG files as an outline, so they look the
same on a machine without these fonts, and no font file is kept in the repository.
The PNG files are drawn from the SVG files with system fonts turned off, which shows
that nothing in them needs a font.

It writes:

- mark.svg, mark-512.png and mark-400.png: a yellow p_ on a dark rounded tile, the shape
  of the PERSON_ and EMAIL_ tokens agents get back. 512 px is what most MCP registry
  entries use; 400 px is what Cline's marketplace form asks for.
- wordmark-light.svg (dark letters, for light pages) and wordmark-dark.svg (light
  letters, for dark pages): the README's heading.
- social-preview.svg and social-preview.png: the 1280x640 picture GitHub shows when the
  repository link is shared. GitHub takes it only through the repository's settings page
  and only under 1 MB. Every line is drawn at 28 px or more, so it stays readable at the
  width of a phone's link preview.

Colors come from the demo recording: the tile #12151c, the token yellow #f2c86b, the
value grey #d3d4da and the blue #80c4ef.
"""

from __future__ import annotations

import argparse
import math
from pathlib import Path

import resvg_py
import uharfbuzz as hb
from fontTools.pens.boundsPen import BoundsPen
from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.pens.transformPen import TransformPen
from fontTools.ttLib import TTFont

ROOT = Path(__file__).resolve().parent.parent
BRAND = ROOT / "docs" / "brand"

TILE = "#12151c"
YELLOW = "#f2c86b"
VALUE = "#d3d4da"
BLUE = "#80c4ef"
INK_ON_LIGHT = "#1f2328"
INK_ON_DARK = "#e6edf3"
# On a dark page the #12151c tile all but disappears, so the dark wordmark and the link
# preview, which sit on near-black, draw the tile a step lighter with an edge.
TILE_ON_DARK = "#1b1f27"
TILE_EDGE = "#3d444d"
PREVIEW_BACKGROUND = "#0f1219"
PREVIEW_PROSE = "#b0b3ba"
PREVIEW_LABEL = "#87898e"

LICENSE_NOTE = (
    "<!-- Letters are JetBrains Mono{inter} (SIL Open Font License 1.1) turned into "
    "outlines by scripts/build_brand.py. -->"
)


def number(value: float) -> str:
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


class Face:
    def __init__(self, path: Path, features: dict[str, bool]):
        self.font = TTFont(path)
        self.glyphs = self.font.getGlyphSet()
        self.order = self.font.getGlyphOrder()
        self.units = self.font["head"].unitsPerEm
        self.shaper = hb.Font(hb.Face(hb.Blob.from_file_path(str(path))))
        self.features = features

    def outline(self, text: str, size: float, x: float, baseline: float):
        """The SVG path of `text` set at `size` px from (x, baseline), and its ink box."""
        buffer = hb.Buffer()
        buffer.add_str(text)
        buffer.guess_segment_properties()
        hb.shape(self.shaper, buffer, self.features)
        scale = size / self.units
        path = SVGPathPen(self.glyphs, ntos=number)
        ink = BoundsPen(self.glyphs)
        cursor = 0
        for info, place in zip(buffer.glyph_infos, buffer.glyph_positions):
            glyph = self.glyphs[self.order[info.codepoint]]
            # Font units grow upward; SVG y grows downward.
            move = (scale, 0, 0, -scale,
                    x + (cursor + place.x_offset) * scale, baseline - place.y_offset * scale)
            glyph.draw(TransformPen(path, move))
            glyph.draw(TransformPen(ink, move))
            cursor += place.x_advance
        return path.getCommands(), ink.bounds

    def centered(self, text: str, size: float, cx: float, cy: float) -> str:
        """The path of `text` with its ink box centered on (cx, cy)."""
        _, (left, top, right, bottom) = self.outline(text, size, 0, 0)
        d, _ = self.outline(text, size, cx - (left + right) / 2, cy - (top + bottom) / 2)
        return d


def load_faces(font_dir: Path) -> dict[str, Face]:
    # JetBrains Mono's ligatures would join pairs such as -> into one glyph; the mark and
    # the token rows must show each character as typed.
    mono = {"liga": False, "calt": False}
    return {
        "mono-bold": Face(font_dir / "JetBrainsMono-Bold.ttf", mono),
        "mono-semibold": Face(font_dir / "JetBrainsMono-SemiBold.ttf", mono),
        "mono": Face(font_dir / "JetBrainsMono-Regular.ttf", mono),
        "sans-semibold": Face(font_dir / "Inter-SemiBold.ttf", {}),
        "sans": Face(font_dir / "Inter-Regular.ttf", {}),
    }


def svg(width: float, height: float, body: list[str], *, inter: bool = False) -> str:
    return "\n".join([
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {number(width)} {number(height)}"'
        f' width="{number(width)}" height="{number(height)}">',
        LICENSE_NOTE.format(inter=" and Inter" if inter else ""),
        "<title>pseudogate</title>",
        *body,
        "</svg>",
        "",
    ])


def mark(faces: dict[str, Face]) -> str:
    # Proportions of the plan's 72 px drawing: a 15 px corner and a 34 px p_.
    side = 512
    return svg(side, side, [
        f'<rect width="{side}" height="{side}" rx="{number(side * 15 / 72)}" fill="{TILE}"/>',
        f'<path fill="{YELLOW}" d="{faces["mono-bold"].centered("p_", side * 34 / 72, side / 2, side / 2)}"/>',
    ])


def wordmark(faces: dict[str, Face], *, dark: bool) -> str:
    # The plan's drawing: a 40 px tile, then the name at 26 px from x 52 on baseline 29.
    name, (_, _, right, _) = faces["mono-semibold"].outline("pseudogate", 26, 52, 29)
    width = math.ceil(right) + 2
    if dark:
        tile = (f'<rect x="0.5" y="0.5" width="39" height="39" rx="8.5" fill="{TILE_ON_DARK}"'
                f' stroke="{TILE_EDGE}"/>')
    else:
        tile = f'<rect width="40" height="40" rx="9" fill="{TILE}"/>'
    return svg(width, 40, [
        tile,
        f'<path fill="{YELLOW}" d="{faces["mono-bold"].centered("p_", 19, 20, 20)}"/>',
        f'<path fill="{INK_ON_DARK if dark else INK_ON_LIGHT}" d="{name}"/>',
    ])


def social_preview(faces: dict[str, Face]) -> str:
    def line(face: str, text: str, size: float, x: float, baseline: float, fill: str) -> str:
        d, _ = faces[face].outline(text, size, x, baseline)
        return f'<path fill="{fill}" d="{d}"/>'

    columns = (72, 528, 1056)
    return svg(1280, 640, [
        f'<rect width="1280" height="640" fill="{PREVIEW_BACKGROUND}"/>',
        f'<rect x="73.5" y="65.5" width="101" height="101" rx="23" fill="{TILE_ON_DARK}"'
        f' stroke="{TILE_EDGE}" stroke-width="3"/>',
        f'<path fill="{YELLOW}" d="{faces["mono-bold"].centered("p_", 50, 124, 116)}"/>',
        line("mono-semibold", "pseudogate", 70, 210, 141, INK_ON_DARK),
        line("sans-semibold", "Agent data gateway", 50, 72, 252, INK_ON_DARK),
        line("sans", "Read-only SQL for AI agents. Personal columns", 38, 72, 314, PREVIEW_PROSE),
        line("sans", "come back as tokens made in the database.", 38, 72, 364, PREVIEW_PROSE),
        *(line("mono", label, 36, x, 446, PREVIEW_LABEL)
          for label, x in zip(("full_name", "email", "orders"), columns)),
        line("mono", "PERSON_afd1c684…", 36, columns[0], 502, YELLOW),
        line("mono", "EMAIL_ede6d8b1…", 36, columns[1], 502, YELLOW),
        line("mono", "12", 36, columns[2], 502, VALUE),
        line("mono", "DuckDB · Postgres · BigQuery · MCP", 38, 72, 590, BLUE),
    ], inter=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("font_dir", type=Path, help="folder holding the five font files")
    faces = load_faces(parser.parse_args().font_dir)
    BRAND.mkdir(parents=True, exist_ok=True)
    files = {
        "mark.svg": mark(faces),
        "wordmark-light.svg": wordmark(faces, dark=False),
        "wordmark-dark.svg": wordmark(faces, dark=True),
        "social-preview.svg": social_preview(faces),
    }
    for name, text in files.items():
        (BRAND / name).write_text(text, encoding="utf-8")
    for name, source, width in (
        ("mark-512.png", "mark.svg", 512),
        ("mark-400.png", "mark.svg", 400),
        ("social-preview.png", "social-preview.svg", 1280),
    ):
        png = resvg_py.svg_to_bytes(svg_string=files[source], width=width,
                                    skip_system_fonts=True)
        (BRAND / name).write_bytes(bytes(png))
    for path in sorted(BRAND.iterdir()):
        print(f"{path.relative_to(ROOT)}  {path.stat().st_size:,} bytes")


if __name__ == "__main__":
    main()
