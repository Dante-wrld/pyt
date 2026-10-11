"""Search for entry filters that trim rugs (read-only; train on the earlier 60%, check on the later 40%).

Every graduation the early books traded is rebuilt as a 75 s buy (the late book's entry, with its 'already down since
30 s' screen) under the plain +5%/-1% exit, with the numbers known by then: the recorder's pool activity, the price
and pool-SOL moves, and what the entry log holds (creator buy, graduation age, pool, holders, 5-minute trading,
RugCheck, holder wallets where logged). For each feature and cutoff it asks 'what if we skipped the tokens above
(or below) it?': the change in net P&L on the training part, then on the untouched later part. A rule only counts when
it helps in both. About 1,000 rules are tried, so a few will look good by luck: read the validation column.

    python3 scripts/entry_trim_search.py
"""
from __future__ import annotations

import json
import sqlite3
import statistics as st
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from profit_ideas_replay import ROOT, plain   # noqa: E402


def build():
    grad = {}
    for line in open(ROOT / "launch_guard_graduations.jsonl"):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("source") != "jupiter-crosscheck":
            grad.setdefault(row["mint"], row["at"])
    ctx = {}
    for line in open(ROOT / "launch_guard_entry_context.jsonl"):
        if '"graduated": true' not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        ctx[row["mint"]] = row
    mints = set()
    for path, agent in ((".book_backups/launch_guard_grad_shadow_capital.json.20261010_reset", "grad-shadow-v1"),
                        ("launch_guard_grad_shadow_capital.json", "grad-shadow-v1"),
                        ("launch_guard_grad_take_capital.json", "grad-take-v1"),
                        ("launch_guard_grad_solo_capital.json", "grad-solo-v1")):
        for t in json.load(open(ROOT / path))["agents"][agent]["completed_trades"]:
            if not (t["return_pct"] > 100 and t["holding_seconds"] < 120):
                mints.add(t["mint"])
    fast = sqlite3.connect(f"file:{ROOT / 'launch_guard_fast_prices.db'}?mode=ro", uri=True)
    pool = sqlite3.connect(f"file:{ROOT / 'launch_guard_pool_ticks.db'}?mode=ro", uri=True)
    first = pool.execute("SELECT MIN(at) FROM pool_ticks").fetchone()[0]
    rows = []
    for m in mints:
        g = grad.get(m)
        if not g or g < first:
            continue
        r = [(a - g, p) for a, p in fast.execute(
            "SELECT at, price FROM jup_prices WHERE mint=? AND at BETWEEN ? AND ? ORDER BY at", (m, g + 10, g + 1500))]
        ref = next((x for x in r if x[0] >= 30), None)
        ent = next((x for x in r if x[0] >= 75), None)
        if len(r) < 40 or not ref or not ent or ent[1] / ref[1] - 1 < -0.03:
            continue
        tk = pool.execute("SELECT at, quote_reserve FROM pool_ticks WHERE mint=? AND at BETWEEN ? AND ? ORDER BY at",
                          (m, g + 20, g + 75)).fetchall()
        if len(tk) < 10:
            continue

        def swaps(a, b):
            w = [x for x in tk if g + a <= x[0] <= g + b]
            nb = ns = 0
            vb = vs = 0.0
            for x, y in zip(w, w[1:]):
                d = y[1] - x[1]
                if d > 0.05:
                    nb += 1
                    vb += d
                elif d < -0.05:
                    ns += 1
                    vs += -d
            return len(w), nb, ns, vb, vs

        n1, b1, s1, vb1, vs1 = swaps(20, 32)
        n2, b2, s2, vb2, vs2 = swaps(32, 75)
        feat = {"upd_20_32": n1, "upd_32_75": n2, "buys_20_32": b1, "sells_20_32": s1, "buys_32_75": b2, "sells_32_75": s2,
                "sol_in_20_32": vb1, "sol_out_20_32": vs1, "sol_in_32_75": vb2, "sol_out_32_75": vs2,
                "price_chg_30_75": (ent[1] / ref[1] - 1) * 100, "pool_sol_chg_20_75": (tk[-1][1] / tk[0][1] - 1) * 100,
                "pool_sol_75": tk[-1][1], "price_30": ref[1]}
        c = ctx.get(m, {})
        for k in ("creator_sol", "creator_launches", "graduation_age_s", "pool_usd", "holder_count", "top_holders_pct",
                  "buys_5m", "sells_5m", "traders_5m", "net_buyers_5m", "buy_volume_5m", "chg_60s_pct", "vol_30s_pct",
                  "fit_graduations_prior_2min", "dev_mints", "rc_score", "rc_top10_wallets_pct", "rc_insider_pct",
                  "hf_top1_pct", "hf_top10_pct", "organic_buy_share_5m"):
            if isinstance(c.get(k), (int, float)):
                feat[k] = float(c[k])
        rows.append({"g": g, "feat": feat, "pnl": plain(r, ent, 5, 1) / 10, "path": r, "entry": ent})
    return sorted(rows, key=lambda x: x["g"])


def main() -> None:
    rows = build()
    cut = int(len(rows) * 0.6)
    train, valid = rows[:cut], rows[cut:]
    base_t, base_v = sum(r["pnl"] for r in train), sum(r["pnl"] for r in valid)
    print(f"{len(rows)} tokens; train {len(train)} (net ${base_t:+.2f}), validate {len(valid)} (net ${base_v:+.2f}); "
          f"rugs (<= -$2) train {sum(r['pnl'] <= -2 for r in train)}, validate {sum(r['pnl'] <= -2 for r in valid)}\n")
    names = sorted({k for r in rows for k in r["feat"]})
    out = []
    for name in names:
        vals = [r["feat"][name] for r in train if name in r["feat"]]
        if len(vals) < 100:
            continue
        cuts = sorted({round(q, 6) for q in st.quantiles(vals, n=20)})
        for c in cuts:
            for direction in ("skip_above", "skip_below"):
                def skipped(r):
                    v = r["feat"].get(name)
                    return v is not None and (v >= c if direction == "skip_above" else v <= c)
                tr = [r for r in train if skipped(r)]
                va = [r for r in valid if skipped(r)]
                if not (0.05 * len(train) <= len(tr) <= 0.40 * len(train)) or len(va) < 8:
                    continue
                gain_t = -sum(r["pnl"] for r in tr)          # P&L change from skipping them
                gain_v = -sum(r["pnl"] for r in va)
                out.append((gain_t, gain_v, name, direction, c, len(tr), len(va),
                            sum(r["pnl"] <= -2 for r in tr), sum(r["pnl"] <= -2 for r in va)))
    good = [o for o in out if o[0] > 0 and o[1] > 0]
    good.sort(key=lambda o: -min(o[0] / len(train), o[1] / len(valid)))
    print(f"{len(out)} rules tried; {len(good)} help on both parts. Best by the weaker of the two (change in net $ per token):\n")
    print(f"{'rule':44s} {'train gain':>10s} {'valid gain':>10s} {'skips tr/va':>11s} {'rugs skipped tr/va':>18s}")
    seen = set()
    for o in good:
        if o[2] in seen:
            continue
        seen.add(o[2])
        print(f"{o[2] + ' ' + o[3].replace('_', ' ') + ' ' + format(o[4], 'g'):44s} {o[0]:+10.2f} {o[1]:+10.2f} "
              f"{str(o[5]) + '/' + str(o[6]):>11s} {str(o[7]) + '/' + str(o[8]):>18s}")
        if len(seen) >= 12:
            break


if __name__ == "__main__":
    main()
