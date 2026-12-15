#!/usr/bin/env bash
# The whole check, as CI runs it: lint, migrations up to date, then the test suite on Postgres.
#
#   tools/test.sh                 # starts a throwaway Postgres (pgvector) in Docker, removes it after
#   DATABASE_URL=... tools/test.sh  # uses a Postgres you already have (it needs CREATE DATABASE rights)
#   tools/test.sh -k orders       # arguments go to pytest
set -euo pipefail
cd "$(dirname "$0")/.."

started=""
cleanup() { if [[ -n "$started" ]]; then docker rm -f "$started" >/dev/null 2>&1 || true; fi; }
trap cleanup EXIT

if [[ -z "${DATABASE_URL:-}" ]]; then
  name="bookstore-test-$$"
  docker run -d --rm --name "$name" -e POSTGRES_USER=bookstore -e POSTGRES_PASSWORD=bookstore -e POSTGRES_DB=bookstore \
    -p 127.0.0.1::5432 --tmpfs /var/lib/postgresql:rw pgvector/pgvector:pg18 >/dev/null
  started="$name"
  port="$(docker port "$name" 5432/tcp | head -1 | sed 's/.*://')"
  export DATABASE_URL="postgres://bookstore:bookstore@127.0.0.1:${port}/bookstore"
  for _ in $(seq 1 60); do
    if docker exec "$name" pg_isready -U bookstore -d bookstore >/dev/null 2>&1; then break; fi
    sleep 0.5
  done
fi
export APP_ENV=test

ruff check src tests tools
python -m bookstore makemigrations --check --dry-run >/dev/null || { echo "a model changed without a migration: run 'bookstore makemigrations'" >&2; exit 1; }
python -m pytest "$@"
