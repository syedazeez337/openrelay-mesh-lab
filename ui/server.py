#!/usr/bin/env python3
"""KV Cache Observatory — live backend for the 2xvLLM + LMCache mesh dashboard.

Runs on the host (vllm-lab venv: fastapi+uvicorn+httpx+pyzmq+msgspec+transformers).
Talks to both pods via port-forwards set up by scripts/run_ui.sh:
  A: :18000 vLLM, :17000 LMCache API, :15557 kv-events ZMQ
  B: :18001 vLLM, :17001 LMCache API, :15558 kv-events ZMQ

Endpoints:
  GET  /              -> the dashboard (ui/dashboard.html wrapped as a full page)
  GET  /api/stream    -> SSE: 'block' (decoded KV blocks) + 'metrics' (per-pod + store)
  POST /api/submit    -> streams the completion; classifies which tier served it
"""
import asyncio, json, os, re, time, threading, subprocess
from contextlib import asynccontextmanager

import httpx, zmq, msgspec
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse, HTMLResponse
from transformers import AutoTokenizer

HERE = os.path.dirname(os.path.abspath(__file__))
MODEL = os.environ.get("OBS_MODEL", "Qwen/Qwen2.5-0.5B-Instruct")
PODS = {
    "a": {"http": "http://localhost:18000", "lm": "http://localhost:17000", "zmq": "tcp://localhost:15557"},
    "b": {"http": "http://localhost:18001", "lm": "http://localhost:17001", "zmq": "tcp://localhost:15558"},
}

subscribers: set[asyncio.Queue] = set()
mainloop: asyncio.AbstractEventLoop | None = None
tok = None

# Resident GPU-cache blocks per pod, tracked from BlockStored/BlockRemoved events.
# vllm:kv_cache_usage_perc is an INSTANTANEOUS gauge (blocks held by in-flight requests);
# idle pods read ~0 because prefix-cached blocks sit on the free list. Event accounting
# is the honest measure of "what is cached in this pod's VRAM right now".
resident_blocks = {"a": 0, "b": 0}
capacity_blocks = {"a": 0, "b": 0}   # discovered from vllm:cache_config_info if present


def broadcast(event: str, data: dict):
    msg = (event, json.dumps(data))
    for q in list(subscribers):
        try: q.put_nowait(msg)
        except Exception: pass


# ---- vLLM KV-events subscriber (per pod, background thread) ----
def zmq_thread(pod: str):
    ctx = zmq.Context.instance()
    s = ctx.socket(zmq.SUB)
    s.connect(PODS[pod]["zmq"])
    s.setsockopt_string(zmq.SUBSCRIBE, "")
    dec = msgspec.msgpack.Decoder()
    while True:
        try:
            parts = s.recv_multipart()
            batch = dec.decode(parts[-1])          # EventBatch -> [ts, events, dp_rank]
        except Exception:
            continue
        events = batch[1] if isinstance(batch, list) and len(batch) >= 2 and isinstance(batch[1], list) else []
        for ev in events:
            if not isinstance(ev, dict):
                continue
            typ = ev.get("type")
            if typ == "BlockStored":
                tids = ev.get("token_ids") or []
                resident_blocks[pod] += len(ev.get("block_hashes") or [])
                text = tok.decode(tids) if (tok and tids) else ""
                payload = {"pod": pod, "type": "stored", "tokens": len(tids),
                           "text": text.replace("\n", " ")[:90], "medium": ev.get("medium", "GPU")}
            elif typ == "BlockRemoved":
                resident_blocks[pod] = max(0, resident_blocks[pod] - len(ev.get("block_hashes") or []))
                payload = {"pod": pod, "type": "removed", "tokens": 0, "text": "evicted", "medium": ev.get("medium", "GPU")}
            elif typ == "AllBlocksCleared":
                resident_blocks[pod] = 0
                payload = {"pod": pod, "type": "removed", "tokens": 0, "text": "all blocks cleared", "medium": "GPU"}
            else:
                continue
            if mainloop:
                mainloop.call_soon_threadsafe(broadcast, "block", payload)


# ---- Cilium/Hubble flow streamer (background thread) ----
# Streams eBPF-observed pod-to-pod flows for namespace `mesh` via `hubble observe --follow`.
# Needs the hubble-relay port-forward on :4245 (set up by scripts/mesh.sh). Fails quietly if absent.
INTERESTING_PORTS = {8000, 65432, 5557}  # vLLM API, LMCache store, KV events

