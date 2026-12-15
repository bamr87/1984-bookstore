# Architecture

> The apps, the data model, the API conventions and the design decisions behind 1984 Bookstore.

## Shape

One Django project (`src/bookstore`) on one Postgres database, with Redis for the cache, rate limits and the task queue. The same functions sit under every interface: the public store and library, the staff workbench and till, the admin back office, the JSON API (`/api/v1`), the `bookstore` CLI and the MCP server. Domain modules (`services.py` in each app) take plain arguments and return dicts; the interfaces only parse input and format output. The decision behind this shape is [ADR 0001](adr/0001-django-postgres-and-commerce.md).

```
scan sources ──► intake.record ──► intake.process ──► enrich (providers → matcher, the mirror)
 (scan/, CSV)          │                  │
                       ▼                  ▼
                    scans ──accept──► catalog (books, authors, subjects, tags, editions) ──► search vector
                                          │
                                          ▼
                     inventory (copies, locations) ◄── every status change locks the copy's row
                                          │
       till · web store · Shopify · eBay · AbeBooks · Biblio
                                          ▼
                       sales (orders, lines, payments, refunds, shipments) ──► audit trail (events)
                                          │
              market (prices, values, rarity) · library (text inside, embeddings, Ask) · analytics
```

## Apps

| App | Holds |
| --- | --- |
| `core` | The audit trail (`events`), the error envelope, request ids, security headers and CORS, JSON logging with redaction, the API helpers, health endpoints, the language-model client, pure helpers (ISBN, text, money, the Observation and Candidate records), brand tokens and the base template; the SQLite importer and `seed` |
| `accounts` | Users by email, the four staff roles (Owner, Manager, Clerk, Cataloguer) kept in step with their permissions after every migration, hashed API keys |
| `catalog` | Books, authors, subjects, tags, collections, editions, embeddings; the catalog service, organizing, search and browse, CSV exports |
| `inventory` | Copies and shelf locations; the copy lifecycle |
| `sales` | Orders from every channel, their lines, payments, refunds and shipments; the till |
| `intake`, `enrich`, `scan` | Scans and the review queue, the language model's second opinion; metadata providers, the matcher, the Open Library mirror, editions, covers; reading barcodes, cards and Document AI |
| `market`, `library` | Open-market prices, values and rarity; text from inside the books, embeddings, search by meaning, related books and Ask |
| `analytics`, `staff` | Reports; the staff workbench (one page on the API) |
| `mcp`, `graph.py` | The MCP server for AI assistants (read-only); the Neo4j graph of Open Library and the shop |

## Data model

