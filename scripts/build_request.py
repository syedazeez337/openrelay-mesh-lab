#!/usr/bin/env python3
"""Build a vLLM /v1/completions request with a long, expensive prefix.

Usage: python3 build_request.py [variant]      # variant defaults to "a"

The prefix (a system instruction + a long reference document) is ~1500 tokens -- the
part that is costly to prefill and that prefix caching lets us reuse. Different variants
use DIFFERENT document text, so their prefixes hash differently and do NOT share cache.
That lets us compare a cache HIT (re-send the same variant) against a cache MISS (a new
variant) while the engine is already warm -- isolating prefix caching from warmup.
"""
import json
import sys
from pathlib import Path

variant = sys.argv[1] if len(sys.argv) > 1 else "a"

# Distinct sentence per variant -> distinct token blocks -> no cross-variant cache sharing.
sentences = {
    "a": "The quick brown fox jumps over the lazy dog. ",
    "b": "Pack my box with five dozen liquor jugs today. ",
}
sentence = sentences.get(variant, sentences["a"])

doc = sentence * 150  # length drives prefill cost; content only needs to differ across variants
prefix = "You are a meticulous assistant. Consult this reference document:\n" + doc

payload = {
    "model": "Qwen/Qwen2.5-0.5B-Instruct",
    "prompt": prefix + "\n\nQuestion: Summarize the document in one sentence.\nAnswer:",
    "max_tokens": 32,
    "temperature": 0,    # deterministic -> runs differ only in caching
    "ignore_eos": True,  # always emit exactly max_tokens -> equal output length across runs,
                         # so E2E/TPOT stay comparable even when the prompt changes (e.g. --unique)
    "stream": True,      # stream so we can timestamp the first token client-side (TTFT)
}

path = str(Path(__file__).resolve().parent.parent / "phase0-baseline" / f"req_{variant}.json")
with open(path, "w") as f:
    json.dump(payload, f)

print("wrote", path, f"(variant {variant})")
print("approx prompt words:", len(payload["prompt"].split()))
