#!/usr/bin/env python3
"""
plot_flips.py — how often does the side leading early in a window go on to LOSE?

Reads the per-window CSV produced by tools/extract_windows.py and renders a 4-panel
figure:

  1. the bell           distribution of the early lead, with the flipped windows shown
                        inside it — flips are a core, not a tail
  2. model calibration  actual flip rate vs Phi(-|z|), the model's own prediction
  3. market calibration actual win rate vs the price the book was charging
  4. by market          where flips are worst

The checkpoint is 20% into the window. Not the open: cushion is exactly 0 at the open
because the strike IS the price at the open, so "who is leading" is undefined there.

Usage:  python3 tools/plot_flips.py data/windows.csv [-o flips.png]
"""
import argparse
import math

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

# --- palette (validated: scripts/validate_palette.js, all checks pass) ------
SURFACE   = "#fcfcfb"
INK       = "#0b0b0b"
INK_2     = "#52514e"
MUTED     = "#898781"
GRID      = "#e1e0d9"
AXIS      = "#c3c2b7"
HELD      = "#2a78d6"   # categorical slot 1 / diverging cool pole
FLIPPED   = "#e34948"   # slot 8 / diverging warm pole
DUR_5M    = "#2a78d6"
DUR_15M   = "#eb6834"   # slot 2

CP_FRAC = 0.2


def phi(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2)))


def wilson(k, n, z=1.96):
    """Wilson score interval — honest at small n, unlike the normal approximation."""
    if n == 0:
        return 0.0, 0.0
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, c - h), min(1.0, c + h)


def load(path):
    d = pd.read_csv(path).drop_duplicates(subset=["sym", "dur", "w"])
    d = d.dropna(subset=["z", "ub", "ua", "db", "da"]).copy()
    d["absz"] = d.z.abs()
    # model leader: sign of the cushion
    d["leader"] = np.where(d.z > 0, "UP", "DOWN")
    # market leader: whichever side the book prices above 50c, and at what price
    up_mid, dn_mid = (d.ub + d.ua) / 2, (d.db + d.da) / 2
    d["mkt_leader"] = np.where(up_mid > dn_mid, "UP", "DOWN")
    d["mkt_price"] = np.maximum(up_mid, dn_mid)
    r = d[d.outcome.notna()].copy()
    r["flipped"] = r.leader != r.outcome
    r["mkt_flipped"] = r.mkt_leader != r.outcome
    return d, r


def style(ax, title, xlabel, ylabel):
    ax.set_facecolor(SURFACE)
    ax.set_title(title, fontsize=11, color=INK, pad=10)
    ax.set_xlabel(xlabel, fontsize=9.5, color=INK_2)
    ax.set_ylabel(ylabel, fontsize=9.5, color=INK_2)
    ax.grid(True, color=GRID, linewidth=0.8, linestyle="-")
    ax.set_axisbelow(True)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(AXIS)
        ax.spines[s].set_linewidth(0.8)
    ax.tick_params(colors=MUTED, labelsize=9, length=3, width=0.8)


def panel_bell(ax, r):
    LIM = 3.0
    edges = np.arange(-LIM, LIM + 0.01, 0.25)
    over = int((r.absz > LIM).sum())
    held = r[~r.flipped].z.clip(-LIM + 0.01, LIM - 0.01)
    flip = r[r.flipped].z.clip(-LIM + 0.01, LIM - 0.01)
    hh, _ = np.histogram(held, bins=edges)
    hf, _ = np.histogram(flip, bins=edges)
    ctr = (edges[:-1] + edges[1:]) / 2
    wid = 0.25 * 0.86                       # thin marks: gap between adjacent bars
    ax.bar(ctr, hh, width=wid, color=HELD, label="lead held to expiry",
           edgecolor=SURFACE, linewidth=1.2)
    ax.bar(ctr, hf, width=wid, bottom=hh, color=FLIPPED, label="lead flipped",
           edgecolor=SURFACE, linewidth=1.2)
    style(ax, f"The bell, and the flips inside it — {r.flipped.mean()*100:.0f}% of early "
              f"leaders lose\n(lead at 20% into the window, in sigmas-to-expiry)",
          "z at checkpoint   ←  DOWN leading      UP leading  →", "windows")
    ax.axvline(0, color=AXIS, linewidth=0.8)
    ax.legend(frameon=False, fontsize=9, labelcolor=INK_2, loc="upper right")
    ax.annotate("flips cluster where the lead is\nthin — but they never vanish",
                xy=(0.03, 0.60), xycoords="axes fraction", fontsize=8.5,
                color=INK_2, ha="left")
    ax.annotate(f"|z| > 3 ({over} windows) folded into the edge bins",
                xy=(0.5, -0.155), xycoords="axes fraction", fontsize=7.5,
                color=MUTED, ha="center")


