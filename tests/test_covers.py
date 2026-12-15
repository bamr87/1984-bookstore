"""Front covers as local files: which covers the catalog points to, fetching them, handing out /covers/
paths for the ones kept, and serving them (only them) to anyone, cached for a year."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from django.apps import apps
from django.test import Client

from bookstore.catalog import services as catalog
from bookstore.catalog.models import BookEdition
from bookstore.core import api as core_api
from bookstore.enrich.covers import Localizer, cover_ids, fetch

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 400


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    covers = tmp_path / "covers"
    covers.mkdir()
    (covers / "123-M.jpg").write_bytes(JPEG)
    (covers / "456-L.jpg").write_bytes(JPEG)
    (tmp_path / "secret.jpg").write_bytes(b"not for you")
    return covers


def test_the_localizer_hands_out_the_covers_kept(folder: Path):
    local = Localizer(folder)
    assert local("https://covers.openlibrary.org/b/id/123-M.jpg") == "/covers/123-M.jpg"
    assert local("https://covers.openlibrary.org/b/id/456-M.jpg") == "/covers/456-L.jpg"       # the other size, when that is what is kept
    assert local("https://covers.openlibrary.org/b/id/789-M.jpg") == "https://covers.openlibrary.org/b/id/789-M.jpg"
    assert local("https://example.com/123-M.jpg") == "https://example.com/123-M.jpg" and local(None) is None
    assert Localizer(None)("https://covers.openlibrary.org/b/id/123-M.jpg").startswith("https://")


def test_covers_are_public_and_only_covers(settings, folder: Path):
    settings.SHOP = settings.SHOP.override(covers_dir=folder)
    client = Client()
    found = client.get("/covers/123-M.jpg")
    assert found.status_code == 200 and found["Content-Type"] == "image/jpeg" and b"".join(found.streaming_content) == JPEG
    assert found["Cache-Control"] == "public, max-age=31536000, immutable"
    for name in ("../secret.jpg", "..%2Fsecret.jpg", "sub/123-M.jpg", "123-M.png", "999-M.jpg", "123-X.jpg"):
        assert client.get(f"/covers/{name}").status_code == 404, name
    assert client.post("/covers/123-M.jpg").status_code == 405
    settings.SHOP = settings.SHOP.override(covers_dir=None)
    assert client.get("/covers/123-M.jpg").status_code == 404


def test_the_app_hands_out_local_covers_when_the_folder_is_set(settings, folder: Path, monkeypatch):
    monkeypatch.setattr(core_api, "cover_localizer", core_api.cover_localizer)   # restored after the test
    settings.SHOP = settings.SHOP.override(covers_dir=folder)
    apps.get_app_config("enrich").ready()
    assert isinstance(core_api.cover_localizer, Localizer)
    assert core_api.out({"cover_url": "https://covers.openlibrary.org/b/id/123-M.jpg"}) == {"cover_url": "/covers/123-M.jpg"}


def test_fetch_downloads_the_catalogs_covers_once(tmp_path: Path):
    own = catalog.add_book(title="Emma", cover_url="https://covers.openlibrary.org/b/id/11-M.jpg")
    carded = catalog.add_book(title="Middlemarch")
    BookEdition.objects.create(book_id=carded, edition_key="openlibrary:/books/OL1M", rank=0, score=0.9,
                               cover_url="https://covers.openlibrary.org/b/id/22-M.jpg")
    BookEdition.objects.create(book_id=carded, edition_key="openlibrary:/books/OL2M", rank=1, score=0.5,
                               cover_url="https://covers.openlibrary.org/b/id/33-M.jpg")           # neither first nor probable
    catalog.add_book(title="Nostromo", cover_url="https://books.google.com/x.jpg")                  # not Open Library's
    assert cover_ids() == {own: {11}, carded: {22}}
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        if "/22-" in request.url.path:
            return httpx.Response(404)
        return httpx.Response(200, content=JPEG, headers={"content-type": "image/jpeg"})

    client = httpx.Client(transport=httpx.MockTransport(answer))
    covers = tmp_path / "covers"
    tally = fetch(covers, sizes=("M",), client=client)
    assert tally == {"covers": 2, "wanted": 2, "downloaded": 1, "missing": 1, "failed": 0}
    assert (covers / "11-M.jpg").read_bytes() == JPEG and not (covers / "22-M.jpg").exists()
    again = fetch(covers, sizes=("M",), client=client)
    assert again["wanted"] == 1 and len(asked) == 3                   # what is kept is not fetched again
    with pytest.raises(ValueError, match="sizes are S, M and L"):
        fetch(covers, sizes=("XL",), client=client)
