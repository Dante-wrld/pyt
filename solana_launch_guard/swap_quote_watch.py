"""Real swap quotes beside a paper book's trades (research only: quotes, never swaps).

The paper books fill at Jupiter's price plus a flat 1.2% round-trip cost and an impact estimate. Before real money, this
measures what a live trade would really have got: when the watched book (default grad-trimlite-v1) opens a position it
asks Jupiter's free quote API what $10 of SOL buys right then, and when the book closes it asks what those tokens sell
for. Each line of launch_guard_swap_quotes.jsonl compares the quote with the paper fill, so a few days show the real
cost and timing gap. Network, priority and app fees (e.g. a trading app's per-trade fee) are NOT in the quotes.

Quote timing matches a live bot reasonably: the watcher sees a new position within ~2 s of the book writing it (a live
order would also land 1-2 s after the decision).
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import ssl
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger("solana_launch_guard.swap_quote_watch")

WSOL = "So11111111111111111111111111111111111111112"
QUOTE_URL = "https://lite-api.jup.ag/swap/v1/quote?inputMint={i}&outputMint={o}&amount={a}&slippageBps=300"
PRICE_URL = "https://lite-api.jup.ag/price/v3?ids=" + WSOL
DEFAULT_OUT = "launch_guard_swap_quotes.jsonl"
EXTRA_SIZES = (15.0, 20.0, 30.0)      # also quoted at entry and exit, to measure how the cost grows with the order size
TOKEN_DECIMALS = 6        # pump.fun tokens


def http_get(url: str) -> Any:
    import certifi

    request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "launch-guard-swap-quotes"})
    with urllib.request.urlopen(request, timeout=8, context=ssl.create_default_context(cafile=certifi.where())) as response:
        return json.loads(response.read().decode("utf-8"))


def buy_quote(mint: str, order_usd: float, sol_usd: float, get=http_get) -> dict[str, Any]:
    """What `order_usd` of SOL buys now: tokens, the effective USD price per token and Jupiter's price impact."""
    lamports = int(order_usd / sol_usd * 1e9)
    started = time.time()
    q = get(QUOTE_URL.format(i=WSOL, o=mint, a=lamports))
    tokens = int(q["outAmount"]) / 10 ** TOKEN_DECIMALS
    return {"tokens_raw": int(q["outAmount"]), "eff_price_usd": order_usd / tokens if tokens else None,
            "impact_pct": float(q.get("priceImpactPct") or 0) * 100, "quote_ms": round((time.time() - started) * 1000),
            "route": [r.get("swapInfo", {}).get("label") for r in q.get("routePlan", [])]}


def sell_quote(mint: str, tokens_raw: int, sol_usd: float, get=http_get) -> dict[str, Any]:
    """What `tokens_raw` of the token sells for now, in USD."""
    started = time.time()
    q = get(QUOTE_URL.format(i=mint, o=WSOL, a=tokens_raw))
    usd = int(q["outAmount"]) / 1e9 * sol_usd
    return {"usd_out": usd, "impact_pct": float(q.get("priceImpactPct") or 0) * 100,
            "quote_ms": round((time.time() - started) * 1000)}


def sol_price(get=http_get) -> float | None:
    try:
        return float(get(PRICE_URL)[WSOL]["usdPrice"])
    except Exception:  # noqa: BLE001
        return None


def compare_entry(position: dict[str, Any], quote: dict[str, Any]) -> dict[str, Any]:
    """+x% = a live buy would have paid x% more per token than the paper entry price."""
    paper = float(position.get("entry_price") or 0)
    eff = quote.get("eff_price_usd")
    return {"paper_entry_price": paper, "live_entry_price": eff,
            "entry_gap_pct": round((eff / paper - 1) * 100, 3) if paper and eff else None}


def compare_exit(trade: dict[str, Any], order_usd: float, usd_out: float | None) -> dict[str, Any]:
    """Live P&L of the round trip (quotes only, before fees) against the paper P&L."""
    paper = float(trade.get("realized_pnl_usd") or 0)
    live = (usd_out - order_usd) if usd_out is not None else None
    return {"paper_pnl_usd": round(paper, 4), "live_pnl_usd": round(live, 4) if live is not None else None,
            "live_minus_paper_usd": round(live - paper, 4) if live is not None else None,
            "paper_return_pct": trade.get("return_pct")}


