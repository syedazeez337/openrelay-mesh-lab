#!/usr/bin/env bash
# Accurate prefix-cache measurement: steady-state HIT vs steady-state MISS.
# Wraps measure.py with the right paths so there's no long line to mis-paste.
#   HIT  : same prefix re-sent -> cache reused every run
#   MISS : --unique prepends a per-run nonce -> fresh prefix every run
set -euo pipefail

DIR="$(cd "$(dirname "$0")/.." && pwd)"
REQ="$DIR/phase0-baseline/req_a.json"

python3 "$DIR/scripts/measure.py" --req "$REQ" --warmup 3 --runs 10 --label HIT
python3 "$DIR/scripts/measure.py" --req "$REQ" --unique --warmup 1 --runs 10 --label MISS
