# ADR 0001 — Django and Postgres under the shop, and one order model for every channel

- **Status**: proposed
- **Date**: 2026-12-15
- **Deciders**: Amr (BASH Consulting), on 2026-12-15: rebuild the repo to be production ready under the `bash-365` organization as an ecommerce, inventory, sales and information-library bookstore; Django 6 on Postgres; all four sales channels in the first release; the whole library public, with search-inside snippets and a rate-limited, cost-capped Ask
- **Related**: fleet standards UPS-OPS-30/31 (Postgres, generated migrations), UPS-BE (API conventions), UPS-OPS-23 (security headers); hub ADR 0020 (the platform is hosted on Google Cloud); [docs/ROADMAP.md](../ROADMAP.md)

## Context

1984 Bookstore was a single-shop tool: one Python package on FastAPI, a plain-DOM web app, and SQLite with hand-written migrations, run on a machine in the shop. It declared deviations from the fleet's database standard on the grounds that there was one writer and no server to run, and said to revisit them "if multi-store or concurrent-writer use arrives".

It now has to sell. An online store, a Shopify storefront and three book marketplaces will take orders at any hour while the till takes them in the shop. Each copy of a used book is unique, so every channel reaches for the same rows at once, and a copy sold twice is a refund, an apology and a marketplace's seller rating. The store also needs what a public site needs: customer and staff accounts, sessions and CSRF, a back office, pages a search engine can read, payment webhooks, email and an audit of who did what.

The old code was clean and well tested (130 tests), with one strong pattern: domain functions take a connection and return dicts, and three interfaces (CLI, API, web app) only parse and format around them. What it lacked was the platform: no authentication at all (it listened on 127.0.0.1), one global lock for writes, SQLite-only SQL (FTS5, `INSERT OR IGNORE`, `PRAGMA user_version`), and no notion of an order.

If nothing is decided, the store gets built on the single-writer tool and the first busy weekend sells a book twice.

## Decision

1. **Django 6.1 on Postgres 18.** The package becomes a Django project (`src/bookstore`, apps `core accounts catalog inventory sales intake enrich market library analytics staff`, later `storefront channels`). Postgres replaces SQLite with generated migrations (UPS-OPS-30/31); `pgvector` holds embeddings, `pg_trgm` serves typo-tolerant search, and full-text search uses weighted `tsvector`s (books, kept by `catalog.services.reindex`; book pages, a generated column). Redis is the cache, the rate-limit store and Celery's broker. The read-only Open Library mirror stays a SQLite file: it is a 29 GB lookup table built from dumps, not the shop's data.
2. **The domain keeps its shape.** Every service function keeps its name, parameters and returned dict, minus the connection. Table names stay (`books`, `copies`, `scans` ...), so analytics SQL, the graph export and the MCP server's schema read the same. The API keeps its paths and response shapes (`/api/v1`, ids as strings, cursors, one error envelope), so the staff web app, ocrmd's Send and the MCP server keep working.
3. **One order model for every channel.** The till, the web store, Shopify, eBay, AbeBooks and Biblio all produce a `sales.Order` with a line per copy. A copy can be on one *active* line only, enforced by a partial unique index, and every stock change takes the copy's row lock. A channel that sells a copy already gone gets a clear error, and its order is flagged for a person. A sale's cost is kept on its line, payments and refunds are their own rows, and a provider's reference is unique per method, so a webhook delivered twice records one payment.
4. **Accounts and roles.** Staff and customers sign in by email (a custom user model, set before any data exists). Staff have one of four roles (Owner, Manager, Clerk, Cataloguer), kept in step with their permissions after every migration. Machines use hashed API keys (`Authorization: Bearer bk_…` or `X-API-Key`). The staff API needs a staff account; the storefront's API is public and rate-limited.
5. **Production defaults.** Settings are read once into a typed object, and production refuses to start without its secret key, hosts, address and database, naming what is missing. HTML gets a nonce-based CSP with no inline script or style, HSTS in production, and the fleet's headers. Logs are JSON lines with request ids and token redaction. Every change to the catalog, stock or an order writes an audit event with who made it.
6. **Shipped as one image.** The same container runs the web app (gunicorn), the task worker and the schedule (Celery). `compose.yml` runs the whole shop on a laptop, and `compose.prod.yml` runs it on the fleet's Google Cloud node behind the node's reverse proxy (hub ADR 0020). A deploy, a secret and a DNS record stay the maintainer's.
7. **The cutover is a one-way import.** `bookstore import_sqlite` copies an existing shop's SQLite database (schema 8) into Postgres with its ids, and verifies counts table by table. The SQLite file is kept, read-only, as the fallback.

The work lands as stacked pull requests: the platform at parity, then orders and the till, the storefront and library, the sales channels, and production operations ([docs/ROADMAP.md](../ROADMAP.md)).

## Consequences

**Positive**

- The database refuses a double sale, whichever channels race for a copy.
- The fleet's database deviations (UPS-OPS-30/31) are retired; the remaining ones (the search cursor, CSV exports, the mono font stack) are unchanged.
- Accounts, sessions, CSRF, an admin back office, sitemaps and email come from Django rather than bespoke code.
- Search improves: weighted ranking, stemming, accent-insensitivity and trigram typo matching in the database.

**Negative**

- The shop needs a Postgres and a Redis to run, where one file used to do. On a laptop, `docker compose up` starts both. The tests need a Postgres too, which `tools/test.sh` starts in Docker.
- Every module was rewritten against the ORM; the old tests were ported one for one to keep their intent, but the port is a large change to review.
- The API now needs a staff account or an API key. Local tools that called it anonymously (ocrmd's Send, the MCP wrapper on the box) need a key.

## Alternatives considered

- **Keep FastAPI and move to SQLAlchemy and Alembic on Postgres.** Less churn in the API layer, but accounts, sessions, CSRF, an admin, server-rendered pages and email would all be bespoke code to write and secure. Rejected by the maintainer in favour of Django.
- **Build the shop inside the fleet's Django ERP (djangoerp).** Its inventory, sales and double-entry books are close to what a shop needs, but a used-book shop's unit is a unique copy with a provenance, not a quantity of a product, and coupling the two would tie both to each other's release cycle. Kept as a later integration: sales can be posted to its ledger through its API.
- **Shopify as the whole store, this repo as a sync tool.** Fewer parts, but the marketplaces, the till, the cards' history and the library would still need this system of record, and Shopify would own the customer relationship. Shopify stays one channel among several.

## Supersedes / Superseded by

- Supersedes: the SQLite deviations from UPS-OPS-30/31 declared in AGENTS.md before this change
- Superseded by: none
