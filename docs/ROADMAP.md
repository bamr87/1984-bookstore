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
| 5 | #24 `chore/production` | Releases (release-please), the image published to GHCR, the deploy workflow that checks `/readyz`, backups to a bucket with a restore drill, the runbook. | In review |

## Getting it into production

The work from here is tracked as GitHub issues, the backlog of record: the tracking issue [#26 Production launch of 1984 Bookstore](https://github.com/bamr87/1984-bookstore/issues/26) and the board [1984 Bookstore: production launch](https://github.com/orgs/bash-365/projects/2). Its milestones are the phases: merging this stack, the repository in `bash-365`, the server, the catalog on staging, payments and the channels, the launch, and after it. Most of it is the maintainer's: settings, accounts, keys, the cloud and the cutover.

## Later

What comes after the launch is the milestone [M6 · After launch](https://github.com/bamr87/1984-bookstore/milestone/7): shipping labels from the order page, Stripe Terminal at the till, the ERP ledger, Amazon, search engines' feeds, and the four brand features deferred in [brand.md](brand.md).
