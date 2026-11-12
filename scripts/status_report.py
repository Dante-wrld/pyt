"""Compact status report for the paper books (read-only).

Prints a full report, then one `PUSH:` line (<200 chars, for a phone
notification), one `LOG:` line (for .away_log.md) and any `ALERT:` / `TOPUP:`
lines. Never writes anything and never touches a process.
"""
import datetime as dt
import json
import os
import re
import statistics as st
import subprocess
import sys
import time

os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
NOW = time.time()
sys.path.insert(0, os.getcwd())
from solana_launch_guard.rug_stats import rug_summary, verdict  # noqa: E402
BOOKS = [("momentum-take-v1", "launch_guard_momentum_take_capital.json", 10),
         ("young-big-v1", "launch_guard_young_big_capital.json", 10),
         ("young-trail-v1", "launch_guard_young_trail_capital.json", 10),
         ("young-dip-v1", "launch_guard_young_dip_capital.json", 10),
         ("young-step-v1", "launch_guard_young_step_capital.json", 10),
         ("young-guard-v1", "launch_guard_young_guard_capital.json", 10),
         ("young-rebuy-v1", "launch_guard_young_rebuy_capital.json", 10),
         ("young-combo-v1", "launch_guard_young_combo_capital.json", 10),
         ("young-aged-v1", "launch_guard_young_aged_capital.json", 10),
         ("old-swing-v1", "launch_guard_old_swing_capital.json", 10),
         ("old-swing-trail-v1", "launch_guard_old_swing_trail_capital.json", 10),
         ("hunter-v1", "launch_guard_agent_capital.json", 5),
         ("copy-lowliq-v1", "launch_guard_copy_lowliq_capital.json", 5),
         ("grad-take-v1", "launch_guard_grad_take_capital.json", 10),
         ("grad-solo-v1", "launch_guard_grad_solo_capital.json", 10),
         ("grad-shadow-v1", "launch_guard_grad_shadow_capital.json", 10),
         ("grad-late-v1", "launch_guard_grad_late_capital.json", 10),
         ("grad-trim-v1", "launch_guard_grad_trim_capital.json", 10),
         ("grad-trimlite-v1", "launch_guard_grad_trimlite_capital.json", 10),
         ("grad-trimbig-v1", "launch_guard_grad_trimbig_capital.json", 10),
         ("grad-runner-v1", "launch_guard_grad_runner_capital.json", 10),
         ("grad-latepool-v1", "launch_guard_grad_latepool_capital.json", 10),
         ("grad-trimcreator-v1", "launch_guard_grad_trimcreator_capital.json", 10),
         ("grad-trimlow-v1", "launch_guard_grad_trimlow_capital.json", 10),
         ("grad-trimdump-v1", "launch_guard_grad_trimdump_capital.json", 10),
         ("grad-trimbigwallet-v1", "launch_guard_grad_trimbigwallet_capital.json", 10),
         ("grad-trimquiet-v1", "launch_guard_grad_trimquiet_capital.json", 10),
         ("grad-trimboth-v1", "launch_guard_grad_trimboth_capital.json", 10),
         ("grad-trimbigpool-v1", "launch_guard_grad_trimbigpool_capital.json", 10),
         ("grad-trimorig-v1", "launch_guard_grad_trimorig_capital.json", 10),
         ("grad-trim6-v1", "launch_guard_grad_trim6_capital.json", 20),
         ("grad-trimwallet-v1", "launch_guard_grad_trimwallet_capital.json", 10),
         ("grad-trimrc-v1", "launch_guard_grad_trimrc_capital.json", 10),
         ("grad-trimrc10-v1", "launch_guard_grad_trimrc10_capital.json", 10),
         ("grad-trimrcwide-v1", "launch_guard_grad_trimrcwide_capital.json", 10),
         ("grad-trimlite10-v1", "launch_guard_grad_trimlite10_capital.json", 10),
         ("grad-trimwallet45-v1", "launch_guard_grad_trimwallet45_capital.json", 10),
         ("grad-fewholders-v1", "launch_guard_grad_fewholders_capital.json", 10),
         ("grad-fewlist-v1", "launch_guard_grad_fewlist_capital.json", 10),
         ("grad-fewwide-v1", "launch_guard_grad_fewwide_capital.json", 10),
         ]
