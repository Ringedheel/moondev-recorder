# moondev-recorder

A passive, one-row-per-second tape of Polymarket's **up/down crypto markets** — both
order books plus two independent views of "who's winning" — written so that trading
rules can be argued from evidence instead of from a hunch.

It places no orders, holds no keys, and needs no Polymarket account.

## Why it exists

Polymarket runs short-dated binary markets ("Bitcoin Up or Down", 5-minute and
15-minute windows) that settle on **Chainlink** price data. Backtesting a rule on
those markets is deceptively hard: the Gamma/CLOB APIs will tell you the *outcome* of
a window, but not what the book looked like second by second while it was running. So
every strategy question — *was that fill reachable? had the quote survived? was there
size at the touch?* — gets answered with a guess.

This recorder exists to remove the guessing. It tapes the whole window, from open to
expiry, for every market it watches, and it records **both** of the competing price
views side by side in the same row so they can be scored against each other after the
fact:

- **The Chainlink-only view** — `cushion = chainlink_now − chainlink_at_open`, scaled
  by volatility into `z`, and a fair value `fv = Φ(z)`. This is the settlement feed,
  the one the market actually resolves on.
- **The Binance-lead view** — the same thing, but with a velocity term folded in
  (`lean = cushion + λ·v_B·τ`), on the theory that a centralised exchange leads the
  Chainlink fence by a few seconds.

Two measurements were the original brief:

1. **Does the Binance lead improve the side pick?** Every window writes a summary row
   with the side chosen by `fv` and by `fv'` at t−3min, next to the actual outcome.
2. **How deep does the eventual winner's bid dip?** The per-window minimum bid inside
   the 3→2 minute band, for touch-and-recover / stop-depth analysis.

Everything since has come out of the same tape. The top-of-book **sizes**
(`ubs/uas/dbs/das`) were added on 2026-07-28 specifically to close a replay honesty
gap: without depth you can model a fill that no real order could have gotten.

## Design rules

- **Passive.** No orders, no keys, no wallet. It only reads public endpoints.
- **Never raises.** Any feed hiccup degrades to `null` in the row. A logger that dies
  loses tape; a logger that writes a null tells you it had no data. The second is
  strictly more useful.
- **Honest about provenance.** When the Chainlink websocket misses a window boundary,
  the strike falls back to a Binance 1-minute open — a *different feed* than the one
  that settles the market. Rows say which was used (`strike_src`), because a mixed-eyes
  row that doesn't admit it is worse than a null.
- **Append-only, one file per UTC day per market family.** Nothing is ever rewritten.

## Output

`data/convergence_<symbol><label>_YYYYMMDD.jsonl`, one JSON object per line.
BTC-5m keeps the legacy stem `convergence_YYYYMMDD.jsonl` so its series is unbroken.

### Tick row — one per second per window

| field | meaning |
|---|---|
| `t` | `"tick"` |
| `w` | window start (unix seconds; always a multiple of the duration) |
| `ts` | when this row was sampled |
| `tl` | seconds left in the window |
| `cl` | Chainlink spot — **the settlement feed** |
| `stale` | 1 if `cl` is byte-identical to the previous tick |
| `strike` | Chainlink price at window open (the fence). Re-read every tick, so mid-window revisions are caught |
| `cush` | `cl − strike`. Positive = UP is winning |
| `sig` | per-second sigma, from the last 30 one-minute bars |
| `z` | `cush / (sig·√tl)` — cushion in sigmas-to-expiry |
| `fv` | `Φ(z)`, fair value of UP on the Chainlink-only view |
| `bmid` | Binance mid |
| `vB` | smoothed Binance velocity, $/s |
| `lean` | `cush + λ·vB·τ` (λ=0.5, τ=45s) |
| `zp`, `fvp` | `z` and `Φ(z)` recomputed from `lean` — the Binance-lead view |
| `bar` | `15·tanh(zp/1.5)`, a ±15 display scale |
| `bn` | Binance momentum points for UP, ±21 scale (see `binance_feed.py`) |
| `ub`, `ua` | UP best bid / best ask |
| `db`, `da` | DOWN best bid / best ask |
| `ubs`, `uas` | shares at the UP touch (bid / ask) |
| `dbs`, `das` | shares at the DOWN touch (bid / ask) |
| `cl_age` | seconds since the Chainlink value arrived |
| `deg` | true when the Chainlink websocket was unusable and Coinbase REST was substituted |
| `strike_src` | `"ws"` (Chainlink boundary tick) or `"bars"` (Binance 1m open fallback) |
| `basis` | `bmid − cl` |

