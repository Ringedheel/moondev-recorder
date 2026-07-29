#!/usr/bin/env python3
"""
v2.4 CONVERGENCE LOGGER (2026-07-17, full-window + multi-duration 2026-07-28)
— passive, no trading, no keys.

2026-07-29 changes (health audit before open-sourcing — see docs/):
  * TRUE 1-SECOND CADENCE. The loop used to `work(); sleep(1.0)`, so the real
    period was 1.0 + work ~= 1.17s and every window on tape was ~16% short
    (253/300 rows at 5m, 764/900 at 15m). Now deadline-scheduled: sleep only
    the remainder of the slot. Overruns are counted as `slipped` and reported
    in the heartbeat rather than silently thinning the tape.
  * DEPENDENCY DECOUPLING. Imports `market_data` instead of `sniper_v5`, which
    pulled in sniper_v4 -> load_dotenv() -> PRIVATE_KEY/API_KEY/SECRET at import
    time. Same functions, same behaviour, no key material in a passive process.
  Row schema is UNCHANGED by both — the tape series stays continuous.

2026-07-28 changes (both-sides / early-book study):
  * LOG_ACTIVE_T now defaults to the FULL window (was 180s): the tape was
    blind for the first 2:00 of every 5m window — exactly where cheap
    both-sides prints live. Old behavior available via LOG_ACTIVE_T=180.
  * LOG_DURATION env (300|900): one logger process per market duration.
    900 tapes the btc-updown-15m market to convergence15m_YYYYMMDD.jsonl
    (5m keeps the legacy convergence_YYYYMMDD.jsonl name). Window math and
    slug are local to this file — sniper_v4/v5 stay 5m-only and untouched.
  * LOG_SLUG_PREFIX env overrides the slug family if Polymarket's 15m slug
    is not "{symbol}-updown-15m". Verify with:
    curl "https://gamma-api.polymarket.com/markets?slug=btc-updown-15m-<wts>"
  * The measurement-#1 "pick" stays at t-3m (LOG_PICK_T=180) so summaries
    remain comparable with the pre-patch tape.
  * 2026-07-28b: tick rows now carry top-of-book SIZES (ubs/uas/dbs/das,
    shares) — closes the last replay honesty gap (fills vs real depth);
    plus prunes for the _bars_strike and _info_attempt caches.

One row per second (from window open by default) for every window:
  chainlink spot (+stale flag), strike (EVERY tick — catches mid-window
  revisions), cushion, sigma, z, fv=Phi(z)  ...the Chainlink-only view
  binance mid, v_B ($/s smoothed), lean = cushion + LAMBDA*v_B*TAU,
  z' = lean/(sigma*sqrt(t_left)), fv'=Phi(z'), seesaw bar = 15*tanh(z'/1.5),
  bn_pts (+/-21 scale)          ...the Binance-lead view, side by side
  both books (Up bid/ask, Down bid/ask)

Per window it also writes a SUMMARY row after resolution:
  side picked by fv at t-3m vs side picked by fv' at t-3m vs actual outcome
  (measurement #1: does the Binance lead improve the side pick), plus the
  min bid of the eventual winner inside the 3->2min band (measurement #2:
  stop-depth / touch-and-recover analysis, done offline from the tape).

Output: data/convergence_YYYYMMDD.jsonl (UTC day). Never raises; any feed
hiccup degrades to nulls in the row, never a crash. Heartbeats to journal.

Run:  python3 logger_v24.py            # service mode (bot-btc-logger)
      python3 logger_v24.py --smoke    # 20s self-test, then exit
"""
import json
import math
import os
import sys
import threading
import time
import urllib.request

import market_data as md
from feeds import ChainlinkFeed
from binance_feed import BinanceFeed, BN_HOST

