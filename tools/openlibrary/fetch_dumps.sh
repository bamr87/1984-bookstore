#!/usr/bin/env bash
# Download Open Library's monthly data dumps (CC0): authors, works and editions.
#   tools/openlibrary/fetch_dumps.sh DIR [DATE]      DATE as YYYY-MM-DD; default: the latest
# archive.org throttles each connection to about 1 MB/s, so each file is fetched as 256 MB byte ranges,
# 16 at a time, each retried until complete; then joined and checked against archive.org's MD5.
# Re-running resumes: finished ranges are kept.
set -Eeuo pipefail

dir=$1 date=${2:-}
jobs=${JOBS:-16}
chunk=$((256 * 1024 * 1024))
mkdir -p "$dir"
cd "$dir"

if [[ -z $date ]]; then
  url=$(curl -sIL -o /dev/null -w '%{url_effective}' https://openlibrary.org/data/ol_dump_editions_latest.txt.gz)
  date=$(grep -oE '[0-9]{4}-[0-9]{2}-[0-9]{2}' <<<"$url" | head -1)
fi
item="ol_dump_$date"
base="https://archive.org/download/$item"
echo "dump $date"
curl -sSL "$base/${item}_files.xml" -o files.xml

fetch_range() {  # url start end out
  local url=$1 start=$2 end=$3 out=$4 want=$(($3 - $2 + 1))
  until [[ -f $out && $(stat -c %s "$out") -eq $want ]]; do
    curl -sSL --retry 5 --retry-all-errors --speed-limit 100000 --speed-time 45 -r "$start-$end" -o "$out.part" "$url" && mv "$out.part" "$out" || sleep 5
  done
}
export -f fetch_range

for kind in authors works editions; do
  file="ol_dump_${kind}_$date.txt.gz"
  md5=$(grep -A6 "name=\"$file\"" files.xml | grep -oE '<md5>[0-9a-f]+' | cut -c6-)
  if [[ -f $file ]] && [[ $(md5sum "$file" | cut -c1-32) == "$md5" ]]; then
    echo "$file: already here"
    continue
  fi
  size=$(curl -sIL "$base/$file" | grep -i '^content-length' | tail -1 | tr -dc '0-9')
  echo "$file: $((size / 1048576)) MiB in $(((size + chunk - 1) / chunk)) ranges"
  mkdir -p "parts/$kind"
  for ((start = 0; start < size; start += chunk)); do
    end=$((start + chunk - 1)); ((end >= size)) && end=$((size - 1))
    printf '%s %s %s %s\n' "$base/$file" "$start" "$end" "parts/$kind/$(printf %06d $((start / chunk)))"
  done | xargs -P "$jobs" -L 1 bash -c 'fetch_range "$@"' _
  cat parts/"$kind"/[0-9]* > "$file"
  got=$(md5sum "$file" | cut -c1-32)
  if [[ $got != "$md5" ]]; then echo "$file: MD5 $got, expected $md5" >&2; exit 1; fi
  rm -rf "parts/$kind"
  echo "$file: ok ($md5)"
done
echo "done"
