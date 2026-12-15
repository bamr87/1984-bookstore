#!/usr/bin/env bash
# Deploy a released image on the shop's server: back up the database, pull, migrate, start, wait for
# /readyz, and roll back to the previous image if it does not come up. Runs ON the server, in the folder
# holding compose.prod.yml and .env (the deploy workflow copies this script there).
#
#   ./deploy.sh ghcr.io/bash-365/1984-bookstore:0.2.0       (the deploy workflow copies it beside compose.prod.yml)
#
# COMPOSE overrides the compose command (e.g. COMPOSE="podman compose"). Migrations are forward-only, so a
# release must not break the previous one's reads (expand first, contract a release later); a rollback
# therefore restarts the old image on the new schema, and restoring the pre-deploy dump is a separate,
# deliberate step (docs/operations.md).
set -euo pipefail

image="${1:?usage: deploy.sh <image:tag>}"
here="$(cd "$(dirname "$0")" && pwd)"
cd "$here"
read -r -a base <<< "${COMPOSE:-docker compose}"
compose=("${base[@]}" -f compose.prod.yml --env-file .env)
port="$(grep -E '^BOOKSTORE_APP_PORT=' .env 2>/dev/null | tail -1 | cut -d= -f2)"
port="${port:-8040}"
previous="$(cat .deployed-image 2>/dev/null || true)"

wait_ready() {
  for _ in $(seq 1 90); do
    if curl -fsS "http://127.0.0.1:${port}/readyz" >/dev/null 2>&1; then return 0; fi
    sleep 2
  done
  return 1
}

echo "== backing up before the deploy"
"$here/backup.sh" pre-deploy

echo "== pulling $image"
BOOKSTORE_IMAGE="$image" "${compose[@]}" pull app

echo "== migrating and starting"
if BOOKSTORE_IMAGE="$image" "${compose[@]}" up -d --remove-orphans && wait_ready; then
  echo "$image" > .deployed-image
  echo "== deployed $image ($(curl -fsS "http://127.0.0.1:${port}/version"))"
  exit 0
fi

echo "!! $image did not become ready" >&2
"${compose[@]}" logs --tail 80 migrate app >&2 || true
if [[ -n "$previous" ]]; then
  echo "== rolling back to $previous" >&2
  BOOKSTORE_IMAGE="$previous" "${compose[@]}" up -d --remove-orphans
  wait_ready && echo "== back on $previous" >&2
fi
exit 1
