#!/usr/bin/env python3
"""
tape_health.py — audit a recorder tape before you trust a number that came out of it.

This is the script that produced docs/HEALTH_2026-07-29.md. Run it on any
convergence_*.jsonl and it reports, per file:

  coverage    rows per window vs the duration the file claims, plus how many
              windows are actually >=95% sampled. A tape that is uniformly 84%
              full is a cadence bug, not bad luck.
  continuity  missing windows, dead time from >1.6s gaps, tick-period quantiles.
  integrity   unparseable lines, truncated tail, duplicate (window, t_left) keys.
              Duplicates are the fingerprint of two logger processes writing the
              same file — e.g. enabling both bot-btc-logger and bot-logger5@btc.
  feeds       degraded (Chainlink websocket down, Coinbase fallback in use),
              stale (Chainlink value identical to previous tick), and which
              source set the strike ("ws" = the fence that settles the market,
              "bars" = Binance 1m open, a different feed).
  books       null rate per field and per minute-left, so an end-of-window
              blackout does not masquerade as a whole-tape problem.
  precision   distinct cushion values, and the share of rows whose rounded
              `cush` can no longer reproduce that row's own `z`. On a sub-$2
              coin, 2-decimal rounding collapses the price columns entirely.
  outcomes    summary rows resolved vs "outcome never resolved".

Usage:
    python3 tools/tape_health.py data/convergence_*.jsonl
    python3 tools/tape_health.py --json data/convergence_20260729.jsonl > health.json

Duration is inferred from the filename (…15m… -> 900s, otherwise 300s) unless
you pass --dur.
"""
import argparse
import json
import math
import statistics as st
from collections import Counter, defaultdict


