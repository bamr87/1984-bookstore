# 1984 Bookstore

> Back from the memory hole: the catalog, inventory, sales and online store and library of a shop of used and rare books, with barcode and inventory-card intake, Open Library matching with a review queue, a till, and listings on Shopify and the book marketplaces.

[![CI](https://github.com/bash-365/1984-bookstore/actions/workflows/ci.yml/badge.svg)](https://github.com/bash-365/1984-bookstore/actions/workflows/ci.yml) [![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

<picture><source media="(prefers-color-scheme: dark)" srcset="docs/brand/wordmark-dark.svg"><img alt="1984 Bookstore" src="docs/brand/wordmark-light.svg" width="440"></picture>

## Overview

In 1984 the shop's typed records stopped and its books went into storage. 1984 Bookstore brings them back onto the market: its 3,483 inventory cards, typed from 1978 to 1984, are read, matched and valued one by one, and the books are sold in the shop, on the web and on the marketplaces where used and rare books sell. The name plays off Orwell's *Nineteen Eighty-Four*, where the Ministry of Truth sent its records down the memory hole; here the records survived and bring the books back. [docs/brand.md](docs/brand.md) has the name, the voice, the colours and the marks.

It runs a shop of books from the counter to the report. Every book that comes in is scanned (a barcode, a photo, a typed ISBN, a spreadsheet row, a scanned inventory card) and matched against Open Library; a certain match is catalogued at once, an uncertain one waits for a person with its ranked candidates. Each physical copy is tracked with a SKU, a condition, a price, a cost and a shelf. Customers browse and search the whole catalog as a public library, read about every book and search inside the ones that were scanned, ask questions of the collection, and buy copies online. The same copies are rung up at the till and listed on Shopify, eBay, AbeBooks and Biblio, and a copy that sells anywhere is withdrawn everywhere. Every movement is in the audit trail, and the stock and the sales can be searched, organized and analyzed.

It began in 2023 as three scripts in [it-journey](https://github.com/bamr87/it-journey) that turned photographed inventory cards into a CSV; those scripts and their data are kept in [`legacy/`](legacy/) ([docs/legacy.md](docs/legacy.md)). In 2026 it became a single-shop catalog tool, and then, on Django and Postgres, the shop's production system ([docs/adr/0001](docs/adr/0001-django-postgres-and-commerce.md)).

## Features

- **The store and library:** a public page for every book (cover, description, authors, subjects, editions, the inventory card it came from), browse and search with facets, author, subject and collection pages, search inside the scanned books (snippets only), and Ask, which answers from the collection and cites the books it used (rate-limited, with a monthly cost cap). Copies for sale show their condition, notes and price; a book with none in stock takes a want-list signup.
- **Checkout:** a cart, Stripe's hosted checkout (no card data on the shop's server) with Stripe Tax and the shop's shipping rates, order emails, customer accounts with their orders.
- **The till:** scan a SKU or ISBN, discount, take cash (with change), a card on the shop's terminal, a check or store credit, print an 80 mm receipt; returns and refunds for managers.
- **Sales channels:** listings on Shopify, eBay and AbeBooks kept in step with the stock, a Biblio feed (and UIEE and tab-delimited feeds for any other marketplace), their orders imported, and fulfilment and tracking sent back. One order model for every channel, with a database rule that a copy is sold once.
- **Intake:** USB and Bluetooth barcode scanners, photos of back covers, typed ISBNs, CSV spreadsheets, Document AI card scans and the digitized inventory cards.
- **Matching and review:** Open Library editions by ISBN and works by title and author (Google Books with a key), scored with the reasons, tolerant of truncated, swapped and misread titles; a review queue with bulk accept, a local language model's second opinion, and review sheets for a stronger reviewer. A local Open Library mirror answers without the network.
- **Inventory:** copies with printable SKUs, conditions, jacket, first edition and signed flags, weights, prices, costs and shelves, received, moved, repriced, reserved, sold, returned or withdrawn, every change in the audit trail with who made it.
- **The market:** prices for every ISBN from Better World Books and eBay, kept as history; each book's estimated retail value with its basis and confidence, the shop's base price, and signs of rarity.
- **Inside the books:** pages scanned with [ocrmd](https://github.com/bamr87/ocrmd) attach to their books: chapters, the copyright page as edition evidence, search by words or meaning.
- **Analysis:** stock value, sales and margin by period and channel, breakdowns, shelf age, slow movers, top sellers, sell-through, catalog gaps.
- **Interfaces:** the store, the staff workbench (Search, Browse, Ask, Scan, Review, Stock, Insights, the till), an admin back office, a JSON API at `/api/v1` with an [OpenAPI document](docs/reference/openapi-v1.json), a CLI for everything, and an MCP server for AI assistants.

## Quick start

The whole shop on this machine, with its own Postgres and Redis:

```bash
docker compose up --build                                  # http://127.0.0.1:8040
docker compose exec app bookstore staff add you@example.com --role Owner
docker compose exec app bookstore seed                     # a small fictional catalog to try it with
```

For development:

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
tools/test.sh                                              # ruff, the migration check, the suite on a throwaway Postgres
export DATABASE_URL=postgres://bookstore:bookstore@127.0.0.1:5432/bookstore
bookstore migrate && bookstore staff add you@example.com --role Owner
bookstore serve                                            # http://127.0.0.1:8040
```

At the counter, `bookstore scan --receive 1 --price 3.50` reads ISBNs from a barcode scanner until an empty line; `bookstore import cards book-inventory-digitized --process` brings in the digitized cards, and `bookstore review list` shows what needs a person. An existing 1984 Bookstore SQLite database moves over with `bookstore import_sqlite bookstore.db` ([docs/migrating-from-sqlite.md](docs/migrating-from-sqlite.md)).

## Documentation

The full index is [docs/README.md](docs/README.md). Start with these:

- [docs/architecture.md](docs/architecture.md): the apps, the data model, the API conventions and the design decisions.
- [docs/orders-and-till.md](docs/orders-and-till.md): the order every sale is, its steps, the money, the till and who can do what.
- [docs/sales-channels.md](docs/sales-channels.md): Shopify, eBay, AbeBooks and Biblio: what each needs and what happens when a copy sells.
- [docs/storefront.md](docs/storefront.md): the public store and library, checkout with Stripe, accounts, Ask's limits.
- [docs/operations.md](docs/operations.md): running it in production: deploys, backups, the restore drill, rollback, monitoring.
- [docs/intake.md](docs/intake.md): how scans are matched, scored and reviewed.
- [docs/market-value.md](docs/market-value.md), [docs/book-text.md](docs/book-text.md), [docs/ai-and-graph.md](docs/ai-and-graph.md), [docs/openlibrary-mirror.md](docs/openlibrary-mirror.md): the market, the text inside the books, AI and the graph, the local Open Library.
- [docs/ROADMAP.md](docs/ROADMAP.md): what is built, what is next, and what is the maintainer's to do.

Security reports go through [SECURITY.md](SECURITY.md); releases are described in [RELEASING.md](RELEASING.md).

## Project structure

| Path | What lives there |
| --- | --- |
| `src/bookstore/` | The Django project: `core`, `accounts`, `catalog`, `inventory`, `sales`, `storefront`, `channels`, `intake`, `enrich`, `scan`, `market`, `library`, `analytics`, `staff`, `mcp` |
| `tests/` | pytest on Postgres; providers faked, so it runs offline |
| `docs/` | Documentation, the decision records and `reference/openapi-v1.json` |
| `tools/` | `test.sh` (the check CI runs), `ops/` (deploy, backup, restore drill), `gen_openapi.py`, `digitize/`, `openlibrary/`, `graph/`, `brand/` |
| `legacy/` | The 2023 scripts and their output, as restored from it-journey |

## Development

[AGENTS.md](AGENTS.md) is the guide for contributors and coding agents: the commands, the layout and the conventions. Issues and pull requests are welcome; the fleet's [contributing guide](https://github.com/bamr87/bamr87/blob/main/CONTRIBUTING.md) applies.

## Changelog

See [CHANGELOG.md](CHANGELOG.md).

## License

MIT, see [LICENSE](LICENSE).

---

<!-- bamr87-portfolio-footer -->
Built by [BASH Consulting](https://bash-365.com); part of the [bamr87 portfolio](https://github.com/bamr87).
