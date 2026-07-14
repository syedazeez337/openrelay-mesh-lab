#!/usr/bin/env bash
# Start the shared LMCache KV store. Both vLLM instances attach to this on :65432.
# PYTHONHASHSEED must match across ALL processes or cross-instance hashes won't line up.
set -euo pipefail
exec env PYTHONHASHSEED=0 /home/aze/vllm-lab/.venv/bin/lmcache_server localhost 65432
