"""Draw the 1984 Bookstore marks from one geometry and write them where they are used.

    python tools/brand/build.py            # the favicon, the README wordmarks and the pages' inline wordmark
    python tools/brand/build.py --social   # also the social image (needs Google Chrome or Chromium for the PNG)

The web marks go to src/bookstore/core/static/brand/ (the favicon, the social image) and
src/bookstore/core/templates/brand/wordmark.html (the inline wordmark the pages include); the README's
to docs/brand/.

The letters are drawn here, on a 6 x 10 grid, rather than set in a font: the marks need no font file, no
licence and no network, and look the same everywhere. See docs/brand.md for what each mark is for.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "src" / "bookstore" / "core" / "static" / "brand"
TEMPLATES = ROOT / "src" / "bookstore" / "core" / "templates" / "brand"
DOCS = ROOT / "docs" / "brand"

# -- the letters -------------------------------------------------------------------------------------
# Each glyph is an outline and its counters (holes), in grid units: 6 wide, 10 tall, y pointing down.
# Strokes are 2 units; outer corners of the round letters are cut at 45 degrees, like stencilled signage.
Point = tuple[float, float]


def _box(x0: float, y0: float, x1: float, y1: float) -> list[Point]:
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


GLYPHS: dict[str, tuple[list[Point], list[list[Point]]]] = {
    "1": ([(0.5, 0), (4.5, 0), (4.5, 8), (6, 8), (6, 10), (0.5, 10), (0.5, 8), (2.5, 8), (2.5, 2), (0.5, 2)], []),
    "9": ([(1.5, 0), (4.5, 0), (6, 1.5), (6, 8.5), (4.5, 10), (0, 10), (0, 8), (4, 8), (4, 6.5), (1.5, 6.5), (0, 5), (0, 1.5)],
          [_box(2, 2, 4, 4.5)]),
    "8": ([(1.5, 0), (4.5, 0), (6, 1.5), (6, 4), (5.5, 5), (6, 6), (6, 8.5), (4.5, 10), (1.5, 10), (0, 8.5), (0, 6), (0.5, 5),
           (0, 4), (0, 1.5)], [_box(2, 2, 4, 4), _box(2, 6, 4, 8)]),
    "4": ([(0, 0), (2, 0), (2, 5.5), (3.5, 5.5), (3.5, 0), (5.5, 0), (5.5, 5.5), (6, 5.5), (6, 7.5), (5.5, 7.5), (5.5, 10),
           (3.5, 10), (3.5, 7.5), (0, 7.5)], []),
    "B": ([(0, 0), (4.5, 0), (6, 1.5), (6, 4), (5.5, 5), (6, 6), (6, 8.5), (4.5, 10), (0, 10)], [_box(2, 2, 4, 4), _box(2, 6, 4, 8)]),
    "O": ([(1.5, 0), (4.5, 0), (6, 1.5), (6, 8.5), (4.5, 10), (1.5, 10), (0, 8.5), (0, 1.5)], [_box(2, 2, 4, 8)]),
    "K": ([(0, 0), (2, 0), (2, 3.6), (3.9, 0), (6, 0), (3.4, 5), (6, 10), (3.9, 10), (2, 6.4), (2, 10), (0, 10)], []),
    "S": ([(1.5, 0), (6, 0), (6, 2), (2, 2), (2, 4), (4.5, 4), (6, 5.5), (6, 8.5), (4.5, 10), (0, 10), (0, 8), (4, 8), (4, 6),
           (1.5, 6), (0, 4.5), (0, 1.5)], []),
    "T": ([(0, 0), (6, 0), (6, 2), (4, 2), (4, 10), (2, 10), (2, 2), (0, 2)], []),
    "R": ([(0, 0), (4.5, 0), (6, 1.5), (6, 4.5), (4.9, 5.6), (6, 10), (4, 10), (2.9, 6), (2, 6), (2, 10), (0, 10)], [_box(2, 2, 4, 4)]),
    "E": ([(0, 0), (6, 0), (6, 2), (2, 2), (2, 4), (5, 4), (5, 6), (2, 6), (2, 8), (6, 8), (6, 10), (0, 10)], []),
}
WIDTH, HEIGHT, TRACK = 6.0, 10.0, 1.3


def _num(v: float) -> str:
    text = f"{v:.2f}".rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def text_path(text: str, x: float = 0, y: float = 0, scale: float = 1.0) -> str:
    """The SVG path data for ``text`` with its top-left corner at (x, y)."""
    parts = []
    for i, ch in enumerate(text):
        outline, holes = GLYPHS[ch]
        ox = x + i * (WIDTH + TRACK) * scale
        for ring in [outline, *holes]:
            pts = [(ox + px * scale, y + py * scale) for px, py in ring]
            parts.append("M" + " ".join(f"{_num(px)} {_num(py)}" for px, py in pts) + "Z")
    return "".join(parts)


def text_width(text: str, scale: float = 1.0) -> float:
    return (len(text) * WIDTH + (len(text) - 1) * TRACK) * scale


# -- colours -------------------------------------------------------------------------------------------
# Literal colours live only in standalone files (the favicon, README images, the social image); the pages'
# inline wordmark takes them from the design tokens in core/static/brand/tokens.css. Keep these equal to them.
LIGHT = {"ink": "#1a1917", "paper": "#fbf8f1", "ground": "#f3eee2", "red": "#a8201a", "muted": "#57524a"}
DARK = {"ink": "#e9e6dc", "paper": "#1b1f1b", "ground": "#121512", "red": "#ff6a5c", "muted": "#a4a99f"}

# -- the marks -----------------------------------------------------------------------------------------
PAD, LIFT, WORD_GAP = 1.6, 1.1, 3.4


def _lockup(classes: dict[str, str] | None = None, colours: dict[str, str] | None = None) -> tuple[str, float, float]:
    """The horizontal wordmark: 1984 reversed out of a lifted redaction bar, then BOOKSTORE.

    Returns the SVG body, its width and its height (viewBox from -1, -1).
    """
    bar_w, bar_h = text_width("1984") + 2 * PAD, HEIGHT + 2 * PAD
    word_x = bar_w + LIFT + WORD_GAP

    def paint(role: str) -> str:
        if classes:
            return f'class="{classes[role]}"'
        assert colours is not None
        return f'fill="{colours[role]}"'

    body = (
        f'<rect {paint("red")} x="{_num(LIFT)}" y="{_num(LIFT)}" width="{_num(bar_w)}" height="{_num(bar_h)}"/>'
        f'<g {paint("bar") if classes else ""}>'
        f'<rect {"" if classes else paint("ink")} x="0" y="0" width="{_num(bar_w)}" height="{_num(bar_h)}"/>'
        f'<path {paint("cut") if classes else paint("paper")} d="{text_path("1984", PAD, PAD)}"/>'
        "</g>"
        f'<path {paint("word") if classes else paint("ink")} d="{text_path("BOOKSTORE", word_x, PAD)}"/>'
    )
    return body, word_x + text_width("BOOKSTORE") + 1, bar_h + LIFT + 1


def inline_wordmark() -> str:
    """The pages' wordmark, coloured by brand/marks.css through classes (so it follows the light and dark tokens)."""
    body, w, h = _lockup(classes={"red": "wm-red", "bar": "wm-bar", "cut": "wm-cut", "word": "wm-word"})
    return (f'<svg class="wordmark" viewBox="-1 -1 {_num(w + 1)} {_num(h + 1)}" aria-hidden="true" focusable="false">'
            f"{body}</svg>")


