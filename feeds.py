#!/usr/bin/env python3
"""
Resolution-aligned price feed. Polymarket up/down crypto markets resolve on
CHAINLINK data streams — so the bot must read the same source, not exchange spot.

Primary: Polymarket RTDS websocket (wss://ws-live-data.polymarket.com),
topic crypto_prices_chainlink (subscribe-all; filter client-side — the
per-symbol filter syntax is unreliable). Fallback: Coinbase REST, clearly
flagged DEGRADED so gates can refuse to bet on a mismatched feed.

Also snapshots the WINDOW OPEN (strike) per symbol at each window boundary,
so delta = chainlink_now - chainlink_open: both legs from the judge's feed.

Usage:
    feed = ChainlinkFeed(symbols=["btc/usd"], window_secs=300)
    feed.start()
    px = feed.get("btc/usd")   # {'value','ts','age','source','degraded'}
    strike = feed.window_open("btc/usd")   # None until a boundary is seen
"""
import asyncio
import json
import os
import threading
import time

import requests

RTDS = "wss://ws-live-data.polymarket.com"
# v-Jul28 zombie-socket watchdog: the RTDS connection can go half-dead — no
# frames arrive, but nothing errors, so recv() times out forever and the
# reconnect logic never fires. Tape evidence (Jul 26-28): ~50% of all ticks
# degraded, in 9-a-day runs of median ~20 min, max 61 min — while a HEALTHY
# connection delivers frames at median 0.5s age. If no frame (data or PONG)
# arrives for CL_WS_WATCHDOG seconds, the socket is a zombie: force-close and
# reconnect instead of waiting for TCP to notice. 30s is ~60x the healthy
# inter-frame gap on the subscribe-all firehose — silence that long is death,
# not quiet markets.
WS_WATCHDOG = float(os.getenv("CL_WS_WATCHDOG", "30"))
COINBASE = {"btc/usd": "BTC-USD", "eth/usd": "ETH-USD",
            "sol/usd": "SOL-USD", "xrp/usd": "XRP-USD"}
MAX_AGE = 8.0   # seconds before a tick is considered stale -> degraded


class ChainlinkFeed:
    def __init__(self, symbols, window_secs=300):
        self.symbols = set(symbols)
        self.window_secs = window_secs
        self.latest = {}          # sym -> (value, ts_ms, recv_time)
        self.opens = {}           # sym -> {window_ts: open_value}
        self._stop = False
        self._thread = None

    # ---- public API ----------------------------------------------------
    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop = True

    def get(self, sym):
        """Latest price; falls back to Coinbase REST (flagged degraded)."""
        rec = self.latest.get(sym)
        now = time.time()
        if rec and now - rec[2] <= MAX_AGE:
            return {"value": rec[0], "ts": rec[1], "age": now - rec[2],
                    "source": "chainlink", "degraded": False}
        try:  # fallback — different feed than resolution! gates should be stricter
            r = requests.get(f"https://api.exchange.coinbase.com/products/{COINBASE[sym]}/ticker",
                             timeout=3)
            return {"value": float(r.json()["price"]), "ts": time.time() * 1000,
                    "age": 0.0, "source": "coinbase-FALLBACK", "degraded": True}
        except Exception:
            return None

    def window_open(self, sym, window_ts=None):
        """Chainlink price captured at the window boundary (the true strike)."""
        w = window_ts or int(time.time() // self.window_secs * self.window_secs)
        return self.opens.get(sym, {}).get(w)

    # ---- internals -------------------------------------------------------
    def _record(self, sym, value, ts_ms):
        prev = self.latest.get(sym)
        now = time.time()
        self.latest[sym] = (value, ts_ms, now)
        w = int(now // self.window_secs * self.window_secs)
        d = self.opens.setdefault(sym, {})
        if w not in d:
            # first tick at/after the boundary = window open (strike).
            # if the previous tick was <2s before the boundary, it's the closer read.
            if prev and now - prev[2] < 2.0:
                d[w] = prev[0]
            else:
                d[w] = value
            # keep last 10 windows only
            for k in sorted(d)[:-10]:
                del d[k]

    def _run(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop.run_until_complete(self._client())

    async def _client(self):
        import websockets
        while not self._stop:
            try:
                async with websockets.connect(RTDS, ping_interval=None) as ws:
                    await ws.send(json.dumps({"action": "subscribe", "subscriptions": [
                        {"topic": "crypto_prices_chainlink", "type": "*", "filters": ""}]}))
                    last_ping = time.time()
                    last_msg = time.time()
                    while not self._stop:
                        if time.time() - last_ping > 5:
                            await ws.send("PING")
                            last_ping = time.time()
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=5)
                        except asyncio.TimeoutError:
                            if time.time() - last_msg > WS_WATCHDOG:
                                break    # zombie socket: close + reconnect NOW
                            continue
                        last_msg = time.time()
                        if not raw:
                            continue
                        try:
                            p = json.loads(raw).get("payload", {})
                        except Exception:
                            continue
                        sym = p.get("symbol")
                        if sym in self.symbols and "value" in p:
                            self._record(sym, float(p["value"]), p.get("timestamp", 0))
            except Exception:
                await asyncio.sleep(2)   # reconnect backoff


if __name__ == "__main__":
    f = ChainlinkFeed(["btc/usd", "xrp/usd", "sol/usd"])
    f.start()
    time.sleep(8)
    for s in ["btc/usd", "xrp/usd", "sol/usd"]:
        print(s, f.get(s))
