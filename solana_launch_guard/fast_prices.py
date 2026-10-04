"""Fast price recorder for fresh tokens (research data, paper only).

The board's price history (launch_guard.db board_samples) is sampled about
every 33 seconds. For very young tokens that is too coarse to tell whether a
pullback or a stop could really be traded: a replay that bought a 10% pullback
at the sample that crossed -10% showed +2.8% per trade, which fell to -0.07%
when the entry was delayed by one sample. This process records the same tokens
every few seconds so that question can be answered with entry-delay realism.

Each cycle it picks the fresh mints (under FAST_PRICES_MAX_AGE_MINUTES old, from
the recommendations snapshot, plus anything a paper book holds), prices them in
batched DEX Screener requests with one long-lived client (pool pinning, so a
token stays on one pool), and writes launch_guard_fast_prices.db:

  fast_prices(at, latency_ms, mint, pair, price, liquidity_usd, volume_m5_usd,
              buys_m5, sells_m5, price_change_m5_pct, pair_created_ms)

A row is written when the price changes or FAST_PRICES_HEARTBEAT_SECONDS have
passed since the last one for that mint, so the table also shows how often
DEX Screener's own price really updates. Rows older than FAST_PRICES_KEEP_DAYS
are pruned. It never trades, never touches the other databases, and backs off
(doubling the interval, up to a minute) on a 429 so it cannot starve the other
processes sharing the IP.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sqlite3
import ssl
import time
import urllib.error
import urllib.request
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .pool_pin import PoolPinner

LOGGER = logging.getLogger("solana_launch_guard.fast_prices")

DEFAULT_DB_PATH = "launch_guard_fast_prices.db"
DEXSCREENER_BATCH_URL = "https://api.dexscreener.com/tokens/v1/solana/"
BATCH_SIZE = 30
MAX_BACKOFF_SECONDS = 60.0


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if math.isfinite(value) else default


def select_mints(
    snapshot: Mapping[str, Any], held: Iterable[str], now: float, *,
    max_age_minutes: float, cap: int,
) -> list[str]:
    """Held mints first, then ranked candidates, then tracked ones, keeping
    only tokens younger than max_age_minutes (unknown age is skipped)."""
    chosen: list[str] = []
    seen: set[str] = set()

    def add(mint: Any) -> None:
        if isinstance(mint, str) and mint and mint not in seen and len(chosen) < cap:
            seen.add(mint)
            chosen.append(mint)

    for mint in held:
        add(mint)
    for key in ("candidates", "tracked_candidates"):
        rows = snapshot.get(key)
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            created = row.get("pair_created_at_ms")
            if created is None:
                continue
            try:
                age = (now * 1000 - float(created)) / 60_000
            except (TypeError, ValueError):
                continue
            if 0 <= age < max_age_minutes:
                add(row.get("mint"))
    return chosen


def parse_rows(
    payload: Any, requested: Iterable[str], pinner: PoolPinner, *, at: float,
    latency_ms: float,
) -> dict[str, tuple[Any, ...]]:
    """One row per requested mint that has a usable price on its pinned pool."""
    found: dict[str, list[dict[str, Any]]] = {}
    for pair in payload if isinstance(payload, list) else []:
        if not isinstance(pair, dict) or pair.get("chainId") != "solana":
            continue
        mint = str((pair.get("baseToken") or {}).get("address") or "")
        try:
            price = float(pair.get("priceUsd") or 0.0)
        except (TypeError, ValueError):
            continue
        if mint and price > 0:
            found.setdefault(mint, []).append(pair)

    def liquidity(pair: dict[str, Any]) -> float:
        try:
            return float((pair.get("liquidity") or {}).get("usd") or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def number(value: Any) -> float | None:
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    rows: dict[str, tuple[Any, ...]] = {}
    for mint in requested:
        chosen = pinner.choose(
            mint, found.get(mint, []), pair_of=lambda p: str(p.get("pairAddress") or ""),
            liquidity_of=liquidity)
        if chosen is None:
            continue
        txns = (chosen.get("txns") or {}).get("m5") or {}
        rows[mint] = (
            at, latency_ms, mint, str(chosen.get("pairAddress") or ""),
            float(chosen["priceUsd"]), liquidity(chosen),
            number((chosen.get("volume") or {}).get("m5")),
            number(txns.get("buys")), number(txns.get("sells")),
            number((chosen.get("priceChange") or {}).get("m5")),
            number(chosen.get("pairCreatedAt")),
        )
    return rows


class FastPriceStore:
    def __init__(self, path: str | Path) -> None:
        self.db = sqlite3.connect(str(path), timeout=30)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS fast_prices (at REAL NOT NULL, "
            "latency_ms REAL, mint TEXT NOT NULL, pair TEXT, price REAL NOT NULL, "
            "liquidity_usd REAL, volume_m5_usd REAL, buys_m5 REAL, sells_m5 REAL, "
            "price_change_m5_pct REAL, pair_created_ms REAL)")
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS idx_fast_prices_mint ON fast_prices(mint, at)")
        self.db.commit()
        self._last: dict[str, tuple[float, float]] = {}

    def due(self, row: Sequence[Any], heartbeat_seconds: float) -> bool:
        at, mint, price = float(row[0]), str(row[2]), float(row[4])
        last = self._last.get(mint)
        return last is None or price != last[1] or at - last[0] >= heartbeat_seconds

    def add(self, rows: Iterable[Sequence[Any]], heartbeat_seconds: float) -> int:
        fresh = [r for r in rows if self.due(r, heartbeat_seconds)]
        if fresh:
            self.db.executemany(
                "INSERT INTO fast_prices VALUES (?,?,?,?,?,?,?,?,?,?,?)", fresh)
            self.db.commit()
            for r in fresh:
                self._last[str(r[2])] = (float(r[0]), float(r[4]))
        return len(fresh)

    def prune(self, older_than: float) -> int:
        cursor = self.db.execute("DELETE FROM fast_prices WHERE at < ?", (older_than,))
        self.db.commit()
        return cursor.rowcount

    def close(self) -> None:
        self.db.close()


class BatchFetcher:
    def __init__(self, timeout_seconds: float = 15.0) -> None:
        import certifi

        self._ssl = ssl.create_default_context(cafile=certifi.where())
        self._timeout = timeout_seconds

    def fetch(self, mints: Sequence[str]) -> Any:
        request = urllib.request.Request(
            DEXSCREENER_BATCH_URL + ",".join(mints),
            headers={"Accept": "application/json", "User-Agent": "launch-guard-fast"})
        with urllib.request.urlopen(
            request, timeout=self._timeout, context=self._ssl
        ) as response:
            return json.loads(response.read().decode("utf-8"))


def next_interval(current: float, base: float, *, rate_limited: bool) -> float:
    """Double on a 429 (capped), return to the base interval on success."""
    return min(max(current, base) * 2, MAX_BACKOFF_SECONDS) if rate_limited else base


def run_cycle(
    store: FastPriceStore, fetcher: Any, pinner: PoolPinner, mints: Sequence[str], *,
    heartbeat_seconds: float, clock: Any = time.time,
) -> int:
    """Price `mints` in batches and store the rows; raises HTTPError on a 429."""
    stored = 0
    for start in range(0, len(mints), BATCH_SIZE):
        batch = list(mints[start:start + BATCH_SIZE])
        began = clock()
        payload = fetcher.fetch(batch)
        done = clock()
        rows = parse_rows(payload, batch, pinner, at=done,
                          latency_ms=(done - began) * 1000)
        stored += store.add(rows.values(), heartbeat_seconds)
    return stored


def main(argv: Sequence[str] | None = None) -> None:
    from .eval_cli import _load_dotenv
    from .position_quotes import book_paths, held_mints
    from .swing_strategy import _read_snapshot

    _load_dotenv()
    parser = argparse.ArgumentParser(
        prog="launch-guard-fast-prices",
        description="record fresh tokens' prices every few seconds (research only)")
    parser.add_argument("--db", default=os.getenv("FAST_PRICES_DB", DEFAULT_DB_PATH))
    parser.add_argument("--interval", type=float,
                        default=_env_float("FAST_PRICES_INTERVAL_SECONDS", 5.0))
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    base = max(args.interval, 3.0)
    max_age = _env_float("FAST_PRICES_MAX_AGE_MINUTES", 60.0)
    cap = int(_env_float("FAST_PRICES_MAX_MINTS", 60))
    heartbeat = _env_float("FAST_PRICES_HEARTBEAT_SECONDS", 30.0)
    keep_seconds = _env_float("FAST_PRICES_KEEP_DAYS", 7.0) * 86400
    snapshot_path = os.getenv(
        "RECOMMENDATION_SNAPSHOT_PATH", "launch_guard_recommendations.json")
    store = FastPriceStore(args.db)
    fetcher = BatchFetcher()
    pinner = PoolPinner()
    interval, last_prune = base, 0.0
    LOGGER.warning("fast prices: %s every %gs, tokens under %g min old, up to %d",
                   args.db, base, max_age, cap)
    while True:
        rate_limited = False
        try:
            now = time.time()
            mints = select_mints(
                _read_snapshot(snapshot_path), held_mints(book_paths()), now,
                max_age_minutes=max_age, cap=cap)
            if mints:
                run_cycle(store, fetcher, pinner, mints, heartbeat_seconds=heartbeat)
            if now - last_prune > 3600:
                last_prune = now
                store.prune(now - keep_seconds)
        except urllib.error.HTTPError as exc:
            rate_limited = exc.code == 429
            LOGGER.warning("fast prices: HTTP %s, interval %gs", exc.code, interval)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            LOGGER.warning("fast prices cycle skipped: %s", exc)
        interval = next_interval(interval, base, rate_limited=rate_limited)
        if args.once:
            return
        time.sleep(interval)


if __name__ == "__main__":
    main()
