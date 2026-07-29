#!/usr/bin/env python3
"""
extract_windows.py — collapse a tape into one row per window, for analysis.

The tape is ~28 MB per logger per day and answers per-second questions. Most
strategy questions are per-WINDOW ("did the early leader hold?"), so this reduces
each window to a single row: its state at a checkpoint, plus its outcome.

The checkpoint defaults to 20% into the window, and that is not arbitrary — at the
open the cushion is exactly 0, because the strike IS the price at the open. "Who is
leading" is undefined there. 20% in is early enough to be an early read and late
enough for a lead to exist.

Outcome comes from the summary row. Two fields are worth knowing about:
`outcome` is what Gamma reported, and is missing for 20-58% of windows (see
docs/HEALTH_2026-07-29.md, finding 4). `close_cl` and `strike` are the recorder's
own last Chainlink read and the window's fence, at FULL precision — the summary row
is not subject to the tick rows' 2-decimal rounding. So `close_cl > strike` gives a
derived outcome for every window, which agrees with Gamma 97.6% of the time. Use the
reported outcome as ground truth and the derived one to check for selection bias.

Usage:
    python3 tools/extract_windows.py windows.csv data/convergence_*.jsonl
    python3 tools/extract_windows.py windows.csv --at 0.5 data/convergence_*.jsonl

Rows are APPENDED, so a repeated run adds duplicates by design (you may be pointing
at overlapping drains). Deduplicate on (sym, dur, w) when you load — tools/plot_flips.py
does this for you.
"""
import argparse
import csv
import json
import os

HDR = ["sym", "dur", "w", "day", "tl", "cush", "z", "fv", "sig", "vB", "zp",
       "ub", "ua", "db", "da", "ubs", "uas", "dbs", "das",
       "outcome", "close_cl", "strike_end", "ticks"]


def parse_name(base):
    """convergence_20260729.jsonl -> (btc, 300); convergence_xrp15m_*.jsonl -> (xrp, 900)"""
    parts = base.split("_")
    if len(parts) == 2:
        return "btc", 300, parts[-1][:8]
    sl = parts[1]
    if sl.endswith("15m"):
        return sl[:-3], 900, parts[-1][:8]
    if sl.endswith("5m"):
        return sl[:-2], 300, parts[-1][:8]
    return None, None, None


def extract(path, frac):
    base = os.path.basename(path)
    sym, dur, day = parse_name(base)
    if sym is None:
        return []
    target = int(dur * (1 - frac))
    # cheap byte prefilter: json.loads on 64k rows/file x 16 files is the whole cost,
    # and we need ~0.4% of the rows. Tolerance of +-4s absorbs the cadence gaps.
    pats = [('"tl": %d,' % t).encode() for t in range(target - 4, target + 5)]
    SUMMARY = b'"t": "summary"'
    cp, summ = {}, {}
    with open(path, "rb") as f:
        for raw in f:
            if SUMMARY in raw:
                try:
                    r = json.loads(raw)
                except Exception:
                    continue
                summ[r.get("w")] = r
                continue
            if not any(p in raw for p in pats):
                continue
            try:
                r = json.loads(raw)
            except Exception:
                continue
            w, tl = r.get("w"), r.get("tl")
            if w is None or tl is None:
                continue
            prev = cp.get(w)
            if prev is None or abs(tl - target) < abs(prev["tl"] - target):
                cp[w] = r
    out = []
    for w, r in cp.items():
        s = summ.get(w)
        if s is None:          # window has no summary yet (still pending, or lost to a restart)
            continue
        row = {k: r.get(k) for k in HDR if k in r}
        row.update(sym=sym, dur=dur, w=w, day=day,
                   outcome=s.get("outcome"), close_cl=s.get("close_cl"),
                   strike_end=s.get("strike"), ticks=s.get("ticks"))
        out.append(row)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("files", nargs="+")
    ap.add_argument("--at", type=float, default=0.2,
                    help="checkpoint as a fraction into the window (default 0.2)")
    a = ap.parse_args()
    rows = []
    for p in a.files:
        r = extract(p, a.at)
        rows += r
        print(f"  {os.path.basename(p)}: {len(r)} windows")
    new = not os.path.exists(a.out)
    with open(a.out, "a", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=HDR, extrasaction="ignore")
        if new:
            wr.writeheader()
        wr.writerows(rows)
    print(f"{len(rows)} windows -> {a.out}")


if __name__ == "__main__":
    main()
