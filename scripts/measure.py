#!/usr/bin/env python3
"""Accurate measurement harness for prefix-cache experiments.

Measures, from the client side and over multiple repetitions:
  TTFT : streaming -- wall time until the FIRST token chunk arrives (perf_counter).
  E2E  : full request wall time.
  TPOT : (E2E - TTFT) / (output_tokens - 1)  -- decode cost per token.
  hit% : prefix-cache hit rate for the measured block, from /metrics counter deltas.
         With --external, also reports the CROSS-INSTANCE (LMCache) counters.

Warmup runs are executed first and discarded (they pay one-time CUDA-graph/autotune cost).

Usage:
  python3 measure.py --req <file.json> [--port 8000] [--runs 10] [--warmup 3]
                     [--label NAME] [--unique] [--external]

Stdlib only; runs under plain python3 (no venv needed).
"""
import argparse
import json
import re
import secrets
import statistics
import time
import urllib.request

COUNTERS = [
    "prefix_cache_queries_total",
    "prefix_cache_hits_total",
    "external_prefix_cache_queries_total",
    "external_prefix_cache_hits_total",
]


def read_counters(base):
    with urllib.request.urlopen(f"{base}/metrics") as r:
        text = r.read().decode()

    def g(name):
        m = re.search(rf"vllm:{name}\{{[^}}]*\}} ([0-9.eE+]+)", text)
        return float(m.group(1)) if m else 0.0

    return {c: g(c) for c in COUNTERS}


def one_request(base, base_payload, nonce=None):
    payload = dict(base_payload)
    payload["stream"] = True
    if nonce is not None:
        payload["prompt"] = f"[run {nonce}] " + base_payload["prompt"]

    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        f"{base}/v1/completions", data=body, headers={"Content-Type": "application/json"}
    )
    t0 = time.perf_counter()
    ttft = None
    n = 0
    with urllib.request.urlopen(req) as resp:
        for raw in resp:
            line = raw.decode().strip()
            if not line.startswith("data:"):
                continue
            data = line[len("data:"):].strip()
            if data == "[DONE]":
                break
            text = json.loads(data).get("choices", [{}])[0].get("text", "")
            if text:
                if ttft is None:
                    ttft = time.perf_counter() - t0
                n += 1
    e2e = time.perf_counter() - t0
    return ttft, e2e, n


def summarize(name, xs):
    xs = sorted(xs)
    n = len(xs)
    p = lambda q: xs[min(n - 1, int(q * (n - 1) + 0.5))]
    ms = lambda v: f"{v * 1000:7.1f}"
    return (f"  {name:5}  p50={ms(statistics.median(xs))}ms  "
            f"mean={ms(statistics.fmean(xs))}ms  p95={ms(p(0.95))}ms  max={ms(xs[-1])}ms")


def rate(d0, d1, q, h):
    dq, dh = d1[q] - d0[q], d1[h] - d0[h]
    return dq, dh, (dh / dq * 100 if dq > 0 else float("nan"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--req", required=True)
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--runs", type=int, default=10)
    ap.add_argument("--warmup", type=int, default=3)
    ap.add_argument("--label", default="run")
    ap.add_argument("--unique", action="store_true", help="fresh prefix each run (cache MISS)")
    ap.add_argument("--external", action="store_true", help="also report cross-instance counters")
    args = ap.parse_args()

    base = f"http://localhost:{args.port}"
    with open(args.req) as f:
        base_payload = json.load(f)

    fresh = lambda: secrets.token_hex(8) if args.unique else None

    for _ in range(args.warmup):
        one_request(base, base_payload, fresh())

    d0 = read_counters(base)
    ttfts, e2es, tpots = [], [], []
    for _ in range(args.runs):
        ttft, e2e, n = one_request(base, base_payload, fresh())
        if ttft is None or n < 2:
            continue
        ttfts.append(ttft)
        e2es.append(e2e)
        tpots.append((e2e - ttft) / (n - 1))
    d1 = read_counters(base)

    lq, lh, lrate = rate(d0, d1, "prefix_cache_queries_total", "prefix_cache_hits_total")
    print(f"\n=== {args.label} === (port {args.port}, {'MISS mode' if args.unique else 'HIT mode'}, "
          f"{len(ttfts)}/{args.runs} runs)")
    print(summarize("TTFT", ttfts))
    print(summarize("E2E ", e2es))
    print(f"  TPOT   mean={statistics.fmean(tpots) * 1000:.2f}ms/token")
    print(f"  local  hit rate = {lrate:.1f}%  (d_hits={lh:.0f} / d_queries={lq:.0f})")
    if args.external:
        eq, eh, erate = rate(d0, d1, "external_prefix_cache_queries_total",
                             "external_prefix_cache_hits_total")
        print(f"  EXTERNAL hit rate = {erate:.1f}%  (d_hits={eh:.0f} / d_queries={eq:.0f})  "
              f"<- cross-instance (LMCache)")
    print()


if __name__ == "__main__":
    main()