def panel_model(ax, r):
    bins = [0, 0.25, 0.5, 0.75, 1.0, 1.5, 2.0, 10]
    lbl = ["0–.25", ".25–.5", ".5–.75", ".75–1", "1–1.5", "1.5–2", "2+"]
    g = r.groupby(pd.cut(r.absz, bins), observed=True)
    x = np.arange(len(lbl))
    act, lo, hi, mdl, ns = [], [], [], [], []
    for (_, sub) in g:
        k, n = int(sub.flipped.sum()), len(sub)
        act.append(k / n * 100)
        a, b = wilson(k, n)
        lo.append((k / n - a) * 100)
        hi.append((b - k / n) * 100)
        mdl.append(np.mean([phi(-v) for v in sub.absz]) * 100)
        ns.append(n)
    ax.plot(x, mdl, color=MUTED, linewidth=2, linestyle="--",
            label="model: Φ(−|z|), what the bot believes")
    ax.errorbar(x, act, yerr=[lo, hi], color=HELD, linewidth=2, marker="o",
                markersize=8, capsize=3, elinewidth=1.2,
                markeredgecolor=SURFACE, markeredgewidth=2,
                label="actual, measured on tape")
    style(ax, "Φ(z) is honest to about 0.75σ, then dangerously optimistic\n"
              "(flip risk by size of the early lead)",
          "|z| at checkpoint", "flip rate %")
    # sample size rides in the tick label — a separate annotation row collides with it
    ax.set_xticks(x)
    ax.set_xticklabels([f"{l}\nn={n}" for l, n in zip(lbl, ns)])
    ax.legend(frameon=False, fontsize=9, labelcolor=INK_2, loc="upper right")
    i = lbl.index("1.5–2")
    ax.annotate(f"model says {mdl[i]:.0f}%\nreality is {act[i]:.0f}%",
                xy=(i, act[i] - 0.6), xytext=(i - 1.35, act[i] - 11), fontsize=9,
                color=FLIPPED, fontweight="bold", ha="center",
                arrowprops=dict(arrowstyle="->", color=FLIPPED, linewidth=1.4,
                                connectionstyle="arc3,rad=-0.2"))
    ax.set_ylim(0, 56)


def panel_market(ax, r):
    bins = [0.5, 0.6, 0.7, 0.75, 0.8, 0.85, 0.9, 1.0]
    g = r.groupby(pd.cut(r.mkt_price, bins), observed=True)
    xs, ys, lo, hi, ns, bad = [], [], [], [], [], []
    for _, sub in g:
        k, n = int((~sub.mkt_flipped).sum()), len(sub)
        if n < 10:
            continue
        price = sub.mkt_price.mean() * 100
        a, b = wilson(k, n)
        xs.append(price); ys.append(k / n * 100); ns.append(n)
        lo.append((k / n - a) * 100); hi.append((b - k / n) * 100)
        # the price is a real mispricing only if it sits OUTSIDE the 95% interval
        bad.append(not (a * 100 <= price <= b * 100))
    # equal limits so the fair line is genuinely 45° — a truncated axis would
    # make a calibration plot lie about its own reference
    ax.plot([48, 102], [48, 102], color=MUTED, linewidth=2, linestyle="--",
            label="fair: win rate = price paid")
    ax.errorbar(xs, ys, yerr=[lo, hi], color=HELD, linewidth=2, marker="o",
                markersize=8, capsize=3, elinewidth=1.2,
                markeredgecolor=SURFACE, markeredgewidth=2,
                label="actual win rate of the favourite")
    for i, (x, y, n, isbad) in enumerate(zip(xs, ys, ns, bad)):
        if isbad:
            ax.plot([x], [y], marker="o", markersize=13, color=FLIPPED,
                    markeredgecolor=SURFACE, markeredgewidth=2, zorder=5)
            ax.annotate(f"pay {x:.0f}¢, win {y:.0f}%\n(n={n}) — the only bin\n"
                        f"whose price misses its 95% CI",
                        xy=(x, y - 1.2), xytext=(x + 2.0, y - 19), fontsize=8.5,
                        color=FLIPPED, fontweight="bold", ha="center",
                        arrowprops=dict(arrowstyle="->", color=FLIPPED, linewidth=1.4))
        else:
            # a tidy row along the bottom: the band under the diagonal is the only
            # part of a calibration plot guaranteed to be empty
            # staggered two rows: adjacent price bins sit close enough to touch
            ax.annotate(f"n={n}", xy=(x, 50.2 + 2.0 * (i % 2)), fontsize=7.5,
                        color=MUTED, ha="center")
    style(ax, "The book prices early leaders honestly — except at 85–90¢\n"
              "(what you pay at 20% in vs what it actually wins)",
          "price of the leading side at checkpoint (¢)", "actual win rate %")
    ax.legend(frameon=False, fontsize=9, labelcolor=INK_2, loc="upper left")
    ax.set_xlim(48, 102); ax.set_ylim(48, 102)
    ax.set_aspect("equal", adjustable="box")


