#!/usr/bin/env python3
"""Replay 'many wallets are putting real money in' entry signals over the stored older-token ticks (read-only study).

The older-token data has no per-wallet purchase sizes, only five-minute totals, so wallet counts and sizes are proxies:
organic_buyers5m (Jupiter's organic buyer count) and buy_vol5m / organic_buyers5m (average USD per buyer). Entries use
the live base filters (pool >= $150k, 24 h change < 30%, authorities, top holders) but NOT the typical-move cap, and the
live exits (stepped floors, trail 10%), the 24 h cooldown and one position per token (scripts/old_swing_backtest.py).
"""
import os
import statistics
import sys

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import old_swing_backtest as bt  # noqa: E402

SIGNALS = {
    "5+ buyers, avg >= $500 each": lambda r: (r.ob >= 5) & (r.avg >= 500),
    "5+ buyers, avg >= $500, net buying": lambda r: (r.ob >= 5) & (r.avg >= 500) & (r.bv > r.sv),
    "5+ buyers, >= $2,500 in 5 min": lambda r: (r.ob >= 5) & (r.bv >= 2500),
    "10+ buyers, avg >= $200 each": lambda r: (r.ob >= 10) & (r.avg >= 200),
    "20+ buyers, avg >= $100 each": lambda r: (r.ob >= 20) & (r.avg >= 100),
    "50+ buyers, avg >= $100 each": lambda r: (r.ob >= 50) & (r.avg >= 100),
    "100+ buyers, avg >= $100 each": lambda r: (r.ob >= 100) & (r.avg >= 100),
    "100+ buyers, avg >= $100, net buying": lambda r: (r.ob >= 100) & (r.avg >= 100) & (r.bv > r.sv),
}


EXTRA = {m: g.reset_index(drop=True) for m, g in pd.read_sql_query(
    "SELECT mint, organic_buyers5m FROM older_ticks WHERE price > 0 ORDER BY mint, at", bt.con).groupby("mint", sort=False)}


def candidates_for(rule):
    out = []
    for mint, g in bt.GROUPS.items():
        n = len(g)
        if n < 400:
            continue
        c1 = g["chg1h"].abs().to_numpy(float)
        scale = np.full(n, np.nan)
        for i in range(120, n, 10):
            w = c1[max(0, i - 1440):i + 1]
            w = w[~np.isnan(w)]
            if len(w) >= 120:
                scale[i:i + 10] = min(max(statistics.median(w), 0.3), 25.0)
        ob = np.resize(np.append(EXTRA[mint]["organic_buyers5m"].to_numpy(float)[:n], np.full(max(0, n - len(EXTRA[mint])), np.nan)), n)
        bv = g["buy_vol5m"].to_numpy(float)
        sv = g["sell_vol5m"].to_numpy(float)
        with np.errstate(divide="ignore", invalid="ignore"):
            avg = np.where(ob > 0, bv / ob, np.nan)
        frame = type("F", (), {"ob": ob, "bv": bv, "sv": sv, "avg": avg})
        hit = rule(frame)
        liq = g["liquidity"].to_numpy(float)
        c24 = g["chg24h"].to_numpy(float)
        top = g["top_holders_pct"].to_numpy(float)
        ma = g["mint_auth_off"].to_numpy(float)
        fa = g["freeze_auth_off"].to_numpy(float)
        at = g["at"].to_numpy(float)
        for i in np.where(hit)[0]:
            if i < 121 or np.isnan(scale[i]) or not liq[i] >= 150_000:
                continue
            if (not np.isnan(c24[i]) and c24[i] >= 30) or ma[i] == 0 or fa[i] == 0 or (not np.isnan(top[i]) and top[i] > 70):
                continue
            out.append(dict(mint=mint, i=int(i), sig="flow", u=float(scale[i]), at=float(at[i]),
                            minute=int(at[i] // 60), bounce=0.0, net_buy=bool(bv[i] > sv[i])))
    return out


def main():
    for name, rule in SIGNALS.items():
        cands = candidates_for(rule)
        toks = len({c["mint"] for c in cands})
        print(f"\n### {name}: {len(cands):,} qualifying rows on {toks} tokens")
        if not cands:
            continue
        for exit_name, trail in (("stepped floors", 0.0), ("trail 10%", 10.0)):
            trades = bt.run(cands, trail)
            bt.summary(exit_name, trades)


if __name__ == "__main__":
    main()
