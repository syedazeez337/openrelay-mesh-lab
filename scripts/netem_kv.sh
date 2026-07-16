#!/usr/bin/env bash
# netem_kv.sh -- inject emulated network latency/bandwidth on the KV path (the lmcache-server pod's
# host veth), so the crossover study can find where a cross-instance KV fetch stops beating a full
# prefill recompute. This is the FINDINGS-4 tc-netem mechanism, aimed at the STORE veth instead of a
# vLLM veth: only the KV-fetch arm crosses this link, so netem here slows the fetch while leaving a
# local prefill untouched -- exactly the variable the crossover isolates.
#
# The veth is discovered the FINDINGS-4 way: read the pod's eth0 iflink, match that ifindex in the
# host's `ip link` table -> the Cilium `lxc<hash>` veth.
#
# SAFETY: by default this only PRINTS the (sudo) tc commands it would run. Pass --execute to actually
# run them -- intended for the supervised session that has sudo. `show` reads state and runs directly.
#
# Conditions matrix for the sweep (apply one, run scripts/crossover_sweep.py, clear, repeat):
#     delay  in {0, 20, 50, 80} ms          (one-way inter-node latency: same-rack .. cross-region)
#     rate   in {50, 100, 500, 1000} mbit   (link bandwidth: constrained .. fast datacenter)
#
# Usage:
#   scripts/netem_kv.sh show
#   scripts/netem_kv.sh apply <delay_ms> <rate_mbit> [--execute]
#   scripts/netem_kv.sh clear [--execute]
#
# Examples (dry-run first, then --execute in the supervised session):
#   scripts/netem_kv.sh apply 20 100            # prints: sudo tc qdisc replace dev lxcXXXX root netem delay 20ms rate 100mbit
#   scripts/netem_kv.sh apply 20 100 --execute  # actually applies it
#   scripts/netem_kv.sh clear --execute
set -u

NS="${NS:-mesh}"
POD_SELECTOR="${POD_SELECTOR:-app=lmcache-server}"
export KUBECONFIG="${KUBECONFIG:-/etc/rancher/k3s/k3s.yaml}"

EXECUTE=false

# ---- pull --execute out of the args (position-independent) --------------------------------------
ARGS=()
for a in "$@"; do
  if [ "$a" = "--execute" ]; then EXECUTE=true; else ARGS+=("$a"); fi
done
set -- "${ARGS[@]:-}"

discover_veth() {
  local pod ifindex veth
  pod=$(kubectl -n "$NS" get pod -l "$POD_SELECTOR" \
        --field-selector status.phase=Running \
        -o jsonpath='{.items[-1:].metadata.name}' 2>/dev/null)
  [ -n "$pod" ] || { echo "ERROR: no Running pod matching -l $POD_SELECTOR in ns/$NS" >&2; return 1; }
  ifindex=$(kubectl -n "$NS" exec "$pod" -- cat /sys/class/net/eth0/iflink 2>/dev/null | tr -d '[:space:]')
  [ -n "$ifindex" ] || { echo "ERROR: could not read eth0 iflink from pod $pod" >&2; return 1; }
  # Host veth line looks like:  <ifindex>: lxcXXXX@if3: <BROADCAST,...>
  veth=$(ip -o link | sed -n "s/^${ifindex}: \([^@]*\)@.*/\1/p")
  [ -n "$veth" ] || { echo "ERROR: no host veth with ifindex $ifindex (is Cilium the CNI?)" >&2; return 1; }
  echo "$veth"
}

# Print a (sudo) command; run it only under --execute.
run() {
  echo "+ sudo $*"
  if $EXECUTE; then sudo "$@"; fi
}

cmd="${1:-}"
case "$cmd" in
  show)
    VETH=$(discover_veth) || exit 1
    echo "# lmcache-server KV-path veth: $VETH"
    tc qdisc show dev "$VETH"
    ;;
  apply)
    DELAY="${2:-}"; RATE="${3:-}"
    if [ -z "$DELAY" ] || [ -z "$RATE" ]; then
      echo "usage: $0 apply <delay_ms> <rate_mbit> [--execute]" >&2; exit 2
    fi
    VETH=$(discover_veth) || exit 1
    echo "# lmcache-server KV-path veth: $VETH  (delay=${DELAY}ms rate=${RATE}mbit)"
    # `replace` is idempotent: applies whether or not a qdisc is already present.
    run tc qdisc replace dev "$VETH" root netem delay "${DELAY}ms" rate "${RATE}mbit"
    $EXECUTE || echo "# (dry run -- re-run with --execute to apply)"
    ;;
  clear)
    VETH=$(discover_veth) || exit 1
    echo "# lmcache-server KV-path veth: $VETH"
    run tc qdisc del dev "$VETH" root
    $EXECUTE || echo "# (dry run -- re-run with --execute to clear)"
    ;;
  *)
    echo "usage: $0 {show | apply <delay_ms> <rate_mbit> | clear} [--execute]" >&2
    exit 2
    ;;
esac
