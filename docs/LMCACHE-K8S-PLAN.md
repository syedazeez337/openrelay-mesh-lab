# LMCache in Kubernetes — wiring the shared KV store into the mesh

**Concept goal:** reproduce the bare-host cross-instance sharing (FINDINGS-B) *inside* the k3s
cluster. FINDINGS-4 deferred this because `vllm/vllm-openai` ships no lmcache and a custom build
looked like ~20 GB of work. The prebuilt `lmcache/vllm-openai` image removes that blocker.

## The correction that motivated this

"LMCache server **on GPU**" is the misconception. LMCache's job is to move KV *off* scarce GPU
VRAM into a larger, cheaper tier. In this cluster we had **no LMCache at all** — pods ran plain
`vllm/vllm-openai:v0.22.0`, no `--kv-transfer-config`, no cache-server pod. The store is a
**CPU-only** service (vLLM production-stack's `cacheserverSpec` requests CPU+RAM, never a GPU).

```
GPU VRAM (vLLM prefix cache) --offload--> CPU RAM (lmcache local_cpu) --spill--> shared store
   in the vllm-a/vllm-b pods                per-pod hot tier              lmcache-server (CPU pod)
```

## Image decision

`lmcache/vllm-openai:v0.5.1` — pinned. Bundles **vLLM 0.24.0 + LMCache 0.5.1** (verified via
`pip show` inside the pod).
- LMCache **0.5.1** is the exact version proven compatible on bare host (CLUSTER-B-PLAN risk #1,
  RESOLVED). The image is a matched vLLM+LMCache pair by construction.
- **Tag trap (learned the hard way):** do NOT use `v0.5.1-cu129`. That variant bundles a CUDA 12.9
  toolkit, but the vLLM 0.24 wheel inside every tag is built for **CUDA 13** (`libcudart.so.13`),
  so cu129 crashes the GPU pods with `ImportError: libcudart.so.13`. The CPU-only cache server
  survives it (never imports the CUDA platform), which masks the bug until a GPU pod starts. The
  plain `v0.5.1` tag is the default CUDA-13 build and matches the host's 13.2 driver.
- Same image for all three roles: two GPU vLLM pods + one CPU cache-server pod (`lmcache_server`).

## Components (all in namespace `mesh`)

| Object | File | GPU? | Notes |
|---|---|---|---|
| `lmcache-config` ConfigMap | `manifests/lmcache-configmap.yaml` | — | lmcache client YAML, mounted into vllm pods |
| `lmcache-server` Deploy+Svc | `manifests/lmcache-server.yaml` | **no** | `lmcache_server 0.0.0.0 65432`, CPU+RAM only |
| `vllm-a` Deploy (updated) | `manifests/vllm-a-lmcache.yaml` | 1 sliced | image swap + `--kv-transfer-config` + configmap |
| `vllm-b` Deploy (updated) | `manifests/vllm-b-lmcache.yaml` | 1 sliced | same |

Client config (`lmcache-configmap.yaml`), matching the proven bare-host config:
```yaml
chunk_size: 256
local_cpu: true
max_local_cpu_size: 2                 # GB cap on per-pod hot tier (RAM is tight)
remote_url: "lm://lmcache-server:65432"   # the shared store -- makes it a MESH
remote_serde: "cachegen"
```

vLLM pod additions:
- args: `--kv-transfer-config={"kv_connector":"LMCacheConnectorV1","kv_role":"kv_both"}`
- env: `LMCACHE_CONFIG_FILE=/etc/lmcache/lmcache.yaml`, `PYTHONHASHSEED=0`,
  `VLLM_USE_FLASHINFER_SAMPLER=0`
- keep: `--enforce-eager`, `--gpu-memory-utilization=0.40`, `--max-model-len=4096`

## Proven gotchas carried from bare host (FINDINGS-B)

1. `PYTHONHASHSEED=0` on **all** pods (server + both vLLM) or cross-instance token hashes won't match.
2. `--enforce-eager` + 0.40 util so two 0.5B replicas fit 6 GB (CUDA graphs OOM the 2nd).
3. Do **not** set `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True` — rejected with the connector.
4. Verify a **RemoteBackend** connects in each vLLM log (not silent LocalCPU-only = no sharing).

## Gated bring-up (verify each before the next)

- **Gate 0 — server:** apply configmap + server. `lmcache-server` pod Running; `pip show vllm lmcache`
  confirms the matched pair; server logs "listening" on 65432.
- **Gate 1 — vllm-a:** scale to 1. `/health` 200, log shows RemoteBackend -> `lm://lmcache-server:65432`.
  Check `free -h` + GPU.
- **Gate 2 — vllm-b:** scale to 1. Same checks; combined GPU < 6 GB, RAM has margin.
- **Gate 3 — proof:** prime a fresh ~1500-tok prefix P on A, send P to B ->
  `external_prefix_cache_hits_total` on B climbs off zero. Control fresh Q to B -> stays 0.
  Success = external hits move off zero on B (the unconfounded proof from FINDINGS-B).

## Rollback
Re-apply the plain manifests (`vllm-a.yaml`, `vllm-b.yaml`) and delete the server:
`kubectl -n mesh delete -f manifests/lmcache-server.yaml`.

## Resource budget
- RAM: server ~1-2 GB + 2 vLLM ~3 GB each + router; ~4 GB free expected. Watch `free -h`.
- GPU: 2 x 0.40 enforce-eager ~5 GB of 6 GB.
- Disk: one ~13 GB image pull (55 GB free). All three pods share the one cached image.

## STATUS: DONE (2026-07-13)
All four gates passed. Cross-instance KV reuse proven in-cluster: B reused A's KV via the shared
`lmcache-server` at **99.9%** (external_hits +1536 vs +0 control). TTFT was a tie (known 0.5B / pod
-network caveat) — the structural counter is the proof. Full writeup + every breakage in
`phase0-baseline/FINDINGS-5.md`. Config that works: image `v0.5.1` (CUDA-13, NOT cu129),
`kv_buffer_size=256MB`, sequential bring-up, `PYTHONHASHSEED=0`. Next (optional): re-point the
router at the LMCache pods + `tc netem` to make the TTFT win visible.
