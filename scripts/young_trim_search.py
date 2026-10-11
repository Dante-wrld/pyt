"""Do the trims that work on the grad books carry over to the young and momentum books? (read-only)

Rebuilds every old-version young-big / trail / dip / combo / momentum-take trade (the ledgers saved when the books were
reset) with what the board and the entry log knew in the 5 minutes before the buy: five-minute volume and its trend across
the polls, buys and sells, liquidity growth, the price's drop from its recent high and its recent moves, token age, entry
premium and volatility. For each feature and cutoff it asks 'what if we skipped the tokens above (or below) it?' on the
earlier 60% of the trades (training) and the later 40% (validation). A rule counts only if it helps in both. A 'rug' here
is a trade that lost 30% or more. Each trade uses its own book's exit, so P&L is per trade, not per rule.

    python3 scripts/young_trim_search.py
"""
from __future__ import annotations

import json
import sqlite3
import statistics as st
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ts = lambda s: datetime.fromisoformat(s).timestamp()   # noqa: E731


def load_trades():
    seen, rows = set(), []
    for path, agent in ((".book_backups/launch_guard_young_big_capital.json.20261011_oldversions", "young-big-v1"),
                        (".book_backups/launch_guard_young_trail_capital.json.20261011_oldversions", "young-trail-v1"),
                        (".book_backups/launch_guard_young_dip_capital.json.20261011_oldversions", "young-dip-v1"),
                        (".book_backups/launch_guard_young_combo_capital.json.20261011_oldversions", "young-combo-v1"),
                        (".book_backups/launch_guard_momentum_take_capital.json.20261011_oldversions", "momentum-take-v1"),
                        ("launch_guard_young_big_capital.json", "young-big-v1"),
                        ("launch_guard_momentum_take_capital.json", "momentum-take-v1")):
        try:
            trades = json.load(open(ROOT / path))["agents"][agent].get("completed_trades", [])
        except (OSError, KeyError, ValueError):
            continue
        for t in trades:
            key = (agent, t["mint"], t["opened_at"][:16])
            if key in seen or t.get("entry_value_usd", 0) <= 0:
                continue
            seen.add(key)
            rows.append((agent, t))
    return sorted(rows, key=lambda r: r[1]["opened_at"])


def build():
    db = sqlite3.connect(f"file:{ROOT / 'launch_guard.db'}?mode=ro", uri=True)
    ctx = {}
    for line in open(ROOT / "launch_guard_entry_context.jsonl"):
        if '"MOMENTUM BUY"' not in line:
            continue
        try:
            r = json.loads(line)
        except ValueError:
            continue
        ctx.setdefault((r.get("agent"), r["mint"]), []).append((ts(r["at"]), r))
    out = []
    for agent, t in load_trades():
        o = ts(t["opened_at"])
        polls = db.execute("SELECT at, price, volume_m5_usd, buys_m5, sells_m5, liquidity_usd FROM board_samples "
                           "WHERE mint=? AND at BETWEEN ? AND ? ORDER BY at", (t["mint"], o - 300, o)).fetchall()
        if len(polls) < 3:
            continue
        f = {}
        first, last = polls[0], polls[-1]
        f["polls"] = float(len(polls))
        f["vol_m5"] = last[2]
        f["vol_trend"] = (last[2] / first[2]) if first[2] else None
        mid = polls[len(polls) // 2]
        f["vol_trend_recent"] = (last[2] / mid[2]) if mid[2] else None
        f["buys_m5"], f["sells_m5"] = float(last[3]), float(last[4])
        f["trades_m5"] = float(last[3] + last[4])
        f["buy_share"] = last[3] / max(last[3] + last[4], 1)
        f["liq"] = last[5]
        f["liq_growth"] = ((last[5] / first[5] - 1) * 100) if first[5] else None
        hi = max(p[1] for p in polls)
        f["below_high"] = (last[1] / hi - 1) * 100
        f["move_5m"] = (last[1] / first[1] - 1) * 100
        recent = [p for p in polls if p[0] >= last[0] - 60]
        f["move_60s"] = (last[1] / recent[0][1] - 1) * 100 if recent and recent[0][1] else None
        near = [r for a, r in ctx.get((agent, t["mint"]), []) if abs(a - o) < 400]
        if near:
            for k in ("pair_age_min", "first_seen_min", "entry_premium_pct", "vol_30s_pct", "chg_60s_pct"):
                if isinstance(near[0].get(k), (int, float)):
                    f[k] = float(near[0][k])
        out.append({"agent": agent, "o": o, "pnl": t["realized_pnl_usd"], "ret": t["return_pct"],
                    "feat": {k: v for k, v in f.items() if v is not None}})
    return out


def search(label, rs, top=8):
    rug = lambda r: r["ret"] <= -30   # noqa: E731
    cut = int(len(rs) * 0.6)
    tr, va = rs[:cut], rs[cut:]
    nt, nv = sum(r["pnl"] for r in tr), sum(r["pnl"] for r in va)
    print(f"\n=== {label}: {len(rs)} trades; train {len(tr)} net ${nt:+.2f} ({sum(map(rug, tr))} rugs), "
          f"validate {len(va)} net ${nv:+.2f} ({sum(map(rug, va))} rugs)")
    out = []
    for name in sorted({k for r in rs for k in r["feat"]}):
        vals = [r["feat"][name] for r in tr if name in r["feat"]]
        if len(vals) < 60:
            continue
        for c in sorted({round(q, 6) for q in st.quantiles(vals, n=20)}):
            for d in ("above", "below"):
                skip = lambda r: name in r["feat"] and (r["feat"][name] >= c if d == "above" else r["feat"][name] <= c)   # noqa: E731
                a, b = [r for r in tr if skip(r)], [r for r in va if skip(r)]
                if not (0.05 * len(tr) <= len(a) <= 0.4 * len(tr)) or len(b) < 8:
                    continue
                # a book that loses money gains from skipping ANY trades; count only the gain beyond skipping the same share at random
                ex_t = -sum(r["pnl"] for r in a) - len(a) / len(tr) * (-nt)
                ex_v = -sum(r["pnl"] for r in b) - len(b) / len(va) * (-nv)
                out.append((ex_t, ex_v, name, d, c, len(a), len(b), sum(map(rug, a)), sum(map(rug, b)),
                            sum(r["pnl"] > 0 for r in a), sum(r["pnl"] > 0 for r in b)))
    good = sorted([o for o in out if o[0] > 0 and o[1] > 0], key=lambda o: -min(o[0] / len(tr), o[1] / len(va)))
    print(f"{len(out)} rules tried; {len(good)} beat random skipping in both parts. Best per feature (excess gain over random):")
    seen = set()
    for o in good:
        if o[2] in seen:
            continue
        seen.add(o[2])
        print(f"   skip {o[2]} {o[3]} {o[4]:g}: excess train {o[0]:+.2f} / valid {o[1]:+.2f}; skips {o[5]}/{o[6]}; "
              f"rugs {o[7]}/{o[8]}; winners {o[9]}/{o[10]}")
        if len(seen) >= top:
            break
    if not good:
        print("   none")


def main() -> None:
    rows = build()
    search("momentum-take-v1 only (+5% take)", [r for r in rows if r["agent"] == "momentum-take-v1"])
    search("young books (big / trail / dip / combo)", [r for r in rows if r["agent"] != "momentum-take-v1"])


if __name__ == "__main__":
    main()
