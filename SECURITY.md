# Security policy

> How to report a vulnerability in 1984 Bookstore, what is in scope, and how the shop's secrets are kept.

## Reporting

Please report vulnerabilities privately through GitHub's [private vulnerability reporting](https://github.com/bash-365/1984-bookstore/security/advisories/new) for this repository. Do not open a public issue. You should get an acknowledgement within a week.

## Scope

1984 Bookstore runs a shop on the internet: a public store and library, customer accounts, checkout through Stripe, a staff workbench and back office behind staff sign-in, an API for staff accounts and API keys, and webhooks from Stripe, Shopify and eBay. All of it is in scope, as are the import paths (CSV, JSON, ocrmd exports, image uploads, the SQLite importer) and the container.

Card data never reaches the server: payments are taken on Stripe's hosted checkout, by the shop's own card terminal, or by the marketplaces.

## How it is defended

- Staff and customers sign in by email; staff have roles (Owner, Manager, Clerk, Cataloguer), and the staff API needs a staff account or an API key, which is stored only as a hash and sent as `Authorization: Bearer` or `X-API-Key`, never in a URL.
- Every HTML page carries a Content-Security-Policy with per-request nonces and no inline script or style; production adds HSTS and secure cookies; forms carry CSRF tokens.
- Webhooks are verified (Stripe's signature, Shopify's HMAC) before anything is read from them, and are idempotent.
- Public endpoints are rate limited; the public Ask has a monthly cost cap.
- Logs are structured and redact the token shapes the shop uses (Stripe, Shopify, eBay, its own API keys, and the fleet's).
- Every change to the catalog, stock or an order is in the audit trail with who made it.

## Secrets

The shop's secrets live in the server's `.env` (never in git; `.env*` is ignored) and are named in [.env.example](.env.example) and [docs/operations.md](docs/operations.md#configuration). The repository's own secrets (the release app's) are fanned out by the fleet hub.

## Supported versions

Only the latest release receives fixes.
