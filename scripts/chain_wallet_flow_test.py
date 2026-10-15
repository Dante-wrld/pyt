#!/usr/bin/env python3
"""Chain-level test: do wallets putting real money into a fresh graduate in its first 75 s predict the trade? (study)

    python3 scripts/chain_wallet_flow_test.py fetch [N]   # read each sampled token's swaps from the chain (resumable)
    python3 scripts/chain_wallet_flow_test.py report      # the table

Sample: every trimlite trade from the last 40 hours that rugged (-20% or worse) plus a random fill of the rest up to N
tokens (default 60). For each token it lists the swaps on the graduated pool's SOL vault between graduation and +75 s
(the book buys at +75 s), reads each transaction (first signer = the wallet, change of the vault's SOL = the buy or the
sell) and adds up what each wallet put in. Results are cached in chain_flow_cache.jsonl. Read-only: RPC reads only
(about 300-1,000 getTransaction calls per token, 4 at a time, retried on 429).
"""
import collections
import datetime as dt
import json
import os
import random
import ssl
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, ROOT)
CACHE = "chain_flow_cache.jsonl"
WINDOW_END = 75
THREADS = 4
SOL_USD = 117.5       # Jupiter's SOL reference in this bot (usd_per_sol_reference held 117.5 +-1)


def sample(n):
    ledger = list(json.load(open("launch_guard_grad_trimlite_capital.json"))["agents"].values())[0]
    grad = {}
    for line in open("launch_guard_graduations.jsonl"):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        grad.setdefault(row["mint"], (row["at"], row["signature"]))
    cutoff = time.time() - 40 * 3600
    trades = [t for t in ledger["completed_trades"] if t["mint"] in grad and grad[t["mint"]][0] >= cutoff]
    rugs = [t for t in trades if t["return_pct"] <= -20]
    rest = [t for t in trades if t["return_pct"] > -20]
    random.Random(7).shuffle(rest)
    pick = rugs + rest[:max(0, n - len(rugs))]
    return [(t, grad[t["mint"]]) for t in pick]


def call_retry(method, params, tries=6):
    from solana_launch_guard.holder_forensics import rpc_call

    for k in range(tries):
        try:
            return rpc_call(method, params)
        except Exception as exc:  # noqa: BLE001
            if k == tries - 1:
                raise
            time.sleep(0.6 * (2 ** k) if "429" in str(exc) else 0.4 * (k + 1))


def fetch_token(trade, at, sig):
    import certifi

    from solana_launch_guard import rug_autopsy as ra
    from solana_launch_guard.pool_ticks import JUPITER_TOKEN_URL, _json

    mint = trade["mint"]
    ctx = ssl.create_default_context(cafile=certifi.where())
    rows = _json(JUPITER_TOKEN_URL + mint, ctx)
    pool = next(x for x in rows if x["id"] == mint).get("graduatedPool")
    vault = call_retry("getTokenAccountsByOwner", [pool, {"mint": ra.WSOL}, {"encoding": "jsonParsed"}])["value"][0]["pubkey"]
    sigs, before = [], None
    while True:
        cfg = {"limit": 1000, "until": sig}
        if before:
            cfg["before"] = before
        page = call_retry("getSignaturesForAddress", [vault, cfg]) or []
        sigs += page
        if len(page) < 1000:
            break
        before = page[-1]["signature"]
    window = [s for s in sigs if s.get("blockTime") and at - 5 <= s["blockTime"] <= at + WINDOW_END and not s.get("err")]
    swaps = []

    def one(s):
        for version in (0, 1):
            try:
                tx = call_retry("getTransaction", [s["signature"], {"encoding": "jsonParsed", "maxSupportedTransactionVersion": version}])
            except Exception:  # noqa: BLE001
                continue
            if tx and not (tx.get("meta") or {}).get("err"):
                flow = ra.vault_delta(tx, vault)
                who = ra.signers(tx)
                if flow and who:
                    return {"t": s["blockTime"] - at, "w": who[0], "sol": round(flow[0], 4), "pool": round(flow[1], 1)}
            return None
        return None

    with ThreadPoolExecutor(THREADS) as pool_ex:
        swaps = [x for x in pool_ex.map(one, window) if x]
    return {"mint": mint, "return_pct": trade["return_pct"], "pnl": trade["realized_pnl_usd"], "at": at,
            "listed": len(sigs), "in_window": len(window), "swaps": swaps}


