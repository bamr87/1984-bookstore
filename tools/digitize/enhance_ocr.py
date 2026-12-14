"""Stage 1 of digitizing the scanned inventory-card PDF: enhance each page image, then OCR it.

For every ``orig/page-NNNN.jpg`` (extracted losslessly with ``pdfimages -j -p``) this writes

* ``pages/page-NNNN.png``: the enhanced page (flattened background, contrast, deskew, denoise, sharpen)
* ``ocr/page-NNNN.json``: tesseract's words and lines with confidences, split into the card's left and
  right columns, plus the page's 2023 embedded text layer (``pdftotext -layout``) for cross-checking

It needs OpenCV and numpy, and the ``tesseract`` binary with ``eng`` data (``TESSDATA_PREFIX``). It is a
standalone tool for the heavy run on a workstation, not part of the ``bookstore`` package.

    python enhance_ocr.py --work WORK --pdf in/book.pdf [--pages 1-50] [--jobs 28]
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import cv2
import numpy as np

ENHANCE_VERSION = "1"


# ---------------------------------------------------------------- enhancement

def flatten(gray: np.ndarray) -> np.ndarray:
    """Divide out the paper's shading so the background is white and ink keeps its darkness."""
    k = max(31, (min(gray.shape) // 12) | 1)
    bg = cv2.morphologyEx(gray, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (k, k)))
    bg = cv2.GaussianBlur(bg, (0, 0), k / 4)
    out = cv2.divide(gray, np.maximum(bg, 1), scale=255)
    return out


def stretch(gray: np.ndarray) -> np.ndarray:
    """Map the darkest ink to black and darken faint typewriter strokes with a gamma curve."""
    lo = float(np.percentile(gray, 0.3))
    # the paper is most of the card: its median, less a little margin, becomes pure white, so the
    # paper's grain and the flattening's leftovers vanish instead of showing as blotches
    hi = float(np.median(gray)) - 10
    if hi - lo < 40:  # a blank page: nothing to stretch
        return np.full_like(gray, 255)
    x = np.clip((gray.astype(np.float32) - lo) / (hi - lo), 0, 1)
    x = x ** 1.6  # gamma > 1 darkens mid-greys (faded ribbon) and leaves white white
    return (x * 255).astype(np.uint8)


def ink_mask(gray: np.ndarray) -> np.ndarray:
    _, mask = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    return mask


def skew_angle(gray: np.ndarray) -> float:
    """The rotation (degrees) that makes text lines horizontal, by maximizing the row-profile variance."""
    mask = ink_mask(gray)
    if mask.mean() < 0.5:  # almost no ink
        return 0.0
    small = cv2.resize(mask, None, fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA)
    h, w = small.shape
    centre = (w / 2, h / 2)

    def score(angle: float) -> float:
        rot = cv2.warpAffine(small, cv2.getRotationMatrix2D(centre, angle, 1.0), (w, h), flags=cv2.INTER_NEAREST)
        return float(np.var(rot.sum(axis=1, dtype=np.float64)))

    best = max(np.arange(-3.0, 3.01, 0.25), key=score)
    fine = max(np.arange(best - 0.25, best + 0.26, 0.05), key=score)
    return round(float(fine), 2)


def rotate(gray: np.ndarray, angle: float) -> np.ndarray:
    if abs(angle) < 0.1:
        return gray
    h, w = gray.shape
    m = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1.0)
    return cv2.warpAffine(gray, m, (w, h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_CONSTANT, borderValue=255)


def without_rules(gray: np.ndarray) -> np.ndarray:
    """A copy for OCR with the card's ruled lines (and long pen underlines) painted white.

    Two kinds: a solid run of ink at least ~45 px wide (a pen underline; the widest typewriter glyph
    is about 25 px at 300 ppi), and the printed rules of lined cards, which are faint and dashed. A
    printed rule is found as a band of rows where short horizontal dashes cover much of the card's
    width, and only the dashes in that band are erased. The delivered image keeps all of them.
    """
    out = gray.copy()
    ink = ink_mask(gray)
    # 100 px, not less: bold type bleeds letters together into runs of 50+ px
    solid = cv2.morphologyEx(ink, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (100, 1)))
    out[cv2.dilate(solid, cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))) > 0] = 255
    band = rule_band(gray)
    if band is not None:
        faint = (gray < 230).astype(np.uint8) * 255
        dashes = cv2.morphologyEx(faint, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (12, 1)))
        erase = cv2.dilate(cv2.bitwise_and(dashes, band), cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3)))
        out[erase > 0] = 255
    return out


