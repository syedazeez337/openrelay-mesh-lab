#!/usr/bin/env bash
# Send a prompt and SHOW what lands in each tier:
#   - vllm-a GPU KV cache  (vllm:prefix_cache_* + kv_cache_usage_perc)
#   - LMCache CPU/remote   (lmcache_* metrics via the internal API server on :7000)
#   - cross-instance reuse (external_prefix_cache_hits on vllm-b after priming A)
#
# Assumes the LMCache mesh is up with internal_api_server_enabled and (optionally) kv-events.
# Sets up its own port-forwards and cleans them up.
set -u
export KUBECONFIG=${KUBECONFIG:-/etc/rancher/k3s/k3s.yaml}
NS=mesh
PA=$(kubectl -n $NS get pod -l instance=a --field-selector status.phase=Running -o jsonpath='{.items[-1:].metadata.name}')
PB=$(kubectl -n $NS get pod -l instance=b --field-selector status.phase=Running -o jsonpath='{.items[-1:].metadata.name}')
echo "vllm-a pod: $PA"; echo "vllm-b pod: $PB"

kubectl -n $NS port-forward "$PA" 18000:8000 17000:7000 >/tmp/pf-a.log 2>&1 & PFA=$!
kubectl -n $NS port-forward "$PB" 18001:8000            >/tmp/pf-b.log 2>&1 & PFB=$!
trap 'kill $PFA $PFB 2>/dev/null' EXIT
sleep 5

# read a vllm counter: metric name -> summed value across label sets
vc(){ curl -s "http://localhost:$1/metrics" | awk -v m="vllm:$2" '$0 ~ "^"m"{" {s+=$NF} END{printf "%.0f", s+0}'; }
kvusage(){ curl -s "http://localhost:$1/metrics" | awk '/^vllm:kv_cache_usage_perc{/ {print $NF; exit}'; }

NONCE="${RANDOM}${RANDOM}"   # fresh prefix each run so "cold" is genuinely cold
DOC="[run-$NONCE] You are a meticulous assistant. Reference document: $(python3 -c 'print("The quick brown fox jumps over the lazy dog. "*150)')"
PROMPT="$DOC

Question: Summarize the document in one sentence.
Answer:"
send(){ # $1=port
  curl -s "http://localhost:$1/v1/completions" -H 'Content-Type: application/json' \
    -d "$(python3 -c 'import json,sys; print(json.dumps({"model":"Qwen/Qwen2.5-0.5B-Instruct","prompt":sys.stdin.read(),"max_tokens":16,"temperature":0}))' <<<"$PROMPT")" \
    -o /dev/null; }

echo; echo "================ BEFORE (fresh prompt P) ================"
echo "A gpu_prefix_cache: queries=$(vc 18000 prefix_cache_queries_total) hits=$(vc 18000 prefix_cache_hits_total) kv_usage=$(kvusage 18000)"
echo "A external(LMCache): queries=$(vc 18000 external_prefix_cache_queries_total) hits=$(vc 18000 external_prefix_cache_hits_total)"

echo; echo ">>> send P to vllm-a (cold: prefill + store to GPU cache + LMCache) <<<"
send 18000; sleep 1

echo; echo "================ AFTER P on A ================"
echo "A gpu_prefix_cache: queries=$(vc 18000 prefix_cache_queries_total) hits=$(vc 18000 prefix_cache_hits_total) kv_usage=$(kvusage 18000)"
echo "  ^ kv_usage rose = P's KV blocks now occupy A's GPU cache"

echo; echo ">>> re-send P to vllm-a (warm: should be a GPU prefix HIT) <<<"
send 18000; sleep 1
echo "A gpu_prefix_cache: queries=$(vc 18000 prefix_cache_queries_total) hits=$(vc 18000 prefix_cache_hits_total)"
echo "  ^ hits jumped ~= prefix length => P IS stored in A's GPU KV cache"

echo; echo "(settling 4s so the async store to LMCache/remote lands...)"; sleep 4
echo "================ LMCache CPU/remote tier (A's internal API :7000) ================"
if curl -s -m 3 "http://localhost:17000/metrics" -o /tmp/lm.txt 2>/dev/null && [ -s /tmp/lm.txt ]; then
  # the meaningful counters: tokens stored/hit, and bytes to/from the shared server
  grep -E '^lmcache:(num_stored_tokens_total|num_hit_tokens_total|num_requested_tokens_total|num_remote_read_bytes_total|num_remote_write_bytes_total|local_cpu_evict_count_total)\{' /tmp/lm.txt \
    | sed -E 's/\{[^}]*\}//' | awk '{printf "  %-40s %s\n", $1, $2}'
  echo "  ^ num_stored_tokens = P's KV serialized into A's LMCache; num_remote_write_bytes = pushed to the shared server"
else
  echo "(LMCache internal API not reachable on :7000 — is internal_api_server_enabled set + pod restarted?)"
fi

echo; echo "================ CROSS-INSTANCE: send P to vllm-b ================"
echo "B external(LMCache) BEFORE: hits=$(vc 18001 external_prefix_cache_hits_total)"
send 18001; sleep 1
echo "B external(LMCache) AFTER:  hits=$(vc 18001 external_prefix_cache_hits_total)"
echo "  ^ climbed off zero => B pulled P's KV from the SHARED lmcache-server (never prefilled P)"
