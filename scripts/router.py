#!/usr/bin/env python3
"""Prefix-aware router: a lightweight streaming HTTP proxy in front of the two vLLM instances.

Policies:
  round-robin : alternate backends, ignore content (the cache-blind baseline).
  prefix-hash : hash the prompt's leading text and map it to a fixed backend, so the same
                prefix always lands on the same instance -> local prefix-cache hit.

Streams the SSE response through unbuffered (Connection: close), so client-side TTFT stays real.
Stdlib only; no GPU, tiny RAM.

Usage: python3 router.py --policy {round-robin,prefix-hash} [--port 9000]
"""
import argparse
import hashlib
import http.server
import json
import os
import socketserver
import threading
import urllib.request

# Backends: comma-separated URLs. On the bare host these are localhost ports; in k8s the router
# pod sets BACKENDS to the vLLM Service DNS names (e.g. http://vllm-a:8000,http://vllm-b:8000).
BACKENDS = os.environ.get(
    "BACKENDS", "http://localhost:8000,http://localhost:8001"
).split(",")
PREFIX_CHARS = 512   # the shared document lives at the START of the prompt


class Router:
    def __init__(self, policy):
        self.policy = policy
        self._rr = 0
        self._lock = threading.Lock()

    def pick(self, prompt):
        if self.policy == "prefix-hash":
            h = int(hashlib.md5(prompt[:PREFIX_CHARS].encode()).hexdigest(), 16)
            return BACKENDS[h % len(BACKENDS)]
        with self._lock:                      # round-robin
            b = BACKENDS[self._rr % len(BACKENDS)]
            self._rr += 1
            return b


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
        backend = ROUTER.pick(prompt)
        try:
            req = urllib.request.Request(backend + self.path, data=body,
                                         headers={"Content-Type": "application/json"})
            up = urllib.request.urlopen(req)
        except Exception as e:
            self.send_response(502)
            self.end_headers()
            self.wfile.write(str(e).encode())
            return
        self.send_response(up.status)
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
    print(f"router policy={args.policy} on :{args.port} -> {BACKENDS}", flush=True)
    ThreadingServer(("0.0.0.0", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
