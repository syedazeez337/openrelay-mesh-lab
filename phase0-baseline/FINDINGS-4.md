# Phase 4 findings — the mesh in Kubernetes with Cilium/Hubble eBPF observability

**Achieved:** the full mesh (router + 2 vLLM pods) running on single-node k3s, GPU time-sliced via
the NVIDIA device plugin, pod network managed by Cilium, and the router->vLLM datapath observed with
Hubble. Plus the two finales: pod-failure demo and `tc netem` latency injection.

## What runs
- k3s v1.36.2 (flannel + kube-proxy off), Cilium 1.19.1 (kube-proxy replacement) + Hubble.
- NVIDIA device plugin with time-slicing: 6 GB GPU advertised as `nvidia.com/gpu: 2`.
- namespace `mesh`: `vllm-a`, `vllm-b` (Deployments+Services, `vllm/vllm-openai:v0.22.0`, each claims
  1 time-sliced GPU, `--enforce-eager`, 0.40 util), `router` (python:3-slim + router.py via ConfigMap,
  prefix-hash, BACKENDS = vllm Service DNS).

## Resource reality (the RAM fear was overblown)
- k3s + Cilium + Hubble: ~1.5 GB. + 1 vLLM pod -> 8.1 GB free. + 2nd vLLM pod -> **6.1 GB free.**
  The full mesh fits with ~6 GB headroom. GPU: 5061/6144 MiB (both pods).
- **Disk was the real cost:** the `vllm/vllm-openai` image is ~20 GB pulled+extracted (free 55 -> 35 GB).
  The 2nd pod reused the cached image (no second pull). A local registry / slimmer image matters at scale.

## eBPF observability (the Phase-4 point)
`hubble observe --namespace mesh` shows the router's decisions as flows BY POD IDENTITY:
`mesh/router-... -> mesh/vllm-a:8000` and `-> mesh/vllm-b:8000`, matching prefix-hash routing
(alpha/delta->B, beta/gamma->A). Health-probe traffic shows as `(host) -> vllm`. No app changes needed.

## Failover demo (self-heal + an honest router limitation)
Killing `vllm-b`: its Service endpoints dropped to `<none>` immediately and the Deployment recreated
the pod (self-heal). BUT during the outage, requests hashing to the dead shard returned **HTTP 502**
(q2/q3/q5/q8) while survivors returned 200. Lesson: **prefix-hash routing has no health-aware
failover** -- pinning a prefix to a dead pod fails it. Production routers (llm-d) combine prefix
affinity WITH health/load. This is the gap our C.1 router has.

## tc netem (latency injection works)
Found a pod's host veth via `kubectl exec <pod> -- cat /sys/class/net/eth0/iflink` then matching the
ifindex in `ip -o link` (-> `lxc<hash>`). `tc qdisc add dev <veth> root netem delay 500ms` took a
route-matched request from 1.05 s -> 2.05 s (+500 ms each direction); removed cleanly. 40 ms was
invisible against ~1 s inference -- network latency is dwarfed by compute at this scale, the same
lesson as Cluster C. This is the tool to make the router's cross-instance-fetch savings visible.

## Breakages hit and fixed (the "see what breaks" log)
1. **SELinux enforcing** breaks Cilium on Fedora -> `setenforce 0` (reverts on reboot).
2. **Device plugin scheduled 0 pods** -> its nodeAffinity needs GPU-present labels from NFD/GFD;
   fixed by manually `kubectl label node fedora nvidia.com/gpu.present=true`.
3. **~20 GB image pull** dominated the timeline and ate disk; watched with a disk guard.
4. **Router has no failover** (see above) -- design limitation, not a bug.
5. tc netem 40 ms invisible vs inference -> needed 500 ms to demonstrate the mechanism.

## NOT done (deferred, with reasons)
- **LMCache in k8s**: the plain `vllm-openai` image has no lmcache; adding it needs a custom image
  (~another 20 GB build) or pip-at-startup. Cross-instance sharing was already proven on bare host
  (FINDINGS-B). So the k8s pods run plain vLLM; the router/observability/failover/netem story is
  complete without it. Wiring LMCache in-cluster is a stretch.
- Therefore the "tc netem makes the router's cross-instance savings visible" experiment is set up
  (mechanism proven) but not run end-to-end in k8s (would need LMCache in the pods).

## Operational state / cleanup
- k3s auto-starts on boot (~1.5 GB idle) until `/usr/local/bin/k3s-uninstall.sh`.
- SELinux permissive does NOT survive reboot (re-run `sudo setenforce 0`).
- The 2 vLLM pods hold ~6 GB RAM + 5 GB GPU continuously -> `kubectl -n mesh scale deploy/vllm-a
  deploy/vllm-b --replicas=0` to free GPU/RAM while keeping the cluster; or uninstall k3s entirely.
- Detached port-forwards left running: kubectl pf on :18000 (vllm-a), :19000 (router); cilium hubble
  pf on :4245. `pkill -f "port-forward"` to stop.
