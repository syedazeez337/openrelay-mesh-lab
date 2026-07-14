# Cluster C findings — the prefix-aware router (bare host)

**Setup:** a lightweight streaming HTTP router (`scripts/router.py`, :9000) in front of the two-instance
LMCache mesh (A :8000, B :8001). Workload (`scripts/workload.py`): 4 distinct ~1500-token documents,
each queried 10x with a short varying question, shuffled = 40 requests. Same workload shape run
through each router policy; DIFFERENT seed per policy (fresh docs) so prior caching can't leak.

## Result

| metric | round-robin (baseline) | prefix-hash | meaning |
|---|---|---|---|
| **external (cross-instance) hits** | **9.6%** | **0.0%** | fetches from the store |
| local hits | 79.7% | 89.6% | KV already on that instance |
| misses (first-touch prefill) | 10.7% | 10.4% | unavoidable, both policies |
| TTFT p50 | 27.1 ms | 26.0 ms | |
| TTFT mean | 45.2 ms | 41.4 ms | |
| TTFT p95 | 173.7 ms | 172.3 ms | dominated by first-touch prefills (both) |

## What it proves
Prefix-aware routing **eliminated cross-instance KV fetches (9.6% -> 0%)** by pinning each prefix to
one instance; those tokens became local hits (79.7% -> 89.6%). Round-robin scatters a document across
both instances, so the 2nd instance to see it fetches its KV cross-instance; prefix-hash never does.
This is the whole point of the router: keep each prefix's requests where the KV already lives.

## The key caveat (and why Phase 4 exists)
The TTFT win is small here because on **localhost** a cross-instance fetch (~55 ms) is nearly as cheap
as a local hit (~18 ms), so removing it barely moves latency. On a REAL mesh with inter-node latency
(Phase 4 `tc netem`), each eliminated cross-instance fetch would save a full network round-trip -> the
same 9.6%->0% shift would produce a large TTFT win. The structural metric (external hits) is the honest
proof now; the latency payoff needs real network distance to show.

## Tradeoff learned
Prefix-hash improves cache locality but can **imbalance load** (the hash may send more documents to one
instance); round-robin balances perfectly. Production routers (llm-d, production-stack) combine a
prefix-match score WITH load — which is exactly what a precise C.2 router would add.

## What C.1 (this) proves vs. what C.2 would add
- C.1 (prefix-hash): proves the core value — routing to the cache — with ~80 lines, no coordination.
- C.2 (precise, KV-events): subscribe to each instance's KV-events ZMQ stream, index which tokens live
  where, route by longest-prefix match + load. Handles partial overlap, eviction, and balance; and its
  event plane is what Phase 4 (Hubble) observes. Bigger build; optional.

## Gotchas
- Router streaming must pass through unbuffered (Connection: close, flush per SSE line) or TTFT is fake.
- Launching the router via the background-task wrapper flaked (exit 144); `nohup ... & disown` detached
  it reliably.
- Test isolation: caches persist on the servers -> use a different workload seed per policy run.
