"""wallet-watch: what the real wallet holds and how each holding's market is doing, every 15 minutes (read-only).

Why (2026-12-06): the owner asked to track the real wallet's tokens and to see what was happening when each did its
best and what made it decline. A look back with GeckoTerminal showed the pattern (each peak came within days of its
biggest volume day and the slide came as volume dried up 10-30x), but its free API rate-limits hard and keeps only
daily candles, so this keeps our own record from now on.

Every WALLET_WATCH_SECONDS (900): the wallet's token balances from the RPC (SOLANA_RPC_HTTP_URL; 2 calls, one per token
program), then DexScreener's market for every holding (one call per 30 tokens): price, liquidity, market cap, 1-hour and
24-hour volume, buys and sells, price change. Holdings worth under WALLET_WATCH_MIN_USD (0.50) are skipped. One line per
holding per cycle goes to launch_guard_wallet_watch.jsonl. The wallet is SOLANA_WALLET_ADDRESS (or WALLET_WATCH_ADDRESS).

Alerts (a Mac notification, at most one per token per hour): a holding down WALLET_WATCH_ALERT_DROP_PCT (30) from its
reading about an hour ago, or its pool's liquidity down WALLET_WATCH_ALERT_LIQ_PCT (50) from the last reading (a pull).

Read-only: it never signs, sends or changes anything.

    python -m solana_launch_guard.wallet_watch [--once]
    python scripts/wallet_report.py          # each holding's best moment and what changed since
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import time
import urllib.request
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from .momentum_take_shadow import _env_float
from .xstock_hold_shadow import _ctx, _get

LOGGER = logging.getLogger("solana_launch_guard.wallet_watch")
LOG_PATH = "launch_guard_wallet_watch.jsonl"
TOKEN_PROGRAMS = ("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA", "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb")
DEXSCREENER = "https://api.dexscreener.com/tokens/v1/solana/"
FIELDS = ("price_usd", "value_usd", "liquidity_usd", "mcap_usd", "vol_h1", "vol_h24", "buys_h1", "sells_h1",
          "buys_h24", "sells_h24", "chg_h1", "chg_h24")


def rpc_call(url: str, method: str, params: list[Any]) -> Any:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(url, body, {"Content-Type": "application/json"})
    data = json.load(urllib.request.urlopen(req, timeout=30, context=_ctx()))
    if "error" in data:
        raise RuntimeError(f"{method}: {data['error']}")
    return data["result"]


def wallet_balances(owner: str, rpc: Callable[[str, list[Any]], Any]) -> dict[str, float]:
    """mint -> amount held (all token accounts of both token programs, summed); empty accounts left out."""
    out: dict[str, float] = {}
    for program in TOKEN_PROGRAMS:
        result = rpc("getTokenAccountsByOwner", [owner, {"programId": program}, {"encoding": "jsonParsed"}])
        for acct in (result or {}).get("value", []):
            info = acct.get("account", {}).get("data", {}).get("parsed", {}).get("info", {})
            amount = float((info.get("tokenAmount") or {}).get("uiAmount") or 0)
            if info.get("mint") and amount > 0:
                out[info["mint"]] = out.get(info["mint"], 0.0) + amount
    return out


def markets(mints: Iterable[str], get: Callable[[str], Any] = _get) -> dict[str, dict[str, Any]]:
    """mint -> the DexScreener pair with the most liquidity (tokens without a pair are left out)."""
    mints = list(mints)
    best: dict[str, dict[str, Any]] = {}
    for i in range(0, len(mints), 30):
        for pair in get(DEXSCREENER + ",".join(mints[i:i + 30])) or []:
            mint = (pair.get("baseToken") or {}).get("address")
            liq = float((pair.get("liquidity") or {}).get("usd") or 0)
            if mint and (mint not in best or liq > float((best[mint].get("liquidity") or {}).get("usd") or 0)):
                best[mint] = pair
    return best


def snapshot_row(at: float, mint: str, amount: float, pair: dict[str, Any]) -> dict[str, Any]:
    price = float(pair.get("priceUsd") or 0)
    tx, vol, chg = pair.get("txns") or {}, pair.get("volume") or {}, pair.get("priceChange") or {}
    return {
        "at": round(at, 1), "mint": mint, "symbol": (pair.get("baseToken") or {}).get("symbol") or mint[:6],
        "amount": amount, "price_usd": price, "value_usd": round(amount * price, 4),
        "liquidity_usd": float((pair.get("liquidity") or {}).get("usd") or 0), "mcap_usd": float(pair.get("marketCap") or 0),
        "vol_h1": float(vol.get("h1") or 0), "vol_h24": float(vol.get("h24") or 0),
        "buys_h1": int((tx.get("h1") or {}).get("buys") or 0), "sells_h1": int((tx.get("h1") or {}).get("sells") or 0),
        "buys_h24": int((tx.get("h24") or {}).get("buys") or 0), "sells_h24": int((tx.get("h24") or {}).get("sells") or 0),
        "chg_h1": float(chg.get("h1") or 0), "chg_h24": float(chg.get("h24") or 0),
        "pair": pair.get("pairAddress"), "dex": pair.get("dexId"),
    }


def alert_reasons(row: dict[str, Any], history: list[dict[str, Any]], *, drop_pct: float, liq_pct: float) -> list[str]:
    """Why this reading deserves an alert, given the token's earlier readings (oldest first)."""
    reasons = []
    hour_ago = [h for h in history if row["at"] - 4500 <= h["at"] <= row["at"] - 2700]
    if hour_ago and hour_ago[0]["price_usd"] > 0:
        move = (row["price_usd"] / hour_ago[0]["price_usd"] - 1) * 100
        if move <= -drop_pct:
            reasons.append(f"{row['symbol']} down {-move:.0f}% in about an hour (now ${row['value_usd']:.2f} held)")
    if history and history[-1]["liquidity_usd"] > 0:
        liq_move = (row["liquidity_usd"] / history[-1]["liquidity_usd"] - 1) * 100
        if liq_move <= -liq_pct:
            reasons.append(f"{row['symbol']} pool liquidity down {-liq_move:.0f}% since the last check: possible pull")
    return reasons


