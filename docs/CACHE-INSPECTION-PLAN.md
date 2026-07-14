# Cache inspection — "send a prompt, see what's stored where"

Goal: send a prompt and observe (1) what lands in each pod's GPU KV cache, and (2) what lands in
the CPU/remote LMCache tier. Two mechanisms, one per layer (both supported on vLLM 0.24 + LMCache 0.5.1).

## Layer 1 — GPU KV cache per pod  →  vLLM KV cache events
Enable on each vLLM pod:
```
--kv-events-config={"enable_kv_cache_events":true,"publisher":"zmq","endpoint":"tcp://*:5557","replay_endpoint":"tcp://*:5558","topic":"kv-events"}
```
Each pod then PUBLISHes over ZMQ (:5557, replay :5558) these events:
- `BlockStored{ block_hashes, parent_block_hash, token_ids, block_size, lora_id, medium }`
- `BlockRemoved{ block_hashes }`, `AllBlocksCleared`
`token_ids` decoded with the Qwen tokenizer = the actual text whose KV is now in that pod's VRAM.
Subscriber: `scripts/kv_events_sub.py` (ZMQ SUB + msgspec/msgpack, decodes token_ids).

## Layer 2 — CPU/remote LMCache tier  →  LMCache internal API server
Enable in the lmcache ConfigMap:
```yaml
internal_api_server_enabled: True
internal_api_server_port_start: 6999   # scheduler :6999, worker0 :7000
```
Endpoints (per vLLM pod's LMCache worker, port 7000):
- `GET :7000/metrics`  -> Prometheus `lmcache_*` (stored chunks, local/remote hits, evictions)
- `GET :6999/chunk_statistics/status` -> total/unique/duplicate chunks + reuse_rate
  (needs `enable_chunk_statistics: true` too; add only if 0.5.1 accepts it, else rely on /metrics)

## Per-prompt "is THIS prompt cached" (already available, no new config)
- GPU tier: `vllm:gpu_prefix_cache_queries/hits_total` on the pod's :8000/metrics.
- LMCache tier: `external_prefix_cache_queries/hits_total` on the same endpoint.
Send P once (miss, stores it), send P again (hits climb) = proof it was stored, and where.

## Demo tool: scripts/inspect_caches.sh
1. snapshot GPU + external counters on A and B,
2. send prompt P to A,
3. re-read -> show GPU blocks stored on A (usage up, re-send hits) + LMCache chunks stored,
4. send P to B -> external_hits on B climb (P's KV came from the shared store),
5. optionally tail scripts/kv_events_sub.py to see A's BlockStored events live.

## Access (no Service change needed — port-forward straight to the pod)
```
kubectl -n mesh port-forward <vllm-a-pod> 8000:8000 5557:5557 7000:7000
```

## Rollout note
Adding `--kv-events-config` + the lmcache config change = one rollout per pod. Keep it SEQUENTIAL
(A to Ready, then B) — simultaneous restart re-triggers the GPU KV-block OOM (see FINDINGS-5).

## vLLM kv-events wire format (from vllm/distributed/kv_events.py — researched, not guessed)
ZMQ PUB `send_multipart((topic, seq_bytes[8, big-endian], payload))`; `payload = msgspec.msgpack(EventBatch)`.
- `EventBatch` is `array_like=True` -> decodes to a LIST: **`[ts, events, data_parallel_rank]`**
  (events are at index **1**; index -1 is dp_rank, an int — taking `[-1]` was the original bug).
- Each event is `tag=True`, non-array -> a MAP: `{"type":"BlockStored", "block_hashes":[...],
  "parent_block_hash":int|null, "token_ids":[...], "block_size":16, "lora_id":...}`.
  `BlockRemoved` = `{"type":"BlockRemoved","block_hashes":[...]}` (no token_ids). `AllBlocksCleared` too.
- Decode token_ids with the Qwen tokenizer -> the text whose KV is in that pod's VRAM.

## STATUS: DONE (2026-07-13)
Both layers verified end-to-end on the running mesh.
- GPU tier: `scripts/kv_events_sub.py` printed `[BlockStored] 368 tokens -> '[kvfinal-31752] Please
  summarize this text: The lazy dog...'` — the exact fresh prompt, decoded from A's KV events.
- LMCache tier: `scripts/inspect_caches.sh` showed `num_stored_tokens +1536`, `num_remote_write_bytes
  +4.8MB` on A after a prompt, and `external_hits +1536` on B (pulled from the shared server).
- Consistency: A stored +1536 tokens -> B hit exactly +1536; ~1536 tok x 12KiB -> ~4.8MB cachegen (~4x).
Subscriber gotchas baked in: SUBSCRIBE before loading the (slow) tokenizer; `--model none` for a
fast no-decode structure dump.
