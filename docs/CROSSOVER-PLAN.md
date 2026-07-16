# Crossover study — where does fetching KV stop beating recomputing it?

The lab has proven the *structural* win (a router turns cross-instance fetches into local hits,
FINDINGS-C) but every latency comparison so far was a **tie on localhost**: fetching ~1500 tokens of
KV from the store costs about the same as recomputing the prefill (FINDINGS-5: PRIMED 138 ms ≈
CONTROL 132 ms; FINDINGS-B: local 18 ms < cross 55 ms). The repo keeps promising that `tc netem`
"makes the KV-fetch payoff visible," but only a 500 ms mechanism demo was ever run (FINDINGS-4).

This is the real study: sweep emulated network quality and prefix length, and find the **crossover**
— the network condition at which a cross-instance KV fetch stops being faster than a full prefill.

## Hypothesis

A crossover exists. TTFT of the two ways to obtain a prefix's KV on pod B:

- **cross (KV fetch):** transfer P's compressed KV from the store over the network + deserialize.
  Cost ≈ `fixed_deserialize + payload_bytes / bandwidth + RTT`. Rises as delay rises and bandwidth
  falls. LMCache's cachegen compresses KV ~4× (CACHE-INSPECTION: 1536 tokens = 4.8 MB vs ~18 MB
  raw), which **shrinks `payload_bytes` and therefore pushes the crossover toward worse networks** —
  the fetch keeps winning further down the bandwidth curve than a raw-KV transfer would.
- **cold (prefill):** recompute the prefix on B's GPU slice. Cost ≈ prefill FLOPs / effective GPU
  throughput. **Independent of the KV-path network** (netem on the store veth does not touch it), so
  it is the flat baseline. Grows with prefix length.