def standalone_wordmark(colours: dict[str, str]) -> str:
    body, w, h = _lockup(colours={"red": colours["red"], "ink": colours["ink"], "paper": colours["paper"]})
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="-1 -1 {_num(w + 1)} {_num(h + 1)}" '
            f'width="{_num((w + 1) * 4)}" height="{_num((h + 1) * 4)}" role="img" aria-label="1984 Bookstore">'
            f"<title>1984 Bookstore</title>{body}</svg>\n")


def favicon() -> str:
    """An inventory card, its red header rule, and a redaction bar with 84 reversed out of it."""
    c = LIGHT
    scale = 0.95
    digits_w = text_width("84", scale)
    bar_x, bar_y, bar_w, bar_h = 3.5, 11.5, 25.0, 14.5
    dx, dy = bar_x + (bar_w - digits_w) / 2, bar_y + (bar_h - HEIGHT * scale) / 2
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        f'<rect x="1" y="3" width="30" height="26" rx="1.5" fill="#f6f1e3" stroke="{c["ink"]}" stroke-width="1.2"/>'
        f'<rect x="1.6" y="7.6" width="28.8" height="1.4" fill="{c["red"]}"/>'
        f'<rect x="{_num(bar_x + 0.9)}" y="{_num(bar_y + 0.9)}" width="{_num(bar_w)}" height="{_num(bar_h)}" fill="{c["red"]}"/>'
        f'<rect x="{_num(bar_x)}" y="{_num(bar_y)}" width="{_num(bar_w)}" height="{_num(bar_h)}" fill="{c["ink"]}"/>'
        f'<path fill="#f6f1e3" d="{text_path("84", dx, dy, scale)}"/>'
        "</svg>\n"
    )