def rule_band(gray: np.ndarray) -> np.ndarray | None:
    """The rows of a lined card's printed rules (a mask), or None when the card is not lined.

    A rule is a row where short horizontal dashes cover a fifth of the width. Rows of bold type
    pass that too, but type sits in the card's top half, while a lined card's rules run evenly to
    the bottom: three or more rules in the lower 55% make a lined card.
    """
    faint = (gray < 230).astype(np.uint8) * 255
    dashes = cv2.morphologyEx(faint, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (12, 1)))
    coverage = cv2.dilate(dashes, cv2.getStructuringElement(cv2.MORPH_RECT, (1, 3))).mean(axis=1) / 255
    lower = coverage[int(0.45 * len(coverage)):] > 0.2
    if int(lower[0]) + len(np.flatnonzero(lower[1:] & ~lower[:-1])) < 3:
        return None
    rows = coverage > 0.25
    band = np.zeros_like(dashes)
    band[rows, :] = 255
    return cv2.dilate(band, cv2.getStructuringElement(cv2.MORPH_RECT, (1, 5)))


def enhance(path: Path) -> tuple[np.ndarray, dict]:
    gray = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
    if gray is None:
        raise ValueError(f"unreadable image: {path}")
    flat = flatten(gray)
    den = cv2.fastNlMeansDenoising(flat, None, h=6, templateWindowSize=7, searchWindowSize=21)
    con = stretch(den)
    angle = skew_angle(con)
    rot = rotate(con, angle)
    blur = cv2.GaussianBlur(rot, (0, 0), 1.2)
    sharp = cv2.addWeighted(rot, 1.5, blur, -0.5, 0)
    ink = ink_mask(sharp)
    # specks smaller than a typewriter period are not ink
    n, _, stats, _ = cv2.connectedComponentsWithStats(ink, connectivity=8)
    ink_px = int(sum(stats[i, cv2.CC_STAT_AREA] for i in range(1, n) if stats[i, cv2.CC_STAT_AREA] >= 12))
    info = {
        "width": int(gray.shape[1]),
        "height": int(gray.shape[0]),
        "original_mean": round(float(gray.mean()), 1),
        "deskew_degrees": angle,
        "ink_fraction": round(ink_px / ink.size, 5),
    }
    info["blank"] = info["ink_fraction"] < 0.002
    info["lined_card"] = rule_band(sharp) is not None
    return sharp, info


# ---------------------------------------------------------------- OCR

def tesseract_tsv(png: Path, psm: int) -> list[dict]:
    env = dict(os.environ, OMP_THREAD_LIMIT="1")
    out = subprocess.run(
        ["tesseract", str(png), "stdout", "-l", "eng", "--psm", str(psm), "--dpi", "300",
         "-c", "preserve_interword_spaces=1", "-c", "tessedit_create_tsv=1"],
        capture_output=True, text=True, env=env, check=True,
    ).stdout
    words = []
    for row in csv.DictReader(io.StringIO(out), delimiter="\t", quoting=csv.QUOTE_NONE):
        if row.get("level") != "5" or not (row.get("text") or "").strip():
            continue
        words.append({
            "text": row["text"],
            "conf": round(float(row["conf"]), 1),
            "x": int(row["left"]), "y": int(row["top"]), "w": int(row["width"]), "h": int(row["height"]),
            "block": int(row["block_num"]), "par": int(row["par_num"]), "line": int(row["line_num"]),
        })
    return words


def group_lines(words: list[dict], width: int) -> list[dict]:
    """Words into visual lines (by vertical overlap), each line split at wide gaps into segments.

    A card has a left block (author, title, publisher...) and a right block (price, binding, section)
    on the same baselines, so a line is kept as its segments with their x position, not one string.
    """
    lines: list[list[dict]] = []
    for word in sorted(words, key=lambda w: (w["y"] + w["h"] / 2, w["x"])):
        mid = word["y"] + word["h"] / 2
        for line in lines:
            top = min(w["y"] for w in line)
            bottom = max(w["y"] + w["h"] for w in line)
            if top - 4 <= mid <= bottom + 4:
                line.append(word)
                break
        else:
            lines.append([word])
    out = []
    for line in lines:
        line.sort(key=lambda w: w["x"])
        segments: list[list[dict]] = [[line[0]]]
        for prev, word in zip(line, line[1:], strict=False):
            gap = word["x"] - (prev["x"] + prev["w"])
            if gap > max(60, 2.5 * max(prev["h"], word["h"])):
                segments.append([word])
            else:
                segments[-1].append(word)
        for seg in segments:
            x0 = seg[0]["x"]
            x1 = max(w["x"] + w["w"] for w in seg)
            out.append({
                "text": " ".join(w["text"] for w in seg),
                "conf": round(sum(w["conf"] for w in seg) / len(seg), 1),
                "min_conf": min(w["conf"] for w in seg),
                "x": x0, "y": min(w["y"] for w in seg),
                "w": x1 - x0, "h": max(w["y"] + w["h"] for w in seg) - min(w["y"] for w in seg),
                "column": "right" if x0 > 0.62 * width else "left",
            })
    out.sort(key=lambda s: (s["y"], s["x"]))
    return out


