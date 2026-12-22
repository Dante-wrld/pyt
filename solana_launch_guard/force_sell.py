"""Manual force sell from the portfolio manager: the owner sells a holding from their own terminal.

    python -m solana_launch_guard.app --force-sell-list
    python -m solana_launch_guard.app --force-sell-mint MINT [--force-sell-fraction 0.5]
        [--force-sell-max-impact 15] [--force-sell-max-slippage-bps 1500]

Unlike --execute-owned-sell-mint (a one-time $5 test sale behind the agent live-test flags), this sells any amount
of any owned token, as often as the owner wants. The guards that stay:
  - it sells only to USDC through Jupiter, with the keychain signer that must match SOLANA_WALLET_ADDRESS;
  - it quotes and simulates first and prints what the sale will do (tokens, expected and minimum USDC, price
    impact, slippage, route) before anything is signed;
  - the owner must type the confirmation phrase at an interactive terminal, so no script, schedule or agent
    can run it unattended (there is no --yes flag on purpose);
  - price impact and slippage limits (defaults 15% / 1500 bps, ceilings 50% / 5000 bps) and a $0.05 minimum
    output, because below that the network fee costs more than the sale returns;
  - the wallet balance must not change between the quote and the broadcast, and every attempt is claimed in the
    database first and appended to launch_guard_force_sells.jsonl, so a failure is frozen for review, never
    retried automatically.
"""
from __future__ import annotations

import json
import math
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
JOURNAL = "launch_guard_force_sells.jsonl"
MIN_OUTPUT_USD = 0.05
MAX_IMPACT_CEILING = 50.0
MAX_SLIPPAGE_CEILING = 5000


def valid_mint(mint: str) -> bool:
    return 32 <= len(mint) <= 44 and all(c in BASE58 for c in mint)


def phrase_for(mint: str) -> str:
    return f"SELL {mint[:6]}"


def interactive_confirm(prompt: str, expected: str, *, stdin=None, stdout=None) -> bool:
    """True only if a person at a terminal types the exact phrase."""
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    if not getattr(stdin, "isatty", lambda: False)():
        raise ValueError("force sell needs an interactive terminal: run it yourself in Terminal")
    stdout.write(prompt)
    stdout.flush()
    return stdin.readline().strip() == expected


def _journal(entry: dict[str, Any], path: str = JOURNAL) -> None:
    with open(path, "a") as f:
        f.write(json.dumps({**entry, "logged_at": time.time()}) + "\n")


def latest_wallet_values(path: str = "launch_guard_wallet_watch.jsonl") -> dict[str, dict[str, Any]]:
    """mint -> the newest wallet_watch row (symbol, value_usd, liquidity_usd), if the tracker has run."""
    rows: dict[str, dict[str, Any]] = {}
    p = Path(path)
    if not p.exists():
        return rows
    for line in p.open():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("mint"):
            rows[row["mint"]] = row
    return rows


async def list_holdings(settings, rpc) -> list[dict[str, Any]]:
    if not settings.solana_wallet_address:
        raise ValueError("SOLANA_WALLET_ADDRESS is required")
    values = latest_wallet_values()
    out = []
    for item in await rpc.token_holdings(settings.solana_wallet_address):
        if item.raw_amount <= 0 or item.mint == USDC_MINT:
            continue
        seen = values.get(item.mint, {})
        out.append({"mint": item.mint, "symbol": seen.get("symbol") or item.mint[:6],
                    "tokens": item.raw_amount / 10 ** item.decimals,
                    "value_usd_last_seen": seen.get("value_usd"),
                    "liquidity_usd_last_seen": seen.get("liquidity_usd")})
    out.sort(key=lambda r: -(r["value_usd_last_seen"] or 0))
    return out


def _check_limits(fraction: float, max_impact_pct: float, max_slippage_bps: int) -> None:
    if not 0 < fraction <= 1:
        raise ValueError("--force-sell-fraction must be above 0 and at most 1")
    if not 0 < max_impact_pct <= MAX_IMPACT_CEILING:
        raise ValueError(f"--force-sell-max-impact must be above 0 and at most {MAX_IMPACT_CEILING:g}")
    if not 0 < max_slippage_bps <= MAX_SLIPPAGE_CEILING:
        raise ValueError(f"--force-sell-max-slippage-bps must be above 0 and at most {MAX_SLIPPAGE_CEILING}")


