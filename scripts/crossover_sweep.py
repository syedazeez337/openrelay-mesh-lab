#!/usr/bin/env python3
"""Crossover sweep: at what emulated network quality does fetching compressed KV from the LMCache
store stop beating a full prefill recompute?

For the CURRENTLY-APPLIED netem condition (set out-of-band by scripts/netem_kv.sh, which needs sudo)
this sweeps prefix lengths and, for each, measures client-side streaming TTFT for two arms on pod B:

  cross : cross-instance KV FETCH -- prime a fresh prefix P on pod A (A prefills + writes P's KV to
          the shared store), let the store write settle, then measure P on pod B. B misses locally,
          pulls P's KV from the store over the (netem'd) KV path -> an EXTERNAL hit. This is the
          FINDINGS-5 PRIMED pattern, repeated with a fresh nonce each sample so B never has P cached.
  cold  : full PREFILL recompute -- a fresh, never-primed prompt straight to B. B misses the store
          (nothing primed it) and prefills from scratch. Unaffected by netem on the KV path.

netem on the lmcache-server veth slows `cross` but not `cold`; the crossover is the condition where
cross-arm TTFT climbs past the flat cold-arm TTFT and the KV fetch stops paying off.

Conventions match measure.py / measure_cross.py / build_request.py:
  - client-side streaming TTFT (timestamp the first *token* chunk, never curl time_starttransfer);
  - warmup runs discarded (CUDA-graph/autotune + first-request ~5-6s cost);
  - N>=10 samples, report p50/p95/mean;
  - deterministic decode (temperature=0, ignore_eos, fixed max_tokens);
  - fresh nonce per measured prompt so the GPU-local prefix cache never returns a false hit
    (vLLM 0.24 has no /reset_prefix_cache; see docs/CROSSOVER-PLAN.md for the nonce-vs-restart
    tradeoff). The vLLM pods must run with PYTHONHASHSEED=0 (already set) so cross-instance hashes
    match -- that is what makes the `cross` arm actually hit the store.

Does NOT touch tc/sudo. Apply a condition with scripts/netem_kv.sh, pass its --delay-ms/--rate-mbit
here (recorded verbatim in the CSV), run, then clear and move to the next condition.

Output: appends rows to a CSV (one row per condition x prefix x arm). Render with plot_crossover.py.

Usage:
  python3 crossover_sweep.py --delay-ms 20 --rate-mbit 100 \
      [--a-port 18000] [--b-port 18001] [--prefixes 512,1024,1536] \
      [--runs 10] [--warmup 3] [--settle 4.0] [--out phase0-baseline/crossover.csv]

Ports default to the mesh.sh k8s port-forwards (A=18000, B=18001); use 8000/8001 for the bare host.
Stdlib only; runs under plain python3.
"""
import argparse
import csv
import json
import os
import re
import secrets
import statistics
import time
import urllib.request

MODEL = "Qwen/Qwen2.5-0.5B-Instruct"
SENTENCE = "The quick brown fox jumps over the lazy dog. "
# Empirical mapping used throughout the lab: 150 sentence-reps ~= 1500 tokens (build_request.py,
# workload.py) -> ~10 tokens per rep. Prefix lengths are therefore approximate ("~512 tokens").
TOKENS_PER_REP = 10

EXT_Q = "external_prefix_cache_queries_total"
EXT_H = "external_prefix_cache_hits_total"

CSV_FIELDS = ["timestamp", "netem_label", "delay_ms", "rate_mbit", "prefix_tokens", "arm",
              "n", "ttft_p50_ms", "ttft_p95_ms", "ttft_mean_ms", "ext_hits_mean"]


def url(port):
    return f"http://localhost:{port}"


def make_payload(tag, prefix_tokens):
    reps = max(1, round(prefix_tokens / TOKENS_PER_REP))
    doc = SENTENCE * reps
    prompt = (f"[{tag}] You are a meticulous assistant. Consult this reference document:\n{doc}"
              f"\n\nQuestion: Summarize the document in one sentence.\nAnswer:")
    return {"model": MODEL, "prompt": prompt, "max_tokens": 32, "temperature": 0,
            "ignore_eos": True, "stream": True}


def counters(port):
    with urllib.request.urlopen(url(port) + "/metrics") as r:
        text = r.read().decode()

    def g(n):
        m = re.search(rf"vllm:{n}\{{[^}}]*\}} ([0-9.eE+]+)", text)
        return float(m.group(1)) if m else 0.0

    return {EXT_Q: g(EXT_Q), EXT_H: g(EXT_H)}


