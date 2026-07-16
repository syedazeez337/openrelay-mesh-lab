#!/usr/bin/env python3
"""Prefix-aware router: a lightweight streaming HTTP proxy in front of the two vLLM instances.

Policies:
  round-robin : alternate backends, ignore content (the cache-blind baseline).
  prefix-hash : hash the prompt's leading text and map it to a fixed backend, so the same
                prefix always lands on the same instance -> local prefix-cache hit.

Health-aware failover (closes the FINDINGS-4 / war-story-#5 gap):
  A backend is marked UNHEALTHY on a connect error/timeout or a 5xx response (reactive, in the
  request path) and is re-probed in the background (GET /health, then /v1/models) every few
  seconds, returning to rotation once it answers.
  - round-robin skips unhealthy backends.
  - prefix-hash, if its hashed backend is unhealthy, FALLS BACK to the healthiest other backend.
    This temporarily sacrifices cache locality for availability -- the same tradeoff llm-d makes
    (prefix-affinity yields to health/load) -- so a dead shard costs a cross-instance fetch, not a
    502. The fallback decision is logged.

Streams the SSE response through unbuffered (Connection: close), so client-side TTFT stays real.
Stdlib only; no GPU, tiny RAM.

Usage: python3 router.py --policy {round-robin,prefix-hash} [--port 9000]
Env:   BACKENDS, PREFIX_CHARS, PROBE_INTERVAL, PROBE_TIMEOUT, REQUEST_TIMEOUT
"""
import argparse
import hashlib
import http.server
import json
import os
import socketserver
import threading
import time
import urllib.error
import urllib.request

# Backends: comma-separated URLs. On the bare host these are localhost ports; in k8s the router
# pod sets BACKENDS to the vLLM Service DNS names (e.g. http://vllm-a:8000,http://vllm-b:8000).
BACKENDS = os.environ.get(
    "BACKENDS", "http://localhost:8000,http://localhost:8001"
).split(",")
PREFIX_CHARS = int(os.environ.get("PREFIX_CHARS", "512"))   # the shared document lives at the START

PROBE_INTERVAL = float(os.environ.get("PROBE_INTERVAL", "3.0"))   # seconds between health re-probes
PROBE_TIMEOUT = float(os.environ.get("PROBE_TIMEOUT", "1.0"))     # per-probe socket timeout
# REQUEST_TIMEOUT is left unset by default: a legitimate first-token (prefill) wait can be seconds,
# and urllib cannot separate connect- from read-timeout, so a blanket timeout would falsely fail a
# slow-but-healthy prefill. Connect errors (dead pod -> connection refused) are caught regardless,
# and the background probe catches a *hung* pod. Set REQUEST_TIMEOUT to opt into a hard per-request
# ceiling.
_rt = os.environ.get("REQUEST_TIMEOUT")
REQUEST_TIMEOUT = float(_rt) if _rt else None


