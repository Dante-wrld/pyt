#!/usr/bin/env python3
"""Does the wallet that dumps show itself before the pool is pulled? (read-only study)

    python3 scripts/holder_precursor_report.py

Reads launch_guard_position_holders.jsonl (solana_launch_guard/position_holder_watch.py: the top wallets of each token a
book holds, about every 5 s from our entry until 40 s after we left) and rug_autopsy's pulls. For every token it checks,
in the readings BEFORE the pull (rugged tokens) or before the exit (all others), whether:
  * the top non-pool wallet's share fell by 1+ points between two readings (the opener moving tokens out),
  * the wallet set changed (a wallet entered the top 5 or left it),
  * the total wallet share fell.
and how many seconds before the pull the first such change showed. A signal only counts as a warning when it fires on
rugged tokens clearly more often than on tokens that did not rug, with a lead time long enough to sell.
"""
import collections
import json
import os
import statistics as st
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
READINGS = "launch_guard_position_holders.jsonl"


def load():
    rows = collections.defaultdict(list)
    try:
        for line in open(READINGS):
            r = json.loads(line)
            if r.get("top_wallets"):
                rows[r["mint"]].append(r)
    except OSError:
        pass
    for v in rows.values():
        v.sort(key=lambda r: r["at"])
    pulls = {}
    for line in open("launch_guard_rug_autopsy.jsonl"):
        r = json.loads(line)
        if r.get("seconds_from_exit") is not None and r.get("seller") and not r.get("seller_is_creator"):
            pulls[r["mint"]] = (r["closed_at"] + r["seconds_from_exit"], r["seller"])
    return rows, pulls


def signals(readings, end):
    """First time before `end` that each signal fired, or None."""
    first = {"top_wallet_share_fell": None, "wallet_set_changed": None, "total_wallet_share_fell": None, "seller_share_fell": None}
    prev = None
    for r in readings:
        if r["at"] >= end:
            break
        top = {w: p for w, p in r["top_wallets"] if p >= 3}
        if prev is not None:
            ptop, pwal = prev
            if first["top_wallet_share_fell"] is None and any(w in top and ptop[w] - top[w] >= 1.0 for w in ptop):
                first["top_wallet_share_fell"] = r["at"]
            if first["wallet_set_changed"] is None and set(top) != set(ptop):
                first["wallet_set_changed"] = r["at"]
            if first["total_wallet_share_fell"] is None and pwal is not None and (r.get("wallets_pct") or 0) <= pwal - 1.0:
                first["total_wallet_share_fell"] = r["at"]
        prev = (top, r.get("wallets_pct"))
    return first


def main():
    rows, pulls = load()
    rugged = [m for m in rows if m in pulls]
    normal = [m for m in rows if m not in pulls]
    print(f"{len(rows)} tokens with readings: {len(rugged)} pulled, {len(normal)} not pulled "
          f"({sum(len(v) for v in rows.values())} readings, median gap {st.median([b['at'] - a['at'] for v in rows.values() for a, b in zip(v, v[1:])] or [0]):.1f} s)")
    if len(rugged) < 5:
        print("not enough pulls yet (need about 20) to say anything; keep the watcher running")
    for name in ("top_wallet_share_fell", "wallet_set_changed", "total_wallet_share_fell"):
        fired_r = [(pulls[m][0] - signals(rows[m], pulls[m][0])[name]) for m in rugged if signals(rows[m], pulls[m][0])[name]]
        def exit_time(m):
            return rows[m][-1]["at"]
        fired_n = [m for m in normal if signals(rows[m], exit_time(m))[name]]
        lead = f"lead time before the pull: median {st.median(fired_r):.0f} s (min {min(fired_r):.0f}, max {max(fired_r):.0f})" if fired_r else "never fired before a pull"
        print(f"  {name:26s} pulled tokens: {len(fired_r)}/{len(rugged)} ({len(fired_r) / max(1, len(rugged)):.0%}) | normal tokens: "
              f"{len(fired_n)}/{len(normal)} ({len(fired_n) / max(1, len(normal)):.0%}) | {lead}")
    sellers = [m for m in rugged if any(w == pulls[m][1] for r in rows[m] for w, _ in r["top_wallets"])]
    print(f"the autopsy's seller appears among the top-5 wallets in the readings for {len(sellers)} of {len(rugged)} pulled tokens")


if __name__ == "__main__":
    sys.exit(main())
