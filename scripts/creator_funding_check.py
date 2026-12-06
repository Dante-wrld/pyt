#!/usr/bin/env python3
"""Who funded the creator? Do rugs share funders? (read-only: reads the RPC and the ledgers, changes no book)

Every trimlite token is a one-transaction whole-curve buy: a fresh creator wallet buys all 85 SOL of the curve and holds
79% of the supply going into the pool, so insiders cannot be spotted by bundles or RugCheck. But the 85 SOL came from
somewhere. This finds, for each traded token, the creator (the one curve buyer in launch_guard_curve_trades.db) and the
wallet that first sent it SOL (its oldest incoming transfer, before the trade), then asks:

    if we had skipped a token whose funder had ALREADY funded a rug we traded (closed before this buy),
    how many rugs would that have caught, and how many winners would it have thrown away?

Only rugs known before each buy count, so there is no hindsight. Lookups are cached in creator_funding_cache.jsonl, so
a second run is instant and an interrupted run resumes. It uses SOLANA_RPC_HTTP_URL from .env (Helius), at most 4
calls a second, and backs off on 429. About 2-3 calls per token: ~15 minutes for ~1,000 tokens on the first run.

    python3 scripts/creator_funding_check.py                     # grad-trimlite-v1
    python3 scripts/creator_funding_check.py --book grad-trimlite10-v1 --out funding_report.md
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sqlite3
import ssl
import time
import urllib.error
import urllib.request
from collections import defaultdict
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
RUG_PCT = -20.0
CACHE = "creator_funding_cache.jsonl"
MAX_RATE = 4.0
OLDEST_TX_TO_READ = 6
MIN_SIDE = 10

Rpc = Callable[[str, list[Any]], Any]


def env_value(root: Path, name: str) -> str:
    if os.environ.get(name):
        return os.environ[name]
    for line in (root / ".env").read_text().splitlines():
        if line.startswith(name + "="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise SystemExit(f"{name} is not set in .env")


def http_rpc(url: str) -> Rpc:
    try:
        import certifi
        context = ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        context = ssl.create_default_context()
    last = [0.0]

    def call(method: str, params: list[Any]) -> Any:
        for attempt in range(6):
            wait = last[0] + 1 / MAX_RATE - time.time()
            if wait > 0:
                time.sleep(wait)
            last[0] = time.time()
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
            request = urllib.request.Request(url, body, {"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(request, timeout=20, context=context) as response:
                    data = json.loads(response.read())
            except urllib.error.HTTPError as exc:
                if exc.code == 429 or exc.code >= 500:
                    time.sleep(2 ** attempt)
                    continue
                raise
            except (urllib.error.URLError, TimeoutError):
                time.sleep(2 ** attempt)
                continue
            if "error" in data:
                if data["error"].get("code") == 429:
                    time.sleep(2 ** attempt)
                    continue
                raise RuntimeError(f"{method}: {data['error']}")
            return data.get("result")
        raise RuntimeError(f"{method}: gave up after retries")

    return call


def incoming_transfers(tx: dict[str, Any], wallet: str) -> list[tuple[str, float]]:
    """(source, SOL) for every System transfer or account creation that paid `wallet` in this transaction."""
    meta = tx.get("meta") or {}
    if meta.get("err"):
        return []
    instructions = list((tx.get("transaction") or {}).get("message", {}).get("instructions") or [])
    for inner in meta.get("innerInstructions") or []:
        instructions += inner.get("instructions") or []
    out = []
    for ix in instructions:
        parsed = ix.get("parsed")
        if ix.get("program") != "system" or not isinstance(parsed, dict):
            continue
        info = parsed.get("info") or {}
        kind = parsed.get("type")
        if kind in ("transfer", "transferWithSeed") and info.get("destination") == wallet:
            out.append((str(info.get("source")), int(info.get("lamports") or 0) / 1e9))
        elif kind in ("createAccount", "createAccountWithSeed") and info.get("newAccount") == wallet:
            out.append((str(info.get("source")), int(info.get("lamports") or 0) / 1e9))
    return out


def find_funder(rpc: Rpc, wallet: str, before_ts: float) -> dict[str, Any]:
    """The wallet's first incoming SOL transfer at or before `before_ts`: {funder, sol, at, scanned}."""
    signatures: list[dict[str, Any]] = []
    cursor = None
    for _ in range(10):                      # fresh wallets have a handful of transactions; stop at 10,000
        params: dict[str, Any] = {"limit": 1000}
        if cursor:
            params["before"] = cursor
        page = rpc("getSignaturesForAddress", [wallet, params]) or []
        signatures += page
        if len(page) < 1000:
            break
        cursor = page[-1]["signature"]
    oldest = [s for s in reversed(signatures) if not s.get("err") and (s.get("blockTime") or 0) <= before_ts]
    for n, sig in enumerate(oldest[:OLDEST_TX_TO_READ], 1):
        tx = rpc("getTransaction", [sig["signature"], {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}])
        paid = [p for p in incoming_transfers(tx or {}, wallet) if p[0] != wallet]
        if paid:
            source, sol = max(paid, key=lambda p: p[1])
            return {"funder": source, "sol": round(sol, 4), "at": sig.get("blockTime"), "scanned": n,
                    "history": len(signatures)}
    return {"funder": None, "history": len(signatures), "scanned": min(len(oldest), OLDEST_TX_TO_READ)}


