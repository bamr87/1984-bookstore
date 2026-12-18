# 1984 Bookstore

> Back from the memory hole: the catalog, inventory, sales and online store and library of a shop of used and rare books, with barcode and inventory-card intake, Open Library matching with a review queue, a till, and listings on Shopify and the book marketplaces.

## What this repo is

1984 Bookstore is a Django project (`src/bookstore`) on Postgres: a public store and library, a staff workbench and till, an admin back office, a JSON API, a CLI and an MCP server, over one database. The brand (the name, the voice, the colours and the marks) is in [docs/brand.md](docs/brand.md); the decision to build it this way is [docs/adr/0001](docs/adr/0001-django-postgres-and-commerce.md), and what is built and next is [docs/ROADMAP.md](docs/ROADMAP.md). Owned by BASH Consulting (`bash-365`); part of the bamr87 fleet, whose standards it is built to.

A change is done when `tools/test.sh` passes (ruff, the migration check, and the whole suite on Postgres), the committed OpenAPI document is regenerated if the API changed, and the nearest doc says what changed.

## Stack & commands

Python 3.12+ (developed on 3.14), Django 6.1, Django REST Framework with drf-spectacular, Postgres 18 with pgvector and pg_trgm, Redis and Celery, django-typer for the CLI, httpx, rapidfuzz; optional zxing-cpp + Pillow (barcode photos), neo4j (the graph), mcp (the MCP server).

```bash
python3 -m venv .venv && . .venv/bin/activate      # if your shell sets PYTHONPATH, unset it first
pip install -e '.[dev]'
tools/test.sh                            # ruff, makemigrations --check, pytest on a throwaway Postgres (Docker)
tools/test.sh -k orders                  # arguments go to pytest
DATABASE_URL=postgres://... tools/test.sh   # use a Postgres you have (it creates test_<name>)
bookstore makemigrations                 # after changing a model; never edit a released migration
python tools/gen_openapi.py              # regenerate docs/reference/openapi-v1.json
docker compose up --build                # the whole shop on this machine: http://127.0.0.1:8040
bookstore staff add you@example.com --role Owner
```

`bookstore` is Django's `manage.py`: the shop's commands (`bookstore scan`, `bookstore review list`, `bookstore orders show S-000001` ...) sit beside `migrate` and `createsuperuser`.

## Layout

| Path | What lives there |
| --- | --- |
| `src/bookstore/conf.py`, `settings.py`, `urls.py` | The typed settings (every variable read once; production refuses to start without its essentials), Django's settings built from them, the URL map |
| `src/bookstore/core/` | Pure helpers (`isbn`, `text`, `money`, `records`: Observation and Candidate), the audit trail (`audit.log_event`), the error envelope, request ids and security headers, JSON logs with redaction, the API helpers (`api.out`, `page`, `cursor`), health endpoints, the language-model client, brand tokens and the base template |
| `src/bookstore/accounts/` | Users by email, the four staff roles, hashed API keys, permissions |
| `src/bookstore/catalog/` | Books, authors, subjects, tags, collections, editions, embeddings; `services` (add, update, merge, reindex), `organize`, `search`, exports |
| `src/bookstore/inventory/` | Copies and locations; every status change locks the copy's row |
| `src/bookstore/sales/` | Orders for every channel, payments, refunds, shipments; the till at `/staff/till/` |
| `src/bookstore/storefront/` | The public store and library at `/`: book, author, subject and collection pages, search inside (snippets), the public Ask and its limits, the cart, Stripe checkout and its webhook, customer accounts (allauth), staff two-factor, the want list, emails |
| `src/bookstore/channels/` | Shopify, eBay, AbeBooks and Biblio: listings kept in step with the stock, their orders in, fulfilment out, feeds, webhooks |
| `src/bookstore/intake/`, `enrich/`, `scan/` | Scans and the review queue; metadata providers, the matcher, the Open Library mirror, editions, covers; barcode photos, inventory cards, Document AI |
| `src/bookstore/market/`, `library/` | Open-market prices, values and rarity; text from inside the books, search by meaning and Ask |
| `src/bookstore/analytics/`, `staff/`, `mcp/`, `graph.py` | Reports; the staff workbench; the MCP server (`bookstore-mcp`); the Neo4j graph |
| `src/bookstore/*/api.py` | Each app's part of `/api/v1` |
| `src/bookstore/*/management/commands/` | The CLI, one module per command or group |
| `tests/` | pytest on Postgres; providers faked with `FakeWeb` (httpx MockTransport) |
| `tools/test.sh`, `tools/ops/` | The check CI runs; deploy, backup and restore-drill scripts for the server |
| `tools/openlibrary/`, `tools/graph/`, `tools/digitize/`, `tools/brand/` | Open Library's dumps; the graph into Neo4j; the card-PDF digitizing pipeline; the brand's marks (edit `build.py`, never its output) |
| `legacy/` | The 2023 scripts and data, kept as restored: do not edit |

