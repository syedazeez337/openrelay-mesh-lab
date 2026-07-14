#!/usr/bin/env bash
# One switch for the whole OpenRelay observatory.
#   scripts/mesh.sh start    -> scale up the mesh (lmcache-server + vllm-a + vllm-b, gated) + start the UI
#   scripts/mesh.sh stop     -> stop the UI + port-forwards, scale the mesh to 0 (frees GPU/RAM)
#   scripts/mesh.sh restart  -> stop then start
#   scripts/mesh.sh status   -> what's up right now
# The k3s cluster + Cilium/Hubble + DCGM stay running (they auto-start on boot); this only manages
# the inference mesh and the dashboard. Open http://localhost:8080 after `start`.
set -u
export KUBECONFIG=${KUBECONFIG:-/etc/rancher/k3s/k3s.yaml}
NS=mesh
VENV=/home/aze/openrelay-mesh-lab/.venv/bin
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PIDS=/tmp/openrelay-ui.pids
UILOG=/tmp/openrelay-ui.log

wait_ready(){ # $1=label selector  $2=display name
  # 40 min ceiling: a kubelet image-GC eviction forces a ~20 min re-pull of the 13 GB image.
  for i in $(seq 1 240); do
    r=$(kubectl -n $NS get pod -l "$1" --field-selector status.phase=Running \
        -o jsonpath='{.items[-1:].status.containerStatuses[0].ready}' 2>/dev/null)
    [ "$r" = "true" ] && { echo "    $2 ready"; return 0; }
    if [ $((i % 12)) -eq 0 ]; then  # progress note every ~2 min
      reason=$(kubectl -n $NS get pod -l "$1" -o jsonpath='{.items[-1:].status.containerStatuses[0].state.waiting.reason}' 2>/dev/null)
      echo "    …waiting on $2 ($((i*10))s, state: ${reason:-starting})"
    fi
    sleep 10
  done
  echo "    $2 NOT ready after 40m — check: kubectl -n $NS get pods"; return 1
}

start_mesh(){
  kubectl get nodes >/dev/null 2>&1 || { echo "k3s not reachable (KUBECONFIG=$KUBECONFIG). Is k3s running?"; exit 1; }
  echo "[1/3] lmcache-server (shared KV store, CPU)"
  kubectl -n $NS scale deploy/lmcache-server --replicas=1 >/dev/null
  wait_ready app=lmcache-server lmcache-server || { echo "ABORT: store not up — not starting GPU pods."; exit 1; }
  echo "[2/3] vllm-a (brought up alone — sequential GPU start avoids the KV-block OOM)"
  kubectl -n $NS scale deploy/vllm-a --replicas=1 >/dev/null
  wait_ready instance=a vllm-a || { echo "ABORT: vllm-a not up — not starting vllm-b (avoids dual-engine OOM race)."; exit 1; }
  echo "[3/3] vllm-b"
  kubectl -n $NS scale deploy/vllm-b --replicas=1 >/dev/null
  wait_ready instance=b vllm-b || exit 1
}

start_ui(){
  "$VENV/python" -c "import fastapi,uvicorn,httpx,zmq,msgspec,transformers" 2>/dev/null \
    || { echo "UI deps missing. Install once: $VENV/pip install fastapi uvicorn httpx pyzmq msgspec transformers"; exit 1; }
  local PA PB
  PA=$(kubectl -n $NS get pod -l instance=a --field-selector status.phase=Running -o jsonpath='{.items[-1:].metadata.name}')
  PB=$(kubectl -n $NS get pod -l instance=b --field-selector status.phase=Running -o jsonpath='{.items[-1:].metadata.name}')
  : > "$PIDS"
  nohup kubectl -n $NS port-forward "$PA" 18000:8000 17000:7000 15557:5557 >/tmp/pf-ui-a.log 2>&1 & echo $! >>"$PIDS"
  nohup kubectl -n $NS port-forward "$PB" 18001:8000 17001:7000 15558:5557 >/tmp/pf-ui-b.log 2>&1 & echo $! >>"$PIDS"
  nohup kubectl -n kube-system port-forward svc/hubble-relay 4245:80 >/tmp/pf-ui-hubble.log 2>&1 & echo $! >>"$PIDS"
  sleep 5
  ( cd "$ROOT/ui" && nohup "$VENV/python" -m uvicorn server:app --host 127.0.0.1 --port 8080 --log-level warning >"$UILOG" 2>&1 & echo $! >>"$PIDS" )
  for i in $(seq 1 30); do grep -q 'ready on' "$UILOG" 2>/dev/null && break; sleep 2; done
  echo "    dashboard -> http://localhost:8080   (log: $UILOG)"
}

stop_ui(){
  [ -f "$PIDS" ] && { kill $(cat "$PIDS") 2>/dev/null; rm -f "$PIDS"; }
  pkill -f 'uvicorn server:app' 2>/dev/null
  for lp in 18000 18001; do pkill -f "port-forward .*$lp:8000" 2>/dev/null; done
  pkill -f "port-forward svc/hubble-relay" 2>/dev/null
  echo "    UI server + port-forwards stopped"
}

stop_mesh(){
  kubectl -n $NS scale deploy/vllm-a deploy/vllm-b deploy/lmcache-server --replicas=0 >/dev/null 2>&1
  echo "    vllm-a, vllm-b, lmcache-server scaled to 0 (GPU + RAM freed)"
}

case "${1:-}" in
  start)
    echo "== starting mesh + observatory =="; start_mesh; echo "starting UI…"; start_ui
    echo "== UP =="; kubectl -n $NS get deploy ;;
  stop)
    echo "== stopping observatory + mesh =="; stop_ui; stop_mesh
    echo "== DOWN == (k3s + Cilium + DCGM still running; use 'start' to bring the mesh back)" ;;
  restart) "$0" stop; sleep 3; "$0" start ;;
  status)
    echo "-- deployments --"; kubectl -n $NS get deploy 2>/dev/null
    echo -n "-- UI (localhost:8080): "; curl -s -o /dev/null -w "%{http_code}\n" --max-time 3 http://localhost:8080/ 2>/dev/null || echo "DOWN"
    nvidia-smi --query-gpu=memory.used,memory.free --format=csv,noheader 2>/dev/null | sed 's/^/-- GPU: /' ;;
  *) echo "usage: scripts/mesh.sh {start|stop|restart|status}"; exit 1 ;;
esac
