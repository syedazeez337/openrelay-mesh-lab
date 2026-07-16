# Mesh Lab — a KV-cache-aware LLM inference mesh on one 6 GB laptop GPU

Two vLLM replicas share a KV cache through **LMCache** behind a **prefix-aware router**, on
single-node **k3s** with the GPU **time-sliced** between pods, the pod network run by **Cilium**
and observed with **Hubble (eBPF)** — all on an RTX 3050 (6 GB) laptop. The same architecture
that KV-aware serving stacks (vLLM production-stack, llm-d, GPU-mesh clouds like OpenRelay) run
at scale, rebuilt small enough to measure every seam and break every component on purpose.

**Every number below was measured on this machine.** Every failure hit along the way is
documented in the findings files, with root cause and fix.

## Headline results

| What was proven | Number | Where |
|---|---|---|
| Prefix caching removes prefill from TTFT | **107 ms → 18 ms TTFT (~6×)** on a ~1500-token cached prefix | [FINDINGS](phase0-baseline/FINDINGS.md) |
| The three-tier KV latency hierarchy | local hit **~18 ms** · cross-instance fetch **~55 ms** · full prefill **~107–133 ms** | [FINDINGS-B](phase0-baseline/FINDINGS-B.md) |
| One replica reuses KV another replica prefilled (in k8s) | **99.9% external hit** (+1536/1537 tokens) on the primed pod, **+0** on the control | [FINDINGS-5](phase0-baseline/FINDINGS-5.md) |
| Prefix-aware routing eliminates cross-instance fetches | **9.6% → 0%** of prefix tokens fetched cross-instance; local hits 79.7% → 89.6% | [FINDINGS-C](phase0-baseline/FINDINGS-C.md) |
| LMCache's cachegen compresses KV in transit | 1536 tokens = **4.8 MB** over the wire vs ~18 MB raw (**~4×**) | [CACHE-INSPECTION](docs/CACHE-INSPECTION-PLAN.md) |
| Router decisions are visible as eBPF network flows | `hubble observe` shows `router → vllm-a/b` by pod identity, zero app changes | [FINDINGS-4](phase0-baseline/FINDINGS-4.md) |

## Architecture

```mermaid
flowchart TB
    C[client workload] --> R

    subgraph k3s ["single-node k3s · Cilium CNI (kube-proxy replacement) · Hubble eBPF observability"]
        R["router pod<br/>prefix-hash / round-robin"]
        R -->|":8000"| A["vllm-a<br/>Qwen2.5-0.5B · 0.40 util"]
        R -->|":8000"| B["vllm-b<br/>Qwen2.5-0.5B · 0.40 util"]
        A <-->|"KV over :65432<br/>(cachegen, ~4× compressed)"| S["lmcache-server<br/>shared KV store · CPU-only pod"]
        B <-->|"KV over :65432"| S
        A -.->|"KV events<br/>ZMQ :5557"| O
        B -.->|"KV events<br/>ZMQ :5557"| O
        O["KV Cache Observatory<br/>live dashboard :8080"]
    end

    subgraph GPU ["one RTX 3050 · 6 GB · time-sliced as nvidia.com/gpu: 2 (no memory isolation)"]
        A2[vllm-a slice] ~~~ B2[vllm-b slice]
    end
    A --- A2
    B --- B2
```

The mesh is *logical*: two pods on one host behave, to the software, exactly like two on separate
machines. What real distance would add is recovered with `tc netem` on the pod veths (injected
latency) and `kubectl delete pod` (failure injection) — both demonstrated in
[FINDINGS-4](phase0-baseline/FINDINGS-4.md).

## Why this architecture exists (the 30-second version)

A cache **miss** costs a full prefill of the prompt prefix (~107 ms for 1500 tokens even on a
0.5B model; it grows with model and prefix size). vLLM's prefix cache removes that — but it is
private to one engine. **LMCache** makes the KV shareable across replicas through a store
(~55 ms to fetch instead of recompute). The **router** then makes sharing rarely *necessary* by
sending each request to the replica that already holds its prefix locally (~18 ms). The
9.6% → 0% cross-instance-fetch result is the router doing exactly that job. On this toy model
over localhost the latency win is small; the *structural* win (fetches eliminated) is what
scales with model size, prefix length, and real network distance.

