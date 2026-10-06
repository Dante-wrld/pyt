"""Reproduce the headline paper-trading analyses from this branch's files only.

    python3 replay.py

Reads trades/*.csv (every completed trade) and prices/price_paths.csv (prices from
2 minutes before to 15 minutes after each entry: 5-second Jupiter readings where we
had them, 33-second board samples otherwise). Standard library only.

It prints (1) the actual results per book, (2) the exit-rule grid on the 5-second
entries of the two MOMENTUM BUY books, (3) the same entries split by the
30-second volatility before entry, and (4) split by how far the entry price sat
above the median of the prior ~35 seconds. Round-trip cost 1.2%, as in the books.
Small samples: read the "se" (standard error) column before trusting a difference.
"""
from __future__ import annotations

import csv
import statistics as st
from bisect import bisect_right
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).parent
COST = 1.2


def epoch(text: str) -> float:
    return datetime.fromisoformat(text).timestamp()


def load_paths():
    paths: dict[str, list[tuple[float, float, str]]] = {}
    with open(HERE / "prices" / "price_paths.csv") as fh:
        for row in csv.DictReader(fh):
            paths.setdefault(row["mint"], []).append(
                (float(row["epoch_seconds"]), float(row["price_usd"]), row["source"]))
    for rows in paths.values():
        rows.sort()
    return paths


def load_trades(book):
    with open(HERE / "trades" / f"{book}.csv") as fh:
        return list(csv.DictReader(fh))


def summarize(label, returns, dollars=None):
    if not returns:
        print(f"  {label:48s} n=0")
        return
    se = st.pstdev(returns) / len(returns) ** 0.5 if len(returns) > 1 else float("nan")
    total = (f" total ${dollars:+7.2f} (actual)" if dollars is not None
             else f" total ${sum(returns) / 10:+7.2f} on $10 trades")
    print(f"  {label:48s} n={len(returns):3d} mean {st.mean(returns):+6.2f}% "
          f"(se {se:4.1f}) win {sum(r > 0 for r in returns) / len(returns):4.0%}{total}")


def simulate(path, entry_time, entry_price, take, stop, hold):
    """First of: +take%, -stop% or the hold limit, filled at the first reading that crosses."""
    last = None
    for at, price, _ in path:
        if at <= entry_time:
            continue
        gain = (price / entry_price - 1) * 100
        last = gain
        if gain >= take or gain <= -stop or at - entry_time >= hold:
            return gain - COST
    return None if last is None else last - COST


def entries(paths, book, five_second_only=True):
    out = []
    for t in load_trades(book):
        mint, opened = t["mint"], epoch(t["opened_at"])
        rows = paths.get(mint, [])
        window = [r for r in rows if opened - 45 <= r[0] <= opened + 900]
        if not window or (five_second_only and any(r[2] != "jupiter_5s" for r in window)):
            continue
        out.append({"mint": mint, "t0": opened, "price": float(t["entry_price"] or 0),
                    "path": [r for r in rows if r[0] > opened], "pre": [r for r in rows if opened - 45 <= r[0] <= opened + 1],
                    "ret": float(t["return_pct"])})
    return out


def volatility(pre):
    prices = [p for _, p, _ in pre][-7:]
    if len(prices) < 5:
        return None
    moves = [(prices[i] / prices[i - 1] - 1) * 100 for i in range(1, len(prices))]
    return st.pstdev(moves)


def premium(pre, price):
    prior = sorted(p for _, p, _ in pre[:-1])
    if len(prior) < 4 or price <= 0:
        return None
    return (price / st.median(prior) - 1) * 100


