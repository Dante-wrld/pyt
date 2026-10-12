#!/usr/bin/env python3
"""How the repeat sniper wallets trade a graduation: how much they accumulate, when they sell, what they make.

Takes the wallets that most often held 12-15% of a token's supply at our early holder look, reads their recent
transactions on-chain and groups them by token (read-only; Helius URL from SOLANA_RPC_HTTP_URL):
    python3 scripts/sniper_behavior.py [wallets=8] [transactions_per_wallet=150]
"""
import collections
import glob
import json
import os
import statistics as st
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, ROOT)
from solana_launch_guard.eval_cli import _load_dotenv  # noqa: E402

_load_dotenv()
from solana_launch_guard.holder_forensics import rpc_call  # noqa: E402
from solana_launch_guard.rug_autopsy import rpc_tx  # noqa: E402

WSOL = "So11111111111111111111111111111111111111112"
N_WALLETS = int(sys.argv[1]) if len(sys.argv) > 1 else 8
N_TX = int(sys.argv[2]) if len(sys.argv) > 2 else 150

grad = {}
for line in open("launch_guard_graduations.jsonl"):
    try:
        r = json.loads(line)
        grad.setdefault(r["mint"], r["at"])
    except (ValueError, KeyError):
        pass
count = collections.Counter()
for line in open("launch_guard_entry_context.jsonl"):
    try:
        r = json.loads(line)
    except ValueError:
        continue
    for owner, pct in (r.get("hf_top_wallets") or []):
        if 12.0 <= pct <= 15.0:
            count[owner] += 1
wallets = [w for w, _ in count.most_common(N_WALLETS)]
rugged = set()
for line in open("launch_guard_rug_autopsy.jsonl"):
    rugged.add(json.loads(line)["mint"])

tokens = {}      # (wallet, mint) -> events
for w in wallets:
    sigs = rpc_call("getSignaturesForAddress", [w, {"limit": min(N_TX, 1000)}]) or []
    for s in sigs:
        if s.get("err") or not s.get("blockTime"):
            continue
        tx = rpc_tx(s["signature"], rpc_call)
        if not tx:
            continue
        meta = tx["meta"]
        keys = [k["pubkey"] if isinstance(k, dict) else k for k in tx["transaction"]["message"]["accountKeys"]]
        sol = 0.0
        if w in keys:
            i = keys.index(w)
            sol += (meta["postBalances"][i] - meta["preBalances"][i]) / 1e9
        per = collections.defaultdict(float)
        for key, sign in (("preTokenBalances", -1), ("postTokenBalances", 1)):
            for b in meta.get(key, []):
                if b.get("owner") == w:
                    amt = float((b.get("uiTokenAmount") or {}).get("uiAmount") or 0)
                    if b["mint"] == WSOL:
                        sol += sign * amt
                    else:
                        per[b["mint"]] += sign * amt
        for mint, d in per.items():
            if mint in grad and abs(d) > 0:
                tokens.setdefault((w, mint), []).append((s["blockTime"] - grad[mint], d / 1e9 * 100, sol if len(per) == 1 else None))

print(f"{len(wallets)} wallets, {len(tokens)} graduated tokens traded")
rows = []
for (w, mint), ev in tokens.items():
    ev.sort()
    buys = [(t, p) for t, p, _ in ev if p > 0]
    sells = [(t, -p) for t, p, _ in ev if p < 0]
    if not buys:
        continue
    held = sum(p for _, p in buys)
    sold = sum(p for _, p in sells)
    sol_net = sum(s for _, _, s in ev if s is not None)
    buy_sol = -sum(s for _, pp, s in ev if pp > 0 and s is not None)
    sell_sol = sum(s for _, pp, s in ev if pp < 0 and s is not None)
    rows.append(dict(w=w[:8], mint=mint[:6], rug=mint in rugged, first_buy=buys[0][0], held=held, sells=len(sells),
                     first_sell=sells[0][0] if sells else None, last_sell=sells[-1][0] if sells else None,
                     sold=sold, first_sell_share=(sells[0][1] if sells else 0), sol_net=sol_net,
                     buy_sol=buy_sol, sell_sol=sell_sol))