HERE = os.path.dirname(os.path.abspath(__file__))
SYMBOL = os.getenv("SYMBOL", "btc").lower()
LAMBDA = float(os.getenv("V24_LAMBDA", "0.5"))
TAU = float(os.getenv("V24_TAU", "45"))
BN_VEL_S = float(os.getenv("BN_VEL_S", "5"))     # velocity horizon (seconds)
DUR = int(os.getenv("LOG_DURATION", "300"))       # market duration: 300=5m, 900=15m
LABEL = f"{DUR // 60}m"
ACTIVE_T = int(os.getenv("LOG_ACTIVE_T", str(DUR)))  # default: FULL window (was 180)
PICK_T = int(os.getenv("LOG_PICK_T", "180"))      # measurement #1 pick stays at t-3m
OUTCOME_TRIES = int(os.getenv("LOG_OUTCOME_TRIES", "90"))  # x20s = 30 min patience
TICK_S = float(os.getenv("LOG_TICK_S", "1.0"))    # target seconds per row (see main())
SLUG_PREFIX = os.getenv("LOG_SLUG_PREFIX", "") or f"{SYMBOL}-updown-{LABEL}"
PAIRS = {"btc": "BTCUSDT", "eth": "ETHUSDT", "sol": "SOLUSDT", "xrp": "XRPUSDT"}


def wts_now():
    """Current window start for THIS logger's duration (local — not v5's 5m math)."""
    return int(time.time() // DUR * DUR)


def t_left_of(w):
    return int(w + DUR - time.time())


def slug_market_info(w):
    """get_market_info with OUR slug family; v5's is hardwired to -5m."""
    r = md.safe_get("https://gamma-api.polymarket.com/markets",
                    params={"slug": f"{SLUG_PREFIX}-{w}",
                            "closed": "false", "active": "true"}, timeout=10)
    if r is None or r.status_code != 200 or not r.json():
        return None
    m = r.json()[0]
    toks = m.get("clobTokenIds")
    toks = json.loads(toks) if isinstance(toks, str) else (toks or [])
    if len(toks) != 2:
        return None
    return {"market_id": m["id"], "up_token_id": toks[0], "down_token_id": toks[1],
            "question": m.get("question"), "slug": f"{SLUG_PREFIX}-{w}",
            "neg_risk": m.get("negRisk", False)}


def phi(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2)))


class BinanceSpot:
    """1-second Binance mid poller with a smoothed $/s velocity."""

    def __init__(self, symbol):
        self.pair = PAIRS.get(symbol, symbol.upper() + "USDT")
        self._ring = []          # (ts, mid)
        self._vel_ema = None
        self._lock = threading.Lock()
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        url = f"{BN_HOST}/api/v3/ticker/bookTicker?symbol={self.pair}"
        while True:
            try:
                with urllib.request.urlopen(url, timeout=3) as r:
                    d = json.load(r)
                mid = (float(d["bidPrice"]) + float(d["askPrice"])) / 2.0
                now = time.time()
                with self._lock:
                    self._ring.append((now, mid))
                    while self._ring and now - self._ring[0][0] > 4 * BN_VEL_S:
                        self._ring.pop(0)
                    pts = [(t, p) for t, p in self._ring if now - t <= BN_VEL_S]
                    if len(pts) >= 2 and pts[-1][0] > pts[0][0]:
                        raw = (pts[-1][1] - pts[0][1]) / (pts[-1][0] - pts[0][0])
                        self._vel_ema = (raw if self._vel_ema is None
                                         else 0.4 * raw + 0.6 * self._vel_ema)
            except Exception:
                pass
            time.sleep(1.0)

    def mid(self):
        with self._lock:
            return self._ring[-1][1] if self._ring else None

    def vel(self):
        """smoothed $/s; None if feed cold or stale >10s."""
        with self._lock:
            if not self._ring or time.time() - self._ring[-1][0] > 10:
                return None
            return self._vel_ema

    def age(self):
        with self._lock:
            return time.time() - self._ring[-1][0] if self._ring else None