def social_html() -> str:
    """A 1200 x 630 page that Chrome photographs into the social image."""
    c = LIGHT
    bar_scale = 2.4
    bar_w, bar_h = (text_width("1984") + 2 * PAD) * bar_scale, (HEIGHT + 2 * PAD) * bar_scale
    word_scale = bar_w / text_width("BOOKSTORE")
    lift = LIFT * bar_scale
    word_y = bar_h + lift + 5 * bar_scale
    total_h = word_y + HEIGHT * word_scale
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {_num(bar_w + lift)} {_num(total_h)}" width="{_num((bar_w + lift) * 5.2)}">'
        f'<rect fill="{c["red"]}" x="{_num(lift)}" y="{_num(lift)}" width="{_num(bar_w)}" height="{_num(bar_h)}"/>'
        f'<rect fill="{c["ink"]}" x="0" y="0" width="{_num(bar_w)}" height="{_num(bar_h)}"/>'
        f'<path fill="{c["paper"]}" d="{text_path("1984", PAD * bar_scale, PAD * bar_scale, bar_scale)}"/>'
        f'<path fill="{c["ink"]}" d="{text_path("BOOKSTORE", 0, word_y, word_scale)}"/>'
        "</svg>"
    )
    mono = '"Courier New", Courier, ui-monospace, monospace'
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"><style>
html, body {{ margin: 0; width: 1200px; height: 630px; overflow: hidden; background: {c["ground"]}; }}
body {{ display: grid; grid-template-columns: auto 1fr; align-items: center; gap: 64px; padding: 0 88px; box-sizing: border-box;
  border-top: 14px solid {c["red"]}; }}
.words {{ font-family: {mono}; color: {c["ink"]}; }}
.tag {{ font-size: 52px; font-weight: 700; line-height: 1.15; margin: 0 0 36px; white-space: nowrap; }}
.slogans {{ font-size: 21px; letter-spacing: .12em; color: {c["muted"]}; line-height: 1.7; margin: 0; text-transform: uppercase; }}
</style></head><body>{svg}<div class="words"><p class="tag">Back from the<br>memory hole.</p>
<p class="slogans">The past is in stock<br>Old is new<br>Reading is freedom</p></div></body></html>
"""


# -- writing -------------------------------------------------------------------------------------------
def wordmark_template() -> str:
    """The template a page includes for the inline wordmark (``{% include "brand/wordmark.html" %}``)."""
    return "{# drawn by tools/brand/build.py: edit the script and run it, never this file #}" + inline_wordmark() + "\n"


def outputs() -> dict[Path, str]:
    """Every text file this script owns, with the content it should have."""
    return {
        STATIC / "favicon.svg": favicon(),
        TEMPLATES / "wordmark.html": wordmark_template(),
        DOCS / "wordmark-light.svg": standalone_wordmark(LIGHT),
        DOCS / "wordmark-dark.svg": standalone_wordmark(DARK),
    }


def _chrome() -> str | None:
    for candidate in ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(candidate) or (candidate if Path(candidate).is_file() else None)
        if found:
            return found
    return None


def render_social(out: Path) -> None:
    chrome = _chrome()
    if not chrome:
        raise SystemExit("the social image needs Google Chrome or Chromium")
    with tempfile.TemporaryDirectory() as tmp:
        page = Path(tmp) / "social.html"
        page.write_text(social_html(), encoding="utf-8")
        subprocess.run([chrome, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--force-device-scale-factor=1",
                        "--window-size=1200,630", f"--screenshot={out}", page.as_uri()], check=True, capture_output=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--social", action="store_true", help="also render src/bookstore/core/static/brand/social.png with Chrome")
    args = parser.parse_args(argv)
    for path, content in outputs().items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        print(f"wrote {path.relative_to(ROOT)}")
    if args.social:
        render_social(STATIC / "social.png")
        print(f"wrote {(STATIC / 'social.png').relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