VERSIONS = {k: v for k, v in json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "book_versions.json"))).items()
            if not k.startswith("_")}
GUARD = dt.datetime(2026, 10, 4, 3, 7, 45, tzinfo=dt.timezone.utc).timestamp()
alerts, topups = [], []

procs = int(subprocess.run("pgrep -f '[s]olana_launch_guard|[c]oin_tracker.py' | wc -l",
                           shell=True, capture_output=True, text=True).stdout.strip() or 0)
EXPECTED_PROCS = 21      # keep in step with HANDOFF.md "What is running"
if procs != EXPECTED_PROCS:
    alerts.append(f"{procs}/{EXPECTED_PROCS} processes running")
tb = []
for name in ("app", "agent_cli", "tracker", "momentum_take_shadow", "young_big_shadow", "young_trail_shadow", "young_step_shadow", "young_guard_shadow", "young_rebuy_shadow", "young_combo_shadow", "old_swing_shadow", "old_swing_trail_shadow", "copy_lowliq_shadow", "grad_take_shadow", "grad_solo_shadow", "grad_shadow_shadow", "grad_late_shadow", "grad_trim_shadow", "grad_trimlite_shadow", "grad_runner_shadow", "grad_trimcreator_shadow", "grad_trimlow_shadow", "grad_trimdump_shadow", "grad_trimbigwallet_shadow", "grad_trimquiet_shadow", "grad_trimboth_shadow", "grad_trimbigpool_shadow", "grad_trimorig_shadow", "grad_trim6_shadow", "grad_trimwallet_shadow", "grad_trimwallet45_shadow", "grad_trimlite10_shadow", "grad_trimrc_shadow", "grad_trimrc10_shadow", "grad_trimrcwide_shadow", "xstock_hold", "xstock_guard", "grad_fewholders_shadow", "grad_fewlist_shadow", "grad_fewwide_shadow", "graduation_crosscheck", "base_pools", "curve_trades", "swap_quote_watch", "rug_autopsy", "holder_watch", "position_holder_watch", "pool_ticks", "older_tokens",
             "fast_prices", "eval_tracker"):
    try:
        lines = open(f"{name}.log", errors="ignore").readlines()[-300:]
        recent = [l for l in lines if "Traceback" in l]
        if recent:
            tb.append(name)
    except OSError:
        pass
if tb:
    alerts.append("tracebacks in " + ",".join(tb))
stale = []
for j in ("recommendations", "portfolio", "copy_signals"):
    age = NOW - os.path.getmtime(f"launch_guard_{j}.json")
    if age > 90:
        stale.append(f"{j} {age:.0f}s")
if stale:
    alerts.append("stale snapshots: " + ", ".join(stale))
try:
    app = open("app.log", errors="ignore").read().splitlines()
    idx = max(i for i, l in enumerate(app) if "Subscribed to token migrations" in l)
    disc = sum(1 for l in app[idx:] if "Launch feed disconnected" in l)
except (OSError, ValueError):
    disc = -1
try:
    grad = sum(1 for _ in open("launch_guard_graduations.jsonl"))
except OSError:
    grad = 0

split = ""
try:
    line = [l for l in open("tracker.log", errors="ignore").readlines() if "PNL split" in l][-1]
    m = re.search(r"before 20:32 \$(\S+) \| since 20:32 \$(\S+) \| total \$(\S+)", line)
    split = f"before {m.group(1)} | since {m.group(2)} | total {m.group(3)}"
    stamp = line[:19]
except (OSError, IndexError, AttributeError):
    stamp = "?"

