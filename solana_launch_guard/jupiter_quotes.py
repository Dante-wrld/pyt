"""Held-position prices from Jupiter for the wide-fresh style paper books.

The board (DEX Screener) only moves every ~30 s, so a book that holds a position
prices it here instead: Jupiter's price API updates every ~5 s. `without_mints`
removes the held mints from the board snapshot so the cycle prices them through
its off-board lookup (`JupiterQuotes.quotes`), which keeps the last board row's
liquidity and flow fields and falls back to that board row when Jupiter has no
price or fails. `JupiterQuotes.entry_price` gives the entry a fresh price too.
Used by young-big-v1 and momentum-take-v1.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

import os

from .fast_prices import BatchFetcher, fresh_prices, parse_rows

LOGGER = logging.getLogger("solana_launch_guard.jupiter_quotes")


def held_board_rows(
    snapshot: Mapping[str, Any], held: Iterable[str],
) -> dict[str, dict[str, Any]]:
    """The board's latest row for each held mint (liquidity and flow fields)."""
    wanted = set(held)
    rows: dict[str, dict[str, Any]] = {}
    for key in ("tracked_candidates", "candidates"):
        for row in snapshot.get(key) or []:
            if isinstance(row, dict) and row.get("mint") in wanted:
                rows[str(row["mint"])] = row
    return rows


def without_mints(snapshot: Mapping[str, Any], mints: Iterable[str]) -> dict[str, Any]:
    """The snapshot with these mints' rows removed, so the cycle prices them
    through its off-board lookup (Jupiter here) instead of the board quote."""
    drop = set(mints)
    out = dict(snapshot)
    for key in ("tracked_candidates", "candidates"):
        out[key] = [r for r in snapshot.get(key) or []
                    if not (isinstance(r, dict) and r.get("mint") in drop)]
    return out


class JupiterQuotes:
    """Held-mint prices from Jupiter, with the last board row's liquidity and
    flow fields (so the liquidity-collapse exit still works) and a fallback to
    that board row when Jupiter has no price or the request fails."""

    def __init__(self, fetcher: Any = None) -> None:
        self._fetcher = fetcher or BatchFetcher(timeout_seconds=8.0)
        self.board_rows: dict[str, dict[str, Any]] = {}

    def _prices(self, mints: Sequence[str]) -> dict[str, float]:
        # The recorder polls Jupiter for every held mint anyway: use its price when it is a few
        # seconds old, and only ask Jupiter for what it does not have (fewer calls, fewer 429s).
        shared = fresh_prices(_fast_db(), mints)
        missing = [m for m in mints if m not in shared]
        if not missing:
            return shared
        payload = self._fetcher.fetch(list(missing))
        rows = parse_rows(payload, missing, at=time.time(), latency_ms=0.0)
        return {**shared, **{mint: float(row[3]) for mint, row in rows.items()}}

    async def quotes(self, mints: Sequence[str]) -> dict[str, dict[str, Any]]:
        try:
            prices = await asyncio.to_thread(self._prices, mints)
        except Exception as exc:  # noqa: BLE001 - fall back to the board quote
            LOGGER.warning("Jupiter prices failed, using the board quote: %s", exc)
            prices = {}
        out: dict[str, dict[str, Any]] = {}
        for mint in mints:
            base = dict(self.board_rows.get(mint) or {})
            if mint in prices:
                out[mint] = {**base, "price": prices[mint], "price_currency": "USD"}
            elif base:
                out[mint] = base
        return out

    async def entry_price(self, mint: str) -> float | None:
        try:
            prices = await asyncio.to_thread(self._prices, [mint])
        except Exception as exc:  # noqa: BLE001 - keep the board price
            LOGGER.warning("Jupiter entry price lookup failed: %s", exc)
            return None
        return prices.get(mint)


_SYNC_FETCHER: BatchFetcher | None = None


def _fast_db() -> str:
    return os.getenv("FAST_PRICES_DB", "launch_guard_fast_prices.db")


def jupiter_prices(mints: Sequence[str]) -> dict[str, float]:
    """Fresh USD prices from Jupiter (~5 s updates) for the shadow loop, which is
    synchronous. Never raises: a failed request is an empty answer and callers
    fall back to the board quote."""
    global _SYNC_FETCHER
    wanted = [m for m in dict.fromkeys(mints) if m]
    if not wanted:
        return {}
    shared = fresh_prices(_fast_db(), wanted)
    missing = [m for m in wanted if m not in shared]
    if not missing:
        return shared
    try:
        if _SYNC_FETCHER is None:
            _SYNC_FETCHER = BatchFetcher(timeout_seconds=6.0)
        payload = _SYNC_FETCHER.fetch(missing)
        rows = parse_rows(payload, missing, at=time.time(), latency_ms=0.0)
    except Exception as exc:  # noqa: BLE001 - fall back to the board quote
        LOGGER.warning("Jupiter prices failed for the shadow loop: %s", exc)
        return shared
    return {**shared, **{mint: float(row[3]) for mint, row in rows.items()}}
