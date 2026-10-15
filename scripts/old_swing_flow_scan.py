#!/usr/bin/env python3
"""Does buyer/seller activity at the entry separate winners from losers for old-swing's dip signals? (read-only study)

Reuses the live signal maths through scripts/old_swing_backtest.py, then splits the dip candidates into terciles of
each activity feature in launch_guard_older_ticks.db and replays the stepped-floor and trail-10% exits on each tercile.
"""
import os
import statistics
import sys

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import old_swing_backtest as bt  # noqa: E402

FEATURES = {
    "buy share of 5-min volume": lambda r: r["buy_vol5m"] / (r["buy_vol5m"] + r["sell_vol5m"]) if (r["buy_vol5m"] or 0) + (r["sell_vol5m"] or 0) > 0 else np.nan,
    "buy share of 5-min trades": lambda r: r["buys5m"] / (r["buys5m"] + r["sells5m"]) if (r["buys5m"] or 0) + (r["sells5m"] or 0) > 0 else np.nan,
    "net buyers (5 min)": lambda r: r["buyers_net5m"],
    "organic buyers (5 min)": lambda r: r["organic_buyers5m"],
    "traders (5 min)": lambda r: r["traders5m"],
    "5-min volume / liquidity": lambda r: r["vol5m"] / r["liquidity"] if r["liquidity"] else np.nan,
    "liquidity change (5 min)": lambda r: r["liq_chg5m"],
    "holder change (5 min)": lambda r: r["holder_chg5m"],
    "5-min price change": lambda r: r["chg5m"],
}


def main():
    import pandas as pd

    cols = "mint, at, buy_vol5m, sell_vol5m, buys5m, sells5m, buyers_net5m, organic_buyers5m, traders5m, vol5m, liquidity, liq_chg5m, holder_chg5m, chg5m"
    full = pd.read_sql_query(f"SELECT {cols} FROM older_ticks WHERE price > 0 ORDER BY mint, at", bt.con)
    groups = {m: g.reset_index(drop=True) for m, g in full.groupby("mint", sort=False)}
    cands = [c for c in bt.candidates() if c["sig"] == "dip"]
    for c in cands:
        g = groups[c["mint"]]
        c["row"] = g.iloc[c["i"]].to_dict() if c["i"] < len(g) else None
    cands = [c for c in cands if c["row"] is not None]
    print(f"{len(cands):,} dip candidate rows")
    for exit_name, trail in (("stepped floors", 0.0), ("trail 10%", 10.0)):
        print(f"\n===== exit: {exit_name}")
        base = bt.run(cands, trail)
        bt.summary("all dips", base)
        for name, fn in FEATURES.items():
            vals = np.array([fn(c["row"]) for c in cands], dtype=float)
            ok = ~np.isnan(vals)
            if ok.sum() < 300:
                print(f"  {name}: too little data")
                continue
            lo, hi = np.nanpercentile(vals[ok], [33.3, 66.7])
            for label, keep in (("low", lambda v: v <= lo), ("mid", lambda v: lo < v <= hi), ("high", lambda v: v > hi)):
                sub = [c for c, v, o in zip(cands, vals, ok) if o and keep(v)]
                bt.summary(f"{name} {label} (<= {lo:.3g} / > {hi:.3g})", bt.run(sub, trail))


if __name__ == "__main__":
    main()
