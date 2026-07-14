# Cluster B plan — shared KV cache across instances (LMCache)

**Concept goal:** prove that one vLLM instance can reuse a prefix that a *different* instance
prefilled — the core mechanism of the mesh. Measured by the `external_prefix_cache_hits_total`
counter (the cross-instance one that sat at 0.0 in Cluster A Step 4).

**Approach:** do this on the **bare host first** (three processes, no Kubernetes). Learn LMCache
cleanly with less RAM and faster iteration; move it into k8s later in Phase 1/2. A mesh is logical,
so two host processes demonstrate cross-instance sharing exactly as two pods would.

## Why a shared server (the key realization)

vLLM's own prefix cache lives in *one* process's GPU memory. Two separate vLLM instances can't see
each other's cache. LMCache bridges them by putting KV in a **centralized store** both attach to.
For cross-instance sharing the local-CPU backend is NOT enough — we need `lmcache_server`.

## Architecture (adapted to our single 6 GB GPU)

```
        lmcache_server  (localhost:65432, KV store in host RAM)
              ^                 ^
              | LMCacheConnectorV1 (kv_both)
      vLLM A (:8000)      vLLM B (:8001)     <- both on GPU 0, 0.5B each
```

Upstream docs use two GPUs + an 8B model; we adapt: both instances share GPU 0
(`CUDA_VISIBLE_DEVICES=0`), Qwen2.5-0.5B, `--gpu-memory-utilization 0.4` each (~2.4 GB × 2 = 4.8 GB
< 6 GB).

## Config

`manifests/lmcache_config.yaml`:
```yaml
chunk_size: 256
local_cpu: true
remote_url: "lm://localhost:65432"
remote_serde: "cachegen"
max_local_cpu_size: 2      # cap host RAM used by the local hot tier (GB) -- RAM is tight
```

