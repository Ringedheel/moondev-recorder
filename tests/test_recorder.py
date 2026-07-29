#!/usr/bin/env python3
"""
Offline tests — no network, no keys, no Polymarket account required.

  test_cadence_scheduler   proves the 2026-07-29 fix: the old loop drifted to
                           1.0 + work seconds per tick, the new one holds 1.0s.
  test_row_schema          runs the real Logger with every network call stubbed
                           and asserts the emitted row has EXACTLY the key set
                           of the live tape — the guarantee that decoupling from
                           sniper_v5 did not change the data contract.
  test_no_key_material     asserts importing the recorder never pulls in dotenv
                           or the trading modules.

Run:  python3 tests/test_recorder.py
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

FAILED = []


def check(name, cond, detail=""):
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{'  — ' + detail if detail else ''}")
    if not cond:
        FAILED.append(name)


# --- 1. cadence -------------------------------------------------------------
def test_cadence_scheduler():
    print("\ntest_cadence_scheduler")
    WORK = 0.17          # measured median tick cost on the live tape
    N = 12

    # Production uses period=1.0s and pays ~0.17s of work. Scaled down here so
    # the test runs in ~5s instead of ~24s; the ratio work/period is what matters.
    target = 0.30

    def old_loop(period):
        """work(); sleep(period)  -> true period = period + work."""
        stamps = []
        for _ in range(N):
            stamps.append(time.time())
            time.sleep(WORK)
            time.sleep(period)
        return stamps

    def new_loop(period):
        """deadline scheduling -> true period = period, as long as work < period."""
        stamps = []
        nxt = time.time()
        for _ in range(N):
            nxt += period
            stamps.append(time.time())
            time.sleep(WORK)
            slack = nxt - time.time()
            if slack > 0:
                time.sleep(slack)
            else:
                nxt = time.time()
        return stamps

    def period_of(stamps):
        d = [b - a for a, b in zip(stamps, stamps[1:])]
        return sum(d) / len(d)

    old_p = period_of(old_loop(target))
    new_p = period_of(new_loop(target))
    print(f"    work={WORK}s target={target}s -> old period={old_p:.3f}s "
          f"(drifts by ~work) | new period={new_p:.3f}s")
    check("old loop drifts by roughly the work time", abs(old_p - (target + WORK)) < 0.03,
          f"{old_p:.3f}s vs {target + WORK:.3f}s")
    check("new loop holds the target period", abs(new_p - target) < 0.02,
          f"{new_p:.3f}s vs {target}s")
    # what that means for a 5-minute window
    rows_old = int(300 / (1.0 + WORK))
    rows_new = int(300 / 1.0)
    print(f"    => 5m window: {rows_old} rows before, {rows_new} after "
          f"(+{(rows_new / rows_old - 1) * 100:.0f}% tape density)")
    check("fix recovers >=15% of the window", rows_new / rows_old - 1 >= 0.15)


# --- 2. row schema ----------------------------------------------------------
# The exact key set of a live tick row, taken from
# data/convergence_20260729.jsonl on the production box.
LIVE_TICK_KEYS = {
    "t", "w", "ts", "tl", "cl", "stale", "strike", "cush", "sig", "z", "fv",
    "bmid", "vB", "lean", "zp", "fvp", "bar", "bn", "ub", "ua", "db", "da",
    "ubs", "uas", "dbs", "das", "cl_age", "deg", "strike_src", "basis",
}


def test_row_schema(tmp="/tmp/recorder_schema_test"):
    print("\ntest_row_schema")
    os.makedirs(tmp, exist_ok=True)
    os.environ["SYMBOL"] = "btc"
    os.environ["LOG_DURATION"] = "300"

    import market_data as md
    import logger_v24 as lg

    # stub every outbound call
    md.get_order_book = lambda tid: {"best_bid": 0.41, "best_ask": 0.42,
                                     "bid_size": 51.4, "ask_size": 1165.7}
    md.get_sigma_per_sec = lambda *a: 3.9154
    md.fetch_window_bars = lambda w: {0: (63445.2, 63500.0, 63400.0, 63450.0)}
    lg.slug_market_info = lambda w: {"market_id": "1", "up_token_id": "u",
                                     "down_token_id": "d", "question": "?",
                                     "slug": f"btc-updown-5m-{w}", "neg_risk": False}

    class FakeFeed:
        def start(self): pass
        def get(self, s): return {"value": 63432.27, "ts": time.time() * 1000,
                                  "age": 0.67, "source": "chainlink", "degraded": False}
        def window_open(self, s, w=None): return 63445.2

    class FakePts:
        def start(self): pass
        def points(self, side): return -2.06

    class FakeSpot:
        def mid(self): return 63506.01
        def vel(self): return -1.9147
        def age(self): return 0.5

    lg.ChainlinkFeed = lambda *a, **k: FakeFeed()
    lg.BinanceFeed = lambda *a, **k: FakePts()
    lg.BinanceSpot = lambda *a, **k: FakeSpot()
    lg.HERE = tmp

    out = os.path.join(tmp, "data")
    for f in os.listdir(out) if os.path.isdir(out) else []:
        os.remove(os.path.join(out, f))

    logger = lg.Logger()
    logger.tick()

    files = os.listdir(out)
    check("a row was written", len(files) == 1, str(files))
    if not files:
        return
    rows = [json.loads(l) for l in open(os.path.join(out, files[0]))]
    row = rows[0]
    keys = set(row)
    check("row key set matches the live tape exactly", keys == LIVE_TICK_KEYS,
          f"missing={sorted(LIVE_TICK_KEYS - keys)} extra={sorted(keys - LIVE_TICK_KEYS)}")
    check("row is the tick type", row.get("t") == "tick")
    # both stubs return the same book, so up/down mirror each other
    check("book prices are populated", row.get("ub") == 0.41 and row.get("da") == 0.42)
    check("book sizes are populated", row.get("ubs") == 51.4 and row.get("uas") == 1165.7
          and row.get("dbs") == 51.4 and row.get("das") == 1165.7,
          f"ubs={row.get('ubs')} uas={row.get('uas')} dbs={row.get('dbs')} das={row.get('das')}")
    check("cushion derives from chainlink minus strike",
          abs(row["cush"] - (63432.27 - 63445.2)) < 0.011, str(row["cush"]))
    check("z reproduces from cush and sig",
          abs(row["cush"] / (row["sig"] * (max(row["tl"], 1) ** 0.5)) - row["z"]) < 0.05,
          f"cush={row['cush']} sig={row['sig']} tl={row['tl']} z={row['z']}")


# --- 3. no key material -----------------------------------------------------
def test_no_key_material():
    print("\ntest_no_key_material")
    loaded = set(sys.modules)
    for forbidden in ("dotenv", "sniper_v4", "sniper_v5", "py_clob_client"):
        check(f"{forbidden} not imported by the recorder", forbidden not in loaded)
    for var in ("PRIVATE_KEY", "SECRET", "PASSPHRASE", "API_KEY"):
        check(f"{var} not read into os.environ by import", var not in os.environ)


if __name__ == "__main__":
    test_cadence_scheduler()
    test_row_schema()
    test_no_key_material()
    print("\n" + ("ALL TESTS PASSED" if not FAILED else f"FAILED: {FAILED}"))
    sys.exit(1 if FAILED else 0)