def hubble_thread():
    cmd = ["hubble", "observe", "--server", "localhost:4245",
           "--namespace", "mesh", "--follow", "-o", "json"]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    except FileNotFoundError:
        print("hubble CLI not found — flows panel disabled", flush=True)
        return
    last_sent = 0.0
    for line in proc.stdout:
        try:
            obj = json.loads(line)
            f = obj.get("flow", obj)
            l4 = (f.get("l4") or {}).get("TCP") or {}
            dport = l4.get("destination_port", 0)
            if dport not in INTERESTING_PORTS:
                continue
            now = time.monotonic()
            if now - last_sent < 0.15:      # throttle bursts
                continue
            last_sent = now
            src = (f.get("source") or {}).get("pod_name") or (f.get("IP") or {}).get("source", "?")
            dst = (f.get("destination") or {}).get("pod_name") or (f.get("IP") or {}).get("destination", "?")
            payload = {"src": src, "dst": dst, "port": dport,
                       "verdict": f.get("verdict", ""), "t": f.get("time", "")[11:19]}
            if mainloop:
                mainloop.call_soon_threadsafe(broadcast, "flow", payload)
        except Exception:
            continue


# ---- metric parsing ----
def _sum(text: str, metric: str) -> float:
    tot = 0.0
    for m in re.finditer(rf"^{re.escape(metric)}\{{[^}}]*\}}\s+([0-9.eE+-]+)", text, re.M):
        try: tot += float(m.group(1))
        except ValueError: pass
    return tot

def _first(text: str, metric: str) -> float:
    m = re.search(rf"^{re.escape(metric)}\{{[^}}]*\}}\s+([0-9.eE+-]+)", text, re.M)
    return float(m.group(1)) if m else 0.0

def parse_pod(pod: str, vm: str, lm: str) -> dict:
    q = _sum(vm, "vllm:prefix_cache_queries_total"); h = _sum(vm, "vllm:prefix_cache_hits_total")
    # capacity: num_gpu_blocks label on vllm:cache_config_info (discover once per pod)
    if not capacity_blocks[pod]:
        m = re.search(r'num_gpu_blocks="(\d+)"', vm)
        if m: capacity_blocks[pod] = int(m.group(1))
    res_tok = resident_blocks[pod] * 16
    cap_tok = capacity_blocks[pod] * 16
    return {
        "hit": round(100 * h / q) if q else 0,
        # kv = share of GPU cache holding reusable KV (event-tracked), not the in-flight gauge
        "kv": round(100 * res_tok / cap_tok) if cap_tok else 0,
        "kvres": res_tok, "kvcap": cap_tok,
        "busy": round(100 * _first(vm, "vllm:kv_cache_usage_perc")),  # instantaneous, in-flight
        "stored": int(_sum(lm, "lmcache:num_stored_tokens_total")),
        "lhits": int(_sum(lm, "lmcache:num_hit_tokens_total")),
        "rw": _sum(lm, "lmcache:num_remote_write_bytes_total") / 1e6,
        "rr": _sum(lm, "lmcache:num_remote_read_bytes_total") / 1e6,
    }

async def _get(c: httpx.AsyncClient, url: str) -> str:
    try:
        r = await c.get(url, timeout=3); return r.text
    except Exception:
        return ""

def gpu_used() -> int | None:
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"], timeout=3)
        return int(out.decode().split("\n")[0].strip())
    except Exception:
        return None

async def poll_metrics():
    async with httpx.AsyncClient() as c:
        while True:
            snap = {}
            for pod in ("a", "b"):
                vm = await _get(c, PODS[pod]["http"] + "/metrics")
                lm = await _get(c, PODS[pod]["lm"] + "/metrics")
                snap[pod] = parse_pod(pod, vm, lm)
            held_mb = snap["a"]["rw"] + snap["b"]["rw"]
            store = {"mb": held_mb, "held": f"{snap['a']['stored']+snap['b']['stored']} tok · {held_mb:.1f} MB",
                     "transfers": int((snap["a"]["rr"] + snap["b"]["rr"]) > 0) + 0}
            broadcast("metrics", {"a": snap["a"], "b": snap["b"], "store": store, "gpu": gpu_used()})
            await asyncio.sleep(2)


