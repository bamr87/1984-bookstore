#!/usr/bin/env bash
# Prove a backup restores: load a dump into a scratch database beside the live one, count the shop's
# tables, and drop it. Nothing live is touched. Run it after the first backup and after any change to
# the backup (hub ADR 0020: no client data before a backup has been restored once).
#
#   tools/ops/restore-drill.sh backups/20261215T030000Z-daily/bookstore.dump
#
# A real restore (replacing the live database) is a deliberate step in docs/operations.md, not this script.
set -euo pipefail

dump="${1:?usage: restore-drill.sh <path/to/bookstore.dump>}"
here="$(cd "$(dirname "$0")" && pwd)"
cd "$here"
read -r -a base <<< "${COMPOSE:-docker compose}"
compose=("${base[@]}" -f compose.prod.yml --env-file .env)
scratch="bookstore_restore_drill"

( cd "$(dirname "$dump")" && sha256sum -c SHA256SUMS --ignore-missing --quiet )
"${compose[@]}" exec -T db psql -U bookstore -d postgres -qc "DROP DATABASE IF EXISTS $scratch" -c "CREATE DATABASE $scratch"
trap '"${compose[@]}" exec -T db psql -U bookstore -d postgres -qc "DROP DATABASE IF EXISTS $scratch" >/dev/null' EXIT
"${compose[@]}" exec -T db pg_restore -U bookstore -d "$scratch" --no-owner --exit-on-error < "$dump"
"${compose[@]}" exec -T db psql -U bookstore -d "$scratch" -Atc "
  SELECT 'books', count(*) FROM books UNION ALL SELECT 'copies', count(*) FROM copies
  UNION ALL SELECT 'orders', count(*) FROM orders UNION ALL SELECT 'events', count(*) FROM events
  UNION ALL SELECT 'migrations', count(*) FROM django_migrations"
echo "restore drill passed: $dump"
