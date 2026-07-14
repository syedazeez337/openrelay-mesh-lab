# Cluster B findings — cross-instance KV reuse via shared LMCache (bare host)

**Setup (3 processes, one host, one 6 GB GPU):** `lmcache_server` (shared store, :65432) +
two vLLM 0.22.0 / Qwen2.5-0.5B instances, each `LMCacheConnectorV1` `kv_role=kv_both` attached to
the store. `--enforce-eager`, `--gpu-memory-utilization 0.40`, `PYTHONHASHSEED=0` on all three.

## Result: cross-instance sharing CONFIRMED
Prime instance A with a fresh prefix P, then send P to instance B. B reused A's KV:
- `external_prefix_cache_hits_total` on B += **1536 / 1539 queried = 99.8%** (was 0.0 in Cluster A).
- Control (fresh Q straight to B): external hits += 0. Clean contrast.

## THE key finding — a three-tier TTFT hierarchy
Same 0.5B model, ~1500-token prefix, measured client-side (median over runs):

| scenario | TTFT | what happens |
|---|---|---|
| **local prefix hit** (Cluster A) | **~18 ms** | KV already in this instance's GPU |
| **cross-instance hit** (this cluster) | **~55 ms** | KV fetched from the shared store (serialize + transfer to GPU) |
| **miss** (full prefill) | **~133 ms** | recompute the whole prefix |

Cross-instance sharing recovers most of the prefill cost (**133 -> 55 ms, ~2.4x**), but the store
fetch still costs **~37 ms more than a local hit**.

## Why this motivates the router (Cluster C)
The gap between 55 ms (fetch from store) and 18 ms (already local) is pure avoidable overhead.
A prefix-aware router sends the request to the instance that ALREADY holds the prefix locally,
turning a 55 ms cross-instance hit into an 18 ms local hit and skipping the store round-trip
entirely. LMCache proves the KV *can* be shared; the router makes sharing rarely necessary.

## Gotchas learned (hardware/config — all now baked into the scripts)
1. **Two 0.5B instances at 0.45 util OOM the 6 GB card** — the 2nd dies in the sampler warmup
   (`torch.OutOfMemoryError`, ~101 MiB free). Fix: `--enforce-eager` (drops CUDA graphs) +
   `0.40` util -> 2542 MiB each, both fit (5069 MiB combined).
2. **`PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True` is REJECTED with the LMCache connector** —
   vLLM validation error: the VMM allocator can remap/invalidate pinned KV memory. Do not set it.
3. **Killing a vLLM instance can orphan a `VLLM::EngineCore` child + a multiprocessing
   resource_tracker** that keep holding VRAM; a `pkill -f "vllm serve"` misses them. teardown.sh
   now also reaps `VLLM::EngineCor`. (Driver reclaims the CUDA context ~1 s after the kill.)
4. **`PYTHONHASHSEED=0` on all 3 processes** is required or cross-instance token hashes won't match.
5. **RAM is the real ceiling**: 2 instances + store ~= 12 GiB used, ~3 GiB free. Works, no margin.

## Metric caveats
TTFT here is client-side (per docs/METRICS.md), stable across 3 repeats (primed 50-59 ms,
control 131-134 ms). The `external_*` counter (1536 hits) is the unconfounded proof; TTFT deltas
are single-shot-per-run but consistent. Localhost store = no real network latency; real mesh nodes
(Phase 4 `tc netem`) would make the cross-instance fetch cost visibly higher, widening tier 2 vs 1.
