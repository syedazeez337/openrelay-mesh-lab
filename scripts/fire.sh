#!/usr/bin/env bash
# Send a saved request to the vLLM server and report timing.
#
# Usage: bash scripts/fire.sh [label] [variant]
#   label   = free-text tag printed with the result (e.g. cold, warm, miss, hit)
#   variant = which request file to send: req_<variant>.json  (default: a)
#
#   TTFT  = time to the first streamed token. Dominated by prefill, so it DROPS
#           sharply on a prefix-cache hit (the prefill is skipped).
#   total = time to finish all 32 generated tokens.
set -euo pipefail

LABEL="${1:-run}"
VARIANT="${2:-a}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
REQ="$ROOT/phase0-baseline/req_${VARIANT}.json"

printf '[%s / variant %s] ' "$LABEL" "$VARIANT"
curl -sN -o /dev/null \
  -w 'TTFT=%{time_starttransfer}s  total=%{time_total}s\n' \
  http://localhost:8000/v1/completions \
  -H 'Content-Type: application/json' \
  -d @"$REQ"
