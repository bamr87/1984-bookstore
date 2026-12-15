"""Front covers as local files: every catalogued book's Open Library cover, kept beside the catalog.

Open Library serves covers by id (``https://covers.openlibrary.org/b/id/{id}-{S|M|L}.jpg``), public and
free to reuse. ``fetch`` downloads the covers the catalog points to (each book's own cover, and the
covers of the editions its card points to) into a folder as ``{id}-{size}.jpg``. With
``BOOKSTORE_COVERS`` naming that folder the app serves them at ``/covers/`` and hands out those paths
instead of Open Library's, so browsing needs no network.

Open Library's whole cover archive is about 6 TB on archive.org; the mirror keeps every work's and
edition's cover id, so any other book's cover is one URL away.
"""

from __future__ import annotations

import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

import httpx
from django.db.models import Q

from .. import SLUG

OL_COVER = re.compile(r"^https://covers\.openlibrary\.org/b/id/(\d+)-([SML])\.jpg$")
URL = "https://covers.openlibrary.org/b/id/{id}-{size}.jpg?default=false"
FILE_NAME = re.compile(r"^\d+-[SML]\.jpg$")   # the only names the folder holds, and the only ones /covers/ serves


def cover_ids() -> dict[int, set[int]]:
    """Open Library cover ids by book: its own cover and its ranked editions' covers."""
    from ..catalog.models import Book, BookEdition

    found: dict[int, set[int]] = {}
    rows = list(Book.objects.filter(cover_url__isnull=False).values_list("id", "cover_url"))
    rows += BookEdition.objects.filter(Q(probable=True) | Q(confirmed=True) | Q(rank=0), cover_url__isnull=False).values_list("book_id", "cover_url")
    for book_id, url in rows:
        m = OL_COVER.match(url or "")
        if m:
            found.setdefault(book_id, set()).add(int(m.group(1)))
    return found


def fetch(folder: Path, *, sizes: tuple[str, ...] = ("M", "L"), workers: int = 4, client: httpx.Client | None = None,
          user_agent: str = SLUG, progress: Callable[[int, int], None] | None = None) -> dict[str, int]:
    """Download every catalogued cover not already in ``folder``. Returns counts."""
    unknown = [s for s in sizes if s not in ("S", "M", "L")]
    if unknown:
        raise ValueError(f"cover sizes are S, M and L, not {', '.join(unknown)}")
    folder.mkdir(parents=True, exist_ok=True)
    ids = sorted({c for ids in cover_ids().values() for c in ids})
    jobs = [(i, s) for i in ids for s in sizes if not (folder / f"{i}-{s}.jpg").exists()]
    own = client is None
    client = client or httpx.Client(timeout=30, follow_redirects=True, headers={"User-Agent": user_agent})
    tally = {"covers": len(ids), "wanted": len(jobs), "downloaded": 0, "missing": 0, "failed": 0}

    def get(job: tuple[int, str]) -> str:
        cover, size = job
        for attempt in range(3):
            try:
                resp = client.get(URL.format(id=cover, size=size))
                if resp.status_code == 404:
                    return "missing"
                resp.raise_for_status()
                if not resp.headers.get("content-type", "").startswith("image/") or len(resp.content) < 200:
                    return "missing"
                tmp = folder / f".{cover}-{size}.part"
                tmp.write_bytes(resp.content)
                tmp.replace(folder / f"{cover}-{size}.jpg")
                return "downloaded"
            except httpx.HTTPError:
                time.sleep(2 * (attempt + 1))
        return "failed"

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for n, result in enumerate(pool.map(get, jobs), 1):
                tally[result] += 1
                if progress and (n % 100 == 0 or n == len(jobs)):
                    progress(n, len(jobs))
    finally:
        if own:
            client.close()
    return tally


class Localizer:
    """Rewrites Open Library cover URLs to ``/covers/...`` when the file is in the local folder."""

    def __init__(self, folder: Path | None):
        self.folder = folder

    def __call__(self, url: Any) -> Any:
        if not self.folder or not isinstance(url, str):
            return url
        m = OL_COVER.match(url)
        if not m:
            return url
        cover, size = m.group(1), m.group(2)
        for want in (size, "L" if size == "M" else "M"):
            if (self.folder / f"{cover}-{want}.jpg").is_file():
                return f"/covers/{cover}-{want}.jpg"
        return url
