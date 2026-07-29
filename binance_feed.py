#!/usr/bin/env python3
"""
Binance momentum feed (v2.3, 2026-07-15) — weighted points for the executor.

Polls data-api.binance.vision (public market-data mirror: no auth, no geo-block,
works from both the Hetzner box and sandboxes; api.binance.com is geo-blocked
in some regions) for 1m klines and turns them into SIGNED POINTS on a +/-21
scale for the UP side:

    pts_up = W_M1 * tanh(0.7 * m1) + W_M3 * tanh(0.5 * m3) + W_FLOW * imb

    m1  = 1-minute return  / (sigma * sqrt(60))    (z-scaled momentum, fast)
    m3  = 3-minute return  / (sigma * sqrt(180))   (z-scaled momentum, slow)
    imb = taker buy volume / total volume over last 3 min, mapped to [-1, +1]
          (who is hitting the tape: buyers or sellers)
    sigma = stdev of the last 30 closed 1m returns (same vol normalizer idea
            as the z-score cushion; keeps points comparable across regimes)

Backtest (14.5 days Jul 1-15, 4,039 windows, 1,995 z>=0.75 picks, 1m klines):
  baseline wr 89.0% | pts>6: 90.6% (n=1274) | 3..6: 89.4% | 0..3: 82.3%
  | -3..0: 87.5% | pts<-3: 82.8% (n=64). Aligned 89.4% vs against 85.9%.
Interpretation: mild but stable edge at the tails -> use as (a) an entry veto
only when clearly fighting momentum, (b) a scoop/hold tiebreaker at the 0.90
sell decision. NOT a primary signal; weights env-tunable, fail-safe to None.

Fail-safe: any error or staleness > BN_STALE_S makes points() return None and
the executor behaves exactly as if the feature were off. Never raises.
"""
import json
import math
import os
import threading
import time
import urllib.request

BN_HOST = os.getenv("BN_HOST", "https://data-api.binance.vision")
BN_POLL_S = float(os.getenv("BN_POLL_S", "5"))
BN_STALE_S = float(os.getenv("BN_STALE_S", "30"))
BN_W_M1 = float(os.getenv("BN_W_M1", "10"))
BN_W_M3 = float(os.getenv("BN_W_M3", "6"))
BN_W_FLOW = float(os.getenv("BN_W_FLOW", "5"))

PAIRS = {"btc": "BTCUSDT", "eth": "ETHUSDT", "sol": "SOLUSDT", "xrp": "XRPUSDT"}


class BinanceFeed:
    def __init__(self, symbol="btc"):
        self.pair = PAIRS.get(symbol.lower(), symbol.upper() + "USDT")
        self._pts_up = None
        self._ts = 0.0
        self._thread = None

    # ---- public ----------------------------------------------------------
    def start(self):
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def points(self, side):
        """signed points for holding/entering SIDE ('UP'|'DOWN'); None if stale."""
        if self._pts_up is None or time.time() - self._ts > BN_STALE_S:
            return None
        return self._pts_up if side == "UP" else -self._pts_up

    def age(self):
        return time.time() - self._ts if self._ts else None

    # ---- internals -------------------------------------------------------
    def _loop(self):
        while True:
            try:
                self._pts_up = self._compute()
                self._ts = time.time()
            except Exception:
                pass                      # stale -> points() returns None
            time.sleep(BN_POLL_S)

    def _fetch(self):
        url = (f"{BN_HOST}/api/v3/klines?symbol={self.pair}"
               f"&interval=1m&limit=35")
        with urllib.request.urlopen(url, timeout=8) as r:
            return json.load(r)

    def _compute(self):
        kl = self._fetch()
        if len(kl) < 33:
            raise ValueError("short klines")
        closes = [float(k[4]) for k in kl]
        vols = [float(k[5]) for k in kl]
        tbuys = [float(k[9]) for k in kl]
        last = closes[-1]                          # current (open) candle close
        # sigma from the 30 closed candles before the current one
        rets = [(closes[i] - closes[i - 1]) / closes[i - 1]
                for i in range(len(closes) - 31, len(closes) - 1)]
        mu = sum(rets) / len(rets)
        sigma = math.sqrt(sum((r - mu) ** 2 for r in rets) / len(rets)) * last
        if sigma <= 0:
            raise ValueError("zero sigma")
        m1 = (last - closes[-2]) / sigma           # 1m return in candle-sigmas
        m3 = (last - closes[-4]) / (sigma * math.sqrt(3))
        tv = sum(vols[-3:])
        imb = (sum(tbuys[-3:]) / tv * 2 - 1) if tv > 0 else 0.0
        return (BN_W_M1 * math.tanh(0.7 * m1)
                + BN_W_M3 * math.tanh(0.5 * m3)
                + BN_W_FLOW * imb)


if __name__ == "__main__":
    f = BinanceFeed(os.getenv("SYMBOL", "btc"))
    f._pts_up = f._compute()
    f._ts = time.time()
    print(f"{f.pair}: pts_up={f._pts_up:+.2f}  (UP {f.points('UP'):+.2f} / DOWN {f.points('DOWN'):+.2f})")