rows, push_books = [], []
for name, path, per_buy in BOOKS:
    if "RETIRED" in VERSIONS.get(name, {}).get("label", ""):
        continue                      # stopped books: no rows, no top-up alerts
    d = json.load(open(path))["agents"][name]
    all_trades = d.get("completed_trades", [])
    # a stale Jupiter price on a brand-new token booked +190% in seconds (2026-10-09, never real): left out
    # (grad books only: a +100% in seconds on a young pump such as FVNccdHg was a real move)
    fake = [x for x in all_trades if name.startswith("grad-") and x["return_pct"] > 100
            and x.get("holding_seconds", 1e9) < 120]
    t = [x for x in all_trades if x not in fake]
    ts = lambda x: dt.datetime.fromisoformat(x["closed_at"]).timestamp()
    since_guard = [x for x in t if ts(x) > GUARD]
    last2h = [x for x in t if ts(x) > NOW - 7200]
    pnl = lambda xs: sum(x["realized_pnl_usd"] for x in xs)
    opn = len(d.get("positions", {}))
    cash = d["cash_usd"]
    ver = VERSIONS.get(name)
    if ver:
        # figures for the book's CURRENT version only (see scripts/book_versions.json); older versions are not mixed in
        cur = [x for x in t if x["opened_at"][:19] >= ver["since"]]
        rs = rug_summary([x["return_pct"] for x in cur], [x["realized_pnl_usd"] for x in cur])
        rug_text = (f"{rs['rugs']} rugs (rate {rs['rate'] * 100:.1f}%, up to {rs['upper'] * 100:.1f}% at 95%, "
                    f"break-even {rs['break_even'] * 100:.1f}%: {verdict(rs)})") if cur else "0 rugs"
        rows.append(f"{name:17s} THIS VERSION ({ver['label']}): {len(cur)} trades {pnl(cur):+7.2f}, "
                    f"{rug_text} | last 2h {pnl(last2h):+6.2f} | cash {cash:6.2f} open {opn}"
                    + (f" | {len(fake)} fake stale-price trade(s) left out" if fake else ""))
    else:
        rows.append(f"{name:17s} total {pnl(t):+7.2f} ({len(t)} trades) | since guard {pnl(since_guard):+7.2f} "
                f"({len(since_guard)}) | last 2h {pnl(last2h):+6.2f} ({len(last2h)}) | cash {cash:6.2f} open {opn}" + (f" | {len(fake)} fake stale-price trade(s) left out" if fake else ""))
    if name in ("young-big-v1", "young-trail-v1", "young-dip-v1", "young-step-v1", "young-guard-v1", "young-rebuy-v1", "momentum-take-v1", "hunter-v1"):
        push_books.append(f"{ {'young-big-v1':'young','young-trail-v1':'trail','young-dip-v1':'dip','young-step-v1':'step','young-guard-v1':'guard','young-rebuy-v1':'rebuy'}.get(name, name.split('-')[0][:6]) } {pnl(last2h):+.1f}/{len(last2h)}t")
    if opn == 0 and cash < per_buy and name != "swing-v1":
        topups.append(f"{name} cash ${cash:.2f} below the ${per_buy} per-buy size with nothing open")

print(f"STATUS {dt.datetime.now().strftime('%a %H:%M')} | procs {procs}/{EXPECTED_PROCS} | feed disconnects since the app last subscribed {disc} | graduations logged {grad}")
print(f"coin_tracker ({stamp}): {split}")
print("\n".join(rows))
tot = split.split("total ")[-1] if split else "?"
health = "OK" if not alerts else "ALERT"
print(f"PUSH: {health} {dt.datetime.now().strftime('%H:%M')} total P&L {tot} | last 2h: {' '.join(push_books)} | {procs}/{EXPECTED_PROCS} up | grad {grad}"[:195])
print(f"LOG: {dt.datetime.now().strftime('%Y-%m-%d %H:%M')} | scheduled phone report | {health} procs {procs}/{EXPECTED_PROCS} feed disconnects {disc} graduations {grad} | {split} | " + " ; ".join(r.split(' | ')[0] for r in rows))
for a in alerts:
    print("ALERT:", a)
for t_ in topups:
    print("TOPUP:", t_)
