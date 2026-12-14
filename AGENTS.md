# 1984 Bookstore

> Back from the memory hole: scan, catalog, track, search, organize and analyze a bookstore's stock, with barcode and inventory-card intake, Open Library matching with a review queue, a web app and an API.

## What this repo is

1984 Bookstore is a Python package (`bookstore/`) with a CLI, a FastAPI app and a plain-DOM web UI, on one SQLite database. The brand (the name, the voice, the colours and the marks) is in [docs/brand.md](docs/brand.md). Part of the bamr87 fleet: the hub ([bamr87/bamr87](https://github.com/bamr87/bamr87)) holds the standards it is built to and tracks it as a submodule.

A change is done when `pytest` and `ruff check bookstore tests tools` pass, the committed OpenAPI document is regenerated if the API changed, and the nearest doc says what changed.

## Stack & commands

Python 3.12+ (developed on 3.14): FastAPI, Typer, httpx, rapidfuzz, pydantic, SQLite (FTS5); optional zxing-cpp + Pillow for barcode photos.

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
pytest                                   # whole suite, offline (~3 s)
pytest tests/test_matching_intake.py -k swapped
ruff check bookstore tests tools
python tools/gen_openapi.py              # regenerate docs/reference/openapi-v1.json
bookstore --db /tmp/try.db serve         # web app on :8040
```

## Layout

| Path | What lives there |
| --- | --- |
| `bookstore/isbn.py`, `text.py`, `money.py` | Pure helpers: ISBN arithmetic, title/name normalization and similarity, cents |
| `bookstore/db.py` | Connection, forward-only migrations (`MIGRATIONS`, `PRAGMA user_version`), transactions, the audit-trail writer |
| `bookstore/catalog.py`, `inventory.py`, `organize.py` | Books; copies and their lifecycle; locations, tags, collections, shelving |
| `bookstore/intake.py`, `rematch.py` | Scans: record → process (match) → accept / review / reject; a language model's second opinion on the review queue, accepted only when the matcher agrees |
| `bookstore/enrich/` | `providers.py` (Open Library, Google Books, cache, rate limit), `matcher.py` (scoring), `mirror.py` (the local Open Library built from its dumps) and `editions.py` (a card's evidence against a work's editions; enrichment) |
| `bookstore/scan/` | Barcode photos, inventory-card text, digitized cards (`cards.py`), Document AI JSON |
| `bookstore/ai.py`, `graph.py`, `mcp_server.py`, `covers.py` | Embeddings, search by meaning and Ask (Ollama); the Neo4j graph export and queries; the MCP server (`bookstore-mcp`); local covers |
| `bookstore/booktext.py` | Text from inside the books: ocrmd's exports and destination contract, chapters, the copyright page as edition evidence, search inside the books |
| `bookstore/market.py`, `rarity.py` | The open market: prices by ISBN (Better World Books through Open Library, eBay), kept as history, each book's estimated retail value, and its signs of rarity |
| `bookstore/search.py`, `analytics.py`, `transfer.py` | FTS5 search, reports, CSV in/out and the legacy importer |
| `bookstore/api.py`, `cli.py`, `web/static/` | The three interfaces |
| `tools/openlibrary/` | `fetch_dumps.sh`: Open Library's monthly data dumps, in parallel ranges |
| `tools/graph/` | `load_neo4j.sh`: bulk-load the graph CSVs into Neo4j in a container |
| `tools/digitize/` | Standalone pipeline that turns the scanned card PDF into enhanced images and validated JSON (OpenCV, tesseract, a vision LLM on Ollama); see its README |
| `tools/brand/` | `build.py`: draws the wordmark, the favicon and the social image from one geometry; edit it, never its output |
| `legacy/` | The 2023 scripts and data, kept as restored: do not edit |

## Conventions

- **Commits:** Conventional Commits (`feat fix docs refactor test chore perf ci`); branches `<type>/<slug>`; never push to `main`.
- **Schema changes** append a migration to `db.MIGRATIONS`; never edit a released one.
- **Money is integer cents** everywhere inside; text like `"3.50"` only at the edges (`money.parse`).
- **An ISBN is stored only when it is certain:** scanned, typed with a valid checksum, or from an edition lookup. Work-level matches never carry one (see docs/intake.md).
- **Every stock or catalog change writes an event** through `db.log_event`.
- **The web UI inserts API values as text** (`h()` in `app.js`), never as HTML, and runs under a CSP without inline script or style.
- **Tests never touch the network:** use the `FakeWeb` fixture in `tests/conftest.py`.
- **Dependencies float:** lower bounds only, no pins, no lockfile (fleet rule).
- **Names:** "1984 Bookstore" on screens and in prose (`bookstore.NAME`), `1984-bookstore` as the short name (`bookstore.SLUG`). The package, the commands, the `BOOKSTORE_*` variables and `bookstore.db` stay `bookstore`.
- **The brand's voice stays in the frame** (docs/brand.md): masthead, footer, empty, loading and not-found states. Controls, data, API errors and exports stay plain, and a themed line always follows a plain one.
- **Colours are tokens:** only the `--fleet-*` block at the top of `app.css` holds colour literals; `tests/test_brand.py` checks them and their WCAG AA contrast.
- **Markdown:** one paragraph per line.

## Standard deviations

- **UPS-OPS-30 / UPS-OPS-31 (Postgres, generated migrations):** SQLite with hand-written forward-only migrations. 1984 Bookstore is a single-shop, single-writer app whose search is SQLite FTS5; a server database would add an operator burden with no user benefit at this scale. Revisit if multi-store or concurrent-writer use arrives.
- **UPS-BE-03 (cursor pagination):** `/api/v1/search` pages by an opaque offset cursor because results are ranked by relevance or by a sort the caller picks, and can be grouped (a book listed once per author or section), so there is no single key to page by.
- **UPS-BE-02 (JSON only):** `/api/v1/exports/*.csv` returns CSV; it is a file for a spreadsheet.
- **UPS-FE-05 (mono stack):** `--fleet-font-mono` puts `"Courier New", Courier` ahead of `ui-monospace, SFMono-Regular, Menlo`, because the inventory cards were typed and the brand's records and asides are set like them. All are system fonts; no webfont is loaded.
