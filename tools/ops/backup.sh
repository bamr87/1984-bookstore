#!/usr/bin/env bash
# Back up the shop: a Postgres dump (custom format) and the uploaded files, with checksums, into ./backups,
# and, when BACKUP_BUCKET is set (gs://...), a copy off the machine. Runs on the server beside
# compose.prod.yml; the deploy calls it first, and a daily timer runs it (docs/operations.md).
#
#   tools/ops/backup.sh [label]        # label: daily, pre-deploy, manual (the default)
#
# Local copies older than KEEP_DAYS (14) are pruned; the bucket's copies are never deleted by this script
# (hub ADR 0020: no live backup is deleted for its age; the bucket's own retention policy decides).
set -euo pipefail

label="${1:-manual}"
here="$(cd "$(dirname "$0")" && pwd)"
cd "$here"
read -r -a base <<< "${COMPOSE:-docker compose}"
compose=("${base[@]}" -f compose.prod.yml --env-file .env)
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
dir="backups/${stamp}-${label}"
mkdir -p "$dir"

"${compose[@]}" exec -T db pg_dump -U bookstore -d bookstore -Fc --no-owner > "$dir/bookstore.dump"
"${compose[@]}" exec -T app tar -C /data -czf - media > "$dir/media.tar.gz" 2>/dev/null || echo "(no media yet)" > "$dir/media.none"
( cd "$dir" && sha256sum ./* > SHA256SUMS )
size="$(du -sh "$dir" | cut -f1)"
echo "backup $dir ($size)"

if [[ -n "${BACKUP_BUCKET:-}" ]]; then
  gcloud storage cp --recursive "$dir" "${BACKUP_BUCKET%/}/" >/dev/null
  echo "copied to ${BACKUP_BUCKET%/}/$(basename "$dir")"
fi

find backups -mindepth 1 -maxdepth 1 -type d -mtime +"${KEEP_DAYS:-14}" -exec rm -rf {} +
