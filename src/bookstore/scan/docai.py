"""Google Document AI output: one JSON document per scanned card, with ``book_title`` and
``book_author`` entities (from a custom extractor) and the full ``text`` the OCR read.

This replaces ``legacy/json-extractor.py`` + ``legacy/book-data-clean.py``: instead of flattening
the entities into CSVs, each document becomes one ``Observation`` that keeps the entity text, the
card's other fields (price, quantity, binding) and the raw text, so nothing the scan saw is lost.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterator

from ..core import isbn as isbnlib
from ..core.records import CARD_YEARS, Observation
from ..core.text import fold, person_name
from .card import parse_card, repair_title


def _entities(data: dict[str, Any], kind: str) -> list[tuple[str, float]]:
    out = []
    for entity in data.get("entities") or []:
        if entity.get("type") == kind and (entity.get("mentionText") or "").strip():
            confidence = entity.get("confidence")
            out.append((" ".join(entity["mentionText"].split()), 0.5 if confidence is None else float(confidence)))
    return sorted(out, key=lambda e: e[1], reverse=True)


def parse_document(data: dict[str, Any], source_ref: str | None = None, *, receive: bool = False) -> Observation:
    text = data.get("text") or ""
    card = parse_card(text)
    titles = _entities(data, "book_title")
    authors = [a for a, _ in _entities(data, "book_author")]
    title = repair_title(titles[0][0] if titles else None, card.text + card.names)
    if not authors:
        authors = list(card.names)
    seen: set[str] = set()
    unique_authors = []
    for author in authors:
        key = fold(person_name(author))
        if key and key not in seen:
            seen.add(key)
            unique_authors.append(author)
    used = {fold(x) for x in [title or "", *unique_authors]}
    notes = [line for line in card.text if fold(line) not in used]
    isbns = isbnlib.find_isbns(text)
    return Observation(
        source="docai",
        source_ref=source_ref,
        isbn=isbns[0] if isbns else None,
        title=title,
        authors=unique_authors,
        binding=card.binding,
        price_cents=card.price_cents,
        quantity=card.quantity,
        receive=(card.quantity or 1) if receive else 0,
        published_by=CARD_YEARS[1],   # a 1978-84 inventory card
        notes=notes + ([f"date {card.date}"] if card.date else []) + ([f"mark {card.percent}"] if card.percent else []),
        raw={
            "text": text,
            "entities": [
                {"type": e.get("type"), "mention_text": e.get("mentionText"), "confidence": e.get("confidence")}
                for e in data.get("entities") or []
            ],
            "uri": data.get("uri"),
        },
    )


def iter_folder(folder: str | Path, *, receive: bool = False) -> Iterator[tuple[Path, Observation | Exception]]:
    """Every ``*.json`` under ``folder`` as an Observation (or the error that stopped it)."""
    for path in sorted(Path(folder).rglob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
            if not isinstance(data, dict):
                raise ValueError("not a Document AI document (top level is not an object)")
            yield path, parse_document(data, path.name, receive=receive)
        except (OSError, ValueError) as exc:
            yield path, exc