def send(port, payload):
    """Return client-side streaming TTFT (seconds until the first token chunk), or None."""
    body = json.dumps(payload).encode()
    req = urllib.request.Request(url(port) + "/v1/completions", data=body,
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


def pctl(xs, q):
    xs = sorted(xs)
    n = len(xs)
    return xs[min(n - 1, int(q * (n - 1) + 0.5))]


def warm(port, prefix_tokens, n):
    for _ in range(n):
        send(port, make_payload("warm-" + secrets.token_hex(4), prefix_tokens))


def measure_cross(a_port, b_port, prefix_tokens, runs, settle):
    """cross arm: fresh P primed on A, measured on B (external fetch over the netem'd KV path)."""
    ttfts, hits = [], []
    for _ in range(runs):
        P = make_payload("X-" + secrets.token_hex(6), prefix_tokens)
        send(a_port, P)              # A prefills P and writes its KV to the shared store
        time.sleep(settle)           # let the (async) store write land before B queries
        b0 = counters(b_port)
        t = send(b_port, P)          # B pulls P's KV from the store -> external hit
        b1 = counters(b_port)
        if t is not None:
            ttfts.append(t)
            hits.append(b1[EXT_H] - b0[EXT_H])
    return ttfts, hits


def measure_cold(b_port, prefix_tokens, runs):
    """cold arm: fresh, never-primed prompt on B -> store miss -> full prefill recompute."""
    ttfts, hits = [], []
    for _ in range(runs):
        Q = make_payload("C-" + secrets.token_hex(6), prefix_tokens)
        b0 = counters(b_port)
        t = send(b_port, Q)          # never primed -> B prefills from scratch
        b1 = counters(b_port)
        if t is not None:
            ttfts.append(t)
            hits.append(b1[EXT_H] - b0[EXT_H])   # expected ~0
    return ttfts, hits


def row(netem_label, delay_ms, rate_mbit, prefix_tokens, arm, ttfts, hits):
    return {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "netem_label": netem_label,
        "delay_ms": delay_ms,
        "rate_mbit": rate_mbit,
        "prefix_tokens": prefix_tokens,
        "arm": arm,
        "n": len(ttfts),
        "ttft_p50_ms": round(statistics.median(ttfts) * 1000, 2) if ttfts else "",
        "ttft_p95_ms": round(pctl(ttfts, 0.95) * 1000, 2) if ttfts else "",
        "ttft_mean_ms": round(statistics.fmean(ttfts) * 1000, 2) if ttfts else "",
        "ext_hits_mean": round(statistics.fmean(hits), 1) if hits else "",
    }


def append_csv(path, rows):
    new_file = not os.path.exists(path) or os.path.getsize(path) == 0
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        if new_file:
            w.writeheader()
        for r in rows:
            w.writerow(r)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--delay-ms", type=int, required=True,
                    help="the netem delay currently applied by netem_kv.sh (recorded in the CSV)")
    ap.add_argument("--rate-mbit", type=int, required=True,
                    help="the netem rate currently applied by netem_kv.sh (recorded in the CSV)")
    ap.add_argument("--a-port", type=int, default=18000, help="pod A (default: mesh.sh forward)")
    ap.add_argument("--b-port", type=int, default=18001, help="pod B (default: mesh.sh forward)")
    ap.add_argument("--prefixes", default="512,1024,1536",
                    help="comma-separated approx prefix token lengths")
    ap.add_argument("--runs", type=int, default=10)
    ap.add_argument("--warmup", type=int, default=3)
    ap.add_argument("--settle", type=float, default=4.0,
                    help="seconds to let A's async store write land before B queries")
    ap.add_argument("--out", default="phase0-baseline/crossover.csv")
    args = ap.parse_args()

    prefixes = [int(x) for x in args.prefixes.split(",") if x.strip()]
    label = f"{args.delay_ms}ms/{args.rate_mbit}mbit"

    print(f"\n=== crossover sweep === netem={label}  A=:{args.a_port} B=:{args.b_port}  "
          f"prefixes={prefixes}  runs={args.runs} warmup={args.warmup} settle={args.settle}s")
    print("     apply this netem condition FIRST via: scripts/netem_kv.sh apply "
          f"{args.delay_ms} {args.rate_mbit} --execute\n")

    rows = []
    for ptoks in prefixes:
        # Warm both engines at this prefix length (pays the ~5-6s first-request + CUDA warmup).
        warm(args.a_port, ptoks, args.warmup)
        warm(args.b_port, ptoks, args.warmup)

        cross_t, cross_h = measure_cross(args.a_port, args.b_port, ptoks, args.runs, args.settle)
        cold_t, cold_h = measure_cold(args.b_port, ptoks, args.runs)

        r_cross = row(label, args.delay_ms, args.rate_mbit, ptoks, "cross", cross_t, cross_h)
        r_cold = row(label, args.delay_ms, args.rate_mbit, ptoks, "cold", cold_t, cold_h)
        rows += [r_cross, r_cold]

        cp50, dp50 = r_cross["ttft_p50_ms"], r_cold["ttft_p50_ms"]
        verdict = "FETCH WINS" if (cp50 != "" and dp50 != "" and cp50 < dp50) else "PREFILL WINS"
        warn = "" if (cross_h and statistics.fmean(cross_h) > 0) else "  [WARN: cross arm got 0 store hits -- check priming/settle]"
        print(f"  prefix~{ptoks:5} tok  cross p50={cp50}ms (ext_hits~{r_cross['ext_hits_mean']})  "
              f"cold p50={dp50}ms  -> {verdict}{warn}")

    append_csv(args.out, rows)
    print(f"\nwrote {len(rows)} rows -> {args.out}")
    print("render: python3 scripts/plot_crossover.py --csv " + args.out + "\n")


if __name__ == "__main__":
    main()
