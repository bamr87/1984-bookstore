# Architecture

> The modules, the data model, the API conventions and the design decisions behind 1984 Bookstore.

## Shape

One Python package and one SQLite database, with three interfaces over the same functions: the `bookstore` CLI (Typer), the JSON API (FastAPI, `/api/v1`), and a web app (plain DOM, no build step) served by the API. Domain modules take a `sqlite3.Connection` and return dicts. The interfaces only parse input and format output.

```
scan sources ──► intake.record ──► intake.process ──► enrich (providers → matcher)
 (scan/, transfer)      │                 │
                        ▼                 ▼
                     scans  ──accept──► catalog (books, authors, subjects, tags) ──► books_fts
                                          │
                                          ▼
                                     inventory (copies, sales) ──► events (audit trail)
                                          │
                     organize (locations, collections, shelving)   analytics (reports)
```

## Data model

| Table | Holds |
| --- | --- |
| `books` | One row per book: an edition when the ISBN is known (`isbn13` unique), else a work (`work_key` from the provider). Title, sort title, publisher, year, pages, language, binding, description, cover, `source`, `confidence`, `verified` |
| `authors`, `book_authors` | Authors in display form with a sort name, ordered per book |
| `subjects`, `book_subjects`; `tags` | Provider subjects; the shop's own tags |
| `collections`, `collection_books` | Hand-picked groups |
| `locations` | A shelf tree by path (`Fiction/British/A-F`), with parents created as needed |
| `copies` | Physical copies: `sku` (`<book id>-<n>`), condition, status (`in_stock` → `reserved` → `sold`, or `withdrawn`), location, cost and price in cents |
| `sales` | One row per sale with the price and the copy's cost at the time. A return sets `returned_at` |
| `events` | The audit trail: every catalog and stock change, with a JSON detail |
| `scans` | Intake: source, source reference (unique per source), the raw record, the parsed observation, status, candidates, confidence, note |
| `lookup_cache` | Provider answers by request, with their fetch time |
| `book_embeddings` | Each book's embedding (unit-length float32) with the model and a hash of the text it was made from (migration 3) |
| `book_editions` | The editions a book's inventory card points to, ranked, each with its score and evidence; `probable` for the best when it is clear, `confirmed` once a person picks one (migration 2) |
| `books_fts` | FTS5 index over title, subtitle, authors, publisher, subjects, tags, description and ISBN, rewritten per book by `catalog.reindex` |
| `book_texts`, `book_pages`, `book_chapters`, `page_embeddings` | Text from inside the books, scanned with ocrmd: each document, its pages (ocrmd's Markdown and a plain version), chapters, copyright-page facts and page embeddings; `book_pages_fts` is kept in step by triggers (migration 4, [book-text.md](book-text.md)) |
| `book_values.base_cents`, `book_values.total_cents` | The shop's base price on every book, and the base plus the estimated value; the total is a column SQLite computes (migration 8, [market-value.md](market-value.md#base-price-and-total)) |
| `scan_rematches`, `book_rarity`, `books.edition_count` | A language model's reading of a card in review and its verdict; each book's signs of rarity with its score and level; how many editions Open Library knows of its work (migration 7, [intake.md](intake.md#a-second-opinion-on-the-review-queue), [market-value.md](market-value.md#signs-of-rarity)) |
| `market_quotes`, `market_isbns`, `book_values` | The open market: every price a source gave for an ISBN (or a title search), as history; which ISBNs price which book and how each relates to it; and each book's estimated retail value with its basis, confidence and explanation (migration 5, [market-value.md](market-value.md)) |

The schema version is `PRAGMA user_version`. `db.MIGRATIONS` is append-only, and `connect()` applies any migration a database has not seen. Migration 6 only adds an index, `scans(book_id, source)`: every listed book counts its inventory cards, and without the index each count read every card scan (a page of 100 books went from about 230 ms to 3 ms).

## API conventions

These follow the fleet's backend standard (UPS-BE): resources are plural nouns under `/api/v1`, with actions as `POST …/<id>/<action>` (`/copies/{sku}/sell`). Bodies are JSON with snake_case keys, and ids are strings. Lists use cursor pagination, `?limit=&cursor=` → `{items, next_cursor}`. Every non-2xx response uses one error envelope, `{"error": {code, message, status, details, request_id, retry_after}}`. `/healthz`, `/readyz` and `/version` are the operational endpoints. `X-Request-Id` and `X-App-Version` are set on every response, and HTML responses also get a strict CSP. Money goes in as text (`"price": "3.50"`) and comes out as `*_cents` integers. The contract is [reference/openapi-v1.json](reference/openapi-v1.json), and a test fails when it is stale. Declared deviations are listed in [AGENTS.md](../AGENTS.md#standard-deviations).

SQLite has a single writer, so API requests hold a lock around their database work. Provider lookups happen inside that lock, which keeps the cache consistent. That is ample for one shop.

## Decisions

- **SQLite, not a server database.** A shop runs this on one machine. FTS5 gives ranked search with no extra service, and a backup is a copy of one file.
- **Scans are records, not events in passing.** Keeping what each scan saw makes every catalog entry traceable to its source and lets a bad match be re-examined.
- **Certainty is explicit.** `verified`, `confidence`, `source` and the review queue tell a person how far to trust each entry. Nothing the matcher was unsure about enters the catalog silently.
- **Offline first.** Everything except matching works without a network, and matching works from the cache. A scan that cannot be matched waits as `pending`.