## Conventions

- **Commits:** Conventional Commits (`feat fix docs refactor test chore perf ci build`); branches `<type>/<slug>`; never push to `main`. release-please owns the version and the changelog's release sections.
- **Schema changes** are model changes plus a generated migration (`bookstore makemigrations`); never edit a released migration. Table names are the shop's (`books`, `copies`, `orders` ...), set with `db_table`.
- **Services return dicts and keep their names:** a domain function takes plain arguments and returns the dict shape the API, CLI and MCP server share. Views and commands only parse and format.
- **Stock moves through services:** `inventory.services` and `sales.services` lock the copy's row and write the audit trail; never update a copy's status or an order line directly. A copy can be on one active order line only (a database constraint), whatever the channel.
- **Money is integer cents** everywhere inside; text like `"3.50"` only at the edges (`core.money.parse`, `core.api.money`); amounts from providers are parsed exactly, never as floats.
- **An ISBN is stored only when it is certain:** scanned, typed with a valid checksum, or from an edition lookup. Work-level matches never carry one (see docs/intake.md).
- **Every stock, catalog or order change writes an event** through `core.audit.log_event`, inside the change's transaction; the API records who made it (`core.api.acting`).
- **The API's shape:** `/api/v1`, plural nouns, ids as strings, ISO-8601 UTC times with `Z`, `{items, next_cursor}` lists, one error envelope; domain errors subclass `core.errors.DomainError` ("no …" is a 404, anything else a 409 `<domain>.conflict`).
- **Pages insert values as text** (`h()` in the staff app, `textContent` elsewhere, Django's autoescaping in templates), never as HTML, under a CSP with nonces and no inline script or style.
- **Tests never touch the network:** fake providers with `FakeWeb` in `tests/conftest.py` or an httpx MockTransport. Fixtures for one area go in `tests/fixtures_<area>.py`.
- **Dependencies float:** lower bounds only, no pins, no lockfile (fleet rule).
- **Names:** "1984 Bookstore" on screens and in prose (`bookstore.NAME`), `1984-bookstore` as the short name (`bookstore.SLUG`). The package, the commands, the `BOOKSTORE_*` variables and the `bookstore` database stay `bookstore`.
- **The brand's voice stays in the frame** (docs/brand.md): masthead, footer, empty, loading and not-found states, receipts' footers. Controls, data, API errors and exports stay plain, and a themed line always follows a plain one.
- **Colours are tokens:** only `src/bookstore/core/static/brand/tokens.css` holds colour literals; `tests/test_brand.py` checks them and their WCAG AA contrast.
- **Markdown:** one paragraph per line.

## Standard deviations

- **UPS-BE-03 (cursor pagination):** `/api/v1/search` pages by an opaque offset cursor because results are ranked by relevance or by a sort the caller picks, and can be grouped (a book listed once per author or section), so there is no single key to page by.
- **UPS-BE-02 (JSON only):** `/api/v1/exports/*.csv` returns CSV; it is a file for a spreadsheet. The channel feeds (UIEE, tab-delimited) are files for the marketplaces.
- **UPS-FE-05 (mono stack):** `--fleet-font-mono` puts `"Courier New", Courier` ahead of `ui-monospace, SFMono-Regular, Menlo`, because the inventory cards were typed and the brand's records and asides are set like them. All are system fonts; no webfont is loaded.
- **The Open Library mirror is a SQLite file** (UPS-OPS-30 names Postgres for an app's data): it is a 29 GB read-only lookup table built from Open Library's dumps, not the shop's data, and SQLite reads it without a server.
