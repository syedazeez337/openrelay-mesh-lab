# Research notes — how to build this with no issues

Consolidated from web research on 2026-07-13. Configs are copied verbatim from upstream docs —
do not paraphrase them into code. Verify each against the installed tool version before use;
these are point-in-time findings.

## Version / compatibility snapshot

- **vLLM** — installed 0.22.0. KV Offloading Connector (async, pluggable) landed in 0.11.0
  (Jan 2026); Connector API v0.9.0+. 0.22 is newer, so the KV-connector + KV-events paths exist.
- **LMCache** — graduated to production Jan 2026 (used by GKE Inference, CoreWeave, Cohere).
  KV connector interface is `LMCacheConnectorV1`. CPU RAM is a *storage backend* (hot cache,
  pinned memory) — distinct from vLLM's CPU *compute* backend.
- **Cilium** — CLI 0.19.2, image v1.19.3 present; docs current at 1.19.x. Supports kube-proxy
  replacement on k3s.
- **k3s** — not installed yet. Flannel + kube-proxy must be disabled for Cilium.
- **NVIDIA device plugin / GPU operator** — provides time-slicing; no memory/fault isolation.

## Seam 1 — k3s + Cilium (Phase 1 & 4)

Install k3s with its default networking OFF so Cilium can own it:
```bash
curl -sfL https://get.k3s.io | INSTALL_K3S_EXEC="\
--flannel-backend=none \
--disable-network-policy \
--disable-kube-proxy \
--disable=traefik \
--cluster-cidr=10.42.0.0/16 \
--service-cidr=10.43.0.0/16" sh -
```
Then install Cilium via Helm with `kubeProxyReplacement=true` and the k3s API-server endpoint.

**Gotchas**
- Node stays `NotReady` until Cilium is installed — this is normal, not a failure.
- Cilium `CrashLoopBackOff` almost always means flannel wasn't disabled. Fix: stop k3s,
  `rm -rf /var/lib/cni/ /etc/cni/net.d/*`, restart.
- Run `cilium status` + `cilium connectivity test` before deploying any workload.

## Seam 2 — k3s + NVIDIA GPU + time-slicing (Phase 1)

- NVIDIA Container Toolkit must be installed; k3s's **containerd** needs the `nvidia` runtime.
  k3s auto-detects the toolkit and writes a runtime entry, but verify
  `/var/lib/rancher/k3s/agent/etc/containerd/config.toml` has the `nvidia` runtime.
- Device plugin advertises the GPU as `nvidia.com/gpu`. Time-slicing config makes ONE physical
  GPU present as N schedulable `nvidia.com/gpu` units so multiple pods schedule onto it.
- **No memory isolation** between time-sliced replicas — the 6 GB is a shared pool. The
  `--gpu-memory-utilization` cap on each vLLM pod is what prevents the 2nd pod OOMing on load.
  Target ~0.42 per pod for two 0.5–0.6B replicas.

**Gotchas**
- Reboot after installing nvidia-container-runtime has resolved detection issues for others.
- Driver/k3s-version mismatches have caused breakage historically — pin known-good versions,
  don't blind-upgrade mid-project.
- CDI (Container Device Interface) support for containerd+k3s exists but is thinly documented;
  prefer the classic runtime path first.

## Seam 3 — vLLM KV events + LMCache connector (Phases 2 & 3)

The exact flags (from LMCache docs — the router in Phase 3 subscribes to these events):
```bash
vllm serve Qwen/Qwen3-0.6B \
  --kv-transfer-config '{"kv_connector":"LMCacheConnectorV1", "kv_role":"kv_both"}' \
  --kv-events-config '{"enable_kv_cache_events": "True", "publisher": "zmq", "topic": "kv-events"}'
```
- `--kv-transfer-config` wires LMCache as the KV connector (`kv_role: kv_both` = this worker both
  produces and consumes KV).
- `--kv-events-config` turns on the ZMQ event stream the router reads.
- On the LMCache side: set `enable_kv_events: true` in LMCache YAML. With multiple workers, set a
  non-default hash: `pre_caching_hash_algorithm: sha256_cbor_64bit` so hashes match across workers.
- Subscribers receive `BlockStored` events (block hashes, parent hash, token IDs, block size,
  LoRA id, storage medium). This is exactly the signal a prefix-aware router scores on.

**Model note:** docs use `Qwen/Qwen3-0.6B` / `Qwen3-0.6B`; we have `Qwen2.5-0.5B-Instruct` cached.
Either fits; confirm which the router-path decision wants before committing.

## Seam 4 — LMCache multi-replica sharing (Phase 2)

- vLLM production-stack is the K8s-native path: two vLLM replicas + a single-replica LMCache
  cache server; replicas share KV over the cache server.
- `--kv-transfer-config '{"kv_connector":"LMCacheConnectorV1","kv_role":"kv_both"}'` on each
  replica; a shared LMCache backend (CPU RAM hot cache → optional disk/redis).
- **CPU-compute fallback caveat (unverified):** the design's fallback (one GPU pod + one CPU
  *compute* pod) is NOT confirmed to emit KV events / support the LMCache connector on the CPU
  backend. Test event emission on a CPU-compute pod before building Phase 2+ on it. Default to
  two CUDA pods.

## Observability (Phase 4)

- ZMQ KV-events and LMCache transfers are TCP flows on the pod network → Hubble observes them as
  L3/L4 (and L7 if enabled) flows, same on one host as across hosts.
- `tc qdisc add dev <veth> root netem delay 40ms` on a pod's veth simulates the WAN hop, giving
  the router's TTFT-prediction term something to predict.

## Sources

- vLLM KV events / LMCache: https://docs.lmcache.ai/production/kv_cache_events.html
- LMCache guide: https://knightli.com/en/2026/06/25/lmcache-vllm-kv-cache-guide/
- LMCache K8s deploy: https://docs.lmcache.ai/production/kubernetes_deployment.html
- production-stack sharing KV: https://docs.vllm.ai/projects/production-stack/en/latest/use_cases/sharing-kv-cache.html
- production-stack semantic routing: https://docs.vllm.ai/projects/production-stack/en/latest/use_cases/semantic-router-integration.html
- llm-d KV-aware routing: https://developers.redhat.com/articles/2025/10/07/master-kv-cache-aware-routing-llm-d-efficient-ai-inference
- Cilium on k3s: https://docs.cilium.io/en/stable/installation/k3s/  +  https://oneuptime.com/blog/post/2026-03-14-install-cilium-on-k3s/view
- k3s GPU workloads: https://oneuptime.com/blog/post/2026-03-20-k3s-gpu-workloads/view
- NVIDIA time-slicing: https://docs.nvidia.com/datacenter/cloud-native/gpu-operator/latest/gpu-sharing.html
- vLLM on k8s: https://docs.vllm.ai/en/stable/deployment/k8s/