## What's in here

| Phase | What it proves | Findings |
|---|---|---|
| A — prefix caching on bare vLLM | hit-vs-miss TTFT, counter-verified, measurement pitfalls | [FINDINGS.md](phase0-baseline/FINDINGS.md) |
| B — shared KV across 2 instances (bare host) | cross-instance reuse via `lmcache_server`, the three-tier hierarchy | [FINDINGS-B.md](phase0-baseline/FINDINGS-B.md) |
| C — prefix-aware router | round-robin vs prefix-hash on a repeated-prefix workload | [FINDINGS-C.md](phase0-baseline/FINDINGS-C.md) |
| 4 — the mesh in Kubernetes | k3s + Cilium/Hubble + GPU time-slicing + failover + `tc netem` | [FINDINGS-4.md](phase0-baseline/FINDINGS-4.md) |
| 5 — LMCache in Kubernetes | the shared store as a CPU-only pod; in-cluster cross-instance reuse | [FINDINGS-5.md](phase0-baseline/FINDINGS-5.md) |
| Cache inspection | decoding vLLM's ZMQ KV events — literally reading what's in VRAM | [CACHE-INSPECTION-PLAN.md](docs/CACHE-INSPECTION-PLAN.md) |

```
docs/        plans + research notes (per-seam gotchas, verified configs, sources) + METRICS.md
manifests/   k8s: vllm pods (plain + LMCache), lmcache-server, router, time-slicing, DCGM
scripts/     router.py, workload.py, measure.py, kv_events_sub.py, mesh.sh, teardown …
ui/          KV Cache Observatory — FastAPI + SSE dashboard (live KV blocks, tiers, Hubble flows)
phase0-baseline/  findings + the saved request payloads
```

### Next: the crossover study

