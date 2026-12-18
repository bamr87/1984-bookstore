"""The public storefront and library: every page renders for an anonymous visitor under the strict CSP,
only public data reaches a page, books have canonical addresses and JSON-LD, robots and the sitemap, the
branded error pages, and search inside the books never shows more than snippets."""

# ruff: noqa: F811 - the fixtures imported below are named again by the tests that use them
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from django.test import override_settings

from bookstore.catalog import services as catalog
from bookstore.catalog.models import Collection
from bookstore.conf import current
from bookstore.intake.models import Scan
from bookstore.library import services as booktext
from bookstore.library.services import Document

from .fixtures_storefront import store  # noqa: F401

STORE_CSS = Path(__file__).resolve().parents[1] / "src" / "bookstore" / "storefront" / "static" / "storefront" / "store.css"


def page(client, url: str, status: int = 200) -> str:
    response = client.get(url)
    assert response.status_code == status, (url, response.status_code)
    return response.content.decode()


def under_the_csp(response) -> None:
    """Scripts carry the request's nonce; there is no inline style and no inline handler."""
    html = response.content.decode()
    policy = response["Content-Security-Policy"]
    assert "'unsafe-inline'" not in policy and "form-action 'self' https://checkout.stripe.com" in policy
    scripts = re.findall(r"<script\b[^>]*>", html, re.IGNORECASE)
    if scripts:   # Django names a nonce in the policy only when a page used one
        nonce = re.search(r"'nonce-([^']+)'", policy).group(1)
        for tag in scripts:
            assert f'nonce="{nonce}"' in tag, tag
    assert " style=" not in html and "<style" not in html and not re.search(r"\son[a-z]+=", html)


def test_every_public_page_renders_for_a_visitor_under_the_csp(client, store):
    emma, waves = store["emma"], store["waves"]
    urls = ["/", "/books/", "/search/?q=emma", f"/books/{emma}/emma/", f"/books/{waves}/the-waves/", "/library/inside/", "/ask/", "/cart/",
            "/accounts/login/", "/accounts/signup/", "/accounts/password/reset/"]
    author = catalog.get_book(emma)["authors"][0]
    from bookstore.catalog.models import Author, Subject

    urls += [f"/authors/{Author.objects.get(name=author).id}/jane-austen/", f"/subjects/{Subject.objects.get(name='Fiction').id}/fiction/",
             f"/collections/{Collection.objects.get(name='Austen shelf').id}/austen-shelf/"]
    for url in urls:
        response = client.get(url)
        assert response.status_code == 200, url
        under_the_csp(response)
        html = response.content.decode()
        assert 'class="wordmark"' in html and "Back from the memory hole." in html and "/static/storefront/store.css" in html, url
        assert "The past is in stock" in html, url


def test_the_home_page_shows_new_arrivals_rare_finds_collections_and_sections(client, store):
    html = page(client, "/")
    assert "New arrivals" in html and "Rare finds" in html and "Austen shelf" in html and "Staff picks" not in html
    assert '?tag=brit' in html and "Emma" in html and "From $12.50" in html


def test_a_book_page_redirects_to_its_canonical_address_and_describes_itself(client, store):
    emma = store["emma"]
    for wrong in (f"/books/{emma}/", f"/books/{emma}/not-emma/"):
        response = client.get(wrong)
        assert response.status_code == 301 and response["Location"] == f"/books/{emma}/emma/"
    html = page(client, f"/books/{emma}/emma/")
    canonical = f"{current().site_url}/books/{emma}/emma/"
    assert f'<link rel="canonical" href="{canonical}">' in html and '<meta property="og:type" content="book">' in html
    data = json.loads(re.search(r'<script type="application/ld\+json" nonce="[^"]+">(.*?)</script>', html, re.S).group(1))
    assert data["@type"] == "Book" and data["name"] == "Emma" and data["author"] == [{"@type": "Person", "name": "Jane Austen"}]
    assert [(o["sku"], o["price"], o["availability"]) for o in data["offers"]] == [
        (store["a"], "12.50", "https://schema.org/InStock"), (store["b"], "12.50", "https://schema.org/InStock")]
    assert "Very good" in html and "First edition" in html and "Light foxing" in html and "Rare" in html
    assert "The inventory card" in html and "2.95" in html and "3-81" in html
    # private: the market value, the cost, the shelf, the private collection and the card's cost
    for secret in ("43.21", "4321", "Fiction/British", "Staff picks", "3.00", "1.50"):
        assert secret not in html, secret
    assert "Add to cart" not in html and "Buying online opens soon" in html   # checkout is closed without Stripe keys


