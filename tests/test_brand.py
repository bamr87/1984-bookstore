"""The 1984 Bookstore brand (docs/brand.md): generated marks are current, colours are tokens (one file) that pass
WCAG AA in both modes, and the brand's voice stays in the frame around the controls."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest
from django.urls import Resolver404, resolve

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "bookstore"
BRAND = PACKAGE / "core" / "static" / "brand"
TOKENS = (BRAND / "tokens.css").read_text(encoding="utf-8")
INDEX = (PACKAGE / "staff" / "templates" / "staff" / "index.html").read_text(encoding="utf-8")
STYLESHEETS = [BRAND / "base.css", BRAND / "marks.css", PACKAGE / "staff" / "static" / "staff" / "app.css"]


def _build():
    spec = importlib.util.spec_from_file_location("brand_build", ROOT / "tools" / "brand" / "build.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _tokens(mode: str) -> dict[str, str]:
    dark_at = TOKENS.index("@media (prefers-color-scheme: dark)")
    block = TOKENS[:dark_at] if mode == "light" else TOKENS[dark_at:]
    return dict(re.findall(r"--fleet-color-([a-z-]+):\s*(#[0-9a-fA-F]{6})", block))


def _contrast(a: str, b: str) -> float:
    def luminance(hexc: str) -> float:
        def channel(c: float) -> float:
            return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
        r, g, b_ = (int(hexc[i:i + 2], 16) / 255 for i in (1, 3, 5))
        return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b_)
    hi, lo = sorted((luminance(a), luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_generated_marks_are_current():
    # tools/brand/build.py owns these files; edit the script and run it, never the files
    for path, content in _build().outputs().items():
        assert path.read_text(encoding="utf-8") == content, f"{path.relative_to(ROOT)} is stale: run python tools/brand/build.py"
    assert (BRAND / "social.png").read_bytes().startswith(b"\x89PNG")


# text pairs the stylesheets use: (foreground, background)
TEXT_PAIRS = [("ink", "bg"), ("ink", "bg-elevated"), ("ink-muted", "bg"), ("ink-muted", "bg-elevated"), ("on-primary", "primary"),
              ("primary", "bg-elevated"), ("accent", "bg"), ("accent", "bg-elevated"), ("on-primary", "accent"), ("on-primary", "danger"),
              ("success", "bg-elevated"), ("warning", "bg-elevated"), ("danger", "bg-elevated"), ("bg", "ink")]


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_text_colours_pass_wcag_aa(mode):
    tokens = _tokens(mode)
    weak = {f"{fg} on {bg}": round(_contrast(tokens[fg], tokens[bg]), 2) for fg, bg in TEXT_PAIRS
            if _contrast(tokens[fg], tokens[bg]) < 4.5}
    assert not weak, f"{mode} mode under 4.5:1: {weak}"


@pytest.mark.parametrize("sheet", STYLESHEETS, ids=lambda p: p.name)
def test_colour_literals_live_only_in_the_token_file(sheet):
    css = sheet.read_text(encoding="utf-8")
    assert not re.findall(r"#[0-9a-fA-F]{3,8}\b|\b(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch)\(", css)
    assert not re.findall(r"var\(--(?!fleet-)", css)          # every custom property is a fleet token
    assert not re.findall(r"--fleet-[a-z-]+\s*:", css)        # and only tokens.css defines them


def test_the_pages_link_the_token_file():
    assert "{% static 'brand/tokens.css' %}" in INDEX and INDEX.index("brand/tokens.css") < INDEX.index("staff/app.css")
    assert '@import url("tokens.css")' in (BRAND / "base.css").read_text(encoding="utf-8")


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_the_marks_use_the_token_colours(mode):
    tokens, marks = _tokens(mode), getattr(_build(), mode.upper())
    assert {k: marks[k] for k in ("ink", "paper", "ground", "red", "muted")} == {
        "ink": tokens["ink"], "paper": tokens["bg-elevated"], "ground": tokens["bg"], "red": tokens["accent"], "muted": tokens["ink-muted"]}


def test_the_page_carries_the_name_and_keeps_the_controls_plain(client, staff):
    client.force_login(staff)
    page = client.get("/staff/").content.decode()
    assert "<title>1984 Bookstore</title>" in page and '<span class="sr-only">1984 Bookstore</span>' in page
    assert 'class="wordmark"' in page and "Back from the memory hole." in page
    assert " style=" not in INDEX and " style=" not in page        # the CSP allows no inline style
    nav = re.search(r'<nav aria-label="Sections">(.*?)</nav>', page, re.S).group(1)
    labels = [re.sub(r"<[^>]+>", "", b).strip() for b in re.findall(r"<button[^>]*>(.*?)</button>", nav, re.S)]
    assert labels == ["Search", "Browse", "Ask", "Scan", "Review", "Stock", "Insights"]   # the voice is frame-only


def test_the_names():
    from django.conf import settings

    from bookstore import NAME, SLUG
    from bookstore.conf import Settings

    assert (NAME, SLUG) == ("1984 Bookstore", "1984-bookstore")
    assert Settings().user_agent.startswith("1984-bookstore/")
    assert settings.SPECTACULAR_SETTINGS["TITLE"].startswith("1984 Bookstore")


def test_ocrmd_knows_the_shop_by_its_name(api):
    try:
        resolve("/api/v1/integrations/ocrmd")
    except Resolver404:
        pytest.skip("waiting on the library port: /api/v1/integrations/ocrmd is not in this worktree")
    assert api.get("/api/v1/integrations/ocrmd").json()["name"] == "1984 Bookstore"