| Table | Holds |
| --- | --- |
| `books` | One row per book: an edition when the ISBN is known (`isbn13` unique), else a work (`work_key`). Title, sort title, publisher, year, pages, language, binding, description, cover, `source`, `confidence`, `verified`, `edition_count`, and `search_vector` (a weighted `tsvector`: title, authors and ISBNs A, subtitle B, subjects, tags and publisher C, description D; English stemming and accent folding), rewritten by `catalog.services.reindex`; trigram indexes on titles and author names for typos |
| `authors`, `book_authors`; `subjects`, `book_subjects`; `tags` | Authors in display form with a sort name, ordered per book; provider subjects; the shop's own tags (the cards' shelf sections are tags). Names are unique ignoring case |
| `collections`, `collection_books` | Hand-picked groups; a collection can be public (shown in the store) |
| `book_editions` | The editions a book's inventory card points to, ranked with their evidence; `probable` for the clear best, `confirmed` once a person picks one |
| `book_embeddings`, `page_embeddings` | pgvector embeddings with their model and a hash of the text they were made from |
| `locations` | A shelf tree by path (`Fiction/British/A-F`) |
| `copies` | Physical copies: `sku` (`<book id>-<n>`), condition, status (`in_stock` → `reserved` → `sold`, or `withdrawn`), location, cost and price in cents, and what a buyer sees (condition notes, jacket, first edition, signed, weight); `hold_order` and `held_until` while an order holds it |
| `orders`, `order_lines` | One order per sale on any channel (`store`, `web`, `shopify`, `ebay`, `abebooks`, `biblio`), unique per channel and external id; its life (`open`, `placed`, `fulfilled`, `cancelled`) apart from its money (`unpaid`, `paid`, `partially_refunded`, `refunded`). A line per copy with its price, its cost at the time and its share of the tax; **a partial unique index lets a copy be on one active line only** |
| `payments`, `refunds`, `shipments`, `customers` | Money in and out, each with its method and the provider's reference (unique per method, so a webhook delivered twice records once); carriers and tracking; buyers by email |
| `events` | The audit trail: every catalog, stock and order change, with its JSON detail and who made it |
| `scans`, `scan_rematches` | Intake: source, reference (unique per source), what was seen, the candidates, status, resolution; a language model's reading of a card in review and its verdict |
| `lookup_cache` | Provider answers by request, with their fetch time |
| `book_texts`, `book_pages`, `book_chapters` | Text from inside the books (ocrmd): documents, pages with a generated full-text column, chapters, the copyright page's facts |
| `market_quotes`, `market_isbns`, `book_values`, `book_rarity` | Prices by ISBN and source as history; which ISBNs price which book; each book's estimated value, with the base price and their total as a generated column; signs of rarity |
| `users`, `api_keys` | People by email and their roles (Django's groups); machine keys, stored as hashes |

Table names are the shop's, set with `db_table`, so the analytics SQL, the graph export and the MCP server's schema read the same as before the move to Django. Migrations are generated (`bookstore makemigrations`) and forward-only. The Postgres extensions are `pg_trgm`, `unaccent` and `vector`.

## Concurrency

Every change to a copy's status takes its row lock (`select_for_update`) inside the change's transaction, and the database refuses a second active order line for a copy. Two channels selling the same book at the same moment end with one sale and one clear error; an order a marketplace already took for a copy that had gone is flagged for a person. Accepting a scan locks the scan; rebuilding values and rarity takes an advisory lock. Nothing holds a lock across a provider's network call.

## API conventions

These follow the fleet's backend standard (UPS-BE): resources are plural nouns under `/api/v1`, with actions as `POST …/<id>/<action>` (`/copies/{sku}/sell`, `/orders/{id}/complete`). Bodies are JSON with snake_case keys, and ids are strings. Lists use cursor pagination, `?limit=&cursor=` → `{items, next_cursor}`. Every non-2xx response uses one error envelope, `{"error": {code, message, status, details, request_id, retry_after}}`; a domain rule broken is a 409 `<domain>.conflict`, a missing thing a 404 `resource.not_found`, invalid input a 422 with per-field details. `/healthz`, `/readyz` (database, migrations, cache) and `/version` are the operational endpoints. `X-Request-Id` and `X-App-Version` are set on every response, and HTML responses get a nonce-based CSP. Money goes in as text (`"price": "3.50"`) and comes out as `*_cents` integers. The staff API needs a staff account (session) or an API key (`Authorization: Bearer bk_…` or `X-API-Key`), and each role's permissions narrow it. The contract is [reference/openapi-v1.json](reference/openapi-v1.json), served at `/api/v1/openapi.json` with docs at `/api/v1/docs` for staff; a test fails when the committed copy is stale. Declared deviations are listed in [AGENTS.md](../AGENTS.md#standard-deviations).

## Decisions

- **Postgres, with the domain kept.** The move from SQLite to Postgres (ADR 0001) kept every function's name and shape and every table's name, so the port changed the platform and not the shop's logic, and each old test was ported to keep its intent.
- **One order model for every channel.** The till, the web store and the marketplaces are channels of one `Order`; the rule that a copy is sold once is the database's, not each channel's.
- **Scans are records, not events in passing.** Keeping what each scan saw makes every catalog entry traceable to its source and lets a bad match be re-examined.
- **Certainty is explicit.** `verified`, `confidence`, `source` and the review queue tell a person how far to trust each entry. Nothing the matcher was unsure about enters the catalog silently, and an ISBN is stored only when it is certain.
- **Offline first.** Everything except matching and market prices works without a network, and matching works from the cache or the local mirror.
- **Production refuses to start half-configured.** Settings are read once; a missing secret key, host, address or database stops the process with its name, rather than running with a development default.
