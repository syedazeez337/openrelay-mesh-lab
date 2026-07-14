# Phase 4 plan — k8s + Cilium/Hubble + tc netem (the observability payoff)

**Goal:** move the mesh onto single-node k3s with Cilium networking, use **Hubble (eBPF)** to *see*
the router/LMCache datapath, inject real latency with **`tc netem`** so the router's win becomes a
visible TTFT drop (resolving the localhost caveat from FINDINGS-C.md), and demo pod-failure reroute.

## Hard constraints found on this box (2026-07-13)
- **No passwordless sudo** -> all privileged steps (k3s install, SELinux, containerd GPU runtime,
  `tc`) are run by hand; configs/manifests are prepared in advance and each command reviewed.
- **SELinux Enforcing** -> Cilium agent fails on Fedora enforcing (cilium#34068). Set permissive for
  the lab: `sudo setenforce 0` (reverts on reboot; a conscious security-posture choice).
- **RAM ceiling (~15 GB, bare mesh already ~12 GB).** k3s + Cilium add ~1.5-2 GB. Full 2-pod GPU mesh
  in k8s is at/over the edge; may only fit via zram swap (slow) or may OOM. This drives the staging
  below: prove the observability plane FIRST with a trivial pod, decide the GPU mesh after.
- **Disk:** 56 GB free. A vLLM container image is large (~10 GB) -> pulling it is a real cost. Consider
  whether to containerize vLLM at all vs. a lighter demonstration (see Stage 4.4 decision).
- cgroup v2 ✓, nft iptables ✓, k3s not installed (clean).

## Staging (each stage gated; stop and reassess between)

### 4.0 Decisions before any install (USER approves)
- SELinux -> permissive for the lab? (needed for Cilium on Fedora)
- Scope: full 2-pod GPU mesh in k8s (RAM-risky) vs. scaled observability demo (lighter). Recommend
  standing up 4.1-4.2 first (cheap), then deciding 4.4 from observed RAM headroom.

### 4.1 Install k3s with Cilium-ready flags (USER, sudo)
```
curl -sfL https://get.k3s.io | INSTALL_K3S_EXEC="\
--flannel-backend=none --disable-network-policy --disable-kube-proxy \
--disable=traefik --write-kubeconfig-mode=644" sh -
```
Node will be `NotReady` until Cilium is installed -- expected. Then point kubectl at
`/etc/rancher/k3s/k3s.yaml`. (k3s auto-installs its SELinux RPM if internet is up.)

### 4.2 Install Cilium + Hubble, validate observability (mostly non-privileged)
```
cilium install --set kubeProxyReplacement=true --set k8sServiceHost=127.0.0.1 --set k8sServicePort=6443
cilium status --wait
cilium hubble enable --ui        # or hubble-relay + `hubble observe`
cilium connectivity test         # sanity (can skip if RAM tight)
```
Validate: deploy a trivial 2-pod app, `hubble observe` their flows. **This alone teaches the eBPF
observability core at low RAM cost** -- the real Phase-4 learning, before any GPU.

### 4.3 NVIDIA device plugin + time-slicing (USER, sudo for containerd)
- Ensure k3s containerd uses the nvidia runtime (NVIDIA Container Toolkit; k3s auto-detects, verify
  `/var/lib/rancher/k3s/agent/etc/containerd/config.toml`).
- Deploy device plugin with time-slicing so one 6 GB GPU advertises N `nvidia.com/gpu`:
  `helm ... nvidia-device-plugin --set-file config.map.config=time-slicing.yaml`
  (`sharing.timeSlicing.resources: [{name: nvidia.com/gpu, replicas: 2}]`).
- Validate: `kubectl describe node | grep nvidia.com/gpu` shows 2.

### 4.4 Put the mesh in pods (DECISION POINT -- driven by RAM observed in 4.2)
Two vLLM pods (`--enforce-eager`, 0.40 util, LMCacheConnectorV1) + LMCache store pod + router pod,
as k8s Deployments/Services, each pod claiming a time-sliced `nvidia.com/gpu`.
- If RAM after 4.2 looks too tight: fall back to a SCALED demo (single vLLM pod + router + a light
  second backend, or lighter stand-in pods) that still exercises Cilium/Hubble + tc netem + failover.
- Container image: reuse a vLLM image + install lmcache, or build minimal. (Disk cost ~10 GB.)

### 4.5 The payoff
- **Hubble** observes the ZMQ/LMCache/router flows between pods (`hubble observe --namespace mesh`).
- **`tc netem`** (USER, sudo) on a pod veth: `tc qdisc add dev <veth> root netem delay 40ms` to model
  inter-node latency. Re-run the Cluster C workload -> the router's 9.6%->0% cross-instance-fetch
  reduction now shows as a real TTFT drop (the FINDINGS-C caveat resolved).
- **Failover:** `kubectl delete pod <vllm>` mid-load -> watch the Service reroute and Cilium drop the
  endpoint in Hubble. The OpenRelay "node failure is a Tuesday" demo, on one host.

## PROGRESS (2026-07-13)
- [x] 4.0 SELinux set permissive (`setenforce 0`; reverts on reboot -> must re-run after any reboot or Cilium breaks).
- [x] 4.1 k3s v1.36.2 installed (flannel + kube-proxy + traefik off). Uninstall: `/usr/local/bin/k3s-uninstall.sh`.
      kubeconfig: `/etc/rancher/k3s/k3s.yaml` (mode 644). k3s is a systemd service (auto-starts on boot).
- [x] 4.2 Cilium 1.19.1 installed (kube-proxy replacement), node `fedora` Ready. Hubble enabled (relay OK).
      VALIDATED: deployed a client->web demo, `hubble observe` showed the full eBPF-captured TCP
      lifecycle (SYN/ACK/PSH/FIN) by pod identity. Observability core works.
- **RAM checkpoint:** full k3s+Cilium+Hubble stack = ~5 GB used, ~10 GB available. Single vLLM pod
  (~4-5 GB) fits comfortably; two vLLM pods (~8-9 GB) fit but tight (little margin, leans on zram).
- [ ] 4.3 NVIDIA device plugin + time-slicing (next; low RAM cost).
- [ ] 4.4 mesh in pods -- SCOPE DECISION pending (see below).
- [ ] 4.5 tc netem + failover.

Operational notes to keep: SELinux permissive does NOT survive reboot (re-run `sudo setenforce 0`);
k3s auto-starts on boot (consumes ~1.5 GB even idle) until uninstalled; `cilium hubble port-forward`
must be running for the `hubble` CLI (localhost:4245).

## Risks
- RAM OOM (primary) -> staged bring-up, watch `free -h`, scaled fallback in 4.4.
- SELinux enforcing breaks Cilium -> permissive.
- k3s is invasive/system-level and needs sudo -> user-run, revertible via `/usr/local/bin/k3s-uninstall.sh`.
- GPU-in-k8s (containerd nvidia runtime) is the fiddliest bit -> validate device plugin before 4.4.
