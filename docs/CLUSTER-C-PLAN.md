# Cluster C plan — the prefix-aware router (the "brain")

**Concept goal:** put a router in front of the two instances that sends each request to the instance
that already holds its prefix *locally* — converting Cluster B's ~55 ms cross-instance-store hit
into an ~18 ms local hit, and avoiding the store round-trip entirely.

**Why it matters (from FINDINGS-B.md):** local hit ~18 ms < cross-instance hit ~55 ms < miss ~133 ms.
LMCache proved the KV *can* be shared; the router makes sharing rarely necessary by putting the
request where the KV already is.

## Architecture

```
                 client workload (repeated prefixes)
                          |
                    [ router :9000 ]   <- the thing we build
                     /            \        picks backend by prefix
             vLLM A (:8000)   vLLM B (:8001)   both on shared LMCache store
```

The router is a lightweight HTTP proxy (no GPU, ~tens of MB RAM): read the request's `prompt`,
choose a backend, forward the body, stream the response back unchanged.

## We build TWO routers (baseline + smart) so we can measure the difference

1. **Round-robin router (the Phase-1 "cache-blind" baseline).** Alternates A/B ignoring content.
   Repeated prefixes scatter -> each instance re-prefills or fetches cross-instance.
2. **Prefix-aware router (the point of this cluster).** Two designs:
   - **C.1 — simple prefix-hash (recommended first):** route on `hash(first N tokens of prompt)
     % num_backends`. Same prefix -> same backend -> local hit. ~80 lines, no coordination,
     delivers the 55->18 ms win. Blind to partial overlap / eviction / load, and that's fine to start.
   - **C.2 — precise KV-events-aware (advanced, optional):** subscribe to each instance's KV-events
     ZMQ stream, build a prefix index from the `token_ids` in `BlockStored` events, and route by
     longest token-prefix match. This is what llm-d/production-stack do. More complex; using
     `token_ids` (not raw block hashes) sidesteps having to replicate vLLM's exact block-hash fn.

Recommendation: build round-robin + C.1 first (proves the value, low risk), then optionally C.2 to
learn the real mechanism. C.2's event plane is also what Phase 4 (Hubble) will observe.

## KV-events setup (needed for C.2; also sets up Phase 4)

Add to each instance's launch (distinct port per instance so the router can subscribe to each):
```
--kv-events-config '{"enable_kv_cache_events": true, "publisher": "zmq",
                     "endpoint": "tcp://*:5557", "topic": "kv-events"}'   # B uses 5558
```
Event schema (msgpack over ZMQ PUB/SUB): `EventBatch{ts, events[]}` where events are
`BlockStored{block_hashes, parent_block_hash, token_ids, block_size, lora_id}`,
`BlockRemoved{block_hashes}`, `AllBlocksCleared`. A SUB socket per instance decodes these and
updates a `token-prefix -> instance` index. (Not needed for the simple C.1 router.)

## The experiment

Workload: a handful of distinct long prefixes (documents/system prompts), each queried several
times, interleaved — realistic "many users share a few system prompts" shape.

Run the SAME workload through each router and compare, using the metrics harness:
- **round-robin** (baseline): prefixes scatter -> mix of local hits, cross-instance fetches, misses.
- **prefix-aware** (C.1): each prefix pinned to one instance -> mostly local hits.

Measure per instance: TTFT distribution (p50/p95), `prefix_cache_hits` (local) vs
`external_prefix_cache_hits` (cross-instance) counter deltas.

**Success = prefix-aware shows lower TTFT p50/p95 AND a higher local-hit / lower external-hit ratio
than round-robin.** I.e. the router turned cross-instance fetches into local hits.

## Harness / code to build
- `scripts/router.py` — the proxy, with `--policy {round-robin,prefix-hash}` (and later `kv-events`).
- `scripts/workload.py` — generate + drive the repeated-prefix workload through a given endpoint,
  report TTFT distribution and per-instance local/external hit deltas.
- (C.2 only) `scripts/kv_event_sub.py` — ZMQ SUB + msgpack decode, builds the prefix index.

## Risks & notes
- **RAM is fine here** — the router/subscriber are lightweight (no GPU, tiny RAM). The two vLLM
  instances remain the ceiling; same enforce-eager / 0.40-util / PYTHONHASHSEED=0 config as Cluster B.
- **Streaming passthrough**: the router must stream SSE through without buffering (so TTFT is real).
  Prefer an async proxy; verify first token flushes promptly.
- **C.2 tokenizer/hashing fragility**: matching vLLM's view requires the same tokenizer and
  consistent hashing (PYTHONHASHSEED=0 already set). Using `token_ids` from events avoids
  replicating the block-hash function; still needs the HF tokenizer for the incoming prompt.
- **Determinism**: fix the workload seed so round-robin vs prefix-aware see identical requests.

## Open decisions
- **Build vs deploy** — build our own router (learn-first; recommended) vs deploy production-stack's
  router. Recommend build; optionally compare against production-stack later.
- **How far to go** — stop at C.1 (simple, proves the win) or push to C.2 (precise, the real
  mechanism + Phase-4 event plane). Recommend: land C.1 first, decide on C.2 after seeing results.

## STATUS: C.1 DONE (2026-07-13)
Round-robin baseline vs prefix-hash router, 40-req repeated-prefix workload. Prefix-hash
**eliminated cross-instance fetches (9.6% -> 0%)** and raised local hits (79.7% -> 89.6%); TTFT win
modest on localhost (mean 45->41 ms) because cross-instance fetch is cheap without real network
distance -- Phase 4 `tc netem` is what makes that payoff visible. Full writeup + the load-balance
tradeoff in `phase0-baseline/FINDINGS-C.md`. Built `scripts/router.py` + `scripts/workload.py`.
Pending decision: C.2 (precise KV-events router) vs move to Phase 4 (k8s + Cilium/Hubble).
