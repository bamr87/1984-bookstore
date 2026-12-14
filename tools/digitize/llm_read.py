"""Stage 2 of digitizing the inventory-card PDF: a small vision LLM reads each card and checks the OCR.

For each ``ocr/page-NNNN.json`` (stage 1) the model gets the enhanced page image and every machine
read of it (tesseract in two modes, the PDF's 2023 text layer and, where there is one, the 2023
Google Document AI title and author), and returns the card's fields through Ollama's JSON-schema
output. The image is the authority; the OCR reads are hints that are often wrong in places. The reply
goes to ``llm/page-NNNN.json`` untouched, so stage 3 can check it against the OCR deterministically.

    python llm_read.py --work WORK [--model qwen3-vl:8b-instruct] [--pages 1-50] [--workers 2]

With ``--verify CARDS_JSON`` it is the second, checking pass instead: each card that stage 3 sent to review
is read again at a higher resolution, with the first reading and the problems stage 3 found, and the
model corrects what the image shows to be wrong. Replies go to ``llm_verify/``.
"""

from __future__ import annotations

import argparse
import base64
import csv
import json
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import cv2
import httpx

PROMPT_VERSION = "5"

FIELD = {"type": ["string", "null"]}
SCHEMA = {
    "type": "object",
    "properties": {
        "blank": {"type": "boolean"},
        "author": FIELD,
        "title": FIELD,
        "publisher": FIELD,
        "source": FIELD,
        "list_price": FIELD,
        "binding": FIELD,
        "section": FIELD,
        "code": FIELD,
        "discount": FIELD,
        "cost": FIELD,
        "received": {
            "type": "array",
            "items": {"type": "object", "properties": {"date": FIELD, "quantity": FIELD},
                      "required": ["date", "quantity"]},
        },
        "inventory": {
            "type": "array",
            "items": {"type": "object", "properties": {"date": FIELD, "sold": FIELD, "on_hand": FIELD},
                      "required": ["date", "sold", "on_hand"]},
        },
        "struck_out": {"type": "array", "items": {"type": "string"}},
        "other_text": {"type": "array", "items": {"type": "string"}},
        "uncertain": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["blank", "author", "title", "publisher", "source", "list_price", "binding", "section", "code",
                 "discount", "cost", "received", "inventory", "struck_out", "other_text", "uncertain"],
}

SYSTEM = """You digitize a used bookstore's 1970s-80s inventory index cards, one card per image.

TYPED part (typewriter). LEFT block, in roughly this order (the order varies; lines may be missing):
  author as "Last, First" (sometimes the title comes first; some cards have no author, some several)
  TITLE (often in capitals)
  publisher (may be labelled "Pub:" or "Publisher:")
  source or distributor (may be labelled "Source:"; a ditto mark " means same as the line above)
  a discount like "41%", or a cost like "6.49", or both: "40% - 3.57"
  date received and quantity received on one line: "3-84   2", "4-30-80   1"
RIGHT column: list price ("3.50", "$4.95"), binding ("paper", "cloth", "Hard"), and the shop section in
words ("Hist.", "Brit", "Religion"), which may run over two or three lines; sometimes, at the top, a short
catalog code of letters and/or digits ("MB22", "SB 325"). A code is never the section.

HANDWRITTEN part (pen or pencil), told apart by where it is:
  inventory counts, in the MIDDLE or right of the card at or below the typed date line, usually above one
  long pen underline. Either single pairs such as "9.84   2" (month.year, then copies on hand), or a
  small table headed SOLD and O.H. (on hand) whose rows each hold a month/year, a sold count and an
  on-hand count; its last row often has only a date and an on-hand count.
  re-orders, on the LEFT under the typed date line: a later date and a quantity.
  a cost: a money amount written right after the discount.
  a re-price: the typed price crossed out, with a new price written beside it; the new price is the
  list price, not a cost.
  a section written in capitals on the right.

Rules:
- Read the IMAGE. The OCR texts are hints from other machines and are often wrong: typewriter "3" is
  misread as "5", "P" as "F" or "t"; handwriting in OCR is mostly garbage. Use them only where the image
  is hard to read. Read every digit from the image.
- Transcribe exactly what is written, keeping spelling, capitals and abbreviations. Never complete,
  modernize or correct a title or name to one you know.
- Every field is a string as written ("3.50", "41%", "3-84"), or null when the card does not have it.
  Never invent a value; a list with no entries is empty.
- A pair like "8.84   1" in the middle of the card is an INVENTORY entry {date "8.84", sold null,
  on_hand "1"}: never a cost, never a price, never a re-order.
- A ditto mark (") is written as the word ditto.
- Several authors are joined with " / ".
- "list_price": the price in force: after a re-price, the new price (the old one goes in "struck_out").
- "section": all of the section's lines, joined with " / ".
- "received": the typed date/quantity line first, then each handwritten re-order.
- "inventory": one entry per count, top to bottom.
- Crossed-out text goes only in "struck_out", never in a field.
- "other_text": writing that fits no field, verbatim.
- "uncertain": the names of fields whose reading you are not sure of.
- A card with no writing: blank=true, every field null, every list empty."""


def legacy_entities(path: Path | None) -> dict[int, dict[str, list[str]]]:
    """The 2023 Document AI title/author entities by page, from legacy/combined_output.csv."""
    out: dict[int, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    if path and path.exists():
        with path.open(newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                name = row["JSON_file"]
                if name.startswith("pg_") and name.endswith(".json") and name[3:-5].isdigit():
                    out[int(name[3:-5])][row["type"]].append(row["mentionText"])
    return out


def image_b64(png: Path, max_side: int) -> str:
    img = cv2.imread(str(png), cv2.IMREAD_GRAYSCALE)
    scale = max_side / max(img.shape)
    if scale < 1:
        img = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 92])
    if not ok:
        raise ValueError(f"could not encode {png}")
    return base64.b64encode(buf.tobytes()).decode()


def user_prompt(ocr: dict, legacy: dict[str, list[str]] | None) -> str:
    parts = ["Read this card. Machine OCR of the same card, for reference only:"]
    for name, label in (("psm6", "tesseract (block)"), ("psm11", "tesseract (sparse)")):
        read = ocr["tesseract"].get(name)
        if read and read["text"].strip():
            parts.append(f"--- {label}:\n{read['text'].strip()}")
    if ocr.get("embedded_text_2023", "").strip():
        parts.append(f"--- 2023 OCR text layer:\n{ocr['embedded_text_2023'].strip()}")
    if legacy:
        bits = [f"{kind.replace('book_', '')}: {' / '.join(vals)}" for kind, vals in legacy.items()]
        parts.append("--- 2023 Document AI fields: " + "; ".join(bits))
    return "\n".join(parts)


def verify_prompt(ocr: dict, legacy: dict[str, list[str]] | None, first: dict, flags: list[str]) -> str:
    return "\n".join([
        "A first reading of this card gave:",
        json.dumps(first, ensure_ascii=False),
        "Checks against the OCR and the card's arithmetic (list price less the discount is the cost) found:",
        *[f"- {flag}" for flag in flags],
        "Look at the image again, closely, at the fields these concern. Return the whole reading in the same "
        "form, correcting what the image shows to be wrong and keeping what is right. If the image confirms "
        "the first reading, return it unchanged. Do not guess: a value you cannot see is null.",
        "",
        user_prompt(ocr, legacy),
    ])


def read_page(client: httpx.Client, args: argparse.Namespace, page: int, legacy: dict) -> dict:
    stem = f"page-{page:04d}"
    ocr = json.loads((args.work / "ocr" / f"{stem}.json").read_text())
    out_path = args.work / args.out_dir / f"{stem}.json"
    content = user_prompt(ocr, legacy.get(page))
    if args.verify:
        first = json.loads((args.work / "llm" / f"{stem}.json").read_text())["fields"]
        content = verify_prompt(ocr, legacy.get(page), first, args.verify[page])
    if ocr["image"]["blank"]:
        result = {"page": page, "skipped": "blank page (no ink found)", "model": None}
        out_path.write_text(json.dumps(result, indent=1))
        return result
    body = {
        "model": args.model,
        "stream": False,
        "think": False,
        "keep_alive": "20m",
        "format": SCHEMA,
        "options": {"temperature": 0, "num_ctx": args.num_ctx, "num_predict": 1200, "seed": 7},
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": content,
             "images": [image_b64(args.work / ocr["image"]["enhanced"], args.max_side)]},
        ],
    }
    t0 = time.time()
    for attempt in range(4):
        if attempt:
            # the same request at temperature 0 gives the same broken reply: vary it a little, and give a
            # reply that ran long (a looping list) more room
            body["options"].update(temperature=0.2 * attempt, seed=7 + attempt, num_predict=1200 + 600 * attempt,
                                   repeat_penalty=1.1)
        try:
            resp = client.post(f"{args.ollama}/api/chat", json=body, timeout=600)
            resp.raise_for_status()
            data = resp.json()
            content = data["message"]["content"]
            parsed = json.loads(content)
            break
        except (httpx.HTTPError, json.JSONDecodeError, KeyError) as exc:
            if attempt == 3:
                raise RuntimeError(f"page {page}: {exc}") from exc
            time.sleep(2 * (attempt + 1))
    result = {
        "page": page,
        "model": args.model,
        "prompt_version": PROMPT_VERSION + ("-verify" if args.verify else ""),
        "image_max_side": args.max_side,
        "fields": parsed,
        "raw": content,
        "seconds": round(time.time() - t0, 2),
        "tokens": {"prompt": data.get("prompt_eval_count"), "output": data.get("eval_count")},
        "done_reason": data.get("done_reason"),
    }
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=1))
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--work", required=True, type=Path)
    ap.add_argument("--model", default="qwen3-vl:8b-instruct")
    ap.add_argument("--ollama", default="http://127.0.0.1:11434")
    ap.add_argument("--legacy", type=Path, help="legacy/combined_output.csv (2023 Document AI entities)")
    ap.add_argument("--pages")
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--max-side", type=int, default=1280)
    ap.add_argument("--num-ctx", type=int, default=4096)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--verify", type=Path, metavar="CARDS_JSON",
                    help="second pass: re-read the cards stage 3 sent to review (default image size 1600)")
    args = ap.parse_args()
    args.out_dir = "llm_verify" if args.verify else "llm"
    if args.verify:
        cards = json.loads(args.verify.read_text())["cards"]
        args.verify = {c["page"]: c["flags"] for c in cards if c["status"] == "review"}
        if args.max_side == 1280:
            args.max_side = 1600

    (args.work / args.out_dir).mkdir(exist_ok=True)
    pages = sorted(int(p.stem.split("-")[1]) for p in (args.work / "ocr").glob("page-*.json"))
    if args.pages:
        wanted: set[int] = set()
        for part in args.pages.split(","):
            a, _, b = part.partition("-")
            wanted.update(range(int(a), int(b or a) + 1))
        pages = [p for p in pages if p in wanted]
    if args.verify:
        pages = [p for p in pages if p in args.verify]
    todo = [p for p in pages if args.force or not (args.work / args.out_dir / f"page-{p:04d}.json").exists()]
    legacy = legacy_entities(args.legacy)
    print(f"{len(todo)} pages to read with {args.model}, {args.workers} at a time", flush=True)
    t0, done, failed, secs = time.time(), 0, 0, []
    with httpx.Client() as client, ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(read_page, client, args, p, legacy): p for p in todo}
        for fut in as_completed(futures):
            try:
                r = fut.result()
                if r.get("seconds"):
                    secs.append(r["seconds"])
            except Exception as exc:  # noqa: BLE001 - log the page and keep the run going
                failed += 1
                print(f"FAIL page {futures[fut]}: {exc}", file=sys.stderr, flush=True)
                continue
            done += 1
            if done % 25 == 0 or done == len(todo):
                rate = done / (time.time() - t0)
                print(f"{done}/{len(todo)}  {rate * 60:.1f}/min  failed={failed}  "
                      f"mean={sum(secs[-50:]) / max(1, len(secs[-50:])):.1f}s  "
                      f"eta={(len(todo) - done) / rate / 3600:.2f} h", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
