"""Write the API's OpenAPI document to docs/reference/openapi-v1.json (UPS-BE-31), from drf-spectacular.

    python tools/gen_openapi.py            # regenerate
    python tools/gen_openapi.py --check    # exit 1 if the committed file is stale (the tests run this)
    python tools/gen_openapi.py --verbose  # also print drf-spectacular's warnings about views it cannot describe

The document is the one ``/api/v1/openapi.json`` serves, written with sorted keys so a change to the API
shows as a readable diff.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGET = ROOT / "docs" / "reference" / "openapi-v1.json"


def render(*, verbose: bool = False) -> str:
    sys.path.insert(0, str(ROOT / "src"))
    os.environ["DJANGO_SETTINGS_MODULE"] = "bookstore.settings"   # the shop's own, whatever a test runner set
    os.environ.setdefault("APP_ENV", "test")   # the document needs no database, and no checkout's .env
    import django

    django.setup()
    from drf_spectacular.drainage import GENERATOR_STATS
    from drf_spectacular.generators import SchemaGenerator

    with contextlib.nullcontext() if verbose else GENERATOR_STATS.silence():
        schema = SchemaGenerator().get_schema(request=None, public=True)
    return json.dumps(schema, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def main() -> int:
    text = render(verbose="--verbose" in sys.argv)
    if "--check" in sys.argv:
        if not TARGET.exists() or TARGET.read_text(encoding="utf-8") != text:
            print(f"{TARGET.relative_to(ROOT)} is stale: run python tools/gen_openapi.py", file=sys.stderr)
            return 1
        return 0
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    TARGET.write_text(text, encoding="utf-8")
    print(f"wrote {TARGET.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
