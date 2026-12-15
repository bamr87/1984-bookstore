# Changelog

> What changed in each release of 1984 Bookstore.

## Unreleased

### Changed

- **1984 Bookstore runs on Django 6.1 and Postgres 18** ([ADR 0001](docs/adr/0001-django-postgres-and-commerce.md)): every table is a model under its old name with generated migrations; search is a weighted Postgres full-text vector with stemming, accent folding and trigram typo matching; embeddings are pgvector; the package is `src/bookstore`. Every service keeps its functions and shapes, and the API keeps its paths and responses.
- **The API needs a staff account or an API key.** Staff sign in by email with one of four roles (Owner, Manager, Clerk, Cataloguer); machines use `bookstore apikey issue` keys in `Authorization: Bearer` or `X-API-Key`. Local tools that called the API anonymously (ocrmd's Send, the MCP wrapper) need a key.
- **A sale is an order.** `bookstore sell` and `POST /copies/{sku}/sell` record an order of one line with its payment; a return refunds it. A copy can be on one active order line only, enforced by the database.
- The CLI is Django's (`bookstore` is `manage.py`): the shop's commands keep their names and options; `--db` and the global `--offline` are gone (the database is `DATABASE_URL`; `--offline` is on each command that looks things up).
- Settings are read once into a typed object; production (`APP_ENV=production`) refuses to start without `BOOKSTORE_SECRET_KEY`, `BOOKSTORE_ALLOWED_HOSTS`, `BOOKSTORE_SITE_URL` and `DATABASE_URL`. `BOOKSTORE_DB` is gone.

### Added

- `bookstore import_sqlite PATH`: an existing shop's SQLite database (schema 8) into Postgres with its ids, verified table by table ([docs/migrating-from-sqlite.md](docs/migrating-from-sqlite.md)); `bookstore seed`: a small fictional shop to try it with.
- Copies carry what a buyer and the marketplaces need: condition notes, jacket condition, first edition, signed, weight.
- `bookstore staff` and `bookstore apikey`; an admin back office at `/admin/`; the audit trail records who made each change.
- The container runs the web app (gunicorn), the task worker and the schedule (Celery on Redis); `compose.yml` runs the whole shop with its own Postgres and Redis; `tools/test.sh` runs the checks on a throwaway Postgres; CodeQL.

### Added (before the move to Django)

- `tools/digitize/`: the scanned inventory-card PDF to one enhanced image and one validated JSON record per page, with tesseract and a small vision LLM (`qwen3-vl:8b-instruct` on Ollama), checked against the OCR and the cards' own arithmetic; the JSON imports with `bookstore import docai`.
- A local Open Library mirror: `tools/openlibrary/fetch_dumps.sh` downloads the monthly data dumps; `bookstore mirror build | info | search | isbn` builds and queries them; with `BOOKSTORE_OPENLIBRARY_MIRROR` set, matching answers from the mirror with no network.
- `bookstore import cards`: the digitized inventory cards, every field kept.
- `bookstore enrich`: descriptions, subjects, covers and first years from the mirror; each card's evidence (publisher, binding, date received, catalog code) ranks the work's editions into `book_editions` (migration 2), with a probable ISBN that becomes the book's only when a person confirms it.
- API: `GET /api/v1/books/{id}` includes `editions` and `cards`; `POST /api/v1/books/{id}/editions/{edition}/confirm`; `GET /api/v1/scans/{id}/image` (with `BOOKSTORE_CARD_IMAGES`); `GET /api/v1/browse` facets. A search by ISBN also finds a book's ranked editions.
- Web: book pages with the cover, description, subjects, the inventory card's image and history, and the editions it points to.
- AI on a local Ollama (`BOOKSTORE_OLLAMA_URL`): `bookstore embed` (migration 3, `book_embeddings`), search by meaning (`GET /api/v1/search/semantic`), related books (`GET /api/v1/books/{id}/related`) and Ask (`POST /api/v1/ask`, `bookstore ask`), which answers from the catalog and cites only books it was given. Web: a Match: meaning search, an Ask view, and related books on each book page.
- Matching reads inventory cards better: a title that runs on past the work's ("ART BEFORE COLUMBUS Art of Anct. Mexico"), or stops short of it, matches by its start; a typist's abbreviations and ordinals are spelled out ("17th", "Anc.", "U.S."); initials match the names they stand for ("Heizer, R.F."), and initials that disagree count against.
- The graph: `bookstore graph export | schema | sync-shop | embed` and `tools/graph/load_neo4j.sh` put Open Library and the shop into Neo4j (authors, works, editions, publishers, subjects, series, shop books, cards, sections), with full-text and vector indexes.
- `bookstore-mcp`: an MCP server with read-only tools over the mirror, the graph and the shop (search, ISBNs, editions, related works, semantic search, read-only Cypher, the shop's books and cards, Ask). Extras: `bookstore[graph]`, `bookstore[mcp]`.
- `bookstore covers fetch`: every catalogued book's front cover from Open Library, served locally at `/covers/` with `BOOKSTORE_COVERS`.
- Text from inside the books, scanned with ocrmd (migration 4: `book_texts`, `book_pages` with an FTS5 index, `book_chapters`, `page_embeddings`). It comes in through `bookstore text import` (ocrmd's JSON or JSONL export; `--doc` with `BOOKSTORE_OCRMD_ROOT`; `--create` makes the book through intake), `POST /api/v1/books/{id}/text`, or ocrmd's Send button, as a destination at `GET`/`POST /api/v1/integrations/ocrmd`. It gives:
  - chapters, and a book page panel with a page reader;
  - search inside the books by words or meaning (`GET /api/v1/search/inside`, `bookstore text search`);
  - page embeddings (`bookstore embed`) and Ask with passages;
  - MCP tools `search_inside_books`, `book_contents` and `read_book_pages`;
  - `Chapter` nodes in the graph;
  - the copyright page's facts: printed ISBNs, copyright years, edition, printing, LCCN.
- Market value (migration 5: `market_quotes`, `market_isbns`, `book_values`). `bookstore market collect` asks Better World Books (through Open Library's price lookup; no key) and, with a key pair, eBay's Browse API about every ISBN the catalog can be priced by: the book's own or probable edition, its other ranked editions, or other editions of its work from the mirror. Every answer is kept as history. Each book gets an estimated retail value for a used copy, from used prices only (the median for its own edition, else the cheapest other edition of the work), with a basis, a confidence and an explanation. A book with no used price gets the median of similar books, at low confidence; a market price is kept and shown but never sets a value. It shows up in:
  - the book page (a Market value section, "Check prices now", and the estimate as the suggested price when receiving);
  - search (`value:` filter and a value on results) and Insights (totals, "Worth most", a market-value column per breakdown);
  - the API (`GET`/`POST /api/v1/books/{id}/market`, `GET /api/v1/market`), the CSV export, `report summary` and `report by`;
  - the MCP tools `book_market_value` and `market_summary`, and the graph's `ShopBook` nodes.
- An ISBN printed in the copy, with digits both of ocrmd's readings agreed on, and a publisher named on its copyright page now count as edition evidence. Either can make an edition probable, and a person still confirms it.
- Browse lists the whole catalog. It shows a grid of covers or a list with sortable columns. You can filter by words and by facets counted within the filters (shelf section, binding, market value, decade, subject, author, publisher, collection, cover, priced). You can sort by title, author, year, publisher, market value or date added, and group by first letter, author, shelf section, publisher, decade, binding or value band, with a jump to any group. Pages load as you scroll. The whole state is in the address, and coming back from a book returns to the same place.
  - `GET /api/v1/search` takes `sort`, `order` and `group`, and the filters `publisher`, `binding`, `year_from`, `year_to`, `value_from`, `value_to` (cents), `cover` and `priced`. Its items carry `binding` and `tags`. A grouped page carries `group` and `group_label` on each item, and the first page carries `groups` with their counts. `books` counts distinct books, and `total` counts listings (a book is listed once per author or section).
  - `GET /api/v1/browse` takes the same filters and counts its facets among the books they leave. It adds `bindings`, `values` (market-value bands) and `show` (in stock, with a cover, priced).
  - `bookstore search` lists every book with no words, and takes `--sort`, `--desc/--asc` and `--group`.
- Migration 6: an index on `scans(book_id, source)`. A page of 100 search results took about 230 ms, almost all of it counting each book's inventory cards; it now takes about 3 ms.
- The cards' dates narrow the search. A carded book was in print when the shop received it: by its first receipt between 1978 and 1984, else by 1984 (`Observation.published_by`, `models.CARD_YEARS`).
  - Matching: a work first published later is a later record of it and costs ×0.6, so an earlier record wins.
  - Edition ranking: only the editions printed by then are ranked, unless the copy prints the ISBN.
  - Records: `bookstore enrich` moves a book off a later record onto the earlier one its card's editions sit under. It corrects the first year, or clears it when no earlier edition exists. On the catalog this moved 92 books and corrected 274 years.
  - Pricing: other editions are taken from those printed by then, the latest first.
- `bookstore review rematch`: a second opinion on the review queue from a local language model (`--model`, default `qwen2.5:14b`). The model reads each card, its reading is searched once under each author it names, and it picks a candidate or none. A scan is accepted only when the model is confident, the matcher scores its pick at least `auto_accept` against the reading and `review_floor` against the card as typed, and the work was in print by the card's date. The rest stay in review with the model's pick first. Every verdict is kept in `scan_rematches` (migration 7). On the 486 cards in review it accepted 142; a hand check of 45 of them found all 45 right. It suggested a match for 294 and found nothing for 50.
- `bookstore market collect --deeper`: a book no used copy was found for gets up to eight more ISBNs from all of Open Library's records of its work. On the catalog it asked about 2,805 more ISBNs for 546 books. Together with the re-ranked editions, it priced 258 books that had only the similar-books estimate before.
- A book with no used price is valued like the priced books closest to it: the median of the narrowest group of at least 20 sharing its binding, its card's list-price band and its kind of press (university, college or museum, or not). Before, it was the median for its binding. A book with no binding recorded is compared across bindings. On the catalog the estimates run from $6.11 to $12.75, instead of one figure per binding.
- Rarity (`rarity.py`, `book_rarity`, `books.edition_count`, migration 7). Each book's signs of being rare are scored, with a reason for each: no copy on offer, a seller's asking price where nobody offers one, a high used value, few editions of the work, an old printing, a dear card price. A book reads rare at 60 and scarce at 35; on the catalog, 3 read rare and 115 scarce. Rarity shows in:
  - book pages, and pills on search results and Browse tiles;
  - Browse (a filter, a sort and a grouping) and the `rarity:rare` and `rarity:scarce` search prefixes;
  - Insights ("Possibly rare") and `bookstore market rare`;
  - the API (`rarity` on books, on `/books/{id}/market` and in `/market`), the CSV export, the MCP tools and the graph's `ShopBook` nodes.
- A base price on every book (migration 8: `book_values.base_cents`, and `total_cents`, which SQLite computes). The shop's base price is $19.84 unless `BOOKSTORE_BASE_PRICE` says otherwise. The total, the base plus the estimated value, is shown and summed everywhere a value is: tiles and search results, Browse's list, the book page (also the suggested price when receiving), Insights, `report summary`, `report by`, `market summary`, `market show`, `search`, the CSV export (`base_price`, `total`), the API, the MCP tools and the graph. On the catalog: $31,848.31 of estimated value + $67,059.20 of base prices = $98,907.51 for 3,380 books.
- `bookstore review reopen`: send accepted cards back to review, detached from their books, for a wrong match or volumes merged into one book. A book left with nothing on it is removed. A reviewer's verdict can make one volume of a set a book of its own (`"separate": true` and the volume's `"title"`), and `intake.accept` takes the same.
- An outside reviewer for the hardest cards. `bookstore review sheet` writes the cards in review with their candidates and the local model's verdict. `bookstore review verdicts FILE --reviewer NAME --apply` applies the answers on the matcher's terms: a match is accepted at high or medium confidence when the work exists and was in print by the card's date. On the 342 cards left after the local model, Claude Opus 5.5 matched 312 and 303 were accepted. After the audit, the 129 cards it flagged were reopened and Opus accepted 122 of them again, 27 as volumes of their own. 46 cards remain in review.
- `Mirror.first_year`: a work's first year read past Open Library's junk dates. A year before the first author's twelfth birthday is an error, and, with no birth year known, so is a lone year more than a century early. `bookstore enrich` corrects a first year copied from the record: 66 on the catalog, among them *Middlemarch* 1800 → 1871 and *Catch-22* 1904 → 1961.
- An audit of every accepted card by Claude Sonnet 5.5, 3,444 of them: 669 findings on 581 books, in `book-inventory-digitized/audit-2026-12-13.csv` (see that folder's README).

### Changed

- The brand: **1984 Bookstore**, back from the memory hole ([docs/brand.md](docs/brand.md)). The name plays off Orwell's novel and the shop's own 1984, when its cards stop. The web app has a drawn wordmark (1984 reversed out of a lifting redaction bar), a newsprint-and-red light mode and a "telescreen" dark mode, the tagline and three slogans in a footer, a typewriter face for the cards and SKUs, themed empty, loading and not-found states (a missing book or page now says so instead of failing silently), a favicon, a social image and page metadata. Controls, data and exports stay plain. The stylesheet's colours are now the fleet's `--fleet-color-*` tokens; every text pair passes WCAG AA in both modes (`tests/test_brand.py`). `tools/brand/build.py` draws the marks.
- Names: the distribution, the repository, log records' `app`, `/version`'s `name`, the default User-Agent (`1984-bookstore/0.1.0`), the MCP server's name and the fleet labels in `compose.yml` are now `1984-bookstore`; the API title, the CLI's `--version` and ocrmd's destination name are "1984 Bookstore". The package, the `bookstore` and `bookstore-mcp` commands, the `BOOKSTORE_*` variables and the database stay `bookstore`. `compose.yml` names its volume (`bookstore_bookstore-data`) so renaming the checkout keeps the data. After pulling, reinstall: `pip uninstall -y bookstore && pip install -e .`
- The matcher reads run-together initials after a surname as initials: "Eliot, TS" is T. S. Eliot, and scores 0.95 against Thomas Stearns Eliot instead of 0.75. A card typed all in capitals keeps "WILSON, ED" as a name.
- A one-word main title now counts, weakly, toward a card title that runs on into a subtitle ("Style" for "STYLE An Anti-Textbook"). It scores at most 0.7, enough to be a candidate and never enough to accept unseen. Short words ("Art") still count for nothing.

### Fixed

- Rarity counted a seller's asking price on any edition of the work. Now it counts only the book's own edition, or, without one, the editions ranked against its card: *The Fellowship of the Ring* no longer reads scarce for a $793.13 price on a 1975 printing.
- The container kept its database wherever `.env` said. A `.env` written for running natively, as `.env.example` suggests, put it at a path in `/app` that the container's user cannot write, so the app failed to start. `compose.yml` now pins it to the `/data` volume.
- Tests no longer see the shell's `BOOKSTORE_*` settings or a checkout's `.env`: with a local Open Library configured, a CLI test matched a scan it expects to wait offline.
- Web: money and the Insights counts are grouped by thousands ($26,116.10, 2,916).
- The API could wedge under concurrent requests (a browser loading a page fires several at once): the database lock was an `RLock` held across a dependency's `yield`, and FastAPI may release it from another thread, which fails and leaves it held. It is now an `asyncio.Lock`, so a request waits for the database in the event loop. Work in a worker thread takes it through `ThreadSideLock`: pricing a book holds it only between the price sources' answers.

## 0.1.0 — 2026-12-11

The 2023 inventory-card scripts from it-journey, restored with their history and rebuilt as a platform.

### Added

- Intake from barcode scanners, barcode photos, typed ISBNs, CSV spreadsheets and Google Document AI inventory-card scans; every scan recorded once per source reference.
- Matching against Open Library (and Google Books with a key) with calibrated scores, swapped-field and misread-title handling, a cache, rate limiting and an offline mode.
- A review queue: ranked candidates, accept, catalog as scanned, retry with fresh answers, reject, and a previewed bulk accept.
- Catalog, copies with SKUs and an audit trail, locations, tags, collections, shelving suggestions, duplicate merging.
- Full-text and fuzzy search; stock, sales, aging, sell-through and catalog-quality analytics; CSV exports.
- The `bookstore` CLI, a web app and the `/api/v1` JSON API with a committed OpenAPI document.

### Kept

- `legacy/`: the original `json-extractor.py`, `book-data-clean.py`, `book-data-verify.py`, their CSV output and the sample Document AI file, with their 2023 commit.