Launch (all three processes need the SAME hash seed or cross-instance lookups miss):
```
# 1) shared store
PYTHONHASHSEED=0 lmcache_server localhost 65432

# 2) instance A
PYTHONHASHSEED=0 LMCACHE_CONFIG_FILE=manifests/lmcache_config.yaml \
VLLM_USE_FLASHINFER_SAMPLER=0 CUDA_VISIBLE_DEVICES=0 \
vllm serve Qwen/Qwen2.5-0.5B-Instruct --port 8000 \
  --gpu-memory-utilization 0.4 --max-model-len 4096 \
  --kv-transfer-config '{"kv_connector":"LMCacheConnectorV1","kv_role":"kv_both"}'

# 3) instance B -- identical except --port 8001
```
(`--kv-events-config` / ZMQ is NOT needed here; that's for the router in Cluster C.)

## The experiment

1. Build a fresh, never-seen prefix P.
2. Send P to **A** -> A prefills (miss) and writes P's KV to the LMCache server.
3. Send P to **B** -> B queries the server, pulls P's KV -> **external cache hit**. B's TTFT is
   low even though B never prefilled P.
4. Control: send a different fresh prefix Q straight to **B** (no priming) -> miss, high TTFT.

Success = on B, `external_prefix_cache_hits_total` climbs and primed-P TTFT << control-Q TTFT.

## Harness change (the promised one-function extension)

`measure.py` gains:
- `--port` (target A or B),
- `--external` (also read `external_prefix_cache_{queries,hits}_total`),
so we can measure B's cross-instance hit rate. Plus a small `measure_cross.sh` that primes A then
measures B (primed vs control).

## Resource budget & risks

| Risk | Detail | Mitigation |
|---|---|---|
| **LMCache <-> vLLM version compat** (#1) | Documented RUNTIME init failures on mismatched pairs (LMCache issues #1768/#2290, vllm #26452). No published version matrix. | **RESOLVED 2026-07-13.** LMCache 0.5.1 installed into vllm-lab venv; vllm 0.22.0 + torch 2.11 untouched. Runtime smoke test PASSED end-to-end: one vLLM 0.22 instance + `LMCacheConnectorV1` reached `Application startup complete`, LMCache logged `initialized ... vllm version 0.22.0` + `NONE_HASH ... from vLLM (>= PR#20511)` (API handshake OK), and served a real generation. Compatible pair = **vLLM 0.22.0 + LMCache 0.5.1**. Benign warning: LMCache not `SupportsHMA` -> vLLM disables hybrid KV mgr (no effect on Qwen2.5, no sliding-window/Mamba). |
| **Host RAM** (~10 GB free) | 2 vLLM procs + server + client | Stop the Cluster A server first; bring up sequentially watching `free -h`; `max_local_cpu_size: 2` caps the store. |
| **GPU 6 GB** | 2×0.4 util = 4.8 GB | Watch `nvidia-smi`. NOTE: CUDA-graph memory profiling makes *effective* util ~0.05 lower than requested (observed 0.30 -> 0.25), and it needs the card otherwise-empty (a coexisting server caused a `No available memory for cache blocks` abort at 0.3). So: run the two instances on an empty card, start ~0.42-0.45 each, tune during bring-up; reduce `--max-model-len` if KV headroom is slim. |
| **Hash consistency** | Mismatched seeds -> cross lookups silently miss | `PYTHONHASHSEED=0` on ALL THREE processes. |
| **Transfer correctness** | External hit may read 0 if connector misconfigured | Verify `external_prefix_cache_hits_total > 0` before trusting anything. |

## Prerequisites before executing
- [x] Cluster A vLLM server stopped; GPU free (12 MiB).
- [x] LMCache 0.5.1 installed into `~/vllm-lab/.venv`; compatibility with vLLM 0.22.0 verified end-to-end (smoke test).
- [x] Extend `measure.py` for `--port` and `--external` counters.
- [x] Write `manifests/lmcache_config.yaml` (cross-instance) + `measure_cross.py` + start/teardown scripts.

## STATUS: DONE (2026-07-13)
Cross-instance sharing proven end-to-end. B reused A's prefix via the store (external hit 99.8%).
Three-tier TTFT: local hit ~18 ms / cross-instance hit ~55 ms / miss ~133 ms. Full writeup +
gotchas in `phase0-baseline/FINDINGS-B.md`. Config that works: `--enforce-eager`, 0.40 util,
`PYTHONHASHSEED=0`, NO expandable_segments. Next: Cluster C (prefix-aware router) to turn the
55 ms cross-instance hit into an 18 ms local hit.

## Open decisions
- **Bare host vs k8s now** — recommend bare host (this plan). K8s at Phase 1/2.
- **Backend: `lmcache_server` vs Redis** — recommend `lmcache_server` (simplest, matches docs).

## Execution runbook (next step)

Bring-up is gated: verify each component before starting the next, because the live risks are
now RAM/GPU sizing and silent mis-sharing (an instance falling back to local-only cache).

### B.1 Prep (no servers — safe, do first)
1. Extend `scripts/measure.py`: `--port` (target A or B) and `--external` (also read
   `external_prefix_cache_{queries,hits}_total`). One-function change.
2. Write `manifests/lmcache_config.yaml` (cross-instance): `chunk_size: 256`, `local_cpu: true`,
   `max_local_cpu_size: 2`, `remote_url: "lm://localhost:65432"`, `remote_serde: "cachegen"`.
3. Write launch scripts (`start_store.sh`, `start_instance.sh <name> <port>`), an orchestrator,
   and a `teardown.sh`; plus `measure_cross.sh` (prime A -> measure B primed vs control).

### B.2 Bring up one at a time, gate after each
- **Gate 1 — store:** `PYTHONHASHSEED=0 lmcache_server localhost 65432`; confirm it listens on 65432.
- **Gate 2 — instance A** (`:8000`, empty card, `--gpu-memory-utilization 0.45`, `PYTHONHASHSEED=0`,
  `LMCACHE_CONFIG_FILE=manifests/lmcache_config.yaml`): confirm `Application startup complete`,
  `/health` 200, and **log shows a RemoteBackend connected to `lm://localhost:65432`** (not just
  `LocalCPUBackend` — that would mean silent local-only, no sharing). Check `free -h` + `nvidia-smi`.
- **Gate 3 — instance B** (`:8001`, same config): same checks. Confirm combined GPU < 6 GB and RAM ok.
  If KV headroom is slim, drop `--max-model-len` (e.g. 2048) rather than raising util into OOM.

### B.3 The experiment
1. Baseline: `measure.py --port 8001 --external` -> external hits should read 0.
2. Prime: send a fresh prefix **P** to **A** (A prefills, writes P's KV to the store).
3. Measure **B** on **P**: expect **external cache hit** -> `external_prefix_cache_hits_total` on B
   climbs off zero, TTFT low despite B never prefilling P.
4. Control: fresh prefix **Q** straight to **B** -> miss, high TTFT.

**Success = external hits move off zero AND primed-P TTFT << control-Q TTFT on B.**

### B.4 Record
`phase0-baseline/` sibling `FINDINGS-B.md`: numbers + whether the cross-instance win materialized,
and the cost observed (network/serialization to pull KV from the store) — which motivates the
router in Cluster C (route to the instance that already holds the prefix, avoid the copy).
