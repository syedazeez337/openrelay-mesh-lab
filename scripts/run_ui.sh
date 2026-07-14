#!/usr/bin/env bash
# Launch the KV Cache Observatory: sets up port-forwards to both vLLM pods
# (vLLM :8000, LMCache API :7000, kv-events ZMQ :5557) and starts the dashboard server.
# Open http://localhost:8080 when it says ready.
set -u
export KUBECONFIG=${KUBECONFIG:-/etc/rancher/k3s/k3s.yaml}
NS=mesh
VENV=/home/aze/openrelay-mesh-lab/.venv/bin
ROOT="$(cd "$(dirname "$0")/.." && pwd)"

# 0) deps (all ship inside the vllm-lab venv)
if ! "$VENV/python" -c "import fastapi,uvicorn,httpx,zmq,msgspec,transformers" 2>/dev/null; then
  echo "Missing deps in $VENV. Install once:"
  echo "  $VENV/pip install fastapi uvicorn httpx pyzmq msgspec transformers"
  exit 1
fi

# 1) find the running pods
PA=$(kubectl -n $NS get pod -l instance=a --field-selector status.phase=Running -o jsonpath='{.items[-1:].metadata.name}')
PB=$(kubectl -n $NS get pod -l instance=b --field-selector status.phase=Running -o jsonpath='{.items[-1:].metadata.name}')
[ -z "$PA" ] || [ -z "$PB" ] && { echo "vllm-a/vllm-b not both Running. Bring the mesh up first:"; \
  echo "  kubectl -n mesh scale deploy/lmcache-server vllm-a vllm-b --replicas=1"; exit 1; }
echo "pods: A=$PA  B=$PB"

# 2) port-forwards (3 ports per pod)
: > /tmp/pf-ui.pids
kubectl -n $NS port-forward "$PA" 18000:8000 17000:7000 15557:5557 >/tmp/pf-ui-a.log 2>&1 & echo $! >>/tmp/pf-ui.pids
kubectl -n $NS port-forward "$PB" 18001:8000 17001:7000 15558:5557 >/tmp/pf-ui-b.log 2>&1 & echo $! >>/tmp/pf-ui.pids
trap 'kill $(cat /tmp/pf-ui.pids) 2>/dev/null' EXIT
sleep 5

# 3) sanity: both vLLMs reachable
for p in 18000 18001; do
  code=$(curl -s -o /dev/null -w "%{http_code}" "http://localhost:$p/health")
  echo "  vLLM :$p /health -> $code"
done

# 4) serve
echo; echo "==> open http://localhost:8080  (Ctrl-C to stop)"
cd "$ROOT/ui"
exec "$VENV/python" -m uvicorn server:app --host 127.0.0.1 --port 8080 --log-level warning
