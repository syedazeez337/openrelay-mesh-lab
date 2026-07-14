# Phase 5 findings — LMCache shared KV store IN KUBERNETES (the FINDINGS-4 deferral, closed)

**Achieved:** the cross-instance shared KV cache that FINDINGS-4 explicitly deferred ("LMCache in
k8s ... would need a custom image") is now running in-cluster. Two vLLM pods on the time-sliced
6 GB GPU both attach to a single CPU-only `lmcache-server` pod and reuse each other's KV — proven
by the external-hit counter, exactly as on bare host (FINDINGS-B).

## What runs (namespace `mesh`)
- `lmcache-server` — **CPU-only** pod (no `nvidia.com/gpu`), `lmcache_server 0.0.0.0 65432`,
  image `lmcache/vllm-openai:v0.5.1`. This is the shared store. It is NOT a GPU workload —
  `torch_device_type=cpu` in its logs. (Corrects the "LMCache server on GPU" misconception.)
- `vllm-a`, `vllm-b` — same image, each claims 1 time-sliced GPU, `--enforce-eager`, 0.40 util,
  `--kv-transfer-config` selecting `LMCacheConnectorV1` (`kv_role=kv_both`, `kv_buffer_size=256MB`),
  `LMCACHE_CONFIG_FILE` mounted from the `lmcache-config` ConfigMap, `PYTHONHASHSEED=0`.
- Image bundles a **matched pair: vLLM 0.24.0 + LMCache 0.5.1** (verified via `pip show` in-pod).

## THE proof — cross-instance KV reuse (measure_cross.py via port-forwards)
Prime a fresh ~1500-token prefix P on A (A prefills, writes P's KV to the store), then send P to B:

| scenario | external_hits Δ on B | meaning |
|---|---|---|
| **PRIMED** (P to B, after priming A) | **+1536 / 1537 = 99.9%** | B pulled A's KV from the shared store |
| **CONTROL** (fresh Q to B, no prime) | **+0** | clean contrast — no phantom hits |

Both sides confirm the wiring:
- vLLM logs: `Connected to remote storage at lm://lmcache-server:65432`, then
  `Created backend: LocalCPUBackend` AND `Created backend: RemoteBackend` (both tiers, not
  silent local-only).
- Server logs: `Connected by ('10.0.0.23', ...)` (vllm-a) and `('10.0.0.183', ...)` (vllm-b).

## The TTFT caveat (why the script says "no hit" despite 1536 hits)
`measure_cross.py`'s verdict ANDs external-hits WITH a TTFT win. External-hits passed (1536 vs 0);
TTFT was a **tie**: PRIMED 138 ms ≈ CONTROL 132 ms. At 0.5B scale, fetching 1500 tokens of KV from
the store over the pod network + cachegen deserialize costs ~the same as recomputing the prefill
(~89 ms, FINDINGS-A). So the store round-trip does not lower TTFT here — same lesson as FINDINGS-B
(local hit 18 ms < cross hit 55 ms) and FINDINGS-C. **The structural metric (external hits) is the
honest proof; the latency payoff needs a bigger model / longer prefix, which 6 GB can't host.**
This is exactly why the router exists: route to the pod that already holds the KV locally and skip
the cross-instance fetch entirely.

## Resource reality
- GPU: both engines = **5069 / 6144 MiB** (738 MiB headroom). Same footprint as plain vLLM
  (FINDINGS-4) despite LMCache, because we shrank the connector's CUDA buffer 1 GB -> 256 MB.
- RAM: server ~1-2 GB + 2 vLLM + k3s/Cilium; stayed within the 15 GB box.
- Disk: ONE ~13 GB image (`v0.5.1`) shared by all three pods. 55 -> ~35 GB free.

## Breakages hit and fixed (the "see what breaks" log)
1. **Tag trap `v0.5.1-cu129`**: bundles CUDA 12.9, but the vLLM 0.24 wheel needs CUDA 13
   (`ImportError: libcudart.so.13`). The CPU-only server survives it (never imports the CUDA
   platform), masking the bug until a GPU pod starts. Fix: the default `v0.5.1` tag = CUDA-13 build,
   matches the host's 13.2 driver.
2. **Disk pressure from two coexisting images**: pulling `v0.5.1` while `cu129` was still cached
   hit 97% disk -> `DiskPressure=True` -> `NoSchedule` taint -> pods stuck Pending. kubelet GC then
   over-corrected and evicted BOTH images. The taint went **stale** (stayed True at 55 GB free);
   cleared it manually with `kubectl taint node fedora node.kubernetes.io/disk-pressure:NoSchedule-`
   and kubelet did not re-add it. Lesson: this box fits ONE 13 GB image, not two.
3. **LMCache reserves a 1 GB CUDA buffer per engine** (`kv_buffer_size` default, `kv_buffer_device=cuda`)
   ON TOP of weights. Two engines starting at once at 0.40 util -> `ValueError: No available memory
   for the cache blocks` (same abort as FINDINGS-B). Fix: `kv_buffer_size=268435456` (256 MB, right
   for 0.5B) + **sequential bring-up** (A to Ready, then B) so their memory-profiling passes don't
   collide. Simultaneous start on a shared card is the hazard, gating is the fix.
4. **Model re-downloaded per pod** (~98 s each): pod filesystems are isolated, no shared HF cache
   volume. Tolerable at 0.5B; a shared `emptyDir`/PVC HF cache would remove it at larger scale.
5. Benign: `Could not load 'builtin' from vLLM ... using builtin hash` warning + k8s Service env-var
   warnings (`VLLM_A_PORT_8000_TCP...`). Hashes still matched cross-instance (proven by 1536 hits)
   because both pods share identical config + `PYTHONHASHSEED=0`.

## Operational state / cleanup
- Full LMCache mesh running: `lmcache-server` + `vllm-a` + `vllm-b`, GPU 5069/6144.
- Free GPU/RAM without deleting the cluster:
  `kubectl -n mesh scale deploy/vllm-a deploy/vllm-b lmcache-server --replicas=0`.
- Rollback to plain (no-LMCache) pods: `kubectl apply -f manifests/vllm-a.yaml -f manifests/vllm-b.yaml`.
- Manifests: `lmcache-configmap.yaml`, `lmcache-server.yaml`, `vllm-a-lmcache.yaml`,
  `vllm-b-lmcache.yaml`. Plan: `docs/LMCACHE-K8S-PLAN.md`.

## NOT done (deferred, with reasons)
- **Router in front of the LMCache mesh**: the prefix-aware router (Cluster C / FINDINGS-4) would
  turn each cross-instance fetch into a local hit and make the TTFT win visible. The router pod
  exists (`router-k8s.yaml`) but was not re-pointed at the LMCache pods in this pass.
- **tc netem to expose the fetch cost**: with real inter-pod latency the 55 ms store fetch would
  dominate recompute, flipping the TTFT tie into a router win. Mechanism proven in FINDINGS-4; not
  re-run here.