# ---------------------------------------------------------------- one page

def process_page(orig: str, work: str, embedded: str) -> dict:
    orig_p, work_p = Path(orig), Path(work)
    stem = orig_p.stem
    t0 = time.time()
    img, info = enhance(orig_p)
    png = work_p / "pages" / f"{stem}.png"
    cv2.imwrite(str(png), img, [cv2.IMWRITE_PNG_COMPRESSION, 9])
    reads = {}
    if not info["blank"]:
        ocr_png = Path(tempfile.gettempdir()) / f"bookstore-ocr-{os.getpid()}-{stem}.png"
        cv2.imwrite(str(ocr_png), without_rules(img))
        try:
            # psm 6 reads the card as one block (keeps a line's left and right text together);
            # psm 11 hunts for sparse text anywhere (finds the right column and the pen marks)
            for psm in (6, 11):
                words = tesseract_tsv(ocr_png, psm)
                lines = group_lines(words, info["width"])
                reads[f"psm{psm}"] = {
                    "mean_conf": round(sum(w["conf"] for w in words) / len(words), 1) if words else None,
                    "lines": lines,
                    "text": "\n".join(s["text"] for s in lines),
                }
        finally:
            ocr_png.unlink(missing_ok=True)
    record = {
        "page": int(stem.split("-")[1]),
        "image": {"original": f"orig/{orig_p.name}", "enhanced": f"pages/{png.name}", **info,
                  "enhance_version": ENHANCE_VERSION},
        "tesseract": reads,
        "embedded_text_2023": embedded,
        "seconds": round(time.time() - t0, 2),
    }
    (work_p / "ocr" / f"{stem}.json").write_text(json.dumps(record, ensure_ascii=False, indent=1))
    return {"page": record["page"], "blank": info["blank"], "s": record["seconds"]}


def page_range(spec: str | None, total: int) -> set[int]:
    if not spec:
        return set(range(1, total + 1))
    pages: set[int] = set()
    for part in spec.split(","):
        a, _, b = part.partition("-")
        pages.update(range(int(a), int(b or a) + 1))
    return pages


def embedded_layer(pdf: Path, cache: Path) -> list[str]:
    """The PDF's existing (2023) text layer, one string per page, via one ``pdftotext -layout`` run."""
    if not cache.exists():
        subprocess.run(["pdftotext", "-layout", "-enc", "UTF-8", str(pdf), str(cache)], check=True,
                       stderr=subprocess.DEVNULL)
    pages = cache.read_text(encoding="utf-8", errors="replace").split("\f")
    return ["\n".join(line.rstrip() for line in p.splitlines() if line.strip()) for p in pages]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--work", required=True, type=Path)
    ap.add_argument("--pdf", required=True, type=Path)
    ap.add_argument("--pages")
    ap.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 2) - 4))
    ap.add_argument("--force", action="store_true", help="redo pages that already have OCR output")
    args = ap.parse_args()

    for sub in ("pages", "ocr"):
        (args.work / sub).mkdir(parents=True, exist_ok=True)
    origs = sorted((args.work / "orig").glob("page-*.jpg"))
    embedded = embedded_layer(args.pdf, args.work / "embedded-2023.txt")
    wanted = page_range(args.pages, len(origs))
    todo = [p for p in origs if int(p.stem.split("-")[1]) in wanted
            and (args.force or not (args.work / "ocr" / f"{p.stem}.json").exists())]
    print(f"{len(todo)} pages to do with {args.jobs} workers", flush=True)
    t0, done, blanks = time.time(), 0, 0
    with ProcessPoolExecutor(max_workers=args.jobs) as pool:
        futures = {
            pool.submit(process_page, str(p), str(args.work), embedded[int(p.stem.split("-")[1]) - 1]): p
            for p in todo
        }
        for fut in as_completed(futures):
            try:
                r = fut.result()
            except Exception as exc:  # noqa: BLE001 - report the page and keep going
                print(f"FAIL {futures[fut].name}: {exc}", file=sys.stderr, flush=True)
                continue
            done += 1
            blanks += r["blank"]
            if done % 100 == 0 or done == len(todo):
                rate = done / (time.time() - t0)
                print(f"{done}/{len(todo)} pages  {rate:.1f}/s  blank={blanks}  "
                      f"eta={(len(todo) - done) / rate / 60:.1f} min", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
