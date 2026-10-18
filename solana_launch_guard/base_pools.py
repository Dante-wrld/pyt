"""Base new-pool recorder (research only, free keyless data, never trades).

Base has no pump.fun-style graduation: a launch (Clanker, Zora, Bankr, ...) gets a Uniswap pool at once. So the analogue of
a Solana graduate is a brand-new Base pool. This watches GeckoTerminal's free `new_pools` list for Base and records every
new pool for its first BASE_POOLS_TRACK_MINUTES (default 60): price, liquidity, FDV, the last 5 minutes' buys / sells /
buyers / sellers and volume, and the 5-minute and 1-hour price change, about every BASE_POOLS_POLL_SECONDS (default 30).
A few days of that is enough to replay trimlite-style rules (entry about +75 s..+5 min, +5% take, -1% stop) on Base
before any Base book exists.

Two free keyless sources, because GeckoTerminal's limit is shared with the app and a probe at one call per 25 s still got
429 on 2 of 9: GeckoTerminal only DISCOVERS new pools (about one call a minute, page 1; it also gives buyers / sellers),
and DexScreener (/tokens/v1/base/<up to 30 tokens>, 12 of 12 calls answered in 1.2 s) does the frequent polling
(price, liquidity, FDV, 5-minute buys / sells / volume, price change). A 429 backs off (30 s, doubling to 5 min).
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import ssl
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

from .momentum_take_shadow import _env_float

LOGGER = logging.getLogger("solana_launch_guard.base_pools")

API = "https://api.geckoterminal.com/api/v2"
DEXSCREENER = "https://api.dexscreener.com/tokens/v1/base/"
NETWORK = "base"
DEFAULT_DB = "launch_guard_base_pools.db"
COLUMNS = ("at", "pool", "token", "symbol", "dex", "created", "price_usd", "liq_usd", "fdv_usd", "buys5", "sells5",
           "buyers5", "sellers5", "vol5", "chg5", "chg1h")
MAX_MULTI = 30            # addresses per 'multi' call


def _num(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def parse_pool(row: dict[str, Any], now: float) -> dict[str, Any] | None:
    """One GeckoTerminal pool row as a flat dict (a tick), or None when it lacks an address or a creation time."""
    try:
        attrs, rel = row["attributes"], row.get("relationships") or {}
        created = datetime.fromisoformat(str(attrs["pool_created_at"]).replace("Z", "+00:00")).timestamp()
        token = str(((rel.get("base_token") or {}).get("data") or {}).get("id") or "").split("_", 1)[-1]
        txs = (attrs.get("transactions") or {}).get("m5") or {}
        change = attrs.get("price_change_percentage") or {}
        return {
            "at": now, "pool": str(attrs["address"]).lower(), "token": token.lower(),
            "symbol": str(attrs.get("name") or "").split(" / ")[0][:24],
            "dex": str(((rel.get("dex") or {}).get("data") or {}).get("id") or ""), "created": created,
            "price_usd": _num(attrs.get("base_token_price_usd")), "liq_usd": _num(attrs.get("reserve_in_usd")),
            "fdv_usd": _num(attrs.get("fdv_usd")), "buys5": txs.get("buys"), "sells5": txs.get("sells"),
            "buyers5": txs.get("buyers"), "sellers5": txs.get("sellers"),
            "vol5": _num((attrs.get("volume_usd") or {}).get("m5")), "chg5": _num(change.get("m5")),
            "chg1h": _num(change.get("h1")),
        }
    except (KeyError, TypeError, ValueError):
        return None


def parse_dex_pair(pair: dict[str, Any], now: float) -> dict[str, Any] | None:
    """One DexScreener pair as a tick (same columns; buyers / sellers are not in this feed)."""
    try:
        txs = (pair.get("txns") or {}).get("m5") or {}
        change = pair.get("priceChange") or {}
        created = float(pair["pairCreatedAt"]) / 1000.0
        return {
            "at": now, "pool": str(pair["pairAddress"]).lower(),
            "token": str((pair.get("baseToken") or {}).get("address") or "").lower(),
            "symbol": str((pair.get("baseToken") or {}).get("symbol") or "")[:24], "dex": str(pair.get("dexId") or ""),
            "created": created, "price_usd": _num(pair.get("priceUsd")),
            "liq_usd": _num((pair.get("liquidity") or {}).get("usd")), "fdv_usd": _num(pair.get("fdv")),
            "buys5": txs.get("buys"), "sells5": txs.get("sells"), "buyers5": None, "sellers5": None,
            "vol5": _num((pair.get("volume") or {}).get("m5")), "chg5": _num(change.get("m5")),
            "chg1h": _num(change.get("h1")),
        }
    except (KeyError, TypeError, ValueError):
        return None


class BaseStore:
    def __init__(self, path: str | Path) -> None:
        self.db = sqlite3.connect(str(path), timeout=10)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS base_ticks (at REAL NOT NULL, pool TEXT NOT NULL, token TEXT, symbol TEXT, "
            "dex TEXT, created REAL, price_usd REAL, liq_usd REAL, fdv_usd REAL, buys5 INTEGER, sells5 INTEGER, "
            "buyers5 INTEGER, sellers5 INTEGER, vol5 REAL, chg5 REAL, chg1h REAL)")
        self.db.execute("CREATE INDEX IF NOT EXISTS idx_base_ticks_pool ON base_ticks(pool, at)")
        self.db.commit()

    def add(self, ticks: Iterable[dict[str, Any]]) -> int:
        rows = [tuple(t[c] for c in COLUMNS) for t in ticks]
        if rows:
            self.db.executemany(f"INSERT INTO base_ticks ({', '.join(COLUMNS)}) VALUES ({','.join('?' * len(COLUMNS))})", rows)
            self.db.commit()
        return len(rows)

    def prune(self, before: float) -> None:
        self.db.execute("DELETE FROM base_ticks WHERE at < ?", (before,))
        self.db.commit()


class Tracker:
    """The pools being followed: new ones join from discovery, and a pool leaves after `track_seconds` from its creation."""

    def __init__(self, track_seconds: float = 3600.0, max_pools: int = 90) -> None:
        self.track_seconds = track_seconds
        self.max_pools = max_pools
        self.pools: dict[str, float] = {}          # pool address -> created epoch
        self.tokens: dict[str, str] = {}           # pool address -> base token address
        self.discovery_ok = True                   # False after a discovery call failed (the next cycle retries it)

    def discover(self, ticks: Iterable[dict[str, Any]], now: float) -> int:
        added = 0
        for t in ticks:
            if t["pool"] not in self.pools and now - t["created"] <= self.track_seconds and t.get("token"):
                self.pools[t["pool"]] = t["created"]
                self.tokens[t["pool"]] = t["token"]
                added += 1
        self.expire(now)
        return added

    def expire(self, now: float) -> None:
        for pool in [p for p, created in self.pools.items() if now - created > self.track_seconds]:
            del self.pools[pool]
            self.tokens.pop(pool, None)
        if len(self.pools) > self.max_pools:               # keep the newest: the first minutes are what matters
            for pool in sorted(self.pools, key=self.pools.get)[: len(self.pools) - self.max_pools]:
                del self.pools[pool]
                self.tokens.pop(pool, None)

    def batches(self) -> list[list[str]]:
        """Token addresses of the followed pools, newest first, MAX_MULTI per call (DexScreener takes tokens)."""
        pools = sorted(self.pools, key=self.pools.get, reverse=True)
        tokens: list[str] = []
        for pool in pools:
            if self.tokens.get(pool) and self.tokens[pool] not in tokens:
                tokens.append(self.tokens[pool])
        return [tokens[i:i + MAX_MULTI] for i in range(0, len(tokens), MAX_MULTI)]


def http_get(url: str, *, timeout: float = 15.0) -> Any:
    import certifi

    request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "launch-guard-base-pools"})
    with urllib.request.urlopen(request, timeout=timeout, context=ssl.create_default_context(cafile=certifi.where())) as response:
        return json.loads(response.read().decode("utf-8"))


def poll_once(store: BaseStore, tracker: Tracker, get: Callable[[str], Any], now: float, *, discover: bool) -> int:
    """One cycle: discover new pools (optional), then read every tracked pool. Returns the ticks written."""
    written = 0
    if discover:
        try:
            rows = get(f"{API}/networks/{NETWORK}/new_pools?page=1").get("data") or []
            ticks = [t for t in (parse_pool(r, now) for r in rows) if t]
            tracker.discover(ticks, now)
            written += store.add(ticks)
            tracker.discovery_ok = True
        except urllib.error.HTTPError as exc:      # GeckoTerminal's shared limit: still poll the pools already followed
            tracker.discovery_ok = False
            LOGGER.warning("base pools: discovery HTTP %s, polling the %d followed pools anyway", exc.code, len(tracker.pools))
            tracker.expire(now)
    else:
        tracker.expire(now)
    for batch in tracker.batches():
        pairs = get(DEXSCREENER + ",".join(batch))
        ticks = [t for t in (parse_dex_pair(p, now) for p in pairs if isinstance(p, dict)) if t and t["pool"] in tracker.pools]
        written += store.add(ticks)
    return written


def main(argv: list[str] | None = None) -> None:
    from .eval_cli import _load_dotenv

    _load_dotenv()
    parser = argparse.ArgumentParser(prog="launch-guard-base-pools", description="record new Base pools (research only)")
    parser.add_argument("--db", default=os.getenv("BASE_POOLS_DB", DEFAULT_DB))
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    poll = max(_env_float("BASE_POOLS_POLL_SECONDS", 30.0), 15.0)
    track = _env_float("BASE_POOLS_TRACK_MINUTES", 60.0) * 60
    keep = _env_float("BASE_POOLS_KEEP_DAYS", 0.0) * 86400     # 0 (default): keep everything; records are not deleted
    store, tracker = BaseStore(args.db), Tracker(track_seconds=track)
    LOGGER.warning("base pools (research only): %s, new pools followed for %g min, polled every %gs", args.db, track / 60, poll)
    backoff, last_discover, last_prune = 0.0, 0.0, 0.0
    while True:
        now = time.time()
        try:
            due = now - last_discover >= 60
            written = poll_once(store, tracker, http_get, now, discover=due)
            if due and tracker.discovery_ok:
                last_discover = now
            if keep > 0 and now - last_prune >= 3600:
                last_prune = now
                store.prune(now - keep)
            backoff = 0.0
            LOGGER.info("base pools: %d tracked, %d ticks written", len(tracker.pools), written)
        except urllib.error.HTTPError as exc:
            backoff = min(max(backoff * 2, 30.0), 300.0)
            LOGGER.warning("base pools: HTTP %s, next try in %gs", exc.code, backoff)
        except (OSError, ValueError, sqlite3.Error) as exc:
            LOGGER.warning("base pools cycle skipped: %s", exc)
        if args.once:
            return
        time.sleep(max(poll, backoff))


if __name__ == "__main__":
    main()
