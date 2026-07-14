# Measurement methodology (read before trusting any number)

Accuracy rules for every experiment in this lab. Established after a curl-based TTFT reading
misled us in Cluster A (see phase0-baseline/FINDINGS.md).

## The metrics, kept separate

| Metric | Means | Dominated by | How we measure it |
|---|---|---|---|
| **TTFT** | time to first token | prefill (prompt length) | client-side: timestamp the first streamed token chunk |
| **TPOT / ITL** | time per / between output tokens | decode | `(E2E - TTFT) / (output_tokens - 1)` |
| **E2E** | full request wall time | prefill + all decode | client wall clock |
| **prefix-cache hit rate** | reused prefix tokens / queried | cache locality | delta of `prefix_cache_hits_total` / `prefix_cache_queries_total` across the run |

Never collapse these into one "total" — prefix caching only touches **TTFT**, so a "total"
number buries the effect under decode.

## The rules

1. **Stream, and timestamp the first *token* chunk client-side.** Do NOT use
   `curl -w %{time_starttransfer}` — it times the first *byte* (headers/flush), which on a warm
   tiny model is a near-constant floor (~7 ms) that hides prefill. This was the Cluster A bug.
2. **Warm up, then measure.** Discard the first 1-3 runs (one-time CUDA-graph capture, kernel
   autotune, allocator warmup). The 44 ms "cold" reading earlier was warmup, not prefill.
3. **Repeat and report a distribution.** Take N>=10 samples; report **median (p50) and max/p95**,
   not a single value or a bare mean. TTFT is heavy-tailed.
4. **Control the variables.** Fix input length and `max_tokens`, and set **`ignore_eos: true`** so
   every run emits *exactly* `max_tokens` tokens. Otherwise different prompts stop at different
   lengths (EOS), and E2E/TPOT become incomparable even when only the prefix changed. (This bit us:
   TTFT showed the prefix-cache win cleanly, but E2E hid it because the miss-mode prompt generated
   fewer tokens.) TTFT stays clean regardless — it is measured before any generation.
5. **Read cache hit rate from counter deltas**, not one request. Snapshot the counters before and
   after the measured block; hit rate = d(hits)/d(queries).
6. **Note the load level.** Single-request numbers are best-case. When it matters (later phases),
   measure under the concurrency we actually expect — per-user throughput drops under load.

## Two tools

### 1. `scripts/measure.py` — controlled prefix-cache experiments (our harness)
Client-side streaming TTFT + E2E + TPOT over N runs, plus the cache hit rate from counter deltas.
```
# steady-state HIT: same prefix repeated (warm up, then all hits)
python3 scripts/measure.py --req phase0-baseline/req_a.json --warmup 3 --runs 10 --label HIT

# steady-state MISS: --unique prepends a per-run nonce so every run misses the cache
python3 scripts/measure.py --req phase0-baseline/req_a.json --unique --warmup 1 --runs 10 --label MISS
```

### 2. `vllm bench serve` — standardized latency/throughput (official)
Reports TTFT/TPOT/ITL/E2E with percentiles. Verify it exists in this vLLM:
```
vllm bench serve --help | head
```
Example against the running server (fixed input/output length):
```
vllm bench serve --backend vllm --model Qwen/Qwen2.5-0.5B-Instruct \
  --host localhost --port 8000 \
  --dataset-name random --random-input-len 1500 --random-output-len 32 \
  --num-prompts 50
```
Note: the `random` dataset uses *different* prompts per request, so it does NOT exercise prefix
sharing — use it for raw latency/throughput, and use `measure.py` for cache hit/miss experiments.

## Caveats to keep stating
- **Cache state persists across experiment runs.** The vLLM server is long-lived, so its prefix
  cache survives between script invocations. To force a MISS, use a *globally* unique token per
  request (we use `secrets.token_hex`), never a per-process counter — a counter resets to the same
  values each run and collides with prompts the server already cached, producing false hits. (This
  bit us: a "miss" run read 99% hit on its second invocation.)
- Prometheus histogram percentiles (`vllm:time_to_first_token_seconds`) are **estimated from
  buckets**, and p99 over a short window is noisy at low volume — show request count alongside.
- Localhost removes real network latency; cross-pod/`tc netem` numbers (Phase 4) will differ.
