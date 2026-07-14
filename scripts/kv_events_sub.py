#!/usr/bin/env python3
"""Subscribe to a vLLM pod's KV cache events and print what enters/leaves its GPU KV cache.

vLLM publishes ZMQ multipart messages [topic, seq(8B), payload]; payload is msgpack (msgspec).
Each BlockStored event carries token_ids -> decode with the Qwen tokenizer to SEE the text whose
KV now lives in that pod's VRAM. BlockRemoved = evicted.

Run against a port-forwarded pod:
  kubectl -n mesh port-forward <vllm-a-pod> 5557:5557 &
  python3 kv_events_sub.py --endpoint tcp://localhost:5557

Deps: pyzmq + msgspec (both ship inside the vLLM image / vllm-lab venv). transformers optional
(for token->text); without it, token_ids are printed raw.
"""
import argparse, sys

try:
    import zmq
except ImportError:
    sys.exit("need pyzmq: run in the vllm-lab venv, or `kubectl exec -i <pod> -- python - < this`")

# decoder: prefer msgspec (what vLLM encodes with), fall back to msgpack
try:
    import msgspec
    _dec = msgspec.msgpack.Decoder()
    def decode(b): return _dec.decode(b)
except ImportError:
    import msgpack
    def decode(b): return msgpack.unpackb(b, raw=False)


def load_tok(model):
    if model in ("none", "", None):
        return None
    try:
        from transformers import AutoTokenizer
        return AutoTokenizer.from_pretrained(model)
    except Exception as e:
        print(f"(no tokenizer: {e}; printing raw token_ids)", file=sys.stderr)
        return None


def find_token_ids(obj):
    """Heuristic: token_ids is the longest list[int] in a decoded event (tagged arrays / dicts)."""
    best = []
    def walk(x):
        nonlocal best
        if isinstance(x, list):
            if x and all(isinstance(i, int) for i in x):
                if len(x) > len(best):
                    best = x
            else:
                for i in x: walk(i)
        elif isinstance(x, dict):
            for v in x.values(): walk(v)
    walk(obj)
    return best


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--endpoint", default="tcp://localhost:5557")
    ap.add_argument("--topic", default="kv-events")
    ap.add_argument("--model", default="Qwen/Qwen2.5-0.5B-Instruct")
    ap.add_argument("--raw", action="store_true", help="also print the raw decoded event")
    args = ap.parse_args()

    # SUBSCRIBE FIRST (fast: zmq only) so we don't miss events while the tokenizer loads.
    # ZMQ buffers incoming events on the SUB queue until we start reading below.
    ctx = zmq.Context()
    sock = ctx.socket(zmq.SUB)
    sock.connect(args.endpoint)
    sock.setsockopt_string(zmq.SUBSCRIBE, args.topic)
    sock.setsockopt_string(zmq.SUBSCRIBE, "")  # also catch untagged topics
    print(f"subscribed to {args.endpoint} topic='{args.topic}'  (Ctrl-C to stop)", flush=True)
    # THEN load the tokenizer (slow: imports torch/transformers) — events queue meanwhile.
    tok = load_tok(args.model)
    print("(tokenizer ready; waiting for events)\n", flush=True)

    while True:
        parts = sock.recv_multipart()
        payload = parts[-1]  # [topic, seq, payload]
        try:
            batch = decode(payload)
        except Exception as e:
            print(f"[undecodable {len(payload)}B: {e}]", flush=True); continue
        if args.raw:
            print(f"FRAMES={len(parts)} sizes={[len(p) for p in parts]}  BATCH={batch!r}", flush=True)
        # vLLM EventBatch is msgspec array_like -> [ts, events, data_parallel_rank].
        # Each event is a tag=True (non-array) struct -> a MAP {"type":..,"token_ids":[..],..}.
        if isinstance(batch, dict):                       # (defensive) map-encoded batch
            events = batch.get("events", [])
        elif isinstance(batch, list) and len(batch) >= 2 and isinstance(batch[1], list):
            events = batch[1]                             # [ts, EVENTS, dp_rank]
        else:
            events = []
        for ev in events:
            tag = ev.get("type", "event") if isinstance(ev, dict) else "event"
            tids = ev.get("token_ids") if isinstance(ev, dict) else None
            if not tids:
                tids = find_token_ids(ev)                 # fallback if schema shifts
            if tids:
                text = tok.decode(tids) if tok else str(tids)
                shown = text if len(text) < 160 else text[:157] + "..."
                print(f"[{tag}] {len(tids)} tokens -> {shown!r}", flush=True)
            else:
                print(f"[{tag}] (no token_ids; e.g. BlockRemoved/Cleared)", flush=True)
            if args.raw:
                print(f"    raw: {ev}", flush=True)


if __name__ == "__main__":
    main()