class Logger:
    def __init__(self):
        # window_secs=300 is deliberate even for the 15m loggers: 900 % 300 == 0,
        # so the 5-minute boundary snapshot lands on the same instant as a 15m
        # window open, and the feed's 10-window retention (50 min) still spans a
        # 15-minute window. It is correct — by arithmetic coincidence, not design.
        # Do not shorten that retention or change this to a non-divisor without
        # re-deriving it (see docs/HEALTH_2026-07-29.md, finding 6).
        self.feed = ChainlinkFeed([md.CL_SYM], window_secs=300)
        self.feed.start()
        self.bn_spot = BinanceSpot(SYMBOL)
        self.bn_pts = BinanceFeed(SYMBOL)
        self.bn_pts.start()
        self._sig = (None, 0.0)
        self._bars_strike = {}
        self._info = {}
        self._info_attempt = {}
        self._last_cl = None          # (value) for the stale flag
        self.cur = None               # per-window scratch
        self.pending = []             # finished windows awaiting outcome
        self.rows = 0

    # ---- helpers --------------------------------------------------------
    def _path(self):
        day = time.strftime("%Y%m%d", time.gmtime())
        # btc-5m keeps the legacy filename so the existing series is unbroken;
        # every other (symbol, duration) gets its own family, e.g.
        # convergence_btc15m_*.jsonl, convergence_eth5m_*.jsonl — without the
        # symbol in the name the four 5m loggers would collide in one file.
        if SYMBOL == "btc" and DUR == 300:
            stem = "convergence"
        else:
            stem = f"convergence_{SYMBOL}{LABEL}"
        return os.path.join(HERE, "data", f"{stem}_{day}.jsonl")

    def _write(self, rec):
        try:
            p = self._path()
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "a") as f:
                f.write(json.dumps(rec) + "\n")
            self.rows += 1
        except Exception as e:
            print(f"write failed: {str(e)[:60]}")

    def _sigma(self):
        if time.time() - self._sig[1] > 60:
            try:
                self._sig = (md.get_sigma_per_sec(time.time()), time.time())
            except Exception:
                pass
        return self._sig[0]

    def _strike(self, w):
        s = self.feed.window_open(md.CL_SYM, w)
        if s:
            self._strike_source = "ws"
            return s
        if w not in self._bars_strike:
            try:
                bars = md.fetch_window_bars(w)
                self._bars_strike[w] = bars[0][0] if 0 in bars else None
                for k in list(self._bars_strike):     # 2026-07-28b: prune
                    if k < w - 4 * DUR:
                        del self._bars_strike[k]
            except Exception:
                self._strike_source = None
                return None
        # v2.6.1 honesty tag: bars = Binance 1m open, a DIFFERENT feed than
        # the ws Chainlink fence — mixed-eyes rows must say so (Jul 22 the
        # fallback silently produced the *right* fence while ws rows lied).
        self._strike_source = "bars" if self._bars_strike.get(w) is not None else None
        return self._bars_strike.get(w)

    def _market(self, w):
        # Taping now starts at window OPEN, when gamma may not list the market
        # yet — so a failed lookup must RETRY (the old code cached the None for
        # the whole window, which would leave every book field null all window).
        got = self._info.get(w)
        if got is not None:
            return got
        if time.time() - self._info_attempt.get(w, 0.0) < 3.0:
            return None
        self._info_attempt[w] = time.time()
        for k in list(self._info_attempt):            # 2026-07-28b: prune even
            if k < w - 2 * DUR:                       # when lookups keep failing
                del self._info_attempt[k]
        try:
            info = slug_market_info(w)
        except Exception:
            return None
        if info is not None:
            self._info[w] = info
            for d in (self._info, self._info_attempt):
                for k in list(d):
                    if k < w - 2 * DUR:
                        del d[k]
        return info

    def _outcome(self, slug):
        # 2026-07-28 fix: the /markets/slug/<slug> path form fails (100% of the
        # 2,761 summaries on tape say "outcome never resolved"); the query-param
        # form is the one that works. Also require a DECISIVE print (>=0.99)
        # so a pre-resolution 0.6/0.4 book is never mistaken for a winner —
        # chainlink resolution can take a while, so we just keep retrying.
        try:
            r = md.safe_get("https://gamma-api.polymarket.com/markets",
                            params={"slug": slug}, timeout=8)
            if r is None or r.status_code != 200 or not r.json():
                return None
            m = r.json()[0]
            op = m.get("outcomePrices")
            op = json.loads(op) if isinstance(op, str) else op
            if not op or len(op) < 2:
                return None
            up, dn = float(op[0]), float(op[1])
            if max(up, dn) < 0.99:      # not resolved yet
                return None
            return ("UP" if up > dn else "DOWN", [up, dn])
        except Exception:
            return None

    # ---- per-window summary machinery -----------------------------------
    def _finish_window(self):
        if self.cur and self.cur.get("pick_ts"):
            self.cur["done_ts"] = time.time()
            self.cur["tries"] = 0
            self.pending.append(self.cur)
        self.cur = None

    def _drain_pending(self):
        for pw in list(self.pending):
            if time.time() - pw["done_ts"] < 20:
                continue
            out = self._outcome(pw["slug"])
            pw["tries"] += 1
            if out is None:
                if pw["tries"] > OUTCOME_TRIES:   # default 90 x 20s = 30 min patience
                    self.pending.remove(pw)
                    self._write({"t": "summary", "w": pw["w"], "slug": pw["slug"],
                                 "outcome": None, "note": "outcome never resolved",
                                 "close_cl": pw.get("last_cl"),
                                 "strike": pw.get("last_strike")})
                else:
                    pw["done_ts"] = time.time()   # retry in 20s
                continue
            out, op = out
            self.pending.remove(pw)
            self._write({"t": "summary", "w": pw["w"], "slug": pw["slug"],
                         "outcome": out, "outcome_prices": op,
                         "close_cl": pw.get("last_cl"),
                         "strike": pw.get("last_strike"),
                         "pick_ts": pw["pick_ts"], "pick_tl": pw["pick_tl"],
                         "side_fv": pw["side_fv"], "side_fvp": pw["side_fvp"],
                         "fv_at_pick": pw["fv_at_pick"], "fvp_at_pick": pw["fvp_at_pick"],
                         "vB_at_pick": pw["vB_at_pick"],
                         "agree_fv": pw["side_fv"] == out if pw["side_fv"] else None,
                         "agree_fvp": pw["side_fvp"] == out if pw["side_fvp"] else None,
                         "min_up_bid_band": pw["min_up_bid"],
                         "min_dn_bid_band": pw["min_dn_bid"],
                         "strike_revs": pw["strike_revs"],
                         "stale_ticks": pw["stale"], "ticks": pw["ticks"]})

    # ---- one tick -------------------------------------------------------
    def tick(self):
        w = wts_now()
        t_left = t_left_of(w)
        if self.cur and self.cur["w"] != w:
            self._finish_window()
        self._drain_pending()
        if t_left > ACTIVE_T:
            return
        if self.cur is None:
            self.cur = {"w": w, "slug": f"{SLUG_PREFIX}-{w}", "pick_ts": None,
                        "pick_tl": None, "side_fv": None, "side_fvp": None,
                        "fv_at_pick": None, "fvp_at_pick": None, "vB_at_pick": None,
                        "min_up_bid": None, "min_dn_bid": None,
                        "last_cl": None, "last_strike": None,
                        "strike_revs": 0, "stale": 0, "ticks": 0}

        cl = self.feed.get(md.CL_SYM)
        spot = cl["value"] if cl else None
        stale = 1 if (spot is not None and spot == self._last_cl) else 0
        if spot is not None:
            self._last_cl = spot
            self.cur["last_cl"] = spot
        strike = self._strike(w)
        sigma = self._sigma()
        bmid = self.bn_spot.mid()
        vB = self.bn_spot.vel()
        pts = self.bn_pts.points("UP")

        cush = z = fv = lean = zp = fvp = bar = None
        if spot is not None and strike is not None and sigma:
            cush = spot - strike
            den = sigma * math.sqrt(max(t_left, 1))
            z = cush / den
            fv = phi(z)
            lean = cush + (LAMBDA * vB * TAU if vB is not None else 0.0)
            zp = lean / den
            fvp = phi(zp)
            bar = 15.0 * math.tanh(zp / 1.5)

        ub = ua = db = da = None
        ubs = uas = dbs = das = None   # 2026-07-28b: top-of-book SIZES (shares)
        info = self._market(w)
        if info:
            try:
                bu = md.get_order_book(info["up_token_id"])
                bd = md.get_order_book(info["down_token_id"])
                if bu:
                    ub, ua = bu.get("best_bid"), bu.get("best_ask")
                    ubs, uas = bu.get("bid_size"), bu.get("ask_size")
                if bd:
                    db, da = bd.get("best_bid"), bd.get("best_ask")
                    dbs, das = bd.get("bid_size"), bd.get("ask_size")
            except Exception:
                pass

        c = self.cur
        c["ticks"] += 1
        c["stale"] += stale
        if c["last_strike"] is not None and strike is not None and strike != c["last_strike"]:
            c["strike_revs"] += 1
        if strike is not None:
            c["last_strike"] = strike
        # measurement #1: pick stays at t-3m (PICK_T) even though taping now
        # starts at window open — keeps summaries comparable with the old tape
        if c["pick_ts"] is None and fv is not None and t_left <= PICK_T:
            c.update(pick_ts=round(time.time(), 2), pick_tl=t_left,
                     side_fv="UP" if cush > 0 else "DOWN",
                     side_fvp="UP" if lean > 0 else "DOWN",
                     fv_at_pick=round(fv, 4), fvp_at_pick=round(fvp, 4),
                     vB_at_pick=round(vB, 4) if vB is not None else None)
        # measurement #2 raw material: min bids inside the 3->2min band
        if 120 <= t_left <= 180:
            if ub is not None:
                c["min_up_bid"] = ub if c["min_up_bid"] is None else min(c["min_up_bid"], ub)
            if db is not None:
                c["min_dn_bid"] = db if c["min_dn_bid"] is None else min(c["min_dn_bid"], db)

        rnd = lambda v, n=4: (round(v, n) if isinstance(v, (int, float)) else None)
        self._write({"t": "tick", "w": w, "ts": round(time.time(), 2), "tl": t_left,
                     "cl": rnd(spot, 2), "stale": stale, "strike": rnd(strike, 2),
                     "cush": rnd(cush, 2), "sig": rnd(sigma, 5),
                     "z": rnd(z, 3), "fv": rnd(fv, 4),
                     "bmid": rnd(bmid, 2), "vB": rnd(vB, 4),
                     "lean": rnd(lean, 2), "zp": rnd(zp, 3), "fvp": rnd(fvp, 4),
                     "bar": rnd(bar, 2), "bn": rnd(pts, 2),
                     "ub": ub, "ua": ua, "db": db, "da": da,
                     "ubs": rnd(ubs, 1), "uas": rnd(uas, 1),
                     "dbs": rnd(dbs, 1), "das": rnd(das, 1),
                     "cl_age": rnd(cl.get("age") if cl else None, 2),
                     "deg": bool(cl and cl.get("degraded")),
                     "strike_src": getattr(self, "_strike_source", None),
                     "basis": rnd(bmid - spot, 2) if (bmid is not None and spot is not None) else None})


