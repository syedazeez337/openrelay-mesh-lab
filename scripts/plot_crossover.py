#!/usr/bin/env python3
"""Render the crossover sweep CSV (from scripts/crossover_sweep.py) into a chart.

One subplot per prefix length. x-axis = netem conditions ordered by (delay, rate). Two lines:
  cross (solid) : cross-instance KV fetch TTFT (rises as the KV path degrades)
  cold  (dashed): full prefill recompute TTFT (flat -- netem on the KV path doesn't touch it)
The region where cross > cold (KV fetch stops paying off) is shaded: that boundary is the crossover.

matplotlib is NOT in the lab .venv (kept minimal for the vLLM/observatory stack). Run this with a
python that has matplotlib -- e.g. the system python3 (matplotlib present), or add it to the venv via
requirements-dev.txt (`pip install -r requirements-dev.txt`). Do not add matplotlib to the runtime
venv just to plot.

Usage:
  python3 scripts/plot_crossover.py --csv phase0-baseline/crossover.csv [--out crossover.png]
"""
import argparse
import csv
import sys
from collections import defaultdict


def load(path):
    rows = []
    with open(path) as f:
        for r in csv.DictReader(f):
            try:
                r["delay_ms"] = int(r["delay_ms"])
                r["rate_mbit"] = int(r["rate_mbit"])
                r["prefix_tokens"] = int(r["prefix_tokens"])
                r["ttft_p50_ms"] = float(r["ttft_p50_ms"]) if r["ttft_p50_ms"] != "" else None
            except (ValueError, KeyError):
                continue
            rows.append(r)
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", default="phase0-baseline/crossover.csv")
    ap.add_argument("--out", default="crossover.png")
    args = ap.parse_args()

    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        sys.exit("matplotlib not available. Run with system python3, or "
                 "`pip install -r requirements-dev.txt` into the venv. CSV is at " + args.csv)

    rows = load(args.csv)
    if not rows:
        sys.exit("no usable rows in " + args.csv)

    prefixes = sorted({r["prefix_tokens"] for r in rows})
    # Order conditions by (delay, rate); build a shared categorical x-axis.
    conds = sorted({(r["delay_ms"], r["rate_mbit"]) for r in rows})
    cond_label = {c: f"{c[0]}ms\n{c[1]}mbit" for c in conds}
    xidx = {c: i for i, c in enumerate(conds)}

    fig, axes = plt.subplots(1, len(prefixes), figsize=(5 * len(prefixes), 4.2),
                             sharey=True, squeeze=False)
    axes = axes[0]

    C_CROSS, C_COLD, C_SHADE = "#1b6ec2", "#d1495b", "#f2c14e"
    for ax, ptoks in zip(axes, prefixes):
        sub = [r for r in rows if r["prefix_tokens"] == ptoks and r["ttft_p50_ms"] is not None]
        arm_series = defaultdict(dict)   # arm -> {cond: ttft}
        for r in sub:
            arm_series[r["arm"]][(r["delay_ms"], r["rate_mbit"])] = r["ttft_p50_ms"]

        xs = list(range(len(conds)))
        cross = [arm_series["cross"].get(c) for c in conds]
        cold = [arm_series["cold"].get(c) for c in conds]

        ax.plot(xs, cross, "-o", color=C_CROSS, label="cross (KV fetch)")
        ax.plot(xs, cold, "--s", color=C_COLD, label="cold (prefill)")

        # Shade conditions where the KV fetch has stopped winning (cross >= cold).
        for i, c in enumerate(conds):
            cv, dv = arm_series["cross"].get(c), arm_series["cold"].get(c)
            if cv is not None and dv is not None and cv >= dv:
                ax.axvspan(i - 0.5, i + 0.5, color=C_SHADE, alpha=0.25, lw=0)

        ax.set_title(f"~{ptoks} token prefix")
        ax.set_xticks(xs)
        ax.set_xticklabels([cond_label[c] for c in conds], fontsize=8)
        ax.set_xlabel("netem condition (delay / rate)")
        ax.grid(True, axis="y", alpha=0.3)
    axes[0].set_ylabel("TTFT p50 (ms)")
    axes[0].legend(loc="upper left", fontsize=9)
    fig.suptitle("KV-fetch vs prefill crossover under emulated network quality\n"
                 "(shaded = fetch no longer beats recompute)", fontsize=12)
    fig.tight_layout(rect=(0, 0, 1, 0.92))
    fig.savefig(args.out, dpi=130)
    print("wrote", args.out)


if __name__ == "__main__":
    main()
