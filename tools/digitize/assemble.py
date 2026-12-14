"""Stage 3 of digitizing the inventory-card PDF: validate the LLM's reading and write the dataset.

Deterministic, no model: for every page it takes the vision model's fields (stage 2) and checks them
against the OCR (stage 1), the 2023 Document AI entities and the card's own arithmetic, repairs the few
mistakes the model makes systematically, scores each field, and writes

* ``json/page-NNNN.json``: the full record of one page. Its ``text`` and ``entities`` keys follow Google
  Document AI's shape, so ``bookstore import docai DIR/json`` reads the folder as it is.
* ``cards.json``: every page's card, status and flags in one file, with the run's summary.
* ``pages/page-NNNN.png``: the enhanced page images (copied from the work folder).

    python assemble.py --work WORK --out OUT [--legacy legacy/combined_output.csv] [--pdf NAME]
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import shutil
import sys
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

from rapidfuzz import fuzz

DITTO = {'"', "''", "ditto", "do", "do.", "〃", "”", "“"}
BINDINGS = {
    "paper": "paperback", "paperback": "paperback", "pb": "paperback", "pbk": "paperback", "soft": "paperback",
    "trade": "trade_paperback", "trade paper": "trade_paperback", "mm": "mass_market", "mass market": "mass_market",
    "cloth": "hardcover", "hard": "hardcover", "hardcover": "hardcover", "hc": "hardcover", "hb": "hardcover",
    "boards": "hardcover", "lib": "library_binding", "library": "library_binding", "spiral": "spiral",
}
TYPED_FIELDS = ("author", "title", "publisher", "source", "list_price", "binding", "section", "code", "discount")
KEY_FIELDS = ("title", "author", "list_price")


# ---------------------------------------------------------------- normalizers

def clean(value) -> str | None:
    if value is None:
        return None
    text = " ".join(str(value).split())
    return text or None


def cents(text: str | None) -> int | None:
    """``"$4.95"`` -> 495. A typewriter's raised period can come through as ``*`` or ``,``."""
    if not text:
        return None
    m = re.search(r"(\d{1,4})\s*[.,*·•]\s*(\d{2})\b", text)
    if m:
        return int(m.group(1)) * 100 + int(m.group(2))
    m = re.fullmatch(r"\$?\s*(\d{1,4})", text.strip())
    return int(m.group(1)) * 100 if m else None


def percent(text: str | None) -> int | None:
    m = re.search(r"(\d{1,2})\s*%", text or "")
    return int(m.group(1)) if m else None


def year(two: str) -> int | None:
    y = int(two)
    if len(two) == 4:
        return y if 1900 <= y <= 2029 else None
    return 1900 + y if 60 <= y <= 99 else None


def iso_date(text: str | None) -> str | None:
    """Card dates: ``3-84`` / ``9.84`` / ``8/84`` / ``8 84`` -> 1984-03 ..., ``4-30-80`` -> 1980-04-30."""
    if not text:
        return None
    parts = re.findall(r"\d+", text)
    try:
        if len(parts) == 2:
            m, y = int(parts[0]), year(parts[1])
            if 1 <= m <= 12 and y:
                return f"{y:04d}-{m:02d}"
        if len(parts) == 3:
            m, d, y = int(parts[0]), int(parts[1]), year(parts[2])
            if 1 <= m <= 12 and 1 <= d <= 31 and y:
                return date(y, m, d).isoformat()
        if len(parts) == 1 and len(parts[0]) in (3, 4):  # "884" written without a separator
            m, y = int(parts[0][:-2]), year(parts[0][-2:])
            if 1 <= m <= 12 and y:
                return f"{y:04d}-{m:02d}"
    except ValueError:
        return None
    return None


def count(text: str | None) -> int | None:
    m = re.fullmatch(r"\s*(\d{1,3})\s*", text or "")
    return int(m.group(1)) if m else None


def one_digit_apart(a: int, b: int) -> bool:
    x, y = f"{a:d}", f"{b:d}"
    return len(x) == len(y) and sum(p != q for p, q in zip(x, y, strict=True)) == 1