# ---- request counters for tier classification ----
async def counters(c: httpx.AsyncClient, pod: str) -> dict:
    t = await _get(c, PODS[pod]["http"] + "/metrics")
    return {"ph": _sum(t, "vllm:prefix_cache_hits_total"),
            "eh": _sum(t, "vllm:external_prefix_cache_hits_total")}

def choose(target: str, prompt: str) -> str:
    if target in ("a", "b"):
        return target
    return "ab"[hash(prompt[:256]) % 2]      # prefix-hash


# ---- app ----
@asynccontextmanager
async def lifespan(app: FastAPI):
    global mainloop, tok
    mainloop = asyncio.get_running_loop()
    print("loading tokenizer…", flush=True)
    tok = AutoTokenizer.from_pretrained(MODEL)
    for pod in ("a", "b"):
        threading.Thread(target=zmq_thread, args=(pod,), daemon=True, name=f"kvsub-{pod}").start()
    threading.Thread(target=hubble_thread, daemon=True, name="hubble").start()
    asyncio.create_task(poll_metrics())
    print("ready on http://localhost:8080", flush=True)
    yield

app = FastAPI(lifespan=lifespan)

@app.get("/", response_class=HTMLResponse)
async def index():
    body = open(os.path.join(HERE, "dashboard.html"), encoding="utf-8").read()
    return ("<!doctype html><html lang=en><head><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            "</head><body>" + body + "</body></html>")

@app.get("/api/stream")
async def stream():
    q: asyncio.Queue = asyncio.Queue()
    subscribers.add(q)
    async def gen():
        try:
            yield ": connected\n\n"
            while True:
                event, data = await q.get()
                yield f"event: {event}\ndata: {data}\n\n"
        finally:
            subscribers.discard(q)
    return StreamingResponse(gen(), media_type="text/event-stream")

@app.post("/api/reset")
async def reset():
    """Flush every cache we can clear at runtime: LMCache local + shared remote store,
    and the LMCache counters, on both pods. (vLLM's GPU prefix cache is engine-resident
    on this build — it has no HTTP reset; it evicts LRU or clears on a pod restart.)"""
    out = {}
    async with httpx.AsyncClient(timeout=10) as c:
        for pod in ("a", "b"):
            lm = PODS[pod]["lm"]
            try:
                r1 = await c.delete(lm + "/cache/clear")
                r2 = await c.post(lm + "/metrics/reset")
                out[pod] = {"cache_clear": r1.status_code, "metrics_reset": r2.status_code}
            except Exception as e:
                out[pod] = {"error": str(e)}
    return {"ok": True, "pods": out,
            "note": "LMCache local + shared store + counters cleared. GPU prefix cache is engine-resident (LRU)."}

@app.post("/api/submit")
async def submit(req: Request):
    body = await req.json()
    prompt = body.get("prompt", ""); pod = choose(body.get("target", "a"), prompt)
    async def gen():
        async with httpx.AsyncClient(timeout=120) as c:
            before = await counters(c, pod)
            t0 = time.perf_counter(); ttft = None; ntok = 0
            payload = {"model": MODEL, "prompt": prompt, "max_tokens": 64, "temperature": 0, "stream": True}
            try:
                async with c.stream("POST", PODS[pod]["http"] + "/v1/completions", json=payload) as r:
                    async for line in r.aiter_lines():
                        if not line.startswith("data:"): continue
                        d = line[5:].strip()
                        if d == "[DONE]": break
                        txt = json.loads(d)["choices"][0].get("text", "")
                        if txt:
                            if ttft is None: ttft = (time.perf_counter() - t0) * 1000
                            ntok += 1
                            yield f"data: {json.dumps({'token': txt})}\n\n"
            except Exception as e:
                yield f"data: {json.dumps({'token': f'[error: {e}]'})}\n\n"
            dur = time.perf_counter() - t0
            await asyncio.sleep(0.4)                    # let async store land
            after = await counters(c, pod)
            dh = after["ph"] - before["ph"]; de = after["eh"] - before["eh"]
            if de > 8:   tier, label = "remote", "LMCache remote"
            elif dh > 8: tier, label = "local", "GPU local"
            else:        tier, label = "miss", "prefill"
            done = {"done": True, "pod": pod, "tier": tier, "tierLabel": label,
                    "ttft": round(ttft or 0), "tps": round(ntok / dur) if dur else 0,
                    "hit": int(max(dh, de))}
            yield f"data: {json.dumps(done)}\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream")