done = [r for r in rows if r["sells"]]
print(f"{len(rows)} tokens bought, {len(done)} with a sale seen; {sum(r['rug'] for r in rows)} are autopsied rugs")
if done:
    q = lambda v, p: sorted(v)[int(len(v) * p)]
    print("accumulated before the first sale (% of supply): p10/p50/p90", [round(q([r['held'] for r in done], p), 1) for p in (.1, .5, .9)])
    print("first buy, seconds after graduation: p10/p50/p90", [round(q([r['first_buy'] for r in done], p)) for p in (.1, .5, .9)])
    print("first sale, seconds after graduation: p10/p50/p90", [round(q([r['first_sell'] for r in done], p)) for p in (.1, .5, .9)])
    print("sold in one swap:", sum(r['sells'] == 1 for r in done), "of", len(done), "| in 2-3 swaps:", sum(2 <= r['sells'] <= 3 for r in done), "| 4+:", sum(r['sells'] >= 4 for r in done))
    print("share of the position sold in the first sale: median", round(st.median(r['first_sell_share'] / r['held'] * 100 for r in done if r['held'] > 0)), "%")
    print("sold before our +76 s entry:", sum(r['first_sell'] < 76 for r in done), "| from +76 s to +120 s:", sum(76 <= r['first_sell'] < 120 for r in done), "| later:", sum(r['first_sell'] >= 120 for r in done))
    for lab, sel in (("autopsied rugs", [r for r in done if r["rug"]]), ("other tokens", [r for r in done if not r["rug"]])):
        if sel:
            print(f"{lab}: {len(sel)} | first sale median {round(st.median(r['first_sell'] for r in sel))} s | held median {round(st.median(r['held'] for r in sel), 1)}% | net SOL median {round(st.median(r['sol_net'] for r in sel), 2)}")
    print("by hour of the sale (first sale seconds after graduation, buckets of 30 s):", dict(sorted(collections.Counter(int(r['first_sell'] // 30) * 30 for r in done).items())))

# what a $10 stake would have become: sell proceeds over buy cost, for tokens sold out (90%+ of the position) with both known
full = [r for r in done if r["held"] > 0 and r["sold"] >= 0.9 * r["held"] and r["buy_sol"] > 0.5 and r["sell_sol"] > 0]
print()
print(f"{len(full)} tokens sold out with the SOL spent and received both read")
if full:
    roi = [r["sell_sol"] / r["buy_sol"] for r in full]
    print("cost of the ~13.5% position (SOL): p10/p50/p90", [round(q([r['buy_sol'] for r in full], p), 1) for p in (.1, .5, .9)])
    print("a $10 stake becomes: p10/p50/p90", [f"${q(roi, p) * 10:.2f}" for p in (.1, .5, .9)], "| average", f"${st.mean(roi) * 10:.2f}")
    print("sold above cost:", sum(x > 1 for x in roi), "of", len(roi), "| at 1.5x or better:", sum(x >= 1.5 for x in roi), "| at 2x or better:", sum(x >= 2 for x in roi), "| below cost:", sum(x < 1 for x in roi))
    for lab, lo, hi in (("first sale within 2 min", 0, 120), ("first sale 2-10 min", 120, 600), ("first sale after 10 min", 600, 1e9)):
        g = [r for r in full if lo <= r["first_sell"] < hi]
        if g:
            gr = [r["sell_sol"] / r["buy_sol"] for r in g]
            print(f"  {lab}: {len(g)} tokens | $10 -> median ${st.median(gr) * 10:.2f} (p10 ${q(gr, .1) * 10:.2f}, p90 ${q(gr, .9) * 10:.2f})")
    rg = [r["sell_sol"] / r["buy_sol"] for r in full if r["rug"]]
    if rg:
        print("  the autopsied rugs:", len(rg), "| $10 ->", [f"${x * 10:.2f}" for x in rg])
