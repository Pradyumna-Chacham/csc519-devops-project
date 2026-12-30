#!/usr/bin/env bash
# Download the k8s-docs-rag-bench corpus and QA splits (CC BY 4.0) at a pinned revision and
# verify their checksums. Safe to re-run: existing files with the right hash are kept.
#
#   scripts/download_data.sh [DATA_DIR] [FILE...]   (default: data, all files)
#   scripts/download_data.sh data corpus.jsonl     (CI only needs the corpus)
set -euo pipefail

DATA_DIR="${1:-data}"
shift || true
ONLY=("$@")
REPO="evgenypal/k8s-docs-rag-bench"
REV="f8194207544316e1db44ce1f0e81e5cf34a8055b"  # dataset commit, Nov 2026
BASE="https://huggingface.co/datasets/${REPO}/resolve/${REV}"

FILES=(
  "corpus.jsonl f4f460ef95fcc2e910736b2e9b37d76def04cac55d998669189f0106ed4417d2"
  "qa_eval.jsonl bb5de2d9c46e51ce5fddc003e9dacf8a42f7b521af20b1e1b6a182e8f318c650"
  "qa_test.jsonl 44008e1ac1e3c4d5d0c5f62f7baab0f31776584a052629602ba609d118324b2a"
  "qa_train.jsonl c9485a800842f244ac6f2e7fd725c051230c9b33814b5f228afcf7b0e39ad9f2"
)

sha256() { if command -v sha256sum >/dev/null; then sha256sum "$1"; else shasum -a 256 "$1"; fi | cut -d' ' -f1; }

mkdir -p "$DATA_DIR"
for entry in "${FILES[@]}"; do
  read -r name want <<<"$entry"
  if (( ${#ONLY[@]} )) && [[ " ${ONLY[*]} " != *" $name "* ]]; then continue; fi
  path="$DATA_DIR/$name"
  if [[ -f "$path" && "$(sha256 "$path")" == "$want" ]]; then
    echo "ok      $path"
    continue
  fi
  echo "fetch   $path"
  curl -fsSL --retry 3 -o "$path.tmp" "$BASE/$name"
  got="$(sha256 "$path.tmp")"
  if [[ "$got" != "$want" ]]; then
    echo "checksum mismatch for $name: got $got want $want" >&2
    rm -f "$path.tmp"
    exit 1
  fi
  mv "$path.tmp" "$path"
done