def ts(stamp: str) -> float:
    s = stamp.replace("Z", "+00:00")
    parsed = datetime.fromisoformat(s)
    return (parsed if parsed.tzinfo else datetime.fromisoformat(s + "+00:00")).timestamp()


def load_trades(root: Path, book: str) -> list[dict[str, Any]]:
    seen, out = set(), []
    paths = sorted(root.glob("launch_guard_grad_*_capital.json")) + sorted(
        Path(p) for p in glob.glob(str(root / ".book_backups" / "launch_guard_grad_*_capital.json*")))
    for path in paths:
        try:
            agents = json.load(open(path)).get("agents", {})
        except (OSError, ValueError):
            continue
        for t in (agents.get(book) or {}).get("completed_trades", []):
            key = (t.get("mint"), t.get("opened_at"))
            if key in seen or not all(key) or (t.get("return_pct", 0) > 100 and t.get("holding_seconds", 1e9) < 120):
                continue
            seen.add(key)
            out.append({"mint": t["mint"], "opened": ts(t["opened_at"]), "closed": ts(t["closed_at"]),
                        "return_pct": float(t["return_pct"]), "pnl": float(t["realized_pnl_usd"])})
    return sorted(out, key=lambda t: t["opened"])


def creators(root: Path, mints: list[str]) -> dict[str, str]:
    """mint -> the wallet of its first curve buy (the creator's whole-curve buy for these tokens)."""
    db = sqlite3.connect(f"file:{root / 'launch_guard_curve_trades.db'}?mode=ro", uri=True, timeout=30)
    out = {}
    for mint in mints:
        row = db.execute("SELECT wallet, sol, rsol FROM curve_trades WHERE mint = ? AND is_buy = 1 "
                         "ORDER BY slot, at LIMIT 1", (mint,)).fetchone()
        if row and row[2] - row[1] <= 0.5:
            out[mint] = row[0]
    db.close()
    return out


def lookup_all(rpc: Rpc | None, trades: list[dict[str, Any]], creator_of: dict[str, str],
               cache_path: Path) -> dict[str, dict[str, Any]]:
    cache: dict[str, dict[str, Any]] = {}
    if cache_path.exists():
        for line in cache_path.read_text().splitlines():
            try:
                row = json.loads(line)
                cache[row["creator"]] = row
            except (ValueError, KeyError):
                continue
    todo = [t for t in trades if t["mint"] in creator_of and creator_of[t["mint"]] not in cache]
    if todo and rpc is None:
        raise SystemExit("lookups needed but no RPC given")
    started = time.time()
    with open(cache_path, "a") as handle:
        for n, t in enumerate(todo, 1):
            wallet = creator_of[t["mint"]]
            if wallet in cache:
                continue
            try:
                found = find_funder(rpc, wallet, t["opened"])  # type: ignore[arg-type]
            except RuntimeError as exc:
                print(f"  {wallet[:8]}: {exc}")
                continue
            row = {"creator": wallet, **found}
            cache[wallet] = row
            handle.write(json.dumps(row) + "\n")
            handle.flush()
            if n % 25 == 0 or n == len(todo):
                left = (time.time() - started) / n * (len(todo) - n)
                print(f"  looked up {n}/{len(todo)} creators, ~{left / 60:.0f} min left", flush=True)
    return cache


