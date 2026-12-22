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


async def force_sell(
    settings, store, mint: str, *, fraction: float = 1.0, max_impact_pct: float = 15.0,
    max_slippage_bps: int = 1500, rpc=None, seller=None, confirm: Callable[[str, str], bool] | None = None,
    journal_path: str = JOURNAL, print_fn: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Quote, simulate, show, ask, then sell `fraction` of one owned token for USDC."""
    from .execution import (JupiterSwapClient, KeyringSolanaSigner, PortfolioSignalExitPlanner,
                            SolanaAutoSeller)
    from .wallet import SolanaRpc

    if not valid_mint(mint):
        raise ValueError("not a Solana mint address")
    if not 0 < fraction <= 1:
        raise ValueError("--force-sell-fraction must be above 0 and at most 1")
    if not 0 < max_impact_pct <= MAX_IMPACT_CEILING:
        raise ValueError(f"--force-sell-max-impact must be above 0 and at most {MAX_IMPACT_CEILING:g}")
    if not 0 < max_slippage_bps <= MAX_SLIPPAGE_CEILING:
        raise ValueError(f"--force-sell-max-slippage-bps must be above 0 and at most {MAX_SLIPPAGE_CEILING}")
    if mint == USDC_MINT:
        raise ValueError("USDC is what the sale pays out; nothing to sell")
    if not settings.solana_wallet_address or not settings.jupiter_api_key:
        raise ValueError("SOLANA_WALLET_ADDRESS and JUPITER_API_KEY are required")
    rpc = rpc or SolanaRpc(settings.solana_rpc_http_url)
    balance = next((i for i in await rpc.token_holdings(settings.solana_wallet_address)
                    if i.mint == mint and i.raw_amount > 0), None)
    if balance is None:
        raise ValueError("the wallet does not hold this token")
    if seller is None:
        signer = KeyringSolanaSigner(expected_public_key=settings.solana_wallet_address)
        seller = SolanaAutoSeller(client=JupiterSwapClient(api_key=settings.jupiter_api_key), signer=signer,
                                  max_price_impact_pct=max_impact_pct, max_slippage_bps=max_slippage_bps,
                                  floor_percentages=False)
    symbol = latest_wallet_values().get(mint, {}).get("symbol") or mint[:6]
    intent = PortfolioSignalExitPlanner(exit_warning_fraction=fraction).plan(
        mint=mint, symbol=symbol, decision="EXIT WARNING", reason="owner force sell",
        balance_raw=balance.raw_amount, decimals=balance.decimals)
    if intent is None:
        raise ValueError("could not build a sale amount for this balance")
    attempt_id = f"{int(time.time())}"
    intent = replace(intent, event_key=f"solana:{mint}:force-sell:{attempt_id}")
    receipt = await seller.preflight(intent, rpc)          # quote + sign + simulate, nothing broadcast
    prepared = receipt.prepared
    expected = prepared.expected_output_raw / 1_000_000
    minimum = prepared.minimum_output_raw / 1_000_000
    tokens = prepared.input_amount_raw / 10 ** balance.decimals
    print_fn(json.dumps({
        "FORCE SELL PREVIEW (nothing sent yet)": symbol, "mint": mint,
        "tokens": tokens, "share_of_balance": round(prepared.input_amount_raw / balance.raw_amount, 6),
        "expected_usdc": round(expected, 6), "minimum_usdc": round(minimum, 6),
        "price_impact_pct": prepared.quoted_price_impact_pct, "slippage_bps": prepared.quoted_slippage_bps,
        "route": prepared.router}, indent=2))
    if minimum < MIN_OUTPUT_USD:
        _journal({"mint": mint, "symbol": symbol, "status": "REFUSED", "reason": "dust", "minimum_usdc": minimum},
                 journal_path)
        raise ValueError(f"minimum output ${minimum:.4f} is below ${MIN_OUTPUT_USD:.2f}: the fee would cost more "
                         "than the sale returns. Burn it in Phantom instead.")
    phrase = phrase_for(mint)
    ok = (confirm or interactive_confirm)(
        f"\nSell {tokens:,.6f} {symbol} for at least ${minimum:,.4f} USDC? Type '{phrase}' to confirm: ", phrase)
    if not ok:
        _journal({"mint": mint, "symbol": symbol, "status": "CANCELLED"}, journal_path)
        return {"mint": mint, "status": "CANCELLED", "broadcast": False}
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
              "tokens": tokens, "minimum_usdc": minimum}, journal_path)
    try:
        sale = await seller.execute(prepared)
        store.complete_auto_sell_execution(event_key=intent.event_key, signature=sale.signature,
                                           next_stage=intent.stage + 1)
    except (ConnectionError, RuntimeError, ValueError) as exc:
        store.freeze_auto_sell_execution(event_key=intent.event_key, error=str(exc),
                                         signature=getattr(exc, "signature", None))
        _journal({"mint": mint, "symbol": symbol, "status": "REVIEW_REQUIRED", "reason": str(exc),
                  "signature": getattr(exc, "signature", None)}, journal_path)
        raise RuntimeError("sale outcome unknown: check the wallet in Phantom before trying again") from exc
    result = {"mint": mint, "symbol": symbol, "status": "CONFIRMED", "signature": sale.signature,
              "tokens_sold": sale.input_amount_raw / 10 ** balance.decimals,
              "usdc_received": sale.output_amount_raw / 1_000_000,
              "solscan": f"https://solscan.io/tx/{sale.signature}"}
    _journal(result, journal_path)
    return result
