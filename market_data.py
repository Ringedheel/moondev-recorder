#!/usr/bin/env python3
"""
Public market-data helpers for the passive recorder — no keys, no wallet, no orders.

These functions were extracted verbatim from the trading bot (sniper_v4/sniper_v5)
so the recorder can run standalone. That matters for two reasons:

  1. Publishing. The recorder used to `import sniper_v5`, which imports sniper_v4,
     which calls load_dotenv() and reads PRIVATE_KEY / API_KEY / SECRET / PASSPHRASE
     at import time. A passive recorder that advertises "no keys" should not have
     the key material in its address space, and this repo should not need it.
  2. Blast radius. The recorder is the one process that must never stop taping.
     Importing the executor's module graph meant an unrelated edit to the trading
     code could break the tape.

Behaviour is intentionally IDENTICAL to the deployed versions. Nothing here is
"improved" — see docs/HEALTH_2026-07-29.md for the defects that were found and
deliberately NOT fixed, so the tape schema stays stable mid-series.

Symbol is env-driven: SYMBOL=btc|eth|sol|xrp selects the Chainlink stream, the
Binance pair and the Coinbase product together, so a logger process cannot mix
one coin's price with another's book.
"""
import math
import os
import time
from datetime import datetime as _dt

import requests

SYMBOL = os.getenv("SYMBOL", "btc").lower()             # btc | eth | sol | xrp
CL_SYM = f"{SYMBOL}/usd"                                # chainlink stream symbol
BINANCE_SYM = {"btc": "BTCUSDT", "eth": "ETHUSDT",
               "sol": "SOLUSDT", "xrp": "XRPUSDT"}[SYMBOL]
CB_PRODUCT = {"btc": "BTC-USD", "eth": "ETH-USD",
              "sol": "SOL-USD", "xrp": "XRP-USD"}[SYMBOL]
LOOKBACK_MIN = int(os.getenv("SIGMA_LOOKBACK_MIN", "30"))   # bars for sigma estimate

CLOB_HOST = os.getenv("CLOB_HOST", "https://clob.polymarket.com")
GAMMA_HOST = os.getenv("GAMMA_HOST", "https://gamma-api.polymarket.com")


def safe_get(url, params=None, timeout=10):
    """GET that returns None on transport error instead of raising.

    NOTE (measured, see docs/HEALTH_2026-07-29.md): this returns the response
    object on ANY status, so callers that only check `status_code != 200` turn a
    429 into an indistinguishable None. That blindness is the single most
    consequential gap in the tape: the null-book rate is ~1% mid-window and 60% in
    the final 15 seconds, and nobody can currently tell whether the late nulls are
    the CLOB emptying at settlement or get_order_book discarding a usable
    one-sided book. Cross-process contention exists but is second-order (~1.9x
    after controlling for window phase — an earlier 15-24x figure did not control
    for it and was wrong). Kept as-is on purpose: adding a reason field changes
    the row schema.
    """
    try:
        return requests.get(url, params=params, timeout=timeout)
    except requests.exceptions.RequestException:
        return None


def get_order_book(token_id):
    """Top of book for one outcome token. None if the book is empty or the call fails.

    Polymarket returns bids ascending and asks descending, so [-1] is the touch
    on both sides.
    """
    response = safe_get(f"{CLOB_HOST}/book", params={"token_id": token_id}, timeout=10)
    if response is None or response.status_code != 200:
        return None
    data = response.json()
    bids, asks = data.get("bids", []), data.get("asks", [])
    if not bids or not asks:
        return None
    return {"best_bid": float(bids[-1]["price"]), "best_ask": float(asks[-1]["price"]),
            "bid_size": float(bids[-1].get("size") or 0) or None,
            "ask_size": float(asks[-1].get("size") or 0) or None}


def get_sigma_per_sec(now_ts=None):
    """Per-second vol from the last LOOKBACK_MIN 1-min bars (close-to-close + range blend).

    `now_ts` is accepted and ignored — kept so the signature matches the caller
    in the trading bot. Binance first, Coinbase fallback.
    """
    rets = ranges = None
    r = safe_get("https://api.binance.com/api/v3/klines",
                 {"symbol": BINANCE_SYM, "interval": "1m", "limit": LOOKBACK_MIN}, timeout=5)
    if r is not None and r.status_code == 200:
        ks = r.json()
        rets = [abs(float(k[4]) - float(k[1])) for k in ks]      # |close-open| per minute
        ranges = [float(k[2]) - float(k[3]) for k in ks]         # high-low per minute
    else:  # Coinbase fallback: candles = [time, low, high, open, close, volume]
        r = safe_get(f"https://api.exchange.coinbase.com/products/{CB_PRODUCT}/candles",
                     {"granularity": 60}, timeout=5)
        if r is None or r.status_code != 200:
            return None
        ks = r.json()[:LOOKBACK_MIN]
        rets = [abs(float(k[4]) - float(k[3])) for k in ks]
        ranges = [float(k[2]) - float(k[1]) for k in ks]
    if not rets:
        return None
    per_min = 0.5 * (sum(rets) / len(rets)) + 0.5 * (sum(ranges) / len(ranges)) / 2.0
    sig = (per_min / math.sqrt(60.0)) * 1.2530                   # E|X| -> sigma (sqrt(pi/2))
    return max(sig, 1e-9)


def fetch_window_bars(window_ts):
    """1-min OHLC for a 5-minute window: Binance -> Coinbase fallback.

    The recorder uses this only for bars[0][0] — the window-open price — as a
    STRIKE FALLBACK when the Chainlink websocket has not delivered the boundary
    tick. Rows tag which source was used via `strike_src` ("ws" vs "bars"),
    because Binance's 1m open is a different feed than the Chainlink fence that
    actually settles the market.

    NOTE: the +299s / offset<=4 arithmetic hardcodes a 5-minute window. For the
    15m loggers only offset 0 is ever read, so the fallback still returns the
    right open — but this function is NOT a general 15m bar fetcher. Do not
    reuse it as one without parameterising the duration.
    """
    bars = {}
    r = safe_get("https://api.binance.com/api/v3/klines",
                 {"symbol": BINANCE_SYM, "interval": "1m",
                  "startTime": window_ts * 1000, "endTime": (window_ts + 299) * 1000})
    if r is not None and r.status_code == 200:
        for k in r.json():
            off = int((k[0] / 1000 - window_ts) // 60)
            if 0 <= off <= 4:
                bars[off] = (float(k[1]), float(k[2]), float(k[3]), float(k[4]))
    if not bars:
        r = safe_get(f"https://api.exchange.coinbase.com/products/{CB_PRODUCT}/candles",
                     {"granularity": 60,
                      "start": _dt.utcfromtimestamp(window_ts).isoformat(),
                      "end": _dt.utcfromtimestamp(window_ts + 299).isoformat()})
        if r is not None and r.status_code == 200:
            for c in r.json():
                off = int((c[0] - window_ts) // 60)
                if 0 <= off <= 4:
                    bars[off] = (float(c[3]), float(c[2]), float(c[1]), float(c[4]))
    return bars


if __name__ == "__main__":
    print(f"symbol={SYMBOL} binance={BINANCE_SYM} coinbase={CB_PRODUCT} chainlink={CL_SYM}")
    print(f"sigma/sec = {get_sigma_per_sec()}")
    w = int(time.time() // 300 * 300)
    print(f"window {w} bars = {fetch_window_bars(w)}")
