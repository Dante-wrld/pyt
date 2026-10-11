"""Exit when the pre-pull profile appears (read-only replay).

Before a pull the median rugged pool had about 9 buy events, 5.1 SOL bought and 2 sell events (0.5 SOL sold), counted
from +15 s after graduation. This replays a buy 75 s after graduation (skipping a token already down 3% since 30 s)
with the +5% take and -1% stop on every pool tick, and adds an exit that fires once the pool shows that profile:
at least BUYS buy events and SOLIN SOL bought, with at most MAXSELLS sell events. The counts run either from +15 s
(the way the profile was measured) or from our own buy. A buy event is a pool reserve update of +0.05 SOL or more,
a sell event one of -0.05 SOL or less. Costs 1.2%; fills at the tick price, so these numbers are optimistic.

    python3 scripts/conditions_exit_replay.py
"""
from __future__ import annotations

import statistics as st
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from drain_exit_replay import COST, load   # noqa: E402


def run(ticks, buy, buys=None, solin=None, maxsells=None, since_buy=False):
    t0, q0, p0 = buy
    nb = ns = 0
    sol_in = 0.0
    prev = None
    for at, q, p in ticks:
        if prev is not None and (not since_buy or at > t0):
            d = q - prev
            if d > 0.05:
                nb += 1
                sol_in += d
            elif d < -0.05:
                ns += 1
        prev = q
        if at <= t0:
            continue
        gain = (p / p0 - 1) * 100
        if gain >= 5 or gain <= -1:
            return gain - COST, "take/stop"
        if buys is not None and nb >= buys and sol_in >= solin and ns <= maxsells:
            return gain - COST, "profile"
        if at - t0 >= 600:
            return gain - COST, "hold"
    return (ticks[-1][2] / p0 - 1) * 100 - COST, "end"


def main() -> None:
    data = load(75.0)
    half = len(data) // 2
    print(f"{len(data)} graduations; buy 75 s after graduation; exit on the pre-pull profile\n")
    print(f"{'rule':58s} {'net $@10':>9s} {'earlier':>8s} {'later':>8s} {'rugs hit':>8s} {'exits by rule':>13s} {'winners cut':>11s}")
    base = [run(t, b)[0] for g, t, b in data]

    def row(name, **kw):
        res = [run(t, b, **kw) for g, t, b in data]
        r = [x[0] for x in res]
        cut = sum(1 for x, b0 in zip(res, base) if x[1] == "profile" and b0 > 0)
        print(f"{name:58s} {sum(r) / 10:+9.2f} {sum(r[:half]) / 10:+8.2f} {sum(r[half:]) / 10:+8.2f} "
              f"{sum(x <= -20 for x in r):8d} {sum(x[1] == 'profile' for x in res):13d} {cut:11d}")

    row("no profile exit (take +5% / stop -1% only)")
    for buys, solin, ms in ((9, 5.0, 2), (6, 3.0, 2), (12, 5.0, 2), (9, 5.0, 0), (9, 8.0, 2), (15, 10.0, 4)):
        row(f"counts from +15 s: {buys}+ buys, {solin:g}+ SOL, <= {ms} sells", buys=buys, solin=solin, maxsells=ms)
    for buys, solin, ms in ((3, 1.0, 1), (5, 2.0, 2), (9, 5.0, 2)):
        row(f"counts from our buy: {buys}+ buys, {solin:g}+ SOL, <= {ms} sells", buys=buys, solin=solin, maxsells=ms, since_buy=True)
    # what share of the tokens already show the profile at the buy
    nb_at_buy = []
    for g, t, b in data:
        nb = 0
        sol = 0.0
        ns = 0
        for (a0, q0, _), (a1, q1, _) in zip(t, t[1:]):
            if a1 > b[0]:
                break
            d = q1 - q0
            if d > 0.05:
                nb += 1
                sol += d
            elif d < -0.05:
                ns += 1
        nb_at_buy.append((nb, sol, ns))
    meets = sum(1 for nb, sol, ns in nb_at_buy if nb >= 9 and sol >= 5 and ns <= 2)
    print(f"\ntokens already showing 9+ buys, 5+ SOL and <=2 sells (counted from +15 s) at our 75 s buy: {meets} of {len(data)}")
    print(f"median at the buy: {st.median(x[0] for x in nb_at_buy):.0f} buys, {st.median(x[1] for x in nb_at_buy):.1f} SOL bought, {st.median(x[2] for x in nb_at_buy):.0f} sells")


if __name__ == "__main__":
    main()