def audit(path, dur):
    n = bad = ticks = 0
    summaries = resolved = never = 0
    ts = []
    per_window = Counter()
    dup_key = Counter()
    nulls = Counter()
    degraded = stale = 0
    strike_src = Counter()
    book_by_min = defaultdict(lambda: [0, 0])
    z_bad = z_checked = 0
    cush_vals = set()
    last_line = ""

    with open(path, "r", errors="replace") as f:
        for line in f:
            n += 1
            last_line = line
            try:
                r = json.loads(line)
            except Exception:
                bad += 1
                continue
            if r.get("t") == "summary":
                summaries += 1
                if r.get("outcome"):
                    resolved += 1
                else:
                    never += 1
                continue
            ticks += 1
            w, tl, t = r.get("w"), r.get("tl"), r.get("ts")
            per_window[w] += 1
            dup_key[(w, tl)] += 1
            if t is not None:
                ts.append(t)
            for k in ("cl", "strike", "sig", "z", "bmid", "vB",
                      "ub", "ua", "ubs", "uas", "db", "da", "dbs", "das"):
                if r.get(k) is None:
                    nulls[k] += 1
            if r.get("deg"):
                degraded += 1
            if r.get("stale"):
                stale += 1
            strike_src[r.get("strike_src")] += 1
            slot = book_by_min[(tl or 0) // 60]
            slot[0] += 1
            if r.get("ub") is None:
                slot[1] += 1
            c, s, z = r.get("cush"), r.get("sig"), r.get("z")
            if None not in (c, s, z) and s > 0:
                z_checked += 1
                if abs(c / (s * math.sqrt(max(tl or 1, 1))) - z) > 0.05 * max(abs(z), 1):
                    z_bad += 1
            if c is not None:
                cush_vals.add(c)

    if not ticks:
        return {"file": path, "error": "no tick rows"}

    ts.sort()
    dts = [b - a for a, b in zip(ts, ts[1:])] or [0.0]
    gaps = [d for d in dts if d > 1.6]
    wins = sorted(per_window)
    missing = sum(1 for x in range(wins[0], wins[-1] + 1, dur) if x not in per_window)
    counts = list(per_window.values())

    return {
        "file": path.split("/")[-1],
        "duration_s": dur,
        "lines": n, "ticks": ticks, "bad_json": bad,
        "truncated_tail": bool(last_line) and not last_line.endswith("\n"),
        "span_hours": round((ts[-1] - ts[0]) / 3600, 2),
        "windows_seen": len(wins), "missing_windows": missing,
        "windows_95pct_full": sum(1 for c in counts if c >= dur * 0.95),
        "rows_per_window": {"min": min(counts), "median": int(st.median(counts)),
                            "max": max(counts), "expected": dur},
        "coverage_pct": round(st.median(counts) / dur * 100, 1),
        "tick_period_s": {"median": round(st.median(dts), 3),
                          "p95": round(sorted(dts)[int(len(dts) * 0.95)], 3),
                          "max": round(max(dts), 1)},
        "gaps_over_1_6s": len(gaps), "dead_minutes": round(sum(gaps) / 60, 1),
        "duplicate_rows": sum(v - 1 for v in dup_key.values() if v > 1),
        "degraded_pct": round(degraded / ticks * 100, 2),
        "stale_pct": round(stale / ticks * 100, 2),
        "strike_src": {str(k): v for k, v in strike_src.items()},
        "summaries": summaries, "outcome_resolved": resolved,
        "outcome_never_resolved": never,
        "outcome_loss_pct": round(never / summaries * 100, 1) if summaries else None,
        "null_pct": {k: round(v / ticks * 100, 2) for k, v in sorted(nulls.items())},
        "book_null_pct_by_minute_left": {str(k): round(v[1] / v[0] * 100, 1)
                                         for k, v in sorted(book_by_min.items())},
        "distinct_cushion_values": len(cush_vals),
        "z_unreproducible_pct": round(z_bad / z_checked * 100, 1) if z_checked else None,
    }


def render(a):
    if "error" in a:
        print(f"\n### {a['file']}: {a['error']}")
        return
    rpw, tp = a["rows_per_window"], a["tick_period_s"]
    print(f"\n### {a['file']}  ({a['duration_s']}s windows, {a['span_hours']}h)")
    print(f"  coverage    {a['coverage_pct']}%  ({rpw['median']} of {rpw['expected']} rows/window, "
          f"min {rpw['min']}, max {rpw['max']}) | >=95% full: {a['windows_95pct_full']}/{a['windows_seen']}")
    print(f"  continuity  missing windows {a['missing_windows']} | tick period med {tp['median']}s "
          f"p95 {tp['p95']}s max {tp['max']}s | {a['gaps_over_1_6s']} gaps, {a['dead_minutes']} min dead")
    print(f"  integrity   bad json {a['bad_json']} | truncated tail {a['truncated_tail']} | "
          f"duplicate rows {a['duplicate_rows']}")
    print(f"  feeds       degraded {a['degraded_pct']}% | stale {a['stale_pct']}% | strike_src {a['strike_src']}")
    print(f"  books       null% {({k: v for k, v in a['null_pct'].items() if v})}")
    print(f"              by minute-left {a['book_null_pct_by_minute_left']}")
    print(f"  precision   {a['distinct_cushion_values']} distinct cushion values | "
          f"z unreproducible from cush: {a['z_unreproducible_pct']}%")
    print(f"  outcomes    {a['outcome_resolved']} resolved / {a['outcome_never_resolved']} never "
          f"({a['outcome_loss_pct']}% lost)")
    warn = []
    if a["coverage_pct"] < 95:
        warn.append(f"tape is {100 - a['coverage_pct']:.0f}% short of one-row-per-second")
    if a["duplicate_rows"]:
        warn.append("DUPLICATE ROWS — two logger processes are writing this file")
    if a["bad_json"]:
        warn.append("unparseable lines")
    if (a["z_unreproducible_pct"] or 0) > 5:
        warn.append("price columns are rounding-destroyed; do not recompute from cush")
    if (a["outcome_loss_pct"] or 0) > 20:
        warn.append("most windows never got an outcome")
    if a["degraded_pct"] > 5:
        warn.append("Chainlink websocket unhealthy; strike/cushion off-feed")
    for w in warn:
        print(f"  !! {w}")


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("files", nargs="+")
    p.add_argument("--dur", type=int, default=None, help="window seconds (default: infer from name)")
    p.add_argument("--json", action="store_true", help="emit JSON instead of text")
    args = p.parse_args()
    out = [audit(f, args.dur or (900 if "15m" in f else 300)) for f in args.files]
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        for a in out:
            render(a)


if __name__ == "__main__":
    main()
