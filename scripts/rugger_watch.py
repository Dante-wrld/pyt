#!/usr/bin/env python3
"""Watch list of rug wallets whose tokens still pay (read-only study).

    python3 scripts/rugger_watch.py            # prints the table and writes rugger_watch_report.md

A wallet is a rugger once it has sold in an autopsied rug. Many of them also hold tokens that hit the +10% take most of the
time, and the 1-rug skip in trimdump gives those trades up. For every rugger that held 10%+ at the +70 s look of a trimlite
entry this replays the token at +10% take / -2% stop and the real 3% cost, and shows entries, hit rate, rugs and net, in
both halves of the data. A wallet is flagged EXEMPT-READY only when it passes what the big-take wallet 2w3nD9Vd passed:
WATCH_MIN_ENTRIES (default 30) entries, a hit rate of 89%+, a rug rate under 8%, and a positive net in BOTH halves.
Wallets listed in WATCH below are always shown, however few entries they have. Time-aware replays (scripts/exempt replay,
2026-10-18) showed that exempting by hit rate alone loses money live, so nothing here changes a book: this only reports.
"""
import collections
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))
sys.argv = ["replay_real_costs", "3.0"]
import replay_real_costs as R  # noqa: E402

WATCH = ("AcGLjWVZ", "3hDAFWWi")           # named on 2026-10-18: 100% hit, no rugs in our entries, only 10-18 entries so far
MIN_ENTRIES = int(os.getenv("WATCH_MIN_ENTRIES", "30"))
MIN_HIT, MAX_RUG_RATE = 0.89, 0.08


def collect():
    sellers = collections.Counter(r["seller"] for r in map(json.loads, open("launch_guard_rug_autopsy.jsonl"))
                                  if r.get("seller") and not r.get("seller_is_creator"))
    trades = [t for t in R.load("grad_trimlite", "2026-10-12T19:03:48") if t["mint"] in R.look]
    mid = sorted(t["opened"] for t in trades)[len(trades) // 2] if trades else 0
    per = collections.defaultdict(list)
    for t in trades:
        net = R.exit_net(t["path"], 10, 2) / 10
        for w, p in R.look[t["mint"]]["top_wallets"]:
            if p >= 10 and w in sellers:
                per[w].append((t["opened"], net))
    return sellers, per, mid, len(trades)


def summarize(entries, mid):
    nets = [n for _, n in entries]
    a = sum(n for t, n in entries if t < mid)
    b = sum(n for t, n in entries if t >= mid)
    return {"n": len(nets), "hit": sum(n > 0.5 for n in nets) / len(nets), "rugs": sum(n <= -2 for n in nets),
            "net": sum(nets), "h1": a, "h2": b}


def ready(s):
    return (s["n"] >= MIN_ENTRIES and s["hit"] >= MIN_HIT and s["rugs"] / s["n"] < MAX_RUG_RATE and s["h1"] > 0 and s["h2"] > 0)


def main():
    sellers, per, mid, total = collect()
    rows = sorted(((w, summarize(v, mid)) for w, v in per.items()), key=lambda x: -x[1]["net"])
    lines = [f"Rugger watch ({total} trimlite entries, +10%/-2%, 3% cost; {len(sellers)} wallets have sold in a rug)", "",
             "wallet    rugs on record | entries  hit    rugs  net $   (half1 / half2)  status"]
    for w, s in rows:
        watched = w.startswith(WATCH)
        if s["n"] < 10 and not watched:
            continue
        status = "EXEMPT-READY" if ready(s) else ("watching" if watched else "")
        if not ready(s) and watched:
            status += f" ({s['n']}/{MIN_ENTRIES} entries)"
        lines.append(f"{w[:8]}  {sellers[w]:3d}            | {s['n']:4d}   {s['hit']:4.0%}  {s['rugs']:3d}  {s['net']:+7.2f}   ({s['h1']:+.1f} / {s['h2']:+.1f})  {status}")
    shown = {w[:8] for w, _ in rows}
    for name in WATCH:
        if name not in shown:
            lines.append(f"{name}   (not held 10%+ in any entry yet)  watching (0/{MIN_ENTRIES} entries)")
    text = "\n".join(lines)
    open("rugger_watch_report.md", "w").write(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