def fold(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


# ---------------------------------------------------------------- evidence

def ocr_sources(ocr: dict, legacy: dict | None) -> dict[str, list[str]]:
    """Each machine read of the page, as lines."""
    out: dict[str, list[str]] = {}
    for name in ("psm6", "psm11"):
        read = ocr.get("tesseract", {}).get(name)
        if read:
            out[f"tesseract_{name}"] = [s["text"] for s in read["lines"]]
    layer = ocr.get("embedded_text_2023") or ""
    if layer.strip():
        # the layer keeps the card's columns apart with runs of spaces
        out["text_layer_2023"] = [seg for line in layer.splitlines() for seg in re.split(r"\s{3,}", line) if seg.strip()]
    if legacy:
        out["docai_2023"] = [v for vals in legacy.values() for v in vals]
    return out


def support(value: str, lines: list[str], numeric: bool = False) -> int:
    """How well ``value`` is borne out by one source's lines, 0-100.

    Numbers are compared digit for digit (a fuzzy match would call 17.95 close to 4.95); text by fuzzy
    partial match, so a title is found inside a line that also holds the price.
    """
    if numeric:
        want = re.sub(r"\D", "", value)
        if not want:
            return 0
        best = 0
        for line in lines:
            for group in re.findall(r"\d[\d\s.,*·•-]*\d|\d", line):
                got = re.sub(r"\D", "", group)
                best = max(best, 100 if want == got else int(fuzz.ratio(want, got) * 0.8))
        return best
    v = fold(value)
    if not v:
        return 0
    best = 0
    for line in lines:
        f = fold(line)
        if not f:
            continue
        if len(v) <= 4:  # short values (codes, "Brit", "3.50") must match a whole token run
            score = 100 if re.search(rf"(^| ){re.escape(v)}( |$)", f) else int(fuzz.ratio(v, f) if len(f) <= 6 else 0)
        else:
            score = int(fuzz.partial_ratio(v, f)) if len(f) >= 0.6 * len(v) else int(fuzz.ratio(v, f))
        best = max(best, score)
    return best


# ---------------------------------------------------------------- one page

def build(page: int, ocr: dict, llm: dict | None, legacy: dict | None) -> dict:
    stem = f"page-{page:04d}"
    img = ocr["image"]
    record: dict = {
        "page": page,
        "status": None,
        "image": {"enhanced": f"pages/{stem}.png", "width": img["width"], "height": img["height"],
                  "deskew_degrees": img["deskew_degrees"], "lined_card": img.get("lined_card", False)},
    }
    sources = ocr_sources(ocr, legacy)
    record["ocr"] = {
        "tesseract_psm6": ocr.get("tesseract", {}).get("psm6", {}).get("text"),
        "tesseract_psm11": ocr.get("tesseract", {}).get("psm11", {}).get("text"),
        "tesseract_mean_conf": {k: v.get("mean_conf") for k, v in ocr.get("tesseract", {}).items()},
        "text_layer_2023": ocr.get("embedded_text_2023") or None,
        "docai_2023": {k: list(v) for k, v in legacy.items()} if legacy else None,
    }
    if img["blank"] or not llm or llm.get("skipped") or (llm.get("fields") or {}).get("blank"):
        record["status"] = "blank"
        record["card"] = None
        record["validation"] = {"confidence": None, "flags": [], "repairs": [],
                                "note": "no writing found" + ("" if img["blank"] else " (by the model)")}
        record["text"], record["entities"] = "", []
        return record

    raw = llm["fields"]
    f = {k: clean(raw.get(k)) for k in ("author", "title", "publisher", "source", "list_price", "binding",
                                        "section", "code", "discount", "cost")}
    received = [{"date": clean(r.get("date")), "quantity": clean(r.get("quantity"))} for r in raw.get("received") or []]
    inventory = [{"date": clean(r.get("date")), "sold": clean(r.get("sold")), "on_hand": clean(r.get("on_hand"))}
                 for r in raw.get("inventory") or []]
    received = [r for r in received if r["date"] or r["quantity"]]
    inventory = [r for r in inventory if r["date"] or r["on_hand"]]
    repairs: list[str] = []
    flags: list[str] = []
    notes: list[str] = []
    original_list_c = None

    # ---- systematic model mistakes, repaired with a note
    source_written = f["source"]
    if raw.get("source") is not None and (f["source"] is None or f["source"].lower() in DITTO):
        f["source"] = f["publisher"]
        source_written = "ditto"
        repairs.append("source is a ditto mark: same as the publisher")
    if f["section"] and f["code"] and fold(f["section"]) == fold(f["code"]):
        f["section"] = None
        repairs.append("section was a copy of the catalog code: removed")
    list_c = cents(f["list_price"])
    cost_c = cents(f["cost"])
    if f["cost"] and iso_date(f["cost"]) and len(re.findall(r"\d+", f["cost"])) == 2:
        same = [r for r in inventory if r["date"] and re.findall(r"\d+", r["date"]) == re.findall(r"\d+", f["cost"])]
        if same or (list_c and cost_c and cost_c > list_c):
            if not same:
                inventory.append({"date": f["cost"], "sold": None, "on_hand": None})
            repairs.append(f"'{f['cost']}' is an inventory count (month.year), not a cost: moved")
            f["cost"], cost_c = None, None
    rec_dates = {iso_date(r["date"]) for r in received if iso_date(r["date"])}
    kept = []
    for row in inventory:
        d = iso_date(row["date"])
        if d and len(d) == 10:  # a day in the date: counts are month/year, receipts carry a day
            if d not in rec_dates:
                received.append({"date": row["date"], "quantity": row["on_hand"] or row["sold"]})
                rec_dates.add(d)
                repairs.append(f"'{row['date']}' has a day, so it is a receipt, not a count: moved to received")
            else:
                repairs.append(f"inventory row '{row['date']}' repeated a receipt: removed")
            continue
        if d and d in rec_dates:
            repairs.append(f"inventory row '{row['date']}' repeated a receipt: removed")
            continue
        kept.append(row)
    inventory = kept

    # ---- evidence from the OCR reads
    field_ev: dict[str, dict] = {}
    for name in TYPED_FIELDS:
        value = f[name] if name != "source" else (None if source_written == "ditto" else f["source"])
        if not value:
            continue
        numeric = name in ("list_price", "discount") or (name == "code" and bool(re.fullmatch(r"[\d\s-]+", value)))
        per = {src: support(value, lines, numeric) for src, lines in sources.items()}
        best = max(per.values(), default=0)
        agree = sorted(src for src, s in per.items() if s >= 85)
        field_ev[name] = {"best_support": best, "agreeing_sources": agree}

    # ---- the card's own arithmetic: list price less the discount is the cost
    pct = percent(f["discount"])
    arithmetic = "n/a"
    if cost_c and list_c and cost_c == list_c and pct:
        repairs.append(f"cost '{f['cost']}' was a copy of the list price: removed")
        f["cost"], cost_c = None, None
    if list_c and pct is not None and cost_c:
        expected = round(list_c * (100 - pct) / 100)
        arithmetic = "ok" if abs(expected - cost_c) <= 3 else "mismatch"
        cost_seen = max((support(f["cost"], lines, numeric=True) for lines in sources.values()), default=0)
        if arithmetic == "mismatch" and one_digit_apart(cost_c, expected) and cost_seen < 100:
            # a pencilled cost is the least legible number on the card, and the typed price and discount
            # it derives from are read far better: a one-digit slip is corrected. But not when the OCR
            # reads the same digits: then the cost is typed or plain, and the mismatch is the card's own.
            repairs.append(f"cost '{f['cost']}' corrected to {expected / 100:.2f} = {f['list_price']} less {pct}% "
                           "(one digit misread)")
            f["cost"], cost_c, arithmetic = f"{expected / 100:.2f}", expected, "corrected"
        implied = round(cost_c * 100 / (100 - pct)) if pct < 100 else None
        if arithmetic == "mismatch" and implied and implied % 100 == list_c % 100 and implied != list_c:
            # the shop re-priced a card by typing a new dollar digit over the old one; the pencilled cost
            # still follows the old price, so the cents agree and only the dollars differ
            arithmetic = "repriced"
            original_list_c = implied
            notes.append(f"re-priced: the cost {f['cost']} at {pct}% implies an earlier list price of "
                         f"{implied / 100:.2f} (the dollar digit is typed over)")
        if arithmetic == "mismatch":
            flags.append(f"list price {f['list_price']} less {pct}% is {expected / 100:.2f}, but the cost reads {f['cost']}")
    elif list_c and cost_c and cost_c > list_c:
        flags.append(f"cost {f['cost']} is above the list price {f['list_price']}")

    # ---- confidence per field
    uncertain = {u.strip().lower() for u in raw.get("uncertain") or []}
    conf: dict[str, float] = {}
    for name in TYPED_FIELDS + ("cost",):
        if not f[name]:
            continue
        ev = field_ev.get(name)
        if ev is None:  # a ditto source, or the cost (often handwritten)
            c = 0.9 if name == "source" else 0.6
        else:
            c = 0.55 + 0.4 * ev["best_support"] / 100 + 0.05 * min(len(ev["agreeing_sources"]), 2) / 2
        if name in ("list_price", "discount", "cost") and arithmetic == "ok":
            c = 0.99
        elif name in ("discount", "cost") and arithmetic == "repriced":
            c = 0.95
        elif name == "list_price" and arithmetic == "repriced":
            c = min(c, 0.8)
        elif name in ("list_price", "discount") and arithmetic == "corrected":
            c = max(c, 0.95)
        elif name == "cost" and arithmetic == "corrected":
            c = 0.85
        if name in uncertain:
            c *= 0.7
        conf[name] = round(min(c, 0.99), 2)
    if inventory:
        conf["inventory"] = 0.6 * (0.7 if "inventory" in uncertain else 1)

    # ---- what needs a person
    if not f["title"]:
        flags.append("no title read")
    elif field_ev.get("title", {}).get("best_support", 0) < 60:
        flags.append("title is not borne out by any OCR read")
    if f["author"] and re.search(r"\d", f["author"]):
        flags.append("author contains digits (a crossed-out or stray mark?)")
    if f["author"] and field_ev.get("author", {}).get("best_support", 0) < 60:
        flags.append("author is not borne out by any OCR read")
    if not f["list_price"]:
        flags.append("no list price read")
    elif list_c is None:
        flags.append(f"list price '{f['list_price']}' is not an amount")
    elif field_ev.get("list_price", {}).get("best_support", 0) < 60 and arithmetic != "ok":
        flags.append("list price is not borne out by any OCR read")
    for name in KEY_FIELDS:
        if name in uncertain:
            flags.append(f"the model was unsure of the {name}")
    if llm.get("done_reason") not in (None, "stop"):
        flags.append(f"model output ended early ({llm.get('done_reason')})")

    key_conf = [conf.get(k, 0.0) for k in KEY_FIELDS]
    record["status"] = "review" if flags else "ok"
    card = {
        "author": f["author"],
        "authors": [a.strip() for a in re.split(r"\s+/\s+", f["author"])] if f["author"] else [],
        "title": f["title"],
        "publisher": f["publisher"],
        "source": f["source"],
        "source_as_written": source_written,
        "list_price": f["list_price"],
        "list_price_cents": list_c,
        "original_list_price_cents": original_list_c,
        "binding": f["binding"],
        "binding_normalized": BINDINGS.get(fold(f["binding"] or "")),
        "section": f["section"],
        "code": f["code"],
        "discount": f["discount"],
        "discount_percent": pct,
        "cost": f["cost"],
        "cost_cents": cost_c,
        "received": [{"date": r["date"], "date_iso": iso_date(r["date"]), "quantity": count(r["quantity"]),
                      "quantity_as_written": r["quantity"]} for r in received],
        "inventory": [{"date": r["date"], "date_iso": iso_date(r["date"]), "sold": count(r["sold"]),
                       "on_hand": count(r["on_hand"])} for r in inventory],
        "struck_out": [s for s in (clean(x) for x in raw.get("struck_out") or []) if s],
        "other_text": _new_text(raw.get("other_text") or [], f, received),
    }
    record["card"] = card
    record["validation"] = {
        "confidence": round(sum(key_conf) / len(key_conf), 2),
        "field_confidence": conf,
        "evidence": field_ev,
        "arithmetic": arithmetic,
        "repairs": repairs,
        "notes": notes,
        "flags": flags,
        "model_uncertain": sorted(uncertain),
    }
    record["llm"] = {"model": llm.get("model"), "prompt_version": llm.get("prompt_version"),
                     "image_max_side": llm.get("image_max_side"), "seconds": llm.get("seconds"), "fields": raw}
    record["text"], record["entities"] = docai_view(card, conf)
    return record


def second_read(first: dict, second: dict) -> dict:
    """Keep whichever reading of a card passes more checks: fewer flags, then higher confidence.

    The second reading was made with the first one and its flags in view, so it either fixes what the
    checks found or confirms the first reading; it is not trusted for being second.
    """
    def rank(rec: dict) -> tuple:
        v = rec["validation"]
        return (len(v["flags"]), -(v["confidence"] or 0))

    keep = second if rank(second) < rank(first) else first
    other = first if keep is second else second
    changed = sorted(k for k in set(first["card"]) | set(second["card"])
                     if first["card"].get(k) != second["card"].get(k) and not k.endswith(("_cents", "_percent")))
    outcome = ("confirmed" if not changed else "corrected" if keep is second else "kept_first")
    if keep is second and second["status"] == "ok":
        outcome = "resolved" if changed else "confirmed"
    keep["validation"]["second_read"] = {
        "outcome": outcome,
        "used": "second" if keep is second else "first",
        "changed_fields": changed,
        "other_flags": other["validation"]["flags"],
        "other_card": {k: other["card"][k] for k in changed},
    }
    keep["llm"]["other_read"] = {"prompt_version": other["llm"]["prompt_version"],
                                 "image_max_side": other["llm"]["image_max_side"], "fields": other["llm"]["fields"]}
    return keep


def _new_text(lines: list, fields: dict, received: list[dict]) -> list[str]:
    """The model's "other text", less what the fields already hold ("40% 6.00", "10-23-80 1"), once each."""
    known = {fold(str(v)) for v in fields.values() if v} | {fold(f"{r['date']} {r['quantity'] or ''}") for r in received}
    known_words = set(" ".join(known).split())
    out: list[str] = []
    for line in (clean(x) for x in lines):
        if not line or fold(line) in known or set(fold(line).split()) <= known_words or line in out:
            continue
        out.append(line)
    return out


def docai_view(card: dict, conf: dict) -> tuple[str, list[dict]]:
    """The card as Document AI shaped ``text`` + ``entities``, for ``bookstore import docai``.

    The lines are ordered so the importer's card parser reads them right: the list price is the first
    amount, the received quantity is the first bare number, the received date is the first short date.
    """
    source = None if card["source_as_written"] == "ditto" else card["source"]
    lines = [card["author"], card["title"], card["publisher"], source, card["list_price"],
             card["binding"], card["section"], card["discount"]]
    if card["received"]:
        first = card["received"][0]
        lines += [first["date"], first["quantity_as_written"]]
    lines += [card["code"], card["cost"]]
    lines += [f"{r['date']} {r['quantity_as_written'] or ''}".strip() for r in card["received"][1:]]
    lines += [" ".join(str(x) for x in (r["date"], r["sold"], r["on_hand"]) if x is not None) for r in card["inventory"]]
    lines += card["other_text"]
    text = "\n".join(str(x) for x in lines if x)
    entities = []
    if card["title"]:
        entities.append({"type": "book_title", "mentionText": card["title"], "confidence": conf.get("title", 0.5)})
    for a in card["authors"]:
        entities.append({"type": "book_author", "mentionText": a, "confidence": conf.get("author", 0.5)})
    return text, entities


def legacy_entities(path: Path | None) -> dict[int, dict[str, list[str]]]:
    out: dict[int, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    if path and path.exists():
        with path.open(newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                name = row["JSON_file"]
                if name.startswith("pg_") and name.endswith(".json") and name[3:-5].isdigit():
                    out[int(name[3:-5])][row["type"]].append(row["mentionText"])
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--work", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--legacy", type=Path)
    ap.add_argument("--pdf", default="book-inventory-combined.pdf")
    ap.add_argument("--no-images", action="store_true", help="skip copying the enhanced PNGs")
    args = ap.parse_args()

    (args.out / "json").mkdir(parents=True, exist_ok=True)
    (args.out / "pages").mkdir(parents=True, exist_ok=True)
    legacy = legacy_entities(args.legacy)
    cards, statuses, flag_counts, repair_counts, second_reads = [], Counter(), Counter(), Counter(), Counter()
    missing_llm = []
    for ocr_path in sorted((args.work / "ocr").glob("page-*.json")):
        page = int(ocr_path.stem.split("-")[1])
        ocr = json.loads(ocr_path.read_text())
        llm_path = args.work / "llm" / ocr_path.name
        llm = json.loads(llm_path.read_text()) if llm_path.exists() else None
        if llm is None and not ocr["image"]["blank"]:
            missing_llm.append(page)
            continue
        rec = build(page, ocr, llm, legacy.get(page))
        verify_path = args.work / "llm_verify" / ocr_path.name
        if rec["status"] == "review" and verify_path.exists():
            rec = second_read(rec, build(page, ocr, json.loads(verify_path.read_text()), legacy.get(page)))
            second_reads[rec["validation"]["second_read"]["outcome"]] += 1
        rec["image"]["original"] = {"pdf": args.pdf, "page": page}
        (args.out / "json" / f"page-{page:04d}.json").write_text(json.dumps(rec, ensure_ascii=False, indent=1))
        if not args.no_images:
            src, dst = args.work / ocr["image"]["enhanced"], args.out / rec["image"]["enhanced"]
            if not dst.exists() or dst.stat().st_mtime < src.stat().st_mtime:
                shutil.copy2(src, dst)
        statuses[rec["status"]] += 1
        for flag in rec["validation"]["flags"]:
            flag_counts[re.sub(r"'[^']*'|\d+(\.\d+)?%?", "…", flag)] += 1
        for repair in rec["validation"]["repairs"]:
            repair_counts[re.sub(r"'[^']*'", "…", repair)] += 1
        cards.append({
            "page": page, "status": rec["status"], "confidence": rec["validation"]["confidence"],
            "image": rec["image"]["enhanced"], "json": f"json/page-{page:04d}.json",
            **({k: v for k, v in rec["card"].items()} if rec["card"] else {}),
            "flags": rec["validation"]["flags"],
        })
    summary = {
        "pages": len(cards) + len(missing_llm),
        "status": dict(statuses),
        "not_yet_read_by_model": len(missing_llm),
        "flags": dict(flag_counts.most_common()),
        "repairs": dict(repair_counts.most_common()),
        "second_reads": dict(second_reads),
    }
    out = {
        "source_pdf": args.pdf,
        "generated": date.today().isoformat(),
        "pipeline": {
            "images": "pdfimages -j (lossless JPEG per page), then OpenCV: background flattening, NL-means "
                      "denoise, contrast stretch with gamma, deskew by row-profile variance, unsharp mask",
            "ocr": "tesseract 5.5 (eng, tessdata_best), page segmentation modes 6 and 11, on a copy with "
                   "lined-card rules removed; plus the PDF's 2023 text layer and 2023 Document AI entities",
            "llm": "qwen3-vl:8b-instruct (Ollama, Q4_K_M) reads the enhanced image with the OCR as hints, "
                   "into a JSON schema",
            "validation": "deterministic: OCR agreement per field, list price x (1 - discount) = cost, "
                          "repairs of known model slips, flags for review",
        },
        "summary": summary,
        "cards": cards,
    }
    (args.out / "cards.json").write_text(json.dumps(out, ensure_ascii=False, indent=1))
    print(json.dumps(summary, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
