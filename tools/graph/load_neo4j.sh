#!/usr/bin/env bash
# Bulk-load `bookstore graph export` CSVs into a fresh Neo4j and start it, in a container.
#   tools/graph/load_neo4j.sh CSV_DIR DATA_DIR [CONTAINER_NAME]
# The server listens on 127.0.0.1 only: http 17474, bolt 17687. Its password is generated once into
# $NEO4J_PASSWORD_FILE (default ~/.config/bookstore/neo4j.env, mode 600). Afterwards run
# `bookstore graph schema` (indexes, the vector index) with BOOKSTORE_NEO4J_URI=bolt://127.0.0.1:17687.
# Env: NEO4J_IMAGE (neo4j:5-community), PAGECACHE (12G), HEAP (6G).
set -Eeuo pipefail

csv=$(realpath "$1") data=$(realpath -m "$2") name=${3:-bookstore-neo4j}
engine=$(command -v podman || command -v docker)
image=${NEO4J_IMAGE:-docker.io/library/neo4j:5-community}
pw_file=${NEO4J_PASSWORD_FILE:-$HOME/.config/bookstore/neo4j.env}
mkdir -p "$data/data" "$data/logs" "$(dirname "$pw_file")"
if [[ ! -f $pw_file ]]; then
  (umask 077; printf 'NEO4J_PASSWORD=%s\n' "$(head -c 32 /dev/urandom | base64 | tr -dc A-Za-z0-9 | head -c 24)" > "$pw_file")
fi
# shellcheck disable=SC1090
source "$pw_file"

"$engine" rm -f "$name" >/dev/null 2>&1 || true
args=()
for f in "$csv"/nodes/*.csv.gz; do args+=("--nodes=/import/nodes/${f##*/}"); done
for f in "$csv"/relationships/*.csv.gz; do args+=("--relationships=/import/relationships/${f##*/}"); done
echo "importing $(ls "$csv"/nodes | wc -l) node files and $(ls "$csv"/relationships | wc -l) relationship files"
"$engine" run --rm -v "$csv":/import:ro -v "$data/data":/data -e NEO4J_AUTH=none -e NEO4J_ACCEPT_LICENSE_AGREEMENT=yes "$image" \
  neo4j-admin database import full neo4j --overwrite-destination --array-delimiter='|' \
  --skip-bad-relationships=true --skip-duplicate-nodes=true --bad-tolerance=1000000000 \
  --threads="$(nproc)" --high-parallel-io=on --report-file=/data/import-report.txt "${args[@]}"

"$engine" run -d --name "$name" -p 127.0.0.1:17474:7474 -p 127.0.0.1:17687:7687 \
  -v "$data/data":/data -v "$data/logs":/logs -e NEO4J_AUTH="neo4j/$NEO4J_PASSWORD" \
  -e NEO4J_server_memory_pagecache_size="${PAGECACHE:-12G}" \
  -e NEO4J_server_memory_heap_initial__size="${HEAP:-6G}" -e NEO4J_server_memory_heap_max__size="${HEAP:-6G}" \
  -e NEO4J_dbms_security_procedures_unrestricted='db.*' "$image" >/dev/null
for _ in $(seq 1 120); do
  "$engine" exec "$name" cypher-shell -u neo4j -p "$NEO4J_PASSWORD" "RETURN 1" >/dev/null 2>&1 && break
  sleep 5
done
"$engine" exec "$name" cypher-shell -u neo4j -p "$NEO4J_PASSWORD" \
  "UNWIND ['Author','Work','Edition','Publisher','Subject','Series','ShopBook','Card','Section'] AS label
   CALL { WITH label MATCH (n) WHERE label IN labels(n) RETURN count(n) AS n } RETURN label, n" || true
echo "up: bolt://127.0.0.1:17687 (password in $pw_file); next: bookstore graph schema"
