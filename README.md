# 1984 Bookstore

> Back from the memory hole: scan, catalog, track, search, organize and analyze a bookstore's stock, with barcode and inventory-card intake, Open Library matching with a review queue, a web app and an API.

[![CI](https://github.com/bamr87/1984-bookstore/actions/workflows/ci.yml/badge.svg)](https://github.com/bamr87/1984-bookstore/actions/workflows/ci.yml) [![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

<picture><source media="(prefers-color-scheme: dark)" srcset="docs/brand/wordmark-dark.svg"><img alt="1984 Bookstore" src="docs/brand/wordmark-light.svg" width="440"></picture>

## Overview

In 1984 the shop's typed records stopped and its books went into storage. 1984 Bookstore brings them back onto the market: its 3,483 inventory cards, typed from 1978 to 1984, are read, matched and valued one by one. The name plays off Orwell's *Nineteen Eighty-Four*, where the Ministry of Truth sent its records down the memory hole; here the records survived and bring the books back. [docs/brand.md](docs/brand.md) has the name, the voice, the colours and the marks.

It runs a shop's stock of books from the counter to the report. Every book that comes in gets scanned, whether as a barcode, a photo, a typed ISBN, a spreadsheet row or a scanned inventory card. Each scan is matched against Open Library, and a certain match is catalogued straight away. An uncertain match waits in a review queue with its ranked candidates, and someone picks the right one. Once a book is catalogued, its physical copies are tracked with a SKU, condition, price, cost and shelf, from receipt to sale. Every movement is logged, and the stock can be searched, organized and analyzed.

It began in 2023 as three scripts in [it-journey](https://github.com/bamr87/it-journey) that turned photographed inventory cards (Google Document AI output) into a CSV of titles, authors and ISBNs. Those scripts and their data are kept in [`legacy/`](legacy/) with their original commit. Studying their output showed what a platform has to get right: cut-off titles, swapped title and author fields, and ISBNs guessed from the first search hit. [docs/legacy.md](docs/legacy.md) has the full account.

## Features

- **Scanning:** USB and Bluetooth barcode scanners (they type the ISBN), photos of back covers (EAN-13 via zxing-cpp), typed ISBN-10 and ISBN-13 (checksums verified), CSV spreadsheets with column mapping, and Google Document AI scans of inventory cards (price, quantity, binding and date read from the card).
- **Matching:** Open Library editions by ISBN, and works by title and author. Google Books is used when you supply a key. Every candidate is scored, and the scoring handles truncated titles, swapped fields, misread titles and noise. The matcher searches the author's other works when a title is misread, and it never takes an ISBN from a work-level match. Every provider answer is cached, requests are rate-limited, and there is an offline mode.
- **Review queue:** ranked candidates with the reason for each score. Accept a candidate, catalog the scan as scanned, retry with fresh answers, or reject it. A bulk accept above a score shows its plan before it applies.
- **Catalog:** books with authors, subjects, tags, covers, a verified flag and a source. Duplicate finding and merging.
- **Inventory tracking:** copies with printable SKUs, conditions, prices, costs and shelf locations. Copies can be received, moved, repriced, reserved, sold, returned or withdrawn, and every change is recorded in an audit trail.
- **Search:** full text on SQLite FTS5 with `author:` `subject:` `tag:` `isbn:` `in:` `year:` `status:` `value:` filters, and fuzzy matching for typos.
- **Browse:** the whole catalog as a grid of covers or a sortable list. Filter it by words and by facets that count within the filters already chosen: shelf section, binding, market value, decade, subject, author, publisher, collection, cover, and whether the market priced it. Sort it by title, author, year, publisher, market value or date added. Group it by first letter, author, shelf section, publisher, decade, binding or value band, and jump to any group. A book with two authors or sections is listed under each. The address keeps the whole state, so Back, reload and a shared link all return to the same list. The API is `GET /api/v1/search` (`sort`, `order`, `group` and the filters) and `GET /api/v1/browse` for the facets. The CLI takes `bookstore search --sort year --desc --group decade`.
- **Inside the books:** pages scanned with [ocrmd](https://github.com/bamr87/ocrmd), which cross-checks local OCR against a vision model, attach to their books. You get chapters, the copyright page's printed ISBN, edition and printing (evidence for the edition), search inside the books by words or meaning, passages in Ask, and MCP tools. ocrmd's Send button files a single page.
- **Market value:** prices for every ISBN in the catalog from Better World Books (through Open Library; no key) and, with a key, eBay listings, kept as history. Each book gets an estimated retail value for a used copy, with its basis (its edition, other editions of the work, a title search, or similar books), a confidence and a one-line explanation. Values appear on book pages, in search (`value:20-`), in Insights, in the CSV export and through MCP. Every book also carries the shop's base price ($19.84 by default, `BOOKSTORE_BASE_PRICE`), and its total, the base plus the value, is shown and summed everywhere a value is.
- **Rarity:** each book's signs of being rare, scored and explained: no copy on offer, a seller's asking price where nobody offers one, a high used value, few editions of the work, an old printing, a dear card price. They show on book pages, in Browse and search (`rarity:rare`), in Insights and in `bookstore market rare`. They are signs, not an appraisal.
- **The cards' dates:** a carded book was in print when the shop received it, by 1984 at the latest, so matching, edition ranking and pricing only consider what was printed by then. `bookstore review rematch` puts the cards in review to a second, local language model, and accepts a match only when the model and the matcher agree. The cards left after that go out as a sheet (`bookstore review sheet`) to a stronger reviewer, such as Claude, whose verdicts are applied on the same terms (`bookstore review verdicts`).
- **Organizing:** a shelf tree (`Fiction/British/A-F`), tags, collections, and shelving suggestions from each book's subjects (plan first, then apply).
- **Analysis:** stock value at retail and cost, sales and margin by period, breakdowns by subject, author, location, condition, decade, binding, publisher or source, shelf age, slow movers, top sellers, sell-through, and catalog-quality gaps.
- **Interfaces:** a CLI for everything, a web app (Search, Browse, Ask, Scan, Review, Stock, Insights) and a JSON API at `/api/v1` with an [OpenAPI document](docs/reference/openapi-v1.json). Exports to CSV.

## Quick start

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[scan]'               # drop [scan] if you won't read barcode photos
bookstore add 9780141439808 --receive 2 --price 4.50 --location Fiction/British
bookstore search austen
bookstore serve                        # http://127.0.0.1:8040
```

Bring in the 2023 data and work through it:

```bash
bookstore import legacy                # 3,508 cards recorded as scans
bookstore process --limit 100          # match them (Open Library, about 1 request a second)
bookstore review list                  # what needs a person
bookstore review bulk --min 0.75       # preview accepting every best match at or above 0.75 …
bookstore review bulk --min 0.75 --apply
```

The digitized inventory cards, matched and enriched against a local copy of Open Library ([docs/openlibrary-mirror.md](docs/openlibrary-mirror.md)):

```bash
tools/openlibrary/fetch_dumps.sh /data/ol/dumps                    # Open Library's dumps, about 17 GB
bookstore mirror build /data/ol/dumps --out /data/ol/openlibrary.sqlite
export BOOKSTORE_OPENLIBRARY_MIRROR=/data/ol/openlibrary.sqlite BOOKSTORE_CARD_IMAGES=book-inventory-digitized
bookstore import cards book-inventory-digitized --process          # tools/digitize output
bookstore enrich --cards-only                                      # descriptions, subjects, covers, probable editions
bookstore covers fetch book-inventory-digitized/covers             # front covers, served locally
BOOKSTORE_OLLAMA_URL=http://127.0.0.1:11434 bookstore embed          # search by meaning, related books, Ask
bookstore serve                                                    # Browse, Ask, and each book's card and editions
```

The graph and the MCP server for AI assistants are in [docs/ai-and-graph.md](docs/ai-and-graph.md).

At the counter, `bookstore scan --receive 1 --price 3.50` reads ISBNs from a barcode scanner until an empty line. Use `bookstore scan photo.jpg` to read barcode photos, `bookstore import docai cards/` to read a folder of Document AI JSON, and `bookstore import csv stock.csv --map "Book Name=title"` to import a spreadsheet. The container runs with `docker compose up --build`.

In the container, the database is always `/data/bookstore.db` in the `bookstore-data` volume, whatever `.env` says. To serve an existing catalog, copy it in before the first start:

```bash
docker compose run --rm --no-deps --user root -v "$PWD/bookstore.db:/seed.db:ro" app sh -c 'cp /seed.db /data/bookstore.db && chown bookstore /data/bookstore.db'
docker compose up -d
```

Folders on this machine, such as the card images, the covers, or an Ollama on the host (`http://host.docker.internal:11434`), go in a `compose.override.yml` beside `compose.yml`. Compose reads that file automatically, and git ignores it.

## Documentation

The full index is [docs/README.md](docs/README.md). Start with these:

- [docs/intake.md](docs/intake.md): how scans are matched, scored and reviewed.
- [docs/architecture.md](docs/architecture.md): the modules, the data model and the API conventions.
- [docs/legacy.md](docs/legacy.md): where this came from and what the 2023 data taught.
- [docs/openlibrary-mirror.md](docs/openlibrary-mirror.md): the local Open Library, and how a card picks its edition.
- [docs/ai-and-graph.md](docs/ai-and-graph.md): the Neo4j graph, embeddings, the MCP server, Ask and covers.
- [docs/book-text.md](docs/book-text.md): text from inside the books, scanned with ocrmd: chapters, the copyright page, search inside.
- [docs/market-value.md](docs/market-value.md): open-market prices and each book's estimated retail value.
- [docs/reference/openapi-v1.json](docs/reference/openapi-v1.json): the API contract (also served at `/api/docs`).

There is no local roadmap yet: work is tracked on the [Fleet project](https://github.com/users/bamr87/projects/14) and in this repo's issues. Security reports go through [SECURITY.md](SECURITY.md).

## Project structure

| Path | What lives there |
| --- | --- |
| `bookstore/` | The package: `isbn`, `text`, `db`, `catalog`, `inventory`, `organize`, `search`, `analytics`, `intake`, `enrich/` (providers, matcher, the Open Library mirror, editions), `ai` (embeddings, Ask), `graph` (Neo4j), `mcp_server`, `covers`, `scan/` (barcode, cards, digitized cards, Document AI), `transfer` (CSV), `api`, `cli`, `web/static/` |
| `tests/` | pytest suite; providers are faked with httpx's MockTransport, so it runs offline |
| `legacy/` | The 2023 scripts and their output, as restored from it-journey |
| `docs/` | Documentation and `reference/openapi-v1.json` |
| `tools/` | `gen_openapi.py` (regenerates the committed OpenAPI document); `digitize/` (the card PDF to images and JSON, see [its README](tools/digitize/README.md)); `openlibrary/fetch_dumps.sh` (Open Library's data dumps); `graph/load_neo4j.sh` (the graph into Neo4j) |

## Development

```bash
pip install -e '.[dev]'
pytest                                 # the whole suite, offline
ruff check bookstore tests tools
python tools/gen_openapi.py            # after changing the API; a test fails while it is stale
```

[AGENTS.md](AGENTS.md) is the guide for contributors and coding agents.

## Contributing

Issues and pull requests are welcome. This repo has no `CONTRIBUTING.md` of its own, so the hub's [contributing guide](https://github.com/bamr87/bamr87/blob/main/CONTRIBUTING.md) applies. See [AGENTS.md](AGENTS.md) for the conventions.

## Changelog

See [CHANGELOG.md](CHANGELOG.md).

## License

MIT, see [LICENSE](LICENSE).

---

<!-- bamr87-portfolio-footer -->
Part of the [bamr87 portfolio](https://github.com/bamr87) — browse every project on [Amr's GitHub profile](https://github.com/bamr87).
