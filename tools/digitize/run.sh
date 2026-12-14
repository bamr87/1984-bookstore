#!/usr/bin/env bash
# Digitize the scanned inventory-card PDF end to end on a workstation with a GPU and Ollama.
#   tools/digitize/run.sh PDF WORK OUT [LEGACY_CSV]
# Every stage skips the pages it has already done, so the script can be stopped and run again.
# Needs: poppler (pdfimages, pdftotext), tesseract 5 with eng data in $TESSDATA_PREFIX, a Python with
# opencv-python-headless, numpy, httpx and rapidfuzz, and Ollama serving qwen3-vl:8b-instruct.
set -Eeuo pipefail

pdf=$1 work=$2 out=$3 legacy=${4:-}
here=$(cd "$(dirname "$0")" && pwd)
py=${PYTHON:-python3}
legacy_arg=()
[[ -n $legacy ]] && legacy_arg=(--legacy "$legacy")
log() { printf '%s  %s\n' "$(date '+%F %T')" "$*"; }

mkdir -p "$work/orig" "$out"
if [[ -z $(ls -A "$work/orig") ]]; then
  log "extracting page images"
  pdfimages -j -p "$pdf" "$work/orig/x" 2>/dev/null
  for f in "$work"/orig/x-*.jpg; do
    p=${f##*/x-}; p=${p%%-*}
    mv "$f" "$work/orig/page-$(printf %04d $((10#$p))).jpg"
  done
fi

log "stage 1: enhance + OCR"
"$py" "$here/enhance_ocr.py" --work "$work" --pdf "$pdf"

log "stage 2: vision LLM reads every card"
# a page whose reply would not parse is retried with varied sampling on the next run
"$py" "$here/llm_read.py" --work "$work" "${legacy_arg[@]}" || "$py" "$here/llm_read.py" --work "$work" "${legacy_arg[@]}" || true

log "stage 3: validate"
"$py" "$here/assemble.py" --work "$work" --out "$out" "${legacy_arg[@]}" --pdf "$(basename "$pdf")" --no-images >/dev/null

log "stage 2b: second read of the cards sent to review"
"$py" "$here/llm_read.py" --work "$work" "${legacy_arg[@]}" --verify "$out/cards.json" || true

log "stage 3: validate and write the dataset"
"$py" "$here/assemble.py" --work "$work" --out "$out" "${legacy_arg[@]}" --pdf "$(basename "$pdf")"
log "done: $out"