def write(path: str, row: dict[str, Any]) -> None:
    with open(path, "a") as handle:
        handle.write(json.dumps(row) + "\n")


def main(argv: list[str] | None = None) -> None:
    from .eval_cli import _load_dotenv

    _load_dotenv()
    parser = argparse.ArgumentParser(prog="launch-guard-swap-quotes", description=__doc__)
    parser.add_argument("--book", default="launch_guard_grad_trimlite_capital.json")
    parser.add_argument("--agent", default="grad-trimlite-v1")
    parser.add_argument("--order-usd", type=float, default=10.0)
    parser.add_argument("--out", default=os.getenv("SWAP_QUOTES_PATH", DEFAULT_OUT))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    LOGGER.warning("swap quotes (research only, never swaps): %s on %s, $%g, -> %s", args.agent, args.book, args.order_usd, args.out)
    known: dict[str, dict[str, Any]] = {}     # mint -> {position, quote}
    first = True
    while True:
        try:
            account = json.loads(Path(args.book).read_text())["agents"][args.agent]
            positions = account.get("positions", {})
            if first:                         # positions already open at start get no entry quote
                known = {m: {"position": p, "quote": None} for m, p in positions.items()}
                first = False
            for mint, pos in positions.items():
                if mint in known:
                    continue
                sol_usd = sol_price()
                quote = buy_quote(mint, args.order_usd, sol_usd) if sol_usd else None
                sizes = {}
                for size in EXTRA_SIZES:
                    try:
                        sizes[size] = buy_quote(mint, size, sol_usd) if sol_usd else None
                    except Exception:  # noqa: BLE001 - a size with no route is just missing
                        sizes[size] = None
                known[mint] = {"position": pos, "quote": quote, "sol_usd": sol_usd, "sizes": sizes}
                opened = datetime.fromisoformat(str(pos["opened_at"])).timestamp()
                row = {"kind": "entry", "at": time.time(), "mint": mint, "delay_s": round(time.time() - opened, 1),
                       "sol_usd": sol_usd, **(quote or {}), **(compare_entry(pos, quote) if quote else {}),
                       "by_size": {str(int(sz)): {"impact_pct": q["impact_pct"], "eff_price_usd": q["eff_price_usd"]}
                                   for sz, q in sizes.items() if q}}
                write(args.out, row)
                LOGGER.info("entry %s: live vs paper %s%%", mint[:8], row.get("entry_gap_pct"))
            closed = [m for m in known if m not in positions]
            if closed:
                trades = {t["mint"]: t for t in account.get("completed_trades", [])[-50:]}
            for mint in closed:
                info = known.pop(mint)
                trade = trades.get(mint)
                if not trade or not info.get("quote"):
                    continue
                sol_usd = sol_price()
                try:
                    sq = sell_quote(mint, info["quote"]["tokens_raw"], sol_usd) if sol_usd else None
                except Exception as exc:  # noqa: BLE001 - a drained pool may have no route
                    sq = {"error": str(exc)[:120], "usd_out": None}
                closed_at = datetime.fromisoformat(str(trade["closed_at"])).timestamp()
                by_size = {}
                for sz, q in (info.get("sizes") or {}).items():
                    if not q or not sol_usd:
                        continue
                    try:
                        sz_sell = sell_quote(mint, q["tokens_raw"], sol_usd)
                        by_size[str(int(sz))] = {"sell_impact_pct": sz_sell["impact_pct"], "live_pnl_usd": round(sz_sell["usd_out"] - sz, 4)}
                    except Exception:  # noqa: BLE001
                        pass
                row = {"kind": "exit", "at": time.time(), "mint": mint, "delay_s": round(time.time() - closed_at, 1),
                       "sol_usd": sol_usd, **(sq or {}), **compare_exit(trade, args.order_usd, (sq or {}).get("usd_out")),
                       "by_size": by_size}
                write(args.out, row)
                LOGGER.info("exit %s: paper %+.2f live %s", mint[:8], row["paper_pnl_usd"], row.get("live_pnl_usd"))
        except (OSError, ValueError, KeyError) as exc:
            LOGGER.warning("swap quotes cycle skipped: %s", exc)
        except Exception as exc:  # noqa: BLE001 - one bad quote must not stop the watcher
            LOGGER.warning("swap quote failed: %s", str(exc)[:160])
        time.sleep(2.0)


if __name__ == "__main__":
    main()
