# Operations

> Running 1984 Bookstore in production: what runs where, how a release ships, how it is backed up and restored, how to roll back, and what to watch. For the shop's owner and whoever keeps the server.

## What runs

One image, `ghcr.io/bash-365/1984-bookstore:<version>`, runs every process. `compose.prod.yml` starts them on the server:

| Service | What it is |
| --- | --- |
| `db` | Postgres 18 with pgvector: the catalog, stock, orders, customers and the audit trail (volume `bookstore-pg`) |
| `redis` | The cache, rate limits and the task queue (volume `bookstore-redis`, append-only) |
| `migrate` | Applies database migrations, then exits; everything else waits for it |
| `app` | The web store, the staff workbench, the back office and the API (gunicorn), on the node's loopback at `BOOKSTORE_APP_PORT` |
| `worker` | Background tasks: channel listings, imports, market prices, emails |
| `beat` | The schedule: expired holds every minute, channel reconciles, and the rest in `CELERY_BEAT_SCHEDULE` |

Uploaded files live in the `bookstore-media` volume. The node's reverse proxy terminates TLS and forwards the site's host name to the app; `BOOKSTORE_BEHIND_PROXY=true` makes the app trust its `X-Forwarded-Proto`.

The server is the fleet's Google Cloud node (hub ADR 0020): a Debian machine running compose, reached only through the identity-aware tunnel. Creating it, its DNS record and its proxy route are the maintainer's steps.

## Configuration

Settings are environment variables in `.env` beside `compose.prod.yml` on the node, never in git. [.env.example](../.env.example) lists every one. Production refuses to start without `BOOKSTORE_SECRET_KEY`, `BOOKSTORE_ALLOWED_HOSTS`, `BOOKSTORE_SITE_URL` (https) and the database, and its error names what is missing. `POSTGRES_PASSWORD` is the database's. Each sales channel is off until its keys are set ([sales-channels.md](sales-channels.md)).

Secrets by name: `BOOKSTORE_SECRET_KEY`, `POSTGRES_PASSWORD`, `BOOKSTORE_EMAIL_URL` (it holds the mail password), `SENTRY_DSN`, the Stripe keys and webhook secret, the Shopify admin token and webhook secret, the eBay client secret and refresh token, the AbeBooks key, Biblio's upload password, `BOOKSTORE_NEO4J_PASSWORD`, and Google Books' key. Rotate one by changing `.env` and running `docker compose -f compose.prod.yml up -d`.

## Releases and deploys

1. Pull requests land on `main` with Conventional Commit titles. release-please keeps a release pull request open that bumps the version and writes the changelog ([RELEASING.md](../RELEASING.md)).
2. Merging the release pull request tags `vX.Y.Z` and publishes the image to GHCR.
3. Deploy it with the **Deploy** workflow (Actions, run workflow): pick the version and `staging` or `production`. Production waits for its reviewer's approval.

The workflow copies the release's `compose.prod.yml` and `tools/ops/*.sh` to the node and runs `deploy.sh` there, which:

1. backs up the database and the uploaded files (`backup.sh pre-deploy`);
2. pulls the image, runs the migrations and starts the new processes;
3. waits up to three minutes for `/readyz`; if the new version never becomes ready, it restarts the previous image and fails.

The workflow then checks that the public site answers `/readyz` and serves the new version on `/version`.

By hand on the node: `cd <app dir> && ./deploy.sh ghcr.io/bash-365/1984-bookstore:0.2.0`.

### Migrations and rollback

Migrations are forward-only. A release must keep working with the schema the next release leaves: add a column or table in one release and stop using the old one in a later release (expand, then contract). That way a rollback is only ever restarting the previous image (`./deploy.sh <previous image>`), and the database stays as it is.

When a migration itself went wrong, restore the pre-deploy dump (below), then deploy the previous image. That loses anything written since the deploy, so it is the last resort.

## Backups

`backup.sh` writes a Postgres dump (custom format), a tarball of the uploaded files and their checksums to `backups/<time>-<label>/` on the node. With `BACKUP_BUCKET=gs://...` in its environment it also copies them to a Cloud Storage bucket. The node keeps 14 days locally (`KEEP_DAYS`), and the bucket is never pruned by the script; give the bucket a retention policy and object versioning, and no delete permission to the node's account (ADR 0020).

Run it daily from a systemd timer on the node:

```ini
# /etc/systemd/system/bookstore-backup.service
[Service]
Type=oneshot
WorkingDirectory=/srv/1984-bookstore
Environment=BACKUP_BUCKET=gs://<bucket>/1984-bookstore
ExecStart=/srv/1984-bookstore/backup.sh daily

# /etc/systemd/system/bookstore-backup.timer
[Timer]
OnCalendar=*-*-* 03:30:00 UTC
Persistent=true
[Install]
WantedBy=timers.target
```

### The restore drill

No customer data goes on the server before a backup has been restored once (ADR 0020). `restore-drill.sh backups/<dir>/bookstore.dump` checks the checksums, restores the dump into a scratch database beside the live one, counts the shop's tables and drops it. Run it after the first backup, after any change to the backup, and monthly. Write the date and the counts in the ops log.

### A real restore

Only to recover from data loss or a bad migration:

1. Stop the writers: `docker compose -f compose.prod.yml stop app worker beat`.
2. Take a backup of what is there now: `./backup.sh before-restore`.
3. Restore: `docker compose -f compose.prod.yml exec -T db pg_restore -U bookstore -d bookstore --clean --if-exists --no-owner < backups/<dir>/bookstore.dump`.
4. Restore the files if needed: `docker compose -f compose.prod.yml exec -T app tar -C /data -xzf - < backups/<dir>/media.tar.gz`.
5. Start the image that matches the dump's schema: `./deploy.sh <image>`.
6. Reconcile the sales channels (`docker compose -f compose.prod.yml exec app bookstore channels reconcile`): a copy sold online after the dump was taken is back in stock in the restored database, and the channels and orders must be checked by a person.

## Watching it

- `GET /healthz` answers while the process lives; `GET /readyz` checks the database, its migrations and the cache, and answers 503 when any is not right. The container's health check, the deploy and an uptime monitor read them.
- `GET /version` names the release (and the commit, when the image was built with `GIT_SHA`).
- Logs are JSON lines on each container's stdout (`docker compose -f compose.prod.yml logs -f app`), with a request id on every line; the fleet's log shipper reads them through the containers' labels. Tokens are redacted before they are written.
- Errors go to Sentry when `SENTRY_DSN` is set, tagged with the version.
- Orders that need a person (an oversold copy, a paid checkout whose hold ran out): `bookstore orders list --attention`, or the back office.
- Channel health: `bookstore channels status`.

## The first deploy

The maintainer's steps, in order:

1. Transfer the repository to `bash-365`, and turn on secret scanning, push protection and private vulnerability reporting.
2. Create the GitHub Environments `staging` and `production` (production with required reviewers), each with the variables the Deploy workflow names, and the Workload Identity Federation provider and deploy service account in Google Cloud.
3. On the node: a folder (`NODE_APP_DIR`) with `.env` filled from `.env.example`, Docker with compose (or podman's), and the proxy route for the site's host name. Add the DNS record.
4. Cut the first release and deploy it to staging. Create the owner's account: `docker compose -f compose.prod.yml exec app bookstore staff add you@example.com --role Owner`.
5. Import the shop's catalog ([migrating-from-sqlite.md](migrating-from-sqlite.md)), take a backup, and run the restore drill.
6. Set up the payment and channel accounts ([sales-channels.md](sales-channels.md)) in test mode, test an order end to end on each, then switch to live keys and deploy to production.