Every latency comparison so far tied on localhost — fetching ~1500 tokens of KV costs about what
recomputing the prefill costs (FINDINGS-5). [docs/CROSSOVER-PLAN.md](docs/CROSSOVER-PLAN.md) is the
protocol for the missing finale: sweep `tc netem` (delay × bandwidth) on the store veth and prefix
length to find the **crossover** — the network quality at which a compressed cross-instance KV fetch
stops beating a full prefill recompute (cachegen's ~4× compression should push that point toward
worse networks). Harness ready to run: `scripts/netem_kv.sh` · `scripts/crossover_sweep.py` ·
`scripts/plot_crossover.py`. The prefix-hash router also now has **health-aware failover** (war story
#5), so a dead shard costs a cross-instance fetch instead of a 502 — availability with the cache
locality tradeoff kept honest.

## The KV Cache Observatory

`scripts/mesh.sh start` brings the mesh up (gated, sequential — see war story #3) and serves a
live dashboard at `localhost:8080`: per-pod KV blocks landing/evicting in real time (decoded from
vLLM's ZMQ KV events back to text), prefix-hit and residency meters, the shared store's traffic,
Cilium/Hubble flows, and a per-request verdict of **which tier served it** — GPU-local hit,
LMCache remote fetch, or prefill. "Run cache demo" walks a prompt A → A → B → A so you can watch
all three tiers light up.

## Measurement honesty

Numbers here follow [docs/METRICS.md](docs/METRICS.md): client-side streaming TTFT (never curl's
`time_starttransfer` — it lies on a warm localhost engine), warmup discarded, N≥10 with p50/p95,
`ignore_eos` for comparable decode lengths, and cache hit rates from Prometheus **counter deltas**
rather than single readings. Several dashboard-friendly metrics turned out to measure something
other than what they claim; those are documented where they bit.

## War stories (each cost real hours; each is written up)

1. **The CUDA tag trap** — `lmcache/vllm-openai:v0.5.1-cu129` bundles a CUDA 12.9 runtime, but its
   vLLM wheel links `libcudart.so.13`. The CPU-only store pod runs *fine* on the broken image
   (never imports the CUDA platform), masking the bug until the first GPU pod crashloops.
2. **Disk-pressure spiral** — a second 13 GB image pull → kubelet `DiskPressure` taint → image GC
   evicts *both* images → the taint goes stale and pins the node unschedulable at 55 GB free.
3. **Dual-engine OOM race** — LMCache reserves a 1 GB CUDA buffer per engine on top of weights;
   two engines memory-profiling simultaneously on a shared 6 GB card kill each other. Fix:
   256 MB buffer + strictly sequential bring-up (now enforced by `mesh.sh`).
4. **Rolling-update deadlock on scarce GPU** — RollingUpdate surge waits for a GPU slice the old
   pod will never release. GPU workloads on saturated nodes need `strategy: Recreate`.
5. **Routing without health checks** — prefix-hash pins a prefix to a pod; if that pod dies, those
   requests 502 while Kubernetes self-heals. Production routers score prefix-affinity *and*
   health/load. This lab earned that lesson the honest way, then **fixed it**: the router now marks a
   backend unhealthy on a connect error/timeout or 5xx, re-probes it in the background, and (in
   prefix-hash mode) falls back to the healthiest other backend — so a dead shard costs a
   cross-instance fetch, not a 502. The fallback still *sacrifices cache locality for availability*
   for that request, the same tradeoff llm-d makes; that honesty stays. See
   `scripts/router.py` + `scripts/test_router_failover.py`.
6. **Protocol archaeology** — vLLM's KV-event stream decoded from source (`kv_events.py`), not
   guesswork: msgspec `array_like` batches, tagged event maps, and ZMQ PUB/SUB's
   subscribe-before-publish rule.

## Reproduce

Needs: a CUDA GPU (≥6 GB), k3s + Cilium + NVIDIA device plugin (exact install flags and per-seam
gotchas in [docs/RESEARCH.md](docs/RESEARCH.md) and [docs/PHASE-4-PLAN.md](docs/PHASE-4-PLAN.md)).

```bash
kubectl apply -f manifests/lmcache-configmap.yaml -f manifests/lmcache-server.yaml \
              -f manifests/vllm-a-lmcache.yaml -f manifests/vllm-b-lmcache.yaml
scripts/mesh.sh start            # gated bring-up + dashboard on :8080
# router in front (optional): apply manifests/router-k8s.yaml, port-forward svc/router :9000, then
python3 scripts/workload.py --endpoint http://localhost:9000 --seed 101 --label prefix-hash
```

Bare-host variant (no k8s): `scripts/start_store.sh`, `scripts/start_instance.sh 8000` /
`8001`, `scripts/router.py`, then `scripts/measure.py` / `scripts/measure_cross.py`.

## Next

- **The crossover study (harness ready — see [docs/CROSSOVER-PLAN.md](docs/CROSSOVER-PLAN.md)):**
  `tc netem` on the store path to find *where* a compressed-KV fetch stops beating a full prefill
  recompute. Tooling: `scripts/netem_kv.sh` (sweeps delay×rate on the store veth),
  `scripts/crossover_sweep.py` (cross-instance-fetch vs cold-prefill TTFT × prefix length),
  `scripts/plot_crossover.py`. Turns the structural win (fetches eliminated) into a visible TTFT
  boundary under realistic inter-node latency. Needs a supervised session (sudo for `tc`).
- ~~Health-aware failover in the router~~ **— done** (war story #5): a dead pod now costs a
  cross-instance fetch, not a 502; re-probe returns it to rotation. `scripts/test_router_failover.py`.
- The precise router: subscribe to the KV-event streams, index which prefixes live where, route by
  longest-prefix match + load — what llm-d and production-stack do.
- SGLang on the same workload: RadixAttention's radix-tree prefix reuse vs vLLM's block-hash
  prefix cache, measured head-to-head on this hardware.

## Hardware ceiling (the constraint that shaped everything)

| Resource | Have | Consequence |
|---|---|---|
| GPU | RTX 3050, 6 GB | two replicas via time-slicing; `--gpu-memory-utilization 0.40` + `--enforce-eager` are load-bearing |
| RAM | 15 GB | k3s + Cilium + 2× vLLM + LMCache + router fit with ~6 GB headroom — components brought up one at a time |
| Model | Qwen2.5-0.5B FP16 | small enough for two copies; large enough that a 1500-token prefill is measurable |