def load_history(path: str | Path, since: float) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    if not Path(path).exists():
        return out
    for line in Path(path).read_text().splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("at", 0) >= since:
            out.setdefault(row["mint"], []).append(row)
    return out


def notify(message: str) -> None:
    LOGGER.warning("ALERT %s", message)
    try:
        subprocess.run(["osascript", "-e", f'display notification "{message.replace(chr(34), "")}" '
                        'with title "Wallet watch" sound name "Basso"'], timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


def cycle(owner: str, rpc: Callable[[str, list[Any]], Any], get: Callable[[str], Any], *, now: float, log_path: str | Path,
          min_usd: float, drop_pct: float, liq_pct: float, alerted: dict[str, float],
          alert: Callable[[str], None] = notify) -> list[dict[str, Any]]:
    balances = wallet_balances(owner, rpc)
    found = markets(balances, get)
    rows = [snapshot_row(now, m, balances[m], found[m]) for m in balances if m in found]
    rows = [r for r in rows if r["value_usd"] >= min_usd]
    history = load_history(log_path, now - 7200)
    with Path(log_path).open("a") as handle:
        for row in rows:
            handle.write(json.dumps(row) + "\n")
            reasons = alert_reasons(row, history.get(row["mint"], []), drop_pct=drop_pct, liq_pct=liq_pct)
            if reasons and now - alerted.get(row["mint"], 0) >= 3600:
                alerted[row["mint"]] = now
                alert("; ".join(reasons))
    return rows


def main(argv: list[str] | None = None) -> None:
    from .eval_cli import _load_dotenv

    _load_dotenv()
    parser = argparse.ArgumentParser(prog="wallet-watch", description="read-only log of the real wallet's holdings")
    parser.add_argument("--once", action="store_true", help="one cycle, print it, and exit")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    owner = os.getenv("WALLET_WATCH_ADDRESS") or os.getenv("SOLANA_WALLET_ADDRESS")
    url = os.getenv("SOLANA_RPC_HTTP_URL")
    if not owner or not url:
        raise SystemExit("wallet-watch needs SOLANA_WALLET_ADDRESS (or WALLET_WATCH_ADDRESS) and SOLANA_RPC_HTTP_URL")
    every = max(60.0, _env_float("WALLET_WATCH_SECONDS", 900.0))
    min_usd = _env_float("WALLET_WATCH_MIN_USD", 0.5)
    drop = _env_float("WALLET_WATCH_ALERT_DROP_PCT", 30.0)
    liq = _env_float("WALLET_WATCH_ALERT_LIQ_PCT", 50.0)
    path = os.getenv("WALLET_WATCH_PATH", LOG_PATH)
    rpc = lambda method, params: rpc_call(url, method, params)  # noqa: E731
    alerted: dict[str, float] = {}
    LOGGER.warning("wallet-watch (read-only): %s...%s every %gs to %s; alerts at -%g%%/hour or -%g%% liquidity",
                   owner[:4], owner[-4:], every, path, drop, liq)
    while True:
        try:
            rows = cycle(owner, rpc, _get, now=time.time(), log_path=path, min_usd=min_usd, drop_pct=drop,
                         liq_pct=liq, alerted=alerted)
            total = sum(r["value_usd"] for r in rows)
            LOGGER.info("wallet-watch: %d holdings worth $%.2f", len(rows), total)
            if args.once:
                for r in sorted(rows, key=lambda r: -r["value_usd"]):
                    print(f"{r['symbol']:>10} ${r['value_usd']:8.2f}  1h {r['chg_h1']:+6.1f}%  24h {r['chg_h24']:+6.1f}%  "
                          f"liq ${r['liquidity_usd']:,.0f}  vol24 ${r['vol_h24']:,.0f}")
                return
        except Exception as exc:  # noqa: BLE001 - keep running; one missed reading does not matter
            LOGGER.info("wallet-watch cycle skipped: %s", exc)
            if args.once:
                raise
        time.sleep(every)


if __name__ == "__main__":
    main()