class Router:
    def __init__(self, policy, probe_interval=PROBE_INTERVAL):
        self.policy = policy
        self.probe_interval = probe_interval
        self._rr = 0
        self._lock = threading.Lock()
        # Optimistic default: a backend is healthy until proven otherwise, so traffic flows before
        # the first probe cycle completes.
        self._healthy = {b: True for b in BACKENDS}
        self._hlock = threading.Lock()
        self._probe_thread = None

    # ---- health state ----------------------------------------------------------------
    def is_healthy(self, backend):
        with self._hlock:
            return self._healthy.get(backend, True)

    def mark_unhealthy(self, backend, why):
        with self._hlock:
            was = self._healthy.get(backend, True)
            self._healthy[backend] = False
        if was:
            print(f"[health] {backend} DOWN ({why})", flush=True)

    def mark_healthy(self, backend):
        with self._hlock:
            was = self._healthy.get(backend, True)
            self._healthy[backend] = True
        if not was:
            print(f"[health] {backend} back UP (re-probe)", flush=True)

    # ---- backend selection -----------------------------------------------------------
    def pick(self, prompt, exclude=None):
        """Choose a backend, honouring policy but never returning a known-dead one when a healthy
        alternative exists. `exclude` lets the request path retry past a backend that just failed.
        Returns None only when every backend is excluded."""
        exclude = exclude or set()
        candidates = [b for b in BACKENDS if b not in exclude]
        if not candidates:
            return None
        healthy = [b for b in candidates if self.is_healthy(b)]
        pool = healthy if healthy else candidates   # all-dead -> best effort (will surface a 502)

        if self.policy == "prefix-hash":
            h = int(hashlib.md5(prompt[:PREFIX_CHARS].encode()).hexdigest(), 16)
            preferred = BACKENDS[h % len(BACKENDS)]
            if preferred in pool:
                return preferred
            # Hashed shard is unhealthy (or excluded): fall back deterministically to the first
            # other backend in the pool. Locality is sacrificed for this request until the shard
            # returns -- documented tradeoff (see module docstring).
            fallback = next((b for b in pool if b != preferred), pool[0])
            if fallback != preferred:
                print(f"[failover] prefix-hash {preferred} unhealthy -> {fallback} "
                      f"(sacrificing cache locality for availability)", flush=True)
            return fallback

        # round-robin: advance the counter but skip anything not in the pool.
        with self._lock:
            for _ in range(len(BACKENDS)):
                b = BACKENDS[self._rr % len(BACKENDS)]
                self._rr += 1
                if b in pool:
                    return b
        return pool[0]

    # ---- background health probe ------------------------------------------------------
    def _probe_once(self, backend):
        for path in ("/health", "/v1/models"):
            try:
                req = urllib.request.Request(backend + path, method="GET")
                with urllib.request.urlopen(req, timeout=PROBE_TIMEOUT) as r:
                    if 200 <= r.status < 500:
                        return True
            except urllib.error.HTTPError as e:
                if 200 <= e.code < 500:      # answered (even 404) -> the port is alive
                    return True
            except Exception:
                continue
        return False

    def _probe_loop(self):
        while True:
            for b in BACKENDS:
                if self._probe_once(b):
                    self.mark_healthy(b)
                else:
                    self.mark_unhealthy(b, "probe failed")
            time.sleep(self.probe_interval)

    def start_probe(self):
        if self._probe_thread is not None:
            return
        self._probe_thread = threading.Thread(target=self._probe_loop, daemon=True)
        self._probe_thread.start()


ROUTER = None


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        try:
            prompt = json.loads(body).get("prompt", "")
            if isinstance(prompt, list):
                prompt = prompt[0] if prompt else ""
        except Exception:
            prompt = ""

        # Try backends until one accepts the request. A connect error/timeout or 5xx marks the
        # backend unhealthy and re-routes (up to len(BACKENDS) attempts) so the client never sees
        # the failure of a single dead shard.
        tried = set()
        up = None
        backend = None
        for _ in range(len(BACKENDS)):
            backend = ROUTER.pick(prompt, exclude=tried)
            if backend is None:
                break
            tried.add(backend)
            try:
                req = urllib.request.Request(backend + self.path, data=body,
                                             headers={"Content-Type": "application/json"})
                up = urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT)
                break                                         # got response headers -> stream it
            except urllib.error.HTTPError as e:
                if 500 <= e.code < 600:
                    ROUTER.mark_unhealthy(backend, f"HTTP {e.code}")
                    up = None
                    continue                                  # re-route past the 5xx
                up = e                                        # 4xx: a real client error, relay it
                break
            except Exception as e:
                ROUTER.mark_unhealthy(backend, str(e))
                up = None
                continue                                      # connect error/timeout -> re-route

        if up is None:
            self.send_response(502)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            self.wfile.write(b"no healthy backend")
            return

        status = getattr(up, "status", None) or getattr(up, "code", 200)
        self.send_response(status)
        self.send_header("Content-Type", up.headers.get("Content-Type", "application/json"))
        self.send_header("X-Backend", backend)          # so we can see routing decisions
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        for chunk in up:                                # relay each SSE line as it arrives
            self.wfile.write(chunk)
            self.wfile.flush()
        up.close()


class ThreadingServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--policy", choices=["round-robin", "prefix-hash"], default="prefix-hash")
    ap.add_argument("--port", type=int, default=9000)
    args = ap.parse_args()
    global ROUTER
    ROUTER = Router(args.policy)
    ROUTER.start_probe()
    print(f"router policy={args.policy} on :{args.port} -> {BACKENDS} "
          f"(health re-probe every {PROBE_INTERVAL}s)", flush=True)
    ThreadingServer(("0.0.0.0", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