def _make_seller(settings, max_impact_pct: float, max_slippage_bps: int):
    from .execution import JupiterSwapClient, KeyringSolanaSigner, SolanaAutoSeller
    if not settings.solana_wallet_address or not settings.jupiter_api_key:
        raise ValueError("SOLANA_WALLET_ADDRESS and JUPITER_API_KEY are required")
    signer = KeyringSolanaSigner(expected_public_key=settings.solana_wallet_address)
    return SolanaAutoSeller(client=JupiterSwapClient(api_key=settings.jupiter_api_key), signer=signer,
                            max_price_impact_pct=max_impact_pct, max_slippage_bps=max_slippage_bps,
                            floor_percentages=False)


async def _quote(settings, rpc, seller, mint: str, fraction: float, symbol: str | None = None) -> dict[str, Any]:
    """Quote, sign and simulate one sale (nothing broadcast)."""
    from .execution import PortfolioSignalExitPlanner
    balance = next((i for i in await rpc.token_holdings(settings.solana_wallet_address)
                    if i.mint == mint and i.raw_amount > 0), None)
    if balance is None:
        raise ValueError("the wallet does not hold this token")
    symbol = symbol or latest_wallet_values().get(mint, {}).get("symbol") or mint[:6]
    intent = PortfolioSignalExitPlanner(exit_warning_fraction=fraction).plan(
        mint=mint, symbol=symbol, decision="EXIT WARNING", reason="owner force sell",
        balance_raw=balance.raw_amount, decimals=balance.decimals)
    if intent is None:
        raise ValueError("could not build a sale amount for this balance")
    intent = replace(intent, event_key=f"solana:{mint}:force-sell:{time.time_ns()}")
    prepared = (await seller.preflight(intent, rpc)).prepared
    return {"mint": mint, "symbol": symbol, "intent": intent, "prepared": prepared, "balance": balance,
            "tokens": prepared.input_amount_raw / 10 ** balance.decimals,
            "expected_usdc": prepared.expected_output_raw / 1_000_000,
            "minimum_usdc": prepared.minimum_output_raw / 1_000_000,
            "price_impact_pct": prepared.quoted_price_impact_pct,
            "slippage_bps": prepared.quoted_slippage_bps, "route": prepared.router}


def _is_rate_limit(exc: Exception) -> bool:
    text = str(exc)
    return "429" in text or "Too many requests" in text or "rate limit" in text.lower()


async def _quote_retry(settings, rpc, seller, mint: str, fraction: float, symbol: str | None = None, *,
                       sleep=None, tries: int = 4) -> dict[str, Any]:
    """_quote, waiting and retrying when Jupiter rate-limits (HTTP 429)."""
    import asyncio
    sleep = sleep or asyncio.sleep
    for attempt in range(tries):
        try:
            return await _quote(settings, rpc, seller, mint, fraction, symbol)
        except Exception as exc:
            if not _is_rate_limit(exc) or attempt == tries - 1:
                raise
            await sleep(3 * 2 ** attempt)
    raise RuntimeError("unreachable")


def _preview(q: dict[str, Any]) -> dict[str, Any]:
    return {k: (round(v, 6) if isinstance(v, float) else v) for k, v in q.items()
            if k not in ("intent", "prepared", "balance")}


async def _execute(settings, store, rpc, seller, q: dict[str, Any], journal_path: str) -> dict[str, Any]:
    """Recheck the balance, claim, broadcast. An unknown outcome is frozen and raised, never retried."""
    mint, symbol, intent, prepared, balance = q["mint"], q["symbol"], q["intent"], q["prepared"], q["balance"]
    refreshed = next((i for i in await rpc.token_holdings(settings.solana_wallet_address) if i.mint == mint), None)
    if refreshed is None or refreshed.raw_amount != balance.raw_amount:
        raise ValueError("wallet balance changed since the quote; run the command again")
    claimed = store.begin_auto_sell_execution(
        event_key=intent.event_key, chain="solana", token_address=mint, symbol=symbol, stage=intent.stage,
        requested_raw=prepared.input_amount_raw, expected_output_raw=prepared.expected_output_raw,
        balance_before_raw=balance.raw_amount)
    if not claimed:
        raise ValueError("this sale is already claimed in the database; check --auto-sell-review-status")
    _journal({"mint": mint, "symbol": symbol, "status": "PENDING", "event_key": intent.event_key,
              "tokens": q["tokens"], "minimum_usdc": q["minimum_usdc"]}, journal_path)
    try:
        sale = await seller.execute(prepared)
        store.complete_auto_sell_execution(event_key=intent.event_key, signature=sale.signature,
                                           next_stage=intent.stage + 1)
    except (ConnectionError, RuntimeError, ValueError) as exc:
        store.freeze_auto_sell_execution(event_key=intent.event_key, error=str(exc),
                                         signature=getattr(exc, "signature", None))
        _journal({"mint": mint, "symbol": symbol, "status": "REVIEW_REQUIRED", "reason": str(exc),
                  "signature": getattr(exc, "signature", None)}, journal_path)
        raise RuntimeError(f"{symbol}: sale outcome unknown: check the wallet in Phantom before trying again") from exc
    result = {"mint": mint, "symbol": symbol, "status": "CONFIRMED", "signature": sale.signature,
              "tokens_sold": sale.input_amount_raw / 10 ** balance.decimals,
              "usdc_received": sale.output_amount_raw / 1_000_000,
              "solscan": f"https://solscan.io/tx/{sale.signature}"}
    _journal(result, journal_path)
    return result


