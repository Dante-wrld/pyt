"""Older-token recorder (research data, paper only).

Every book so far trades tokens minutes old, where the pool's operator decides the outcome and
the rugs decide the P&L (2026-10-08: 1 in 7 graduates drained). Older tokens, hours to months
old with real liquidity, rug far less (momentum-take's big losses by age at entry: 7 of 93
under 12 min, 5 of 60 at 12-60 min, 1 of 36 at 1-6 h, 1 of 42 at 6-24 h) but move slowly, so
they need a different style of trade (hours, not minutes) and we have no price history on them
to test one. This process builds it.

Once a minute (OLDER_TOKENS_INTERVAL_SECONDS) it reads Jupiter's token lists (top traded 1 h
and 24 h, top trending 1 h, top organic score 1 h: 100 tokens each, one request each, the
price and the 5 minute / 1 hour / 24 hour stats come with every token) and writes every token
at least OLDER_TOKENS_MIN_AGE_HOURS (default 6) old with at least OLDER_TOKENS_MIN_LIQUIDITY_USD
(default 50,000) of liquidity to launch_guard_older_ticks.db:

  older_ticks(at, mint, symbol, price, mcap, liquidity, holders, organic, chg5m, chg1h, chg24h,
              vol5m, vol1h, vol24h, traders1h, src,
              buy_vol5m, sell_vol5m, buy_vol1h, sell_vol1h, buys5m, sells5m, buyers_net5m,
              organic_buyers5m, traders5m, holder_chg5m, liq_chg5m, top_holders_pct,
              mint_auth_off, freeze_auth_off)

The second line is the buy and sell split, the unique and net buyers and the authority flags
added 2026-10-09 (the first 14 hours of rows have them NULL): the inputs an accumulation-then-
breakout test needs (buy-side dollar flow against sell-side, buyers broadening, liquidity and
holder changes, and whether the mint or freeze authority is still live).

so a day or two of minute-resolution history across the actively traded older tokens can be
replayed for swing, momentum and mean-reversion entries before any book is built. It never
trades and never touches the other databases.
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
from calendar import timegm
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from .momentum_take_shadow import _env_float

LOGGER = logging.getLogger("solana_launch_guard.older_tokens")

DEFAULT_DB = "launch_guard_older_ticks.db"
LIST_URL = "https://lite-api.jup.ag/tokens/v2/{path}?limit=100"
LISTS = ("toptraded/1h", "toptraded/24h", "toptrending/1h", "toporganicscore/1h")
# SOL itself is kept: it is the most established token there is. Dollar stablecoins that
# the peg filter might miss (USDC, USDT quote exactly $1) are named here.
STABLES = {
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",   # USDC
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",   # USDT
}


BASE_COLUMNS = ("at", "mint", "symbol", "price", "mcap", "liquidity", "holders", "organic", "chg5m", "chg1h",
                "chg24h", "vol5m", "vol1h", "vol24h", "traders1h", "src")
FLOW_COLUMNS = (("buy_vol5m", "REAL"), ("sell_vol5m", "REAL"), ("buy_vol1h", "REAL"), ("sell_vol1h", "REAL"),
                ("buys5m", "INTEGER"), ("sells5m", "INTEGER"), ("buyers_net5m", "INTEGER"),
                ("organic_buyers5m", "INTEGER"), ("traders5m", "INTEGER"), ("holder_chg5m", "REAL"),
                ("liq_chg5m", "REAL"), ("top_holders_pct", "REAL"), ("mint_auth_off", "INTEGER"),
                ("freeze_auth_off", "INTEGER"))
ALL_COLUMNS = BASE_COLUMNS + tuple(name for name, _ in FLOW_COLUMNS)


class TickStore:
    def __init__(self, path: str | Path) -> None:
        self.db = sqlite3.connect(str(path), timeout=10)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS older_ticks (at REAL NOT NULL, mint TEXT NOT NULL, symbol TEXT, "
            "price REAL, mcap REAL, liquidity REAL, holders INTEGER, organic REAL, chg5m REAL, "
            "chg1h REAL, chg24h REAL, vol5m REAL, vol1h REAL, vol24h REAL, traders1h INTEGER, src TEXT)")
        have = {row[1] for row in self.db.execute("PRAGMA table_info(older_ticks)")}
        for name, kind in FLOW_COLUMNS:                 # a database from before 2026-10-09 gains the new columns
            if name not in have:
                self.db.execute(f"ALTER TABLE older_ticks ADD COLUMN {name} {kind}")
        self.db.execute("CREATE INDEX IF NOT EXISTS idx_older_ticks_mint ON older_ticks(mint, at)")
        self.db.commit()

    def add(self, rows: Iterable[tuple[Any, ...]]) -> int:
        rows = list(rows)
        if rows:
            marks = ",".join("?" * len(ALL_COLUMNS))
            self.db.executemany(
                f"INSERT INTO older_ticks ({', '.join(ALL_COLUMNS)}) VALUES ({marks})", rows)
            self.db.commit()
        return len(rows)

    def prune(self, before: float) -> None:
        self.db.execute("DELETE FROM older_ticks WHERE at < ?", (before,))
        self.db.commit()

    def thin(self, before: float, *, after: float = 0.0, bucket: float = 300.0) -> int:
        """Keep only the last row of each token in each `bucket`-second slot between `after` and `before` (old rows are
        thinned to one per 5 minutes instead of deleted, so the history stays)."""
        lo, hi = math.floor(after / bucket) * bucket, math.floor(before / bucket) * bucket
        if hi <= lo:
            return 0
        cursor = self.db.execute(
            "DELETE FROM older_ticks WHERE at >= ? AND at < ? AND rowid NOT IN ("
            "SELECT MAX(rowid) FROM older_ticks WHERE at >= ? AND at < ? GROUP BY mint, CAST(at / ? AS INTEGER))",
            (lo, hi, lo, hi, bucket))
        self.db.commit()
        return cursor.rowcount


def created_epoch(token: dict[str, Any]) -> float | None:
    """When the token's first pool opened (UTC), from Jupiter's ISO timestamp."""
    text = (token.get("firstPool") or {}).get("createdAt") or token.get("createdAt")
    try:
        return float(timegm(time.strptime(str(text)[:19], "%Y-%m-%dT%H:%M:%S")))
    except (TypeError, ValueError):
        return None


def _volume(stats: dict[str, Any] | None) -> float | None:
    if not isinstance(stats, dict):
        return None
    try:
        return float(stats.get("buyVolume") or 0) + float(stats.get("sellVolume") or 0)
    except (TypeError, ValueError):
        return None


def tick_row(token: dict[str, Any], at: float, src: str) -> tuple[Any, ...]:
    s5, s1, s24 = token.get("stats5m"), token.get("stats1h"), token.get("stats24h")

    def change(stats: Any) -> float | None:
        try:
            return float(stats["priceChange"]) if isinstance(stats, dict) and stats.get("priceChange") is not None else None
        except (TypeError, ValueError):
            return None

    def stat(stats: Any, key: str) -> Any:
        return stats.get(key) if isinstance(stats, dict) else None

    audit = token.get("audit") if isinstance(token.get("audit"), dict) else {}

    def flag(value: Any) -> int | None:
        return None if value is None else int(bool(value))

    return (at, token.get("id"), token.get("symbol"), token.get("usdPrice"), token.get("mcap"),
            token.get("liquidity"), token.get("holderCount"), token.get("organicScore"),
            change(s5), change(s1), change(s24), _volume(s5), _volume(s1), _volume(s24),
            stat(s1, "numTraders"), src,
            stat(s5, "buyVolume"), stat(s5, "sellVolume"), stat(s1, "buyVolume"), stat(s1, "sellVolume"),
            stat(s5, "numBuys"), stat(s5, "numSells"), stat(s5, "numNetBuyers"),
            stat(s5, "numOrganicBuyers"), stat(s5, "numTraders"), stat(s5, "holderChange"),
            stat(s5, "liquidityChange"), audit.get("topHoldersPercentage"),
            flag(audit.get("mintAuthorityDisabled")), flag(audit.get("freezeAuthorityDisabled")))


def _pegged(token: dict[str, Any]) -> bool:
    """A dollar stablecoin (USDG, PYUSD, CASH ...): priced at about $1 and flat for a day. It
    never moves, so there is nothing to learn from it."""
    try:
        price = float(token.get("usdPrice") or 0)
        change = abs(float((token.get("stats24h") or {}).get("priceChange") or 0))
    except (TypeError, ValueError):
        return False
    return 0.97 <= price <= 1.03 and change < 1.0


def select_older(
    lists: dict[str, list[dict[str, Any]]], now: float, *, min_age_hours: float, min_liquidity: float,
) -> dict[str, tuple[dict[str, Any], str]]:
    """mint -> (token, the lists it appeared in) for tokens old enough, liquid enough and not a
    stablecoin (they do not move), first list wins the data, all names kept."""
    chosen: dict[str, tuple[dict[str, Any], str]] = {}
    for name, tokens in lists.items():
        for token in tokens or []:
            mint = token.get("id")
            created = created_epoch(token)
            price = token.get("usdPrice")
            if (not isinstance(mint, str) or mint in STABLES or created is None
                    or now - created < min_age_hours * 3600 or not price or float(price) <= 0
                    or float(token.get("liquidity") or 0) < min_liquidity or _pegged(token)):
                continue
            if mint in chosen:
                chosen[mint] = (chosen[mint][0], chosen[mint][1] + "," + name)
            else:
                chosen[mint] = (token, name)
    return chosen


def fetch_lists(fetch: Callable[[str], Any]) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for name in LISTS:
        try:
            data = fetch(LIST_URL.format(path=name))
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                raise
            LOGGER.info("older tokens: %s failed: HTTP %s", name, exc.code)
            continue
        except (OSError, ValueError) as exc:
            LOGGER.info("older tokens: %s failed: %s", name, exc)
            continue
        if isinstance(data, list):
            out[name] = [t for t in data if isinstance(t, dict)]
    return out


def main(argv: list[str] | None = None) -> None:
    import certifi

    from .eval_cli import _load_dotenv

    _load_dotenv()
    parser = argparse.ArgumentParser(prog="launch-guard-older-tokens",
                                     description="record older liquid tokens' prices and stats (research only)")
    parser.add_argument("--db", default=os.getenv("OLDER_TICKS_DB", DEFAULT_DB))
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    ctx = ssl.create_default_context(cafile=certifi.where())

    def fetch(url: str) -> Any:
        request = urllib.request.Request(url, headers={"Accept": "application/json",
                                                       "User-Agent": "launch-guard-older"})
        with urllib.request.urlopen(request, timeout=15, context=ctx) as response:
            return json.loads(response.read().decode("utf-8"))

    interval = max(_env_float("OLDER_TOKENS_INTERVAL_SECONDS", 60.0), 30.0)
    min_age = _env_float("OLDER_TOKENS_MIN_AGE_HOURS", 6.0)
    min_liquidity = _env_float("OLDER_TOKENS_MIN_LIQUIDITY_USD", 50_000.0)
    store = TickStore(args.db)
    keep = _env_float("OLDER_TOKENS_KEEP_DAYS", 14.0) * 86400
    LOGGER.warning("older tokens: %s every %gs, age >= %g h, liquidity >= $%g, lists %s",
                   args.db, interval, min_age, min_liquidity, ", ".join(LISTS))
    delay = interval
    last_prune = 0.0
    while True:
        try:
            now = time.time()
            if now - last_prune >= 3600:      # hourly, not only at startup (the recorder runs for days)
                # rows past the keep window are thinned to one per 5 minutes, not deleted
                store.thin(now - keep, after=0.0 if last_prune == 0.0 else now - keep - 3 * 3600)
                last_prune = now
            chosen = select_older(fetch_lists(fetch), now, min_age_hours=min_age, min_liquidity=min_liquidity)
            rows = [tick_row(token, now, src) for token, src in chosen.values()]
            LOGGER.info("older tokens: %d recorded", store.add(rows))
            delay = interval
        except urllib.error.HTTPError as exc:
            delay = min(delay * 2, 300.0)
            LOGGER.warning("older tokens: HTTP %s, next try in %gs", exc.code, delay)
        except (OSError, ValueError, sqlite3.Error) as exc:
            LOGGER.warning("older tokens cycle skipped: %s", exc)
        if args.once:
            return
        time.sleep(delay)


if __name__ == "__main__":
    main()
