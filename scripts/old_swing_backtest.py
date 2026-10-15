#!/usr/bin/env python3
"""Replay old-swing's dip/breakout signals over the stored older-token ticks (read-only study).

    python3 scripts/old_swing_backtest.py

Uses the live code for the signal maths (typical_move, exit_decision, impact_pct) on the minute-by-minute rows in
launch_guard_older_ticks.db, with the live entry filters (pool >= $150k, 24 h change < 30%, typical hourly move <= 3%,
mint/freeze authorities, top holders), a 24 h cooldown per token and one position per token. Each variant adds a
market filter (how many tokens are red right now) and/or a 'stabilised' check on top, so they can be compared on
the same signals. Only about five days of ticks exist, so read the per-day split before trusting any total.
"""
import datetime as dt
import os
import sqlite3
import statistics
import sys

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, ROOT)
from solana_launch_guard.copy_lowliq_shadow import impact_pct  # noqa: E402
from solana_launch_guard.old_swing_shadow import checkpoint_step, exit_decision  # noqa: E402

ORDER = 10.0
COST = 0.5
STOP, BUFFER, CONFIRM, LIQ_EXIT, MAX_HOLD = 30.0, 1.0, 2, 50.0, 30.0

con = sqlite3.connect("file:launch_guard_older_ticks.db?mode=ro", uri=True)
df = pd.read_sql_query(
    "SELECT mint, at, price, liquidity, chg1h, chg24h, top_holders_pct, mint_auth_off, freeze_auth_off, "
    "buy_vol5m, sell_vol5m FROM older_ticks WHERE price > 0 ORDER BY mint, at", con)
