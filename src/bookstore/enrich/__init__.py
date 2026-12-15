"""Metadata enrichment: providers (Open Library, Google Books), the matcher that scores them, the local
Open Library mirror, a book's editions from its card's evidence, and local covers.

``Lookup``, ``find_candidates`` and ``score`` are importable from here, as they always were. They load on
first use: the mirror's build runs in worker processes that import ``enrich.mirror`` without Django.
"""

from typing import Any

__all__ = ["Lookup", "find_candidates", "score"]


def __getattr__(name: str) -> Any:
    if name == "Lookup":
        from .providers import Lookup

        return Lookup
    if name in ("find_candidates", "score"):
        from . import matcher

        return getattr(matcher, name)
    raise AttributeError(name)
