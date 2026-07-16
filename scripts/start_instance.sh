#!/usr/bin/env bash
# Launch one vLLM instance wired to the shared LMCache store.
# Usage: start_instance.sh <port>
set -euo pipefail
PORT="${1:?usage: start_instance.sh <port>}"
DIR="$(cd "$(dirname "$0")/.." && pwd)"
VENV=/home/aze/vllm-lab/.venv

# Two 0.5B instances must share one 6 GB card. --enforce-eager drops CUDA graphs
# (big, reliable VRAM saving + skips torch.compile) so both fit at 0.40 util.
# NOTE: do NOT set PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True -- vLLM rejects it
# with the LMCacheConnectorV1 KV connector (it can remap/invalidate pinned KV memory).
exec env \
  PYTHONHASHSEED=0 \
  LMCACHE_CONFIG_FILE="$DIR/manifests/lmcache_config.yaml" \
  VLLM_USE_FLASHINFER_SAMPLER=0 \
  CUDA_VISIBLE_DEVICES=0 \
  "$VENV/bin/vllm" serve Qwen/Qwen2.5-0.5B-Instruct --port "$PORT" \
    --gpu-memory-utilization 0.40 --max-model-len 4096 --enforce-eager \
    --kv-transfer-config '{"kv_connector":"LMCacheConnectorV1","kv_role":"kv_both"}'