df["minute"] = (df["at"] // 60).astype(int)
mk = df.groupby("minute")["chg1h"].agg(med="median", down=lambda s: (s.dropna() < 0).mean(), n="count")
mk = mk[mk["n"] >= 30]
MKT_MED = mk["med"].to_dict()
MKT_DOWN = mk["down"].to_dict()
print(f"{len(df):,} rows, {df['mint'].nunique()} tokens, "
      f"{dt.datetime.fromtimestamp(df['at'].min(), dt.UTC):%m-%d %H:%M} to {dt.datetime.fromtimestamp(df['at'].max(), dt.UTC):%m-%d %H:%M} UTC")


def candidates():
    """Every (mint, row index) where the live entry rules pass, with the signal and the helper values."""
    out = []
    for mint, g in df.groupby("mint", sort=False):
        n = len(g)
        if n < 400:
            continue
        p = g["price"].to_numpy(float)
        ser = pd.Series(p)
        hi = ser.shift(1).rolling(120).max().to_numpy()
        lo = ser.shift(1).rolling(120).min().to_numpy()
        rmax = ser.rolling(240, min_periods=121).max().to_numpy()
        low30 = ser.rolling(30, min_periods=10).min().to_numpy()
        c1 = g["chg1h"].abs().to_numpy(float)
        scale = np.full(n, np.nan)
        for i in range(120, n, 10):
            w = c1[max(0, i - 1440):i + 1]
            w = w[~np.isnan(w)]
            if len(w) >= 120:
                scale[i:i + 10] = min(max(statistics.median(w), 0.3), 25.0)
        liq = g["liquidity"].to_numpy(float)
        c24 = g["chg24h"].to_numpy(float)
        top = g["top_holders_pct"].to_numpy(float)
        ma = g["mint_auth_off"].to_numpy(float)
        fa = g["freeze_auth_off"].to_numpy(float)
        bv = g["buy_vol5m"].to_numpy(float)
        sv = g["sell_vol5m"].to_numpy(float)
        at = g["at"].to_numpy(float)
        for i in range(121, n):
            u = scale[i]
            if np.isnan(u) or u > 3.0:
                continue
            if not (liq[i] >= 150_000) or (not np.isnan(c24[i]) and c24[i] >= 30):
                continue
            if ma[i] == 0 or fa[i] == 0 or (not np.isnan(top[i]) and top[i] > 70):
                continue
            sig = None
            if lo[i] > 0 and (hi[i] / lo[i] - 1) * 100 <= 3 * u and p[i] >= hi[i] * (1 + u / 100):
                sig = "breakout"
            elif (1 - p[i] / rmax[i]) * 100 >= 3 * u and (np.isnan(c24[i]) or c24[i] >= -10.0):
                sig = "dip"
            if sig:
                out.append(dict(mint=mint, i=i, sig=sig, u=float(u), at=float(at[i]),
                                minute=int(at[i] // 60), bounce=float((p[i] / low30[i] - 1) * 100) if low30[i] > 0 else 0.0,
                                net_buy=bool(bv[i] > sv[i]) if not (np.isnan(bv[i]) or np.isnan(sv[i])) else False))
    return out


GROUPS = {m: g.reset_index(drop=True) for m, g in df.groupby("mint", sort=False)}


def run(cands, trail_pct):
    """Take the candidates in time order, one open position per token and a 24 h cooldown."""
    trades = []
    free_at = {}
    for c in sorted(cands, key=lambda c: c["at"]):
        if c["at"] < free_at.get(c["mint"], 0):
            continue
        g = GROUPS[c["mint"]]
        i = c["i"]
        price, liq = float(g.at[i, "price"]), float(g.at[i, "liquidity"] or 0)
        entry = price * (1 + impact_pct(ORDER, liq) / 100)
        meta = {"peak": entry, "below": 0, "liquidity": liq, "scale": c["u"], "step_pct": checkpoint_step(c["u"]),
                "entered_at": c["at"]}
        exit_px, exit_at, why = None, None, "open"
        for j in range(i + 1, len(g)):
            pj, aj = float(g.at[j, "price"]), float(g.at[j, "at"])
            lj = g.at[j, "liquidity"]
            reason, _ = exit_decision(meta, pj, entry, now=aj, liquidity=float(lj) if lj and lj > 0 else None,
                                      stop_pct=STOP, cost_buffer_pct=BUFFER, confirm_cycles=CONFIRM,
                                      liquidity_exit_pct=LIQ_EXIT, max_hold_days=MAX_HOLD, trail_pct=trail_pct)
            if reason:
                exit_px, exit_at, why = pj, aj, reason
                break
        if exit_px is None:
            exit_px, exit_at = float(g.at[len(g) - 1, "price"]), float(g.at[len(g) - 1, "at"])
        slip = min(COST + impact_pct(ORDER, liq), 99.0)
        ret = (exit_px * (1 - slip / 100) / entry - 1) * 100
        trades.append(dict(c, ret=ret, why=why, exit_at=exit_at))
        free_at[c["mint"]] = exit_at + 24 * 3600 if why != "open" else 1e18
    return trades


def summary(label, trades):
    if not trades:
        print(f"  {label:44s} no trades")
        return
    r = [t["ret"] for t in trades]
    closed = [t for t in trades if t["why"] != "open"]
    days = {}
    for t in trades:
        d = dt.datetime.fromtimestamp(t["at"], dt.UTC).strftime("%d")
        days.setdefault(d, []).append(t["ret"] * ORDER / 100)
    perday = " ".join(f"{d}:{sum(v):+.1f}({len(v)})" for d, v in sorted(days.items()))
    print(f"  {label:44s} {len(trades):3d} trades ({len(closed)} closed) avg {statistics.mean(r):+5.1f}% "
          f"win {sum(x > 0 for x in r) / len(r) * 100:3.0f}% total {sum(r) * ORDER / 100:+7.1f} | by day {perday}")


def main():
    cands = candidates()
    print(f"{len(cands):,} candidate rows ({sum(c['sig'] == 'dip' for c in cands):,} dip, "
          f"{sum(c['sig'] == 'breakout' for c in cands):,} breakout)")
    variants = [
        ("no market filter", lambda c: True),
        ("dips only", lambda c: c["sig"] == "dip"),
        ("breakouts only", lambda c: c["sig"] == "breakout"),
        ("market median 1h change > -0.5%", lambda c: MKT_MED.get(c["minute"], 0) > -0.5),
        ("market median 1h change > 0%", lambda c: MKT_MED.get(c["minute"], 0) > 0),
        ("under 55% of tokens down", lambda c: MKT_DOWN.get(c["minute"], 1) < 0.55),
        ("under 65% of tokens down", lambda c: MKT_DOWN.get(c["minute"], 1) < 0.65),
        ("bounced 1u off the 30 min low", lambda c: c["bounce"] >= c["u"]),
        ("net buying in the last 5 min", lambda c: c["net_buy"]),
        ("bounce + net buying", lambda c: c["bounce"] >= c["u"] and c["net_buy"]),
        ("dips + market median > -0.5% + net buying", lambda c: c["sig"] == "dip" and MKT_MED.get(c["minute"], 0) > -0.5 and c["net_buy"]),
    ]
    for trail, name in ((10.0, "TRAIL 10% under the peak"), (0.0, "STEPPED floors"), (20.0, "TRAIL 20% under the peak")):
        print(f"\n== exit: {name}")
        for label, keep in variants:
            summary(label, run([c for c in cands if keep(c)], trail))


if __name__ == "__main__":
    main()