Prediction: at 0 ms / high bandwidth the fetch wins (or ties) at every prefix length; as delay rises
and bandwidth falls, the cross line climbs past the flat cold line — first at short prefixes (small
prefill to beat), last at long prefixes (large prefill, and cachegen's 4× keeps the payload small).

## Arms (per FINDINGS-5 PRIMED/CONTROL), both measured on pod B

| arm | how | affected by netem on KV path? |
|---|---|---|
| **cross** | fresh nonce'd P → prime on A → settle → measure P on B (external hit, fetch from store) | **yes** — the fetch crosses the netem'd link |
| **cold** | fresh nonce'd Q straight to B, never primed → store miss → full prefill | no — pure local GPU recompute |

Same pod (B), same GPU slice, same decode settings → the only difference is fetch-vs-recompute.

## Measurement matrix

- **netem conditions** (`scripts/netem_kv.sh`, applied on the lmcache-server veth, sudo/supervised):
  delay ∈ {0, 20, 50, 80} ms × rate ∈ {50, 100, 500, 1000} mbit.
  Start sparse: the diagonal {0ms/1000, 20ms/500, 50ms/100, 80ms/50} locates the crossover cheaply;
  fill in neighbours around wherever it flips.
- **prefix length** ∈ {512, 1024, 1536} tokens (approx; ~10 tokens/rep, the lab's 150-rep≈1500
  mapping). 1536 is the ceiling this 6 GB / 0.5B setup can host.
- **per cell:** `warmup=3` discarded, then `N=10` samples, client-side streaming TTFT, p50/p95/mean.
  Deterministic decode (`temperature=0`, `ignore_eos`, `max_tokens=32`).

## Exact run order (supervised session — needs sudo for tc)

1. Bring the LMCache mesh up: `scripts/mesh.sh start` (lmcache-server + vllm-a + vllm-b, gated).
   Confirm both vLLM pods run `LMCacheConnectorV1` and `PYTHONHASHSEED=0` (FINDINGS-5) — that env is
   what makes cross-instance hashes match, i.e. what makes the `cross` arm actually hit the store.
2. Ensure port-forwards to A and B exist (mesh.sh's UI forwards give A=:18000, B=:18001).
3. For each netem condition:
   a. `scripts/netem_kv.sh apply <delay> <rate>` — review the printed command, then re-run with
      `--execute`. `scripts/netem_kv.sh show` to confirm the qdisc is on the right `lxc…` veth.
   b. `python3 scripts/crossover_sweep.py --delay-ms <delay> --rate-mbit <rate>` — sweeps all three
      prefix lengths for both arms, appends rows to `phase0-baseline/crossover.csv`, prints a
      per-prefix FETCH-WINS / PREFILL-WINS verdict.
   c. `scripts/netem_kv.sh clear --execute` before the next condition.
4. Render: `python3 scripts/plot_crossover.py --csv phase0-baseline/crossover.csv` (system python3,
   or add matplotlib to the venv via `requirements-dev.txt` — do NOT put it in the runtime venv).

## Controls & the GPU-cache-clearing problem

The GPU-local prefix cache must not leak a hit into either arm, or a "cold" prefill reads as a hit
and the crossover vanishes. vLLM 0.24 in this lab has **no `/reset_prefix_cache` endpoint**, and only
a **pod restart** truly clears the GPU tier.

- **What we do: fresh nonce per measured prompt** (`secrets.token_hex`, same trick measure.py uses for
  MISS mode). A never-before-seen prefix cannot hit the GPU-local cache, so no restart is needed
  between samples. The `cross` arm's hit is then unambiguously the *store* (external counter), and
  the `cold` arm's fresh prompt is a genuine prefill.
- **The tradeoff:** nonces avoid the ~2 min pod-restart + re-warm per sample, but leave stale KV
  blocks accumulating in the GPU tier (eviction pressure over a long sweep). A pod restart gives a
  perfectly clean slate but is far too slow to do per-sample. Nonces are the right call here; if
  eviction pressure ever distorts late samples, restart the two vLLM pods between *conditions* (not
  samples) to reset residency.
- The sweep asserts the `cross` arm actually saw store hits (`ext_hits_mean > 0`) and warns if not —
  catching a broken prime/settle before the numbers are trusted.

## Expected confounders (call them out in the results)

- **Time-sliced GPU contention:** A and B share one 6 GB card with no memory isolation; priming on A
  while measuring on B means both engines are live. Keep the prime→settle→measure sequence serialized
  (the harness does) so the measured B request isn't racing an A prefill.
- **First-request warmup ~5–6 s:** the very first request after bring-up pays CUDA-graph/autotune;
  `warmup=3` per prefix length absorbs it. Never trust run 1.
- **Async store settle ~4 s:** A's KV write to the store can be async; `--settle 4.0` (default) lets
  it land before B queries. Too short → the `cross` arm misses the store and silently becomes a cold
  prefill (the ext_hits warning catches this).
- **Localhost is not a network:** without netem the two pods talk over loopback, so 0 ms/1000 mbit is
  the *floor*, not a real datacenter. The whole point of netem is to synthesize the distance the
  single host doesn't have.

## Results table skeleton (fill from crossover.csv)

| prefix | condition | cross TTFT p50 (ms) | cold TTFT p50 (ms) | winner | ext_hits (cross) |
|---|---|---|---|---|---|
| ~512  | 0ms/1000mbit | | | | |
| ~512  | 20ms/500mbit | | | | |
| ~512  | 50ms/100mbit | | | | |
| ~512  | 80ms/50mbit  | | | | |
| ~1024 | …            | | | | |
| ~1536 | …            | | | | |

**Crossover point:** the first condition (reading worst→best network) where `cross ≥ cold` at each
prefix length. Report it per prefix; expect it to move toward worse networks as prefix length grows
and (vs a hypothetical raw-KV transfer) as cachegen's 4× compression shrinks the payload.

## Notes

- Needs a **supervised session**: `tc` requires sudo (no passwordless sudo on this box, PHASE-4-PLAN),
  and SELinux must be permissive for Cilium (`sudo setenforce 0`, reverts on reboot).
- The harness is ready to run; the sweep itself is **not** run here (no GPU/sudo in this pass).
