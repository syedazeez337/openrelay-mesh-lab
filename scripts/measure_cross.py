#!/usr/bin/env python3
"""Cluster B experiment: prove cross-instance KV reuse via the shared LMCache store.

  PRIMED : send a fresh prefix P to instance A (it prefills and writes P's KV to the store),
           then send the SAME P to instance B. If sharing works, B gets an EXTERNAL cache hit
           (KV pulled from the store) and low TTFT, though B never prefilled P.
  CONTROL: a different fresh prefix Q straight to B, no priming -> miss, high TTFT.

Success = PRIMED external_hits > 0 AND PRIMED TTFT << CONTROL TTFT on B.
Stdlib only.
"""
import argparse
import json
import re
import secrets
import time
import urllib.request

EXT_Q = "external_prefix_cache_queries_total"
EXT_H = "external_prefix_cache_hits_total"


def url(port):
    return f"http://localhost:{port}"


def make_payload(tag):
    doc = "The quick brown fox jumps over the lazy dog. " * 150
    prompt = (f"[{tag}] You are a meticulous assistant. Consult this reference document:\n{doc}"
              f"\n\nQuestion: Summarize the document in one sentence.\nAnswer:")
    return {"model": "Qwen/Qwen2.5-0.5B-Instruct", "prompt": prompt,
            "max_tokens": 32, "temperature": 0, "ignore_eos": True, "stream": True}


def counters(port):
    with urllib.request.urlopen(url(port) + "/metrics") as r:
        text = r.read().decode()
    def g(n):
        m = re.search(rf"vllm:{n}\{{[^}}]*\}} ([0-9.eE+]+)", text)
        return float(m.group(1)) if m else 0.0
    return {EXT_Q: g(EXT_Q), EXT_H: g(EXT_H)}


def send(port, payload):
    body = json.dumps(payload).encode()
    req = urllib.request.Request(url(port) + "/v1/completions", data=body,
                                 headers={"Content-Type": "application/json"})
    t0 = time.perf_counter()
    ttft = None
    with urllib.request.urlopen(req) as resp:
        for raw in resp:
            line = raw.decode().strip()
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
    ap.add_argument("--a-port", type=int, default=8000)
    ap.add_argument("--b-port", type=int, default=8001)
    ap.add_argument("--settle", type=float, default=1.0, help="seconds to let A's store write land")
    args = ap.parse_args()

    # Warm both engines (fresh prefixes, discarded) so warmup doesn't pollute TTFT.
    send(args.a_port, make_payload("warmA-" + secrets.token_hex(4)))
    send(args.b_port, make_payload("warmB-" + secrets.token_hex(4)))

    # ---- PRIMED: fresh P, prime A, measure on B ----
    P = make_payload("P-" + secrets.token_hex(6))
    send(args.a_port, P)                 # A prefills P and writes its KV to the shared store
    time.sleep(args.settle)              # let the (possibly async) store write settle
    b0 = counters(args.b_port)
    ttft_primed = send(args.b_port, P)   # B should pull P's KV from the store -> external hit
    b1 = counters(args.b_port)
    ext_h = b1[EXT_H] - b0[EXT_H]
    ext_q = b1[EXT_Q] - b0[EXT_Q]

    # ---- CONTROL: fresh Q straight to B, no prime ----
    Q = make_payload("Q-" + secrets.token_hex(6))
    c0 = counters(args.b_port)
    ttft_control = send(args.b_port, Q)
    c1 = counters(args.b_port)
    cext_h = c1[EXT_H] - c0[EXT_H]

    print("\n=== Cluster B: cross-instance KV reuse ===")
    print(f"PRIMED  (P on B, after priming A): TTFT={ttft_primed*1000:7.1f} ms   "
          f"external_hits+={ext_h:.0f}  external_q+={ext_q:.0f}")
    print(f"CONTROL (Q on B, never primed):    TTFT={ttft_control*1000:7.1f} ms   "
          f"external_hits+={cext_h:.0f}")
    verdict = ext_h > 0 and ttft_primed < ttft_control
    print(f"\nRESULT: {'SHARING WORKS' if verdict else 'no cross-instance hit observed'} "
          f"(primed external_hits={ext_h:.0f}, TTFT primed {'<' if ttft_primed<ttft_control else '>='} control)\n")


if __name__ == "__main__":
    main()