def main():
    paths = load_paths()
    print("1) ACTUAL results (all trades in the CSVs)")
    for book in ("momentum-take-v1", "young-big-v1", "hunter-v1", "wide-fresh-v1", "wide-v1", "swing-v1", "copy-v1"):
        rows = load_trades(book)
        summarize(book, [float(r["return_pct"]) for r in rows],
                  dollars=sum(float(r["realized_pnl_usd"]) for r in rows))
    pool = entries(paths, "momentum-take-v1") + entries(paths, "young-big-v1")
    print(f"\n   {len(pool)} entries of the two MOMENTUM BUY books have 5-second prices around them")
    print("\n2) exit-rule grid on those entries (stop -10%; hold 5 min up to +5%, 10 min above)")
    for take in (2, 5, 8, 15, 30):
        hold = 300 if take <= 5 else 600
        res = [simulate(e["path"], e["t0"], e["price"], take, 10, hold) for e in pool]
        summarize(f"take +{take}%", [r for r in res if r is not None])
    print("\n3) by the 30-second volatility before entry")
    for lo, hi in ((0, 3), (3, 6), (6, 10), (10, 1e9)):
        rs, actual = [], []
        for e in pool:
            v = volatility(e["pre"])
            if v is not None and lo <= v < hi:
                r = simulate(e["path"], e["t0"], e["price"], 5, 10, 300)
                if r is not None:
                    rs.append(r)
                    actual.append(e["ret"])
        name = f"volatility {lo}-{'+' if hi > 1e8 else hi}%"
        summarize(name + " | replay +5%/-10%/5 min", rs)
        summarize(name + " | what the books actually got", actual)
    print("\n4) by entry price vs the median of the prior ~35 s")
    for lo, hi in ((-1e9, 0), (0, 5), (5, 10), (10, 1e9)):
        rs, actual = [], []
        for e in pool:
            p = premium(e["pre"], e["price"])
            if p is not None and lo <= p < hi:
                r = simulate(e["path"], e["t0"], e["price"], 5, 10, 300)
                if r is not None:
                    rs.append(r)
                    actual.append(e["ret"])
        name = f"entry {('-inf' if lo < -1e8 else lo)}..{('+inf' if hi > 1e8 else hi)}% vs the median"
        summarize(name + " | replay", rs)
        summarize(name + " | actual", actual)


def hunter_trailing_grid():
    """5) hunter-v1: would selling the moment a post-+20% peak falls X% (no wait for
    sell-pressure confirmation) have beaten what the book actually did? Uses the
    price paths up to 15 min after entry; a trade whose trigger is not hit keeps its
    actual result. Mostly 33-second samples, so coarse. No cost is modelled for hunter."""
    paths = load_paths()
    rows = []
    for t in load_trades("hunter-v1"):
        o, c, p0 = epoch(t["opened_at"]), epoch(t["closed_at"]), float(t["entry_price"] or 0)
        pts = [r for r in paths.get(t["mint"], []) if o < r[0] <= c + 5]
        if p0 > 0 and len(pts) >= 3:
            rows.append((t, p0, pts))
    print(f"\n5) hunter-v1 hard trailing stop (arm +20%, hard stop -20%), {len(rows)} trades with price paths")
    actual = sum(float(t["realized_pnl_usd"]) for t, _, _ in rows)
    print(f"  actual (confirmed exits)                         total ${actual:+7.2f}")
    for dd in (8, 10, 12, 15, 20, 25):
        delta = 0.0
        changed = 0
        for t, p0, pts in rows:
            peak, hit = p0, None
            for _, p, _ in pts:
                peak = max(peak, p)
                if (p / p0 - 1) * 100 <= -20 or ((peak / p0 - 1) * 100 >= 20 and (peak - p) / peak * 100 >= dd):
                    hit = (p / p0 - 1) * 100
                    break
            if hit is not None:
                delta += (hit - float(t["return_pct"])) / 100 * float(t["entry_value_usd"])
                changed += abs(hit - float(t["return_pct"])) > 1e-9
        print(f"  sell at once on {dd:2d}% fall from the peak           changes {changed:3d} trades, ${delta:+6.2f} vs actual")


if __name__ == "__main__":
    main()
    hunter_trailing_grid()