Because the market is one shared spread, `uas ≈ dbs` and `ubs ≈ das`. That is expected,
not a bug — an UP ask at 0.59 *is* a DOWN bid at 0.41.

### Summary row — one per window, after resolution

`t="summary"`, `w`, `slug`, `outcome` (`"UP"`/`"DOWN"`), `outcome_prices`, `close_cl`,
`strike`, and the measurement-1 payload: `pick_ts`, `pick_tl`, `side_fv`, `side_fvp`,
`fv_at_pick`, `fvp_at_pick`, `vB_at_pick`, `agree_fv`, `agree_fvp`. Plus
`min_up_bid_band` / `min_dn_bid_band` (measurement 2), `strike_revs`, `stale_ticks`,
`ticks`.

If the outcome never resolves inside the patience budget the row is still written, with
`outcome: null` and `note: "outcome never resolved"` — so a missing outcome is visible
rather than absent. **See Known limits: this fires more often than it should.**

## Running it

```bash
pip install -r requirements.txt

SYMBOL=btc python3 logger_v24.py --smoke   # 20-second self-test, then exit
SYMBOL=btc python3 logger_v24.py           # tape 5-minute BTC to data/
SYMBOL=eth LOG_DURATION=900 python3 logger_v24.py   # 15-minute ETH
```

One process per (symbol, duration). They are independent and write separate files.

| env | default | meaning |
|---|---|---|
| `SYMBOL` | `btc` | `btc` \| `eth` \| `sol` \| `xrp`. Selects the Chainlink stream, Binance pair and Coinbase product **together**, so one process cannot mix one coin's price with another's book |
| `LOG_DURATION` | `300` | market duration in seconds: `300` (5m) or `900` (15m) |
| `LOG_ACTIVE_T` | = duration | start taping when `tl ≤` this. Default is the full window; `180` reproduces the pre-2026-07-28 behaviour |
| `LOG_PICK_T` | `180` | when the measurement-1 side pick is taken. Left at t−3min so summaries stay comparable with older tape |
| `LOG_TICK_S` | `1.0` | target seconds per row |
| `LOG_OUTCOME_TRIES` | `90` | outcome polls at 20s each (90 → 30 min patience) |
| `LOG_SLUG_PREFIX` | `<symbol>-updown-<label>` | override if Polymarket renames the slug family |
| `V24_LAMBDA` / `V24_TAU` | `0.5` / `45` | the `lean` velocity term |
| `BN_VEL_S` | `5` | velocity horizon, seconds |
| `SIGMA_LOOKBACK_MIN` | `30` | 1-minute bars in the sigma estimate |
| `CL_WS_WATCHDOG` | `30` | force-reconnect the Chainlink socket after this much silence |

### systemd

Templated units, so one file covers every symbol:

```bash
cp deploy/bot-logger5@.service deploy/bot-logger15@.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now bot-logger5@btc bot-logger5@eth bot-logger5@sol bot-logger5@xrp
systemctl enable --now bot-logger15@btc bot-logger15@eth bot-logger15@sol bot-logger15@xrp
journalctl -fu bot-logger5@btc        # heartbeats: rows, pending, slipped, feed ages
```

Set `WorkingDirectory=` in both units to wherever you cloned this.

> **Do not also run a per-symbol singleton unit** (e.g. a `bot-btc-logger.service`
> with `SYMBOL=btc`) alongside `bot-logger5@btc`. Both resolve to the same output
> file and both append, so every row lands twice, silently. `tools/tape_health.py`
> reports duplicate rows precisely so this cannot go unnoticed.