async def force_sell(
    settings, store, mint: str, *, fraction: float = 1.0, max_impact_pct: float = 15.0,
    max_slippage_bps: int = 1500, rpc=None, seller=None, confirm: Callable[[str, str], bool] | None = None,
    journal_path: str = JOURNAL, print_fn: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Quote, simulate, show, ask, then sell `fraction` of one owned token for USDC."""
    from .wallet import SolanaRpc

    if not valid_mint(mint):
        raise ValueError("not a Solana mint address")
    _check_limits(fraction, max_impact_pct, max_slippage_bps)
    if mint == USDC_MINT:
        raise ValueError("USDC is what the sale pays out; nothing to sell")
    if not settings.solana_wallet_address or not settings.jupiter_api_key:
        raise ValueError("SOLANA_WALLET_ADDRESS and JUPITER_API_KEY are required")
    rpc = rpc or SolanaRpc(settings.solana_rpc_http_url)
    seller = seller or _make_seller(settings, max_impact_pct, max_slippage_bps)
    q = await _quote(settings, rpc, seller, mint, fraction)
    print_fn(json.dumps({"FORCE SELL PREVIEW (nothing sent yet)": q["symbol"], **_preview(q),
                         "share_of_balance": round(q["prepared"].input_amount_raw / q["balance"].raw_amount, 6)},
                        indent=2))
    if q["minimum_usdc"] < MIN_OUTPUT_USD:
        _journal({"mint": mint, "symbol": q["symbol"], "status": "REFUSED", "reason": "dust",
                  "minimum_usdc": q["minimum_usdc"]}, journal_path)
        raise ValueError(f"minimum output ${q['minimum_usdc']:.4f} is below ${MIN_OUTPUT_USD:.2f}: the fee would cost "
                         "more than the sale returns. Burn it in Phantom instead.")
    phrase = phrase_for(mint)
    ok = (confirm or interactive_confirm)(
        f"\nSell {q['tokens']:,.6f} {q['symbol']} for at least ${q['minimum_usdc']:,.4f} USDC? "
        f"Type '{phrase}' to confirm: ", phrase)
    if not ok:
        _journal({"mint": mint, "symbol": q["symbol"], "status": "CANCELLED"}, journal_path)
        return {"mint": mint, "status": "CANCELLED", "broadcast": False}
    return await _execute(settings, store, rpc, seller, q, journal_path)


async def force_sell_batch(
    settings, store, *, min_usd: float = 1.0, max_impact_pct: float = 15.0, max_slippage_bps: int = 1500,
    max_drift_pct: float = 10.0, rpc=None, seller=None, confirm: Callable[[str, str], bool] | None = None,
    journal_path: str = JOURNAL, print_fn: Callable[[str], None] = print, exclude: set[str] | None = None,
    include_unpriced: bool = False, pause: float = 1.2, sleep=None,
) -> dict[str, Any]:
    """Quote every owned token, show one table, ask once, then sell them one by one.

    Before each sale the token is quoted again (the first quotes expire while you read the table); a coin whose new
    minimum output is more than `max_drift_pct` below the one shown is skipped, not sold. An unknown outcome stops
    the whole batch."""
    from .wallet import SolanaRpc

    _check_limits(1.0, max_impact_pct, max_slippage_bps)
    if min_usd < MIN_OUTPUT_USD:
        raise ValueError(f"--force-sell-min-usd must be at least {MIN_OUTPUT_USD}")
    if not 0 < max_drift_pct <= 50:
        raise ValueError("max drift must be above 0 and at most 50 percent")
    if not settings.solana_wallet_address or not settings.jupiter_api_key:
        raise ValueError("SOLANA_WALLET_ADDRESS and JUPITER_API_KEY are required")
    rpc = rpc or SolanaRpc(settings.solana_rpc_http_url)
    seller = seller or _make_seller(settings, max_impact_pct, max_slippage_bps)
    import asyncio
    sleep = sleep or asyncio.sleep
    exclude = set(exclude or ())
    names = latest_wallet_values()
    plan, skipped = [], []
    holdings = [i for i in await rpc.token_holdings(settings.solana_wallet_address)
                if i.raw_amount > 0 and i.mint != USDC_MINT and i.mint not in exclude]
    for n, item in enumerate(holdings):
        seen = names.get(item.mint, {})
        symbol = seen.get("symbol") or item.mint[:6]
        value = seen.get("value_usd")
        # The wallet tracker prices every token it can; one it never priced is almost always dust or dead, and
        # quoting ~70 of those trips Jupiter's rate limit. Skip them unless asked (--force-sell-include-unpriced).
        if value is None and not include_unpriced:
            skipped.append({"symbol": symbol, "mint": item.mint, "reason": "never priced by the wallet tracker"})
            continue
        if value is not None and value < min_usd * 0.5:
            skipped.append({"symbol": symbol, "mint": item.mint, "reason": f"last seen at ${value:.2f}"})
            continue
        if n:
            await sleep(pause)
        try:
            q = await _quote_retry(settings, rpc, seller, item.mint, 1.0, symbol, sleep=sleep)
        except Exception as exc:  # no route, impact too high, simulation failed: leave it alone
            skipped.append({"symbol": symbol, "mint": item.mint, "reason": str(exc)[:160]})
            continue
        if q["minimum_usdc"] < min_usd:
            skipped.append({"symbol": symbol, "mint": item.mint,
                            "reason": f"worth under ${min_usd:g} (minimum ${q['minimum_usdc']:.4f})"})
            continue
        plan.append(q)
    plan.sort(key=lambda q: -q["minimum_usdc"])
    total = sum(q["minimum_usdc"] for q in plan)
    print_fn("FORCE SELL BATCH PREVIEW (nothing sent yet)")
    for q in plan:
        print_fn(f"  {q['symbol']:<12} {q['tokens']:>20,.6f} tokens -> at least ${q['minimum_usdc']:>9,.4f} USDC "
                 f"(impact {q['price_impact_pct'] if q['price_impact_pct'] is not None else '?'}%)")
    print_fn(f"  {len(plan)} sales, at least ${total:,.2f} USDC in total; {len(skipped)} tokens left alone")
    if not plan:
        return {"status": "NOTHING_TO_SELL", "skipped": skipped}
    phrase = f"SELL ALL {len(plan)}"
    ok = (confirm or interactive_confirm)(f"\nType '{phrase}' to sell all {len(plan)} for USDC: ", phrase)
    if not ok:
        _journal({"status": "BATCH_CANCELLED", "count": len(plan)}, journal_path)
        return {"status": "CANCELLED", "broadcast": False, "planned": [_preview(q) for q in plan]}
    results = []
    for shown in plan:
        await sleep(pause)
        try:
            fresh = await _quote_retry(settings, rpc, seller, shown["mint"], 1.0, shown["symbol"], sleep=sleep)
        except Exception as exc:
            results.append({"symbol": shown["symbol"], "status": "SKIPPED", "reason": f"requote failed: {exc}"[:140]})
            continue
        floor = shown["minimum_usdc"] * (1 - max_drift_pct / 100)
        if fresh["minimum_usdc"] < floor:
            results.append({"symbol": shown["symbol"], "status": "SKIPPED",
                            "reason": f"price fell: now at least ${fresh['minimum_usdc']:.4f}, "
                                      f"shown ${shown['minimum_usdc']:.4f}"})
            continue
        try:
            results.append(await _execute(settings, store, rpc, seller, fresh, journal_path))
        except ValueError as exc:          # refused before any broadcast: skip and carry on
            results.append({"symbol": shown["symbol"], "status": "SKIPPED", "reason": str(exc)[:140]})
        except RuntimeError as exc:        # unknown outcome: stop everything
            results.append({"symbol": shown["symbol"], "status": "REVIEW_REQUIRED", "reason": str(exc)})
            print_fn("Stopping the batch: one sale's outcome is unknown. Check Phantom before running again.")
            break
        print_fn(f"  {results[-1]['symbol']}: {results[-1]['status']}")
    sold = [r for r in results if r.get("status") == "CONFIRMED"]
    return {"status": "DONE", "sold": len(sold), "usdc_received": round(sum(r["usdc_received"] for r in sold), 4),
            "results": results, "left_alone": skipped}