def main():
    smoke = "--smoke" in sys.argv
    lg = Logger()
    stem = "convergence" if (SYMBOL == "btc" and DUR == 300) else f"convergence_{SYMBOL}{LABEL}"
    print(f"logger_v24 up: {SYMBOL} dur={DUR}s slug={SLUG_PREFIX} "
          f"lambda={LAMBDA} tau={TAU}s velwin={BN_VEL_S}s "
          f"active t<={ACTIVE_T}s pick t<={PICK_T}s -> data/{stem}_YYYYMMDD.jsonl")
    t0 = time.time()
    last_hb = 0.0
    # 2026-07-29 cadence fix. The old loop was `work(); sleep(1.0)`, so the true
    # period was 1.0 + work. Measured on 21h of live tape: median 1.17s per tick
    # (the two CLOB /book round-trips), which yielded 253 of 300 rows per 5m
    # window and 764 of 900 per 15m window — every window on tape, every day,
    # ~16% short. Nothing was crashing; the loop was just quietly slower than
    # the "one row per second" contract in the docstring.
    #
    # Deadline scheduling instead: sleep only the remainder of the slot. A 0.17s
    # tick now costs 1.00s, not 1.17s. A tick that overruns its slot does NOT
    # burst-catch-up (that would double-sample a second and desync `tl`); it
    # resyncs and increments `slipped`, which the heartbeat reports so a slow
    # feed shows up in the journal instead of silently thinning the tape.
    next_t = time.time()
    slipped = 0
    while True:
        next_t += TICK_S
        try:
            lg.tick()
        except Exception as e:
            print(f"tick error (non-fatal): {str(e)[:80]}")
        if time.time() - last_hb > 60:
            last_hb = time.time()
            print(f"heartbeat: rows={lg.rows} pending={len(lg.pending)} "
                  f"slipped={slipped} "
                  f"cl_age={(lg.feed.get(md.CL_SYM) or {}).get('age', '?')} "
                  f"bn_age={lg.bn_spot.age()}")
        if smoke and time.time() - t0 > 20:
            print(f"smoke done: rows={lg.rows} slipped={slipped}")
            return
        slack = next_t - time.time()
        if slack > 0:
            time.sleep(slack)
        else:
            slipped += 1
            next_t = time.time()


if __name__ == "__main__":
    main()