def fetch(n):
    done = set()
    if os.path.exists(CACHE):
        done = {json.loads(line)["mint"] for line in open(CACHE) if line.strip()}
    todo = [(t, g) for t, g in sample(n) if t["mint"] not in done]
    print(f"{len(done)} cached, {len(todo)} to fetch", flush=True)
    from solana_launch_guard.eval_cli import _load_dotenv

    _load_dotenv()
    for k, (trade, (at, sig)) in enumerate(todo, 1):
        started = time.time()
        try:
            rec = fetch_token(trade, at, sig)
        except Exception as exc:  # noqa: BLE001
            print(f"[{k}/{len(todo)}] {trade['mint'][:8]} failed: {str(exc)[:80]}", flush=True)
            continue
        with open(CACHE, "a") as handle:
            handle.write(json.dumps(rec) + "\n")
        print(f"[{k}/{len(todo)}] {trade['mint'][:8]} {rec['in_window']} txs read in {time.time() - started:.0f}s, "
              f"{len(rec['swaps'])} swaps, trade {trade['return_pct']:+.1f}%", flush=True)


def features(rec):
    buys = collections.defaultdict(float)
    sells = collections.defaultdict(float)
    for s in rec["swaps"]:
        if s["sol"] > 0:
            buys[s["w"]] += s["sol"]
        else:
            sells[s["w"]] += -s["sol"]
    net = {w: buys[w] - sells.get(w, 0.0) for w in buys}
    usd = lambda w: net[w] * SOL_USD
    return {
        "wallets": len(buys),
        "w100": sum(1 for w in net if usd(w) >= 100), "w500": sum(1 for w in net if usd(w) >= 500),
        "w1000": sum(1 for w in net if usd(w) >= 1000),
        "total_buy_usd": sum(buys.values()) * SOL_USD, "top_buyer_usd": max(net.values(), default=0) * SOL_USD,
    }


def report():
    recs = [json.loads(line) for line in open(CACHE) if line.strip()]
    print(f"{len(recs)} tokens read from the chain; {sum(r['return_pct'] <= -20 for r in recs)} rugs among them\n")
    feats = [(r, features(r)) for r in recs]
    med = lambda xs: sorted(xs)[len(xs) // 2] if xs else float("nan")
    print("first 75 s after graduation, per token (median): wallets buying",
          med([f["wallets"] for _, f in feats]), "| wallets >= $100:", med([f["w100"] for _, f in feats]),
          "| >= $500:", med([f["w500"] for _, f in feats]), "| total bought $", round(med([f["total_buy_usd"] for _, f in feats])))
    def line(name, group):
        if not group:
            print(f"  {name:48s} none")
            return
        pnl = sum(r["pnl"] for r, _ in group)
        rug = sum(r["return_pct"] <= -20 for r, _ in group)
        print(f"  {name:48s} {len(group):3d} tokens, rugs {rug}, P&L {pnl:+7.2f}, avg {pnl / len(group):+5.2f} a trade")
    print("\nsplits (trimlite's own trades on these tokens):")
    line("all sampled tokens", feats)
    for label, test in (("5+ wallets each >= $500 in 75 s", lambda f: f["w500"] >= 5), ("under 5 wallets >= $500", lambda f: f["w500"] < 5),
                        ("20+ wallets each >= $100", lambda f: f["w100"] >= 20), ("under 20 wallets >= $100", lambda f: f["w100"] < 20),
                        ("100+ wallets buying at all", lambda f: f["wallets"] >= 100), ("under 100 wallets buying", lambda f: f["wallets"] < 100),
                        ("a single wallet >= $1,000", lambda f: f["top_buyer_usd"] >= 1000), ("no wallet >= $1,000", lambda f: f["top_buyer_usd"] < 1000)):
        line(label, [(r, f) for r, f in feats if test(f)])
    print("\nrugs vs the rest (median):")
    for key in ("wallets", "w100", "w500", "total_buy_usd", "top_buyer_usd"):
        a = [f[key] for r, f in feats if r["return_pct"] <= -20]
        b = [f[key] for r, f in feats if r["return_pct"] > -20]
        print(f"  {key:15s} rugs {med(a):10.0f} | others {med(b):10.0f}")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "report"
    if cmd == "fetch":
        fetch(int(sys.argv[2]) if len(sys.argv) > 2 else 60)
    else:
        report()
