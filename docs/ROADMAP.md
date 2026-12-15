# Roadmap

> From a single-shop catalog tool to a production store: what is built, what is next, and what is the maintainer's to do. The decision behind it is [ADR 0001](adr/0001-django-postgres-and-commerce.md).

## Release 1: the shop online

Each step is a pull request stacked on the one before, so each can be reviewed on its own; merging them in order lands the release.

| Step | Pull request | Delivers | State |
| --- | --- | --- | --- |
| 1 | #20 `refactor/django-postgres` | Django 6.1 and Postgres 18 under every existing feature: catalog, intake and review, inventory, search and browse, the market and rarity, the library and Ask, the graph, the MCP server, the CLI and the staff workbench. Accounts, roles and API keys. The SQLite importer for the cutover. CI on Postgres, the container and compose. | In review |
| 2 | #21 `feat/orders-and-till` | The order lifecycle for every channel (open, placed, fulfilled, cancelled; payments, refunds, returns; holds that expire), and the till: scan a SKU or ISBN, take cash or card, print a receipt, take a return. | In review |
| 3 | #22 `feat/sales-channels` | Listings and orders on Shopify, eBay, AbeBooks and Biblio (UIEE and tab-delimited feeds where there is no API): a copy that sells anywhere is withdrawn everywhere, and an order for a copy already gone is flagged for a person. | In review |
| 4 | #23 `feat/storefront` | The public store and library: every book's page, browse and search, author, subject and collection pages, search inside the books (snippets only), a public Ask with rate limits and a monthly cost cap. Cart, Stripe Checkout (hosted: no card data on the server), Stripe Tax, shipping rates, order emails, customer accounts, staff two-factor, a want list. Sitemap, structured data. | In review |
| 5 | `chore/production` | Releases (release-please), the image published to GHCR, the deploy workflow that checks `/readyz`, backups to a bucket with a restore drill, the runbook. | In review |

## The maintainer's steps

These change accounts, settings or infrastructure, so they are not done by an agent:

- Transfer the repository to `bash-365` (repository settings).
- Accounts and keys: Stripe (with Tax), Shopify (a custom app), eBay (a developer keyset and a seller token), AbeBooks (a seller API key), Biblio (feed access); each key goes in the server's `.env`, never in git.
- The domain's DNS record, pointing at the Google Cloud node, and the node's reverse proxy route.
- The production cutover: back up, `bookstore import_sqlite`, check the report, switch (see [migrating-from-sqlite.md](migrating-from-sqlite.md)).
- A restore drill before the first real order (hub ADR 0020: no client data without a restored backup).

## Later

- Shipping labels bought from the order page (EasyPost or Shippo), and tracking sent to the buyer.
- Stripe Terminal at the till, so a card payment is recorded without retyping the amount.
- Posting each day's sales to the fleet's ERP ledger (djangoerp) through its API.
- Amazon as a channel.
- The four brand features deferred in [brand.md](brand.md): the "Shelved 8-84" stamp, the "Printed by 1984" badge, the release counter, and the want list for the missing *Nineteen Eighty-Four*.