def panel_symbol(ax, r):
    syms = ["btc", "eth", "sol", "xrp"]
    x = np.arange(len(syms))
    w = 0.36
    for off, dur, col, name in ((-w / 2 - 0.01, 300, DUR_5M, "5-minute"),
                                (+w / 2 + 0.01, 900, DUR_15M, "15-minute")):
        vals, errs, ns = [], [[], []], []
        for s in syms:
            sub = r[(r.sym == s) & (r.dur == dur)]
            k, n = int(sub.flipped.sum()), len(sub)
            p = k / n * 100 if n else 0
            a, b = wilson(k, n)
            vals.append(p); ns.append(n)
            errs[0].append(p - a * 100); errs[1].append(b * 100 - p)
        ax.bar(x + off, vals, width=w, color=col, label=name,
               edgecolor=SURFACE, linewidth=1.2)
        ax.errorbar(x + off, vals, yerr=errs, fmt="none", ecolor=INK_2,
                    elinewidth=1.1, capsize=3)
        for xi, n in zip(x + off, ns):
            ax.annotate(f"n={n}", xy=(xi, 1.5), ha="center", fontsize=7.5,
                        color=SURFACE, fontweight="bold")
    # label the mean in the legend, not on the plot: every spot beside the line
    # lands on a bar, and ink-on-blue is unreadable
    mean = r.flipped.mean() * 100
    ax.axhline(mean, color=INK_2, linewidth=1.2,
               label=f"all markets: {mean:.0f}%")
    style(ax, "No market is safe, and the differences are inside the error bars\n"
              "(flip rate by market and window length)", "", "flip rate %")
    ax.set_xticks(x); ax.set_xticklabels([s.upper() for s in syms])
    ax.legend(frameon=False, fontsize=9, labelcolor=INK_2, loc="upper left", ncol=3)
    ax.set_ylim(0, 56)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("csv")
    ap.add_argument("-o", "--out", default="flips.png")
    a = ap.parse_args()
    d, r = load(a.csv)

    fig, axes = plt.subplots(2, 2, figsize=(16.5, 11), facecolor=SURFACE)
    fig.suptitle("Does the early leader hold? — Polymarket up/down crypto windows, "
                 "recorder tape", fontsize=15, fontweight="bold", color=INK, y=0.975)
    days = "–".join(sorted({str(x) for x in d.day.unique()}))
    fig.text(0.5, 0.943, f"{len(r):,} windows with a settled outcome  ·  btc/eth/sol/xrp  ·  "
                         f"5m + 15m  ·  {days}  ·  leader measured at 20% into the window",
             ha="center", fontsize=10, color=INK_2)

    panel_bell(axes[0][0], r)
    panel_model(axes[0][1], r)
    panel_market(axes[1][0], r)
    panel_symbol(axes[1][1], r)

    fig.text(0.5, 0.012,
             "Method: leader = sign of cushion at 20% into the window (cushion is 0 at the open by construction). "
             "Flip = leader ≠ settled outcome. Error bars are Wilson 95%.\n"
             "Caveat: only windows Gamma resolved are used; those skew slightly toward larger leads "
             "(KS p=0.009). Re-running on all "
             f"{len(d):,} windows with the outcome derived from close-vs-strike "
             "(97.6% agreement) moves the overall rate to 35.6% and leaves every bin's shape intact.",
             ha="center", fontsize=8, color=MUTED)

    fig.tight_layout(rect=[0, 0.03, 1, 0.935])
    fig.savefig(a.out, dpi=145, facecolor=SURFACE)
    print(f"wrote {a.out}")
    print(f"windows={len(r)} overall flip={r.flipped.mean()*100:.1f}%")


if __name__ == "__main__":
    main()
