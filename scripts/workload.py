#!/usr/bin/env python3
"""Drive a repeated-prefix workload through an endpoint and report routing quality.

Shape: `--docs` distinct long prefixes (system prompts / documents), each queried `--repeats`
times with a short varying question at the END, shuffled. This is the realistic "many requests
share a few long prefixes" case where prefix-aware routing should win.

Compares two things a good router improves:
  - TTFT distribution (client-side streaming).
  - WHERE the prefix work landed, summed across BOTH instances via counter deltas:
      local hits  (fast, KV already on that instance)
      external hits (cross-instance fetch from the LMCache store)
      misses      (full prefill)
A better router -> more local hits, fewer external hits + misses -> lower TTFT.

NOTE on isolation: caches persist on the servers. Use a DIFFERENT --seed per policy run so each
run's documents are fresh (never cached before), making the comparison fair.

Usage: python3 workload.py --endpoint http://localhost:9000 --seed 101 --label round-robin
"""
import argparse
import json
import random
import re
import statistics
import time
import urllib.request

BACKENDS = {"A": "http://localhost:8000", "B": "http://localhost:8001"}
COUNTERS = ["prefix_cache_queries_total", "prefix_cache_hits_total",
            "external_prefix_cache_queries_total", "external_prefix_cache_hits_total"]


def counters(base):
    with urllib.request.urlopen(base + "/metrics") as r:
        t = r.read().decode()
    def g(n):
        m = re.search(rf"vllm:{n}\{{[^}}]*\}} ([0-9.eE+]+)", t)
        return float(m.group(1)) if m else 0.0
    return {c: g(c) for c in COUNTERS}


def make_docs(n, seed):
    words = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel"]
    docs = []
    for i in range(n):
        w = words[(seed + i) % len(words)]
        docs.append(f"System prompt s{seed}-d{i} [{w}]. "
                    + (f"The {w} fox jumps over lazy dog {seed}-{i}. " * 150))
    return docs


def make_request(doc, q):
    return {"model": "Qwen/Qwen2.5-0.5B-Instruct",
            "prompt": doc + f"\n\nQuestion {q}: summarize.\nAnswer:",
            "max_tokens": 16, "temperature": 0, "ignore_eos": True, "stream": True}


def send(endpoint, payload):
    body = json.dumps(payload).encode()
    req = urllib.request.Request(endpoint + "/v1/completions", data=body,
                                 headers={"Content-Type": "application/json"})
    t0 = time.perf_counter()
    ttft = None
    with urllib.request.urlopen(req) as resp:
        for raw in resp:
            line = raw.decode("utf-8", "ignore").strip()
            if not line.startswith("data:"):
                continue
            d = line[len("data:"):].strip()
            if d == "[DONE]":
                break
            txt = json.loads(d).get("choices", [{}])[0].get("text", "")
            if txt and ttft is None:
                ttft = time.perf_counter() - t0
    return ttft


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--endpoint", default="http://localhost:9000")
    ap.add_argument("--docs", type=int, default=4)
    ap.add_argument("--repeats", type=int, default=10)
    ap.add_argument("--seed", type=int, default=101)
    ap.add_argument("--label", default="run")
    args = ap.parse_args()

    docs = make_docs(args.docs, args.seed)
    reqs = [make_request(doc, j) for doc in docs for j in range(args.repeats)]
    random.Random(args.seed).shuffle(reqs)

    # Warm both engines directly with throwaway fresh prompts (not counted).
    for base in BACKENDS.values():
        for _ in range(2):
            send(base, make_request(f"warmup {random.random()} " * 20, 0))

    b0 = {k: counters(v) for k, v in BACKENDS.items()}
    ttfts = [t for t in (send(args.endpoint, p) for p in reqs) if t is not None]
    b1 = {k: counters(v) for k, v in BACKENDS.items()}

    tot = lambda key: sum(b1[k][key] - b0[k][key] for k in BACKENDS)
    lh = tot("prefix_cache_hits_total")
    eh = tot("external_prefix_cache_hits_total")
    miss = tot("external_prefix_cache_queries_total") - eh   # queried the store, not found -> prefill
    xs = sorted(ttfts)
    n = len(xs)
    p = lambda q: xs[min(n - 1, int(q * (n - 1) + 0.5))]
    total_prefix = max(lh + eh + miss, 1)

    print(f"\n=== {args.label} === ({n} reqs, {args.docs} docs x {args.repeats}, endpoint {args.endpoint})")
    print(f"  TTFT  p50={statistics.median(xs)*1000:6.1f}ms  p95={p(0.95)*1000:6.1f}ms  "
          f"mean={statistics.fmean(xs)*1000:6.1f}ms")
    print(f"  local hits    = {lh:7.0f} tokens  ({lh/total_prefix*100:4.1f}%)   <- fast (~18ms)")
    print(f"  external hits = {eh:7.0f} tokens  ({eh/total_prefix*100:4.1f}%)   <- cross-instance (~55ms)")
    print(f"  misses(prefill)={miss:7.0f} tokens  ({miss/total_prefix*100:4.1f}%)   <- slow (~133ms)")
    print()


if __name__ == "__main__":
    main()
