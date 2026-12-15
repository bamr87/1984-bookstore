"""Barcode images: read the EAN-13 (the ISBN) off a photo of a book's back cover.

Needs the ``scan`` extra (``pip install '1984-bookstore[scan]'``: zxing-cpp and Pillow). A USB or
Bluetooth barcode scanner needs nothing: it types the digits, and ``bookstore scan`` reads them.

A photo is checked before it is read: at most 15 MB, at most 50 megapixels (a small file can unpack
into a huge image), and a format Pillow recognises from the bytes themselves, never from the name or
the type the sender claimed.
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

from ..core import isbn as isbnlib

MAX_IMAGE_BYTES = 15 * 1024 * 1024
MAX_PIXELS = 50_000_000
# The formats a phone or a scanner makes, as Pillow names them, with the extension a kept photo gets.
FORMATS = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "GIF": ".gif", "BMP": ".bmp", "TIFF": ".tif"}


class ScanDependencyError(RuntimeError):
    pass


def _modules() -> tuple[Any, Any]:
    try:
        import zxingcpp
        from PIL import Image, ImageOps
    except ImportError as exc:  # pragma: no cover - exercised only without the extra
        raise ScanDependencyError("reading barcode images needs the scan extra: pip install '1984-bookstore[scan]'") from exc
    return zxingcpp, (Image, ImageOps)


def _open(source: str | Path | bytes) -> Any:
    _, (Image, _ops) = _modules()
    if isinstance(source, bytes):
        if len(source) > MAX_IMAGE_BYTES:
            raise ValueError("image is larger than 15 MB")
        image = Image.open(io.BytesIO(source))
    else:
        image = Image.open(source)
    if image.width * image.height > MAX_PIXELS:
        raise ValueError("image is larger than 50 megapixels")
    return image


def image_format(source: str | Path | bytes) -> str:
    """The photo's format as its bytes say (``JPEG``, ``PNG`` ...), or ValueError for anything else."""
    found = _open(source).format
    if found not in FORMATS:
        raise ValueError(f"not a photo format this shop reads: {found or 'unknown'}")
    return found


def read_isbns(source: str | Path | bytes) -> list[str]:
    """Every ISBN barcode in an image (path or bytes), as ISBN-13, in reading order, without duplicates."""
    zxingcpp, (_image, ImageOps) = _modules()
    image = ImageOps.exif_transpose(_open(source)).convert("L")
    found: list[str] = []
    for result in zxingcpp.read_barcodes(image):
        isbn = isbnlib.from_barcode(result.text)
        if isbn and isbn not in found:
            found.append(isbn)
    return found