## Auditing a tape

Never trust a number derived from a tape you haven't audited.

```bash
python3 tools/tape_health.py data/convergence_*.jsonl
```

It reports coverage, missing windows, tick-period quantiles, duplicate rows,
unparseable lines, feed health, per-field and per-minute null rates, rounding damage,
and outcome resolution — and prints `!!` warnings for the conditions that invalidate
analysis. `docs/HEALTH_2026-07-29.md` is a worked example on 21 hours of live tape
across 8 loggers, and is worth reading before you rely on any of these columns.

```bash
python3 tests/test_recorder.py    # offline; no network, no keys
```

## Analysing a tape

The tape answers per-second questions, but most strategy questions are per-window.
`extract_windows.py` collapses each window to one row — its state at a checkpoint plus
its outcome — and `plot_flips.py` renders the first question worth asking of it: **how
often does the side leading early go on to lose?**

```bash
python3 tools/extract_windows.py windows.csv data/convergence_*.jsonl
python3 tools/plot_flips.py windows.csv -o flips.png
```

`docs/flips_20260729.png` is that figure on 1,298 settled windows across all four
markets and both durations. Its headline: **a third of early leaders lose**, and while
the model's `Φ(z)` tracks reality well up to about 0.75σ of lead, past that it becomes
badly overconfident — at 1.5–2σ it predicts a 4% flip risk where the tape measures 19%.
Crypto windows have fatter tails than the Gaussian the fair value assumes.

## Known limits

Measured, reproducible, and deliberately **not** fixed here — changing them would
alter the row schema or the column precision mid-series, which breaks continuity with
tape already collected. Full evidence in `docs/HEALTH_2026-07-29.md`.

1. **Sub-$2 coins are rounding-destroyed.** Prices are rounded to 2 decimals. On XRP
   (~$1.07) that leaves **3 distinct cushion values in 64,000 rows**, and 93.6% of
   rows carry a `cush` that can no longer reproduce their own `z`. `z`/`fv`/`zp`/`fvp`
   are computed *before* rounding and remain correct — but do not recompute anything
   from `cush`, `cl`, `strike`, `bmid` or `basis` on XRP.
2. **A null book doesn't say why.** A rate-limited 429, a timeout and a genuinely
   empty book all land as `null`. This is the most consequential unfixed item: the
   null rate runs 60% in the final 15 seconds of a window and ~1% mid-window, and
   because prices only go rich near expiry, roughly a third of all rich ticks fall in
   the blind spot. Whether that is the book genuinely emptying at settlement or
   `get_order_book` throwing away a usable book when one side thins out
   (`if not bids or not asks`) cannot be told from the tape as it stands. Cross-process
   contention is real but second-order (~1.9× after controlling for window phase).
3. **~40–60% of windows never get an outcome.** The 30-minute patience budget is too
   short for Gamma to publish a decisive `outcomePrices`. The summary row is written
   with `outcome: null`, so the loss is visible, but it is large.
4. **Pending windows die with the process.** The outcome queue is in memory only, so a
   restart loses every window awaiting resolution — with no row at all, not even a
   null one. This is the only failure mode that is silent.
5. **The last minute of each window is thin.** Book fields are 39–62% null at `tl→0`
   (worse at 15m) because the market stops being listed as active and the CLOB book
   empties at expiry. Early-window and mid-window data are effectively complete.
6. **The Chainlink feed's window arithmetic is a coincidence.** It is constructed with
   `window_secs=300` even in the 15-minute loggers. That works because 900 is a
   multiple of 300 and the feed's 10-window retention spans 15 minutes — see the
   comment in `logger_v24.py` before changing either number.

## Provenance

The market-plumbing helpers in `market_data.py` were extracted from a Polymarket
trading bot rebuilt from [Moon Dev's 5-minute sniper
video](https://www.youtube.com/watch?v=tZpCEaEcVgM) (June 2026), which shipped no
repo. The recorder itself, the convergence schema, the two measurements and the
health tooling are original. Nothing in this repo trades.
