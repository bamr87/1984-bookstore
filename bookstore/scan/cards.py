"""Digitized inventory cards: the per-page JSON that ``tools/digitize`` makes from the card PDF.

Each file is one page: the card's fields as read by OCR and a vision model and then checked
(``card``), how sure that reading is (``validation``) and the enhanced page image. Unlike a raw
Document AI file, the fields arrive already sorted, so they map straight onto an Observation, and the
whole card (receipts, stock counts, struck-out text, the image) is kept in the scan's raw record for
the book page to show.

A card sells nothing today: its 1978-84 quantities are history, so importing receives no stock.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterator

from ..models import BINDINGS, Observation, card_published_by

SOURCE = "card"


def observation(data: dict[str, Any], source_ref: str | None = None) -> Observation | None:
    """The card on one digitized page, or None for a blank page (or one with nothing to match on)."""
    card = data.get("card")
    if not isinstance(card, dict):
        return None
    title = (card.get("title") or "").strip() or None
    authors = [a for a in card.get("authors") or ([card["author"]] if card.get("author") else []) if a and a.strip()]
    if not (title or authors):
        return None
    received = card.get("received") or []
    inventory = card.get("inventory") or []
    notes: list[str] = []
    if card.get("source") and card.get("source_as_written") != "ditto" and card["source"] != card.get("publisher"):
        notes.append(f"source {card['source']}")
    if card.get("code"):
        notes.append(f"code {card['code']}")
    if card.get("discount"):
        notes.append(f"discount {card['discount']}")
    notes += [f"received {r.get('date')} × {r.get('quantity_as_written') or r.get('quantity') or '?'}" for r in received]
    for row in inventory:
        bits = [f"sold {row['sold']}" if row.get("sold") is not None else None,
                f"on hand {row['on_hand']}" if row.get("on_hand") is not None else None]
        notes.append(f"count {row.get('date')}: " + (", ".join(b for b in bits if b) or "?"))
    notes += [f"struck out: {s}" for s in card.get("struck_out") or []]
    validation = data.get("validation") or {}
    notes += [f"digitizing: {f}" for f in validation.get("flags") or []]
    page = data.get("page")
    binding = card.get("binding_normalized")
    return Observation(
        source=SOURCE,
        source_ref=source_ref or (f"page-{page:04d}" if isinstance(page, int) else None),
        title=title,
        authors=authors,
        publisher=card.get("publisher"),
        binding=binding if binding in BINDINGS else None,
        section=card.get("section"),
        price_cents=card.get("list_price_cents"),
        cost_cents=card.get("cost_cents"),
        quantity=next((r["quantity"] for r in received if isinstance(r.get("quantity"), int)), None),
        receive=0,
        published_by=card_published_by(_year(r.get("date_iso")) for r in received),
        notes=notes,
        raw={
            "page": page,
            "image": (data.get("image") or {}).get("enhanced"),
            "card": card,
            "digitized": {k: validation.get(k) for k in ("confidence", "flags", "notes", "repairs")} | {"status": data.get("status")},
        },
    )


def _year(date_iso: Any) -> int | None:
    text = str(date_iso or "")[:4]
    return int(text) if text.isdigit() else None


def iter_folder(folder: str | Path) -> Iterator[tuple[Path, Observation | Exception | None]]:
    """Every page under ``folder`` (``json/page-NNNN.json``): its Observation, None for a blank page,
    or the error that stopped it."""
    root = Path(folder)
    pages = root / "json" if (root / "json").is_dir() else root
    for path in sorted(pages.glob("page-*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or "page" not in data:
                raise ValueError("not a digitized card page (no 'page')")
            yield path, observation(data, path.stem)
        except (OSError, ValueError) as exc:
            yield path, exc


def card_of(scan: dict[str, Any]) -> dict[str, Any] | None:
    """What the book page shows of a card scan: its fields, history and image."""
    raw = scan.get("raw") or {}
    if scan.get("source") != SOURCE or not isinstance(raw.get("card"), dict):
        return None
    return {
        "scan_id": scan["id"],
        "page": raw.get("page"),
        "image": f"/api/v1/scans/{scan['id']}/image" if raw.get("image") else None,
        "card": raw["card"],
        "digitized": raw.get("digitized") or {},
    }


def cards_of_book(conn, book_id: int) -> list[dict[str, Any]]:
    """The inventory cards behind a book, for its page: newest scan last."""
    from ..intake import get_scan

    ids = [r["id"] for r in conn.execute("SELECT id FROM scans WHERE book_id = ? AND source = ? ORDER BY id", (book_id, SOURCE))]
    return [c for c in (card_of(get_scan(conn, i)) for i in ids) if c]