def test_a_sold_out_book_offers_the_want_list_and_no_offers(client, store):
    html = page(client, f"/books/{store['waves']}/the-waves/")
    assert "No copy is in stock right now." in html and "Notify me" in html and '"offers"' not in html


def test_json_ld_cannot_close_its_script(client, store):
    catalog.update_book(store["emma"], description="</script><script>alert(1)</script>")
    html = page(client, f"/books/{store['emma']}/emma/")
    block = re.search(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', html, re.S).group(1)
    assert "</script" not in block and "\\u003c/script" in block


def test_browse_and_search_with_facets_and_only_public_filters(client, store):
    html = page(client, "/books/?tag=brit")
    assert "Emma" in html and "The Waves" not in html and "Section: brit" in html
    html = page(client, "/search/?q=waves")
    assert "The Waves" in html and "Emma" not in html and "1 book" in html
    assert page(client, "/search/?q=", 302) == ""
    html = page(client, "/books/?in_stock=1")
    assert "Emma" in html and "The Waves" not in html
    # market value: neither a filter, nor a sort; a private collection: not a filter
    html = page(client, "/books/?q=value:40-50")
    assert "Emma" in html and "The Waves" in html
    html = page(client, "/books/?sort=value")
    assert '<option value="value"' not in html and "Market value" not in html
    html = page(client, "/books/?collection=Staff+picks")
    assert "Collection: Staff picks" not in html and "The Waves" in html
    assert page(client, f"/collections/{Collection.objects.get(name='Staff picks').id}/staff-picks/", 404)
    html = page(client, "/search/?q=zzzzqqq")
    assert "No books match." in html and "Not every record is back from the memory hole yet." in html


def test_robots_and_the_sitemap(client, store):
    robots = page(client, "/robots.txt")
    for path in ("/staff/", "/admin/", "/api/", "/cart/", "/checkout/", "/account/", "/accounts/"):
        assert f"Disallow: {path}\n" in robots
    assert f"Sitemap: {current().site_url}/sitemap.xml" in robots
    index = page(client, "/sitemap.xml")
    for section in ("books", "authors", "subjects", "collections", "pages"):
        assert f"/sitemap-{section}.xml" in index
    books = page(client, "/sitemap-books.xml")
    assert f"{current().site_url}/books/{store['emma']}/emma/" in books and f"/books/{store['waves']}/the-waves/" in books
    collections = page(client, "/sitemap-collections.xml")
    assert "austen-shelf" in collections and "staff-picks" not in collections


def test_not_found_and_server_errors_wear_the_brand(client, rf):
    html = page(client, "/no-such-page/", 404)
    assert "Page not found" in html and "It went down the memory hole." in html and 'class="wordmark"' in html
    assert client.get("/api/v1/no-such-thing").json()["error"]["code"] == "resource.not_found"
    from bookstore.storefront.views import server_error

    response = server_error(rf.get("/books/"))
    assert response.status_code == 500 and b"Something went wrong" in response.content and b"Records Department" in response.content


def test_a_card_image_is_served_only_for_an_accepted_card(client, store, settings, tmp_path):
    (tmp_path / "pages").mkdir()
    (tmp_path / "pages" / "page-0077.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
    settings.SHOP = settings.SHOP.override(card_images=tmp_path)
    Scan.objects.filter(id=store["scan"]).update(raw={"page": 77, "image": "pages/page-0077.png", "card": {"title": "EMMA"}})
    html = page(client, f"/books/{store['emma']}/emma/")
    url = f"/books/{store['emma']}/card/{store['scan']}/"
    assert f'src="{url}"' in html
    response = client.get(url)
    assert response.status_code == 200 and response["Content-Type"] == "image/png" and b"".join(response.streaming_content).startswith(b"\x89PNG")
    Scan.objects.filter(id=store["scan"]).update(raw={"image": "../../etc/passwd"})
    assert client.get(url).status_code == 404
    Scan.objects.filter(id=store["scan"]).update(status="pending", raw={"image": "pages/page-0077.png"})
    assert client.get(url).status_code == 404
    assert client.get(f"/books/{store['waves']}/card/{store['scan']}/").status_code == 404


# ---------------------------------------------------------------- search inside the books

LONG = " ".join(f"The lighthouse keeper wrote line {n} of the log by lamplight." for n in range(60))   # about 600 words


def scanned(title: str, pages: list[str]) -> int:
    book_id = catalog.add_book(title=title, authors=["A. Writer"])
    booktext.attach(book_id, Document(slug=f"doc-{book_id}", meta={"title": title}, pages=[
        booktext.page_record(i + 1, page_id=None, label=str(i + 1), status="verified", context=None, agreement=None, kind=None, markdown=text)
        for i, text in enumerate(pages)]))
    return book_id


def snippet_words(html: str) -> list[int]:
    quotes = re.findall(r"<blockquote>(.*?)</blockquote>", html, re.S)
    return [len(re.sub(r"<[^>]+>|…", " ", q).split()) for q in quotes]


def test_search_inside_never_shows_more_than_snippets(client):
    whole = scanned("The Keeper's Log", [LONG, LONG, LONG, LONG, LONG])
    short = scanned("A Short Note", ["The lighthouse stood alone above the bay at night."])
    for n in range(24):
        scanned(f"Volume {n}", [f"Volume {n} mentions a lighthouse once among other things."])
    html = page(client, "/library/inside/?q=lighthouse")
    assert "26 books with those words" in html
    assert html.count("<h2><a href=") == 20                                     # at most 20 books on a page
    keeper = html.split("The Keeper&#x27;s Log")[1].split("<h2>")[0] if "The Keeper&#x27;s Log" in html else ""
    assert keeper.count("<blockquote>") == 3                                    # at most 3 snippets of a book
    assert max(snippet_words(html)) <= 30 and "<mark>lighthouse</mark>" in html.lower()
    assert LONG[:300] not in html                                               # never a page
    html = page(client, f"/library/inside/?q=lighthouse&book={short}")
    (words,) = snippet_words(html)
    assert words < 10                                                           # never most of a short page
    assert "The lighthouse stood alone above the bay at night." not in html
    html = page(client, f"/library/inside/?q=lighthouse&book={whole}")
    assert "1 book with those words" in html and html.count("<blockquote>") == 3
    assert "Page 1 of 2" in page(client, "/library/inside/?q=lighthouse") and "Page 2 of 2" in page(client, "/library/inside/?q=lighthouse&page=2")


def test_search_inside_is_rate_limited_per_client(client):
    with override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "inside-limit"}}):
        codes = [client.get("/library/inside/?q=anything").status_code for _ in range(31)]
        assert codes[:30] == [200] * 30 and codes[30] == 429
        limited = client.get("/library/inside/?q=anything")
        assert int(limited["Retry-After"]) > 0 and b"Too many requests" in limited.content and b"Records Department" in limited.content
        assert client.get("/library/inside/?q=anything", REMOTE_ADDR="10.0.0.9").status_code == 200   # another client


@pytest.mark.parametrize("sheet", [STORE_CSS], ids=lambda p: p.name)
def test_the_store_stylesheet_uses_only_tokens(sheet):
    css = sheet.read_text(encoding="utf-8")
    assert not re.findall(r"#[0-9a-fA-F]{3,8}\b|\b(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch)\(", css)
    assert not re.findall(r"var\(--(?!fleet-)", css) and not re.findall(r"--fleet-[a-z-]+\s*:", css)