def side(trades: list[dict[str, Any]]) -> str:
    rugs = sum(t["return_pct"] <= RUG_PCT for t in trades)
    rate = rugs / len(trades) * 100 if trades else 0.0
    return f"{len(trades)} trades, {rugs} rugs ({rate:.1f}%), P&L {sum(t['pnl'] for t in trades):+.2f}"


def annotate(trades: list[dict[str, Any]], creator_of: dict[str, str], cache: dict[str, dict[str, Any]]) -> None:
    """For each trade: its funder, and how many earlier trades (closed before this buy) that funder was behind."""
    history: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in trades:
        row = cache.get(creator_of.get(t["mint"], ""), {})
        t["funder"] = row.get("funder")
        t["funding_sol"] = row.get("sol")
        if not t["funder"]:
            continue
        known = [p for p in history[t["funder"]] if p["closed"] < t["opened"]]
        t["prior_tokens"] = len(known)
        t["prior_rugs"] = sum(p["return_pct"] <= RUG_PCT for p in known)
        history[t["funder"]].append(t)


def report(trades: list[dict[str, Any]], book: str) -> str:
    funded = [t for t in trades if t.get("funder")]
    lines = [f"# Creator funding check ({book})", "", f"Trades: {side(trades)}",
             f"Creator found and funder traced for {len(funded)} of {len(trades)}.", ""]
    if len(funded) < 2 * MIN_SIDE:
        return "\n".join(lines + ["Too few traced trades to judge."])
    by_funder: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in funded:
        by_funder[t["funder"]].append(t)
    repeat = {f: g for f, g in by_funder.items() if len(g) >= 2}
    lines += [f"Distinct funders: {len(by_funder)}; funders behind 2+ of our tokens: {len(repeat)} "
              f"(covering {sum(len(g) for g in repeat.values())} trades).", "",
              "## Funders behind the most of our tokens"]
    for f, g in sorted(repeat.items(), key=lambda kv: -len(kv[1]))[:10]:
        lines.append(f"- {f[:6]}...{f[-4:]}: {side(g)}")
    lines += ["", "## The screen: skip when the funder was already behind N of our rugs (known at the buy)"]
    split = int(len(funded) * 0.6)
    for need in (1, 2, 3):
        skip = [t for t in funded if t["prior_rugs"] >= need]
        keep = [t for t in funded if t["prior_rugs"] < need]
        early = -sum(t["pnl"] for t in funded[:split] if t["prior_rugs"] >= need)
        late = -sum(t["pnl"] for t in funded[split:] if t["prior_rugs"] >= need)
        lines += [f"- {need}+ earlier rug(s): skipping changes P&L by {early + late:+.2f} (earlier {early:+.2f}, "
                  f"later {late:+.2f}){'' if early > 0 and late > 0 else ' (NOT both halves)'}",
                  f"  skip side: {side(skip)}", f"  keep side: {side(keep)}"]
    seen_before = [t for t in funded if t["prior_tokens"] > 0]
    lines += ["", f"Repeat funder (any earlier token, rug or not): {side(seen_before)}",
              f"First time we saw the funder:               {side([t for t in funded if t['prior_tokens'] == 0])}",
              "", "Read it like the other checks: a screen is worth a paper book only if it helps in both halves and "
              "the skip side rugs clearly more than the keep side. A funder behind many tokens may be an exchange "
              "or a launch service, not one person: check its rug rate, not just its count."]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--book", default="grad-trimlite-v1")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--offline", action="store_true", help="use only the cache, no RPC calls")
    args = parser.parse_args()
    trades = load_trades(args.root, args.book)
    creator_of = creators(args.root, [t["mint"] for t in trades])
    print(f"{len(trades)} trades; creator found in the curve recorder for {len(creator_of)}", flush=True)
    rpc = None if args.offline else http_rpc(env_value(args.root, "SOLANA_RPC_HTTP_URL"))
    cache = lookup_all(rpc, trades, creator_of, args.root / CACHE)
    annotate(trades, creator_of, cache)
    text = report(trades, args.book)
    print("\n" + text)
    if args.out:
        args.out.write_text(text + "\n")


if __name__ == "__main__":
    main()
