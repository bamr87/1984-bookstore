"""Search and browse. CONTRACT STUB: the search port replaces this module; keep the signatures
(the old ``bookstore/search.py`` without its ``conn`` argument)."""

from __future__ import annotations

from typing import Any


def parse(text: str, **filters: Any):
    raise NotImplementedError("bookstore.catalog.search is ported by the search port")


def search(query) -> dict[str, Any]:
    raise NotImplementedError("bookstore.catalog.search is ported by the search port")


def summary(book_id: int) -> dict[str, Any]:
    raise NotImplementedError("bookstore.catalog.search is ported by the search port")
