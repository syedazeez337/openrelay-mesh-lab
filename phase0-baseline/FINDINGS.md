# Phase 0 / Concept Cluster A — findings

**Setup:** Qwen2.5-0.5B-Instruct, vLLM 0.22.0, `--gpu-memory-utilization 0.5`,
`--max-model-len 4096`, prefix caching ON. block_size=16, num_gpu_blocks=5671
(~90k tokens of KV cache). Prefix ~1525 tokens; max_tokens=32; temperature=0; streamed.

## What we proved
Prefix caching reuses the KV of a shared prefix across requests, skipping its prefill.

**Counter proof (unconfounded):** after one cold + one warm send of the same prefix:
- `prefix_cache_queries_total = 3050` (two lookups of ~1525 tokens)
- `prefix_cache_hits_total = 1520` -> the warm request reused ~99.7% of its prefix.

**Latency proof (warm engine, cache miss vs hit):**
- `miss` (fresh prefix, must prefill): total ~0.373 s
- `hit`  (cached prefix, prefill skipped): total ~0.249 s
- **~124 ms saved = the prefill cost of ~1500 tokens**, removed by the cache.

## Accurate baseline (scripts/measure.py, N=10, warm, ignore_eos, client-side streaming TTFT)
Supersedes the curl figures above; this is the trustworthy measurement.

| Metric | HIT | MISS | Δ |
|---|---|---|---|
| TTFT p50 | 18.1 ms | 107.3 ms | +89 ms |
| E2E p50  | 238.1 ms | 327.1 ms | +89 ms |
| TPOT     | 7.09 ms/tok | 7.09 ms/tok | 0 |
| hit rate | 99.7% | 0.0% | — |

Consistency check (why we trust it): E2E delta == TTFT delta (89 ms) and TPOT identical ->
a cache miss costs exactly one prefill of ~1500 tokens (~89 ms here) and nothing in decode.
Prefix caching cuts TTFT ~6x on this small model; the ratio grows with model + prefix size.

## Measurement gotcha (important)
`curl -w %{time_starttransfer}` is NOT a reliable TTFT here. On a warm engine + tiny model
over localhost, the first byte flushes in ~7 ms of fixed overhead that swamps the few-ms
prefill of a 0.5B model, so the "TTFT" reads ~constant and the prefill cost surfaces in
`total` instead. The one large reading (44 ms cold) was warmup stalling the first byte.
- Use the **prefix-cache counters** and the **warm miss-vs-hit `total` delta** as the truth.
- For real per-request TTFT, use `vllm:time_to_first_token_seconds` or server logs.

## Scale note
124 ms on a 0.5B / 1500-token prefix is the SMALL end. Prefill grows with model size and
prefix length, so on larger models / longer shared prefixes this saving dominates latency —
which is why the literature reports ~7x TTFT / ~15x throughput from KV reuse. That gap is the
entire economic case for LMCache (share the cache across pods) and the router (send each
request to the pod that already holds its prefix).
