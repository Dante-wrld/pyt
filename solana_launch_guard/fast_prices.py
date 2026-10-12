"""Fast price recorder for fresh tokens (research data, paper only).

The board's price history (launch_guard.db board_samples) is sampled about
every 33 seconds, and that is DEX Screener's own refresh rate: polling its API
every 2.5 s on a token trading thousands of times in 5 minutes changed the
price once in 70 s (every 30.6 s). That is too coarse to tell whether a
pullback or a stop could really be traded - a replay that bought a 10% pullback
at the sample that crossed -10% showed +2.8% per trade, which fell to -0.07%
with one sample of entry delay. Jupiter's free price API (lite-api.jup.ag
price/v3) updates every ~5.3 s on the same token, so this process records
that instead.

Each cycle it picks the fresh mints (under FAST_PRICES_MAX_AGE_MINUTES old, from
the recommendations snapshot, plus anything a paper book holds or closed a trade
on in the last FAST_PRICES_TRACK_TRADED_HOURS, default 6, so what a token does
after our exit is recorded too, and every token that graduated in the last
FAST_PRICES_TRACK_GRADUATED_MINUTES, default 30, board or not, and every token a tracked leader
bought in the last FAST_PRICES_TRACK_LEADER_MINUTES, default 60), prices them in
batched Jupiter requests and writes launch_guard_fast_prices.db:

  jup_prices(at, latency_ms, mint, price, block_id)

A row is written when the price changes or FAST_PRICES_HEARTBEAT_SECONDS have
passed since the last one for that mint. Rows older than FAST_PRICES_KEEP_DAYS
are pruned. It never trades, never touches the other databases, makes no
DEX Screener requests, and backs off (doubling the interval, up to a minute)
on a 429. (The first version used DEX Screener; its few rows stay in the old
fast_prices table.)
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
from datetime import datetime
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger("solana_launch_guard.fast_prices")

DEFAULT_DB_PATH = "launch_guard_fast_prices.db"
JUPITER_PRICE_URL = "https://lite-api.jup.ag/price/v3?ids="
JUPITER_KEYED_PRICE_URL = "https://api.jup.ag/price/v3?ids="
BATCH_SIZE = 50
MAX_BACKOFF_SECONDS = 20.0   # was 60: a minute of silence is too long while positions are open


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if math.isfinite(value) else default


def recently_traded_mints(
    paths: Iterable[str | Path], now: float, hours: float,
) -> list[str]:
    """Mints a paper book closed a trade on within the last `hours`, most recent
    first. Kept recording after the exit so a "what happened next" study (a
    swing or runner on a token that survived) has the price path for hours,
    not just the first hour of a token's life."""
    if hours <= 0:
        return []
    latest: dict[str, float] = {}
    for path in paths:
        try:
            payload = json.loads(Path(path).read_text())
        except (OSError, ValueError):
            continue
        agents = payload.get("agents") if isinstance(payload, dict) else None
        for account in (agents or {}).values():
            trades = account.get("completed_trades") if isinstance(account, dict) else None
            for trade in trades or []:
                try:
                    closed = datetime.fromisoformat(str(trade["closed_at"])).timestamp()
                    mint = trade["mint"]
                except (KeyError, ValueError, TypeError):
                    continue
                if isinstance(mint, str) and now - closed <= hours * 3600:
                    latest[mint] = max(latest.get(mint, 0.0), closed)
    return sorted(latest, key=lambda m: -latest[m])


def fresh_prices(
    path: str | Path, mints: Iterable[str], *, now: float | None = None,
    max_age_seconds: float | None = None,
) -> dict[str, float]:
    """USD prices the recorder fetched from Jupiter within the last `max_age_seconds`
    (SHARED_PRICE_MAX_AGE_SECONDS, default 8; 0 turns it off) - for the books to use before
    asking Jupiter themselves. Never raises: a missing file or table is an empty answer."""
    limit = _env_float("SHARED_PRICE_MAX_AGE_SECONDS", 8.0) if max_age_seconds is None else max_age_seconds
    wanted = [m for m in dict.fromkeys(mints) if m]
    if limit <= 0 or not wanted:
        return {}
    at = time.time() if now is None else now
    try:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        try:
            out: dict[str, float] = {}
            for i in range(0, len(wanted), 400):
                chunk = wanted[i:i + 400]
                marks = ",".join("?" * len(chunk))
                for mint, seen, price in connection.execute(
                        f"SELECT mint, at, price FROM jup_latest WHERE mint IN ({marks})", chunk):
                    if 0 <= at - float(seen) <= limit and float(price) > 0:
                        out[str(mint)] = float(price)
        finally:
            connection.close()
        return out
    except (sqlite3.Error, OSError, ValueError):
        return {}


def recent_graduated_mints(path: str | Path, now: float, minutes: float) -> list[str]:
    """Mints that migrated to a real pool in the last `minutes` (from the graduation
    log), newest first. They are recorded whether or not the scorer let them onto the
    board, so a rule that rejects tokens at graduation (creator buy above 5 SOL, a
    stale curve price) can be judged on the seconds-to-minutes path the books trade,
    not on the hour-scale outcome tracker. Tolerates a missing file and bad lines."""
    if minutes <= 0:
        return []
    try:
        with Path(path).open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - 400_000))
            lines = handle.read().decode("utf-8", errors="ignore").splitlines()
    except OSError:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for line in reversed(lines):
        try:
            row = json.loads(line)
            at, mint = float(row["at"]), row["mint"]
        except (ValueError, KeyError, TypeError):
            continue
        if now - at > minutes * 60:
            break
        if isinstance(mint, str) and mint and mint not in seen and at <= now + 60:
            seen.add(mint)
            found.append(mint)
    return found


def recent_leader_mints(path: str | Path, now: float, minutes: float) -> list[str]:
    """Mints a tracked leader bought in the last `minutes` (from the leader-entry log), newest
    first, so the thin-pool tokens copy-lowliq-v1 may copy - which never reach the board - get
    a seconds-scale price path to be judged on."""
    if minutes <= 0:
        return []
    try:
        with Path(path).open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - 200_000))
            lines = handle.read().decode("utf-8", errors="ignore").splitlines()
    except OSError:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for line in reversed(lines):
        try:
            row = json.loads(line)
            at = datetime.fromisoformat(str(row["at"])).timestamp()
            mint = row["mint"]
        except (ValueError, KeyError, TypeError):
            continue
        if now - at > minutes * 60:
            break
        if isinstance(mint, str) and mint and mint not in seen:
            seen.add(mint)
            found.append(mint)
    return found


def select_mints(
    snapshot: Mapping[str, Any], held: Iterable[str], now: float, *,
    max_age_minutes: float, cap: int, after: Iterable[str] = (),
) -> list[str]:
    """`held` first, then the board's ranked candidates, then tracked ones (only tokens
    younger than max_age_minutes; unknown age is skipped), then `after` while room is left.
    `after` is for nice-to-have history (tokens a book already sold, older graduations,
    leader buys): on 2026-10-08 grad-take's ~90 recently traded tokens sat ahead of
    everything else and filled the cap, so new graduations and fresh board tokens - the
    entry filters' data - were never priced."""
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
    for mint in after:
        add(mint)
    return chosen


def parse_rows(
    payload: Any, requested: Iterable[str], *, at: float, latency_ms: float,
) -> dict[str, tuple[Any, ...]]:
    """One (at, latency_ms, mint, price, block_id) row per requested mint that
    has a usable price; mints Jupiter does not price (yet) are left out."""
    if not isinstance(payload, dict):
        return {}
    rows: dict[str, tuple[Any, ...]] = {}
    for mint in requested:
        entry = payload.get(mint)
        if not isinstance(entry, dict):
            continue
        try:
            price = float(entry.get("usdPrice") or 0.0)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(price) or price <= 0:
            continue
        block = entry.get("blockId")
        rows[mint] = (at, latency_ms, mint, price,
                      int(block) if isinstance(block, (int, float)) else None)
    return rows


class FastPriceStore:
    def __init__(self, path: str | Path) -> None:
        self.db = sqlite3.connect(str(path), timeout=30)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS jup_prices (at REAL NOT NULL, "
            "latency_ms REAL, mint TEXT NOT NULL, price REAL NOT NULL, "
            "block_id INTEGER)")
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS idx_jup_prices_mint ON jup_prices(mint, at)")
        # The latest price Jupiter returned for each mint on ANY poll (jup_prices only gets a row when
        # the price changes or the heartbeat is due). The paper books read this instead of each polling
        # Jupiter themselves: ten processes polling the same free API every 5 s hit its rate limit
        # (429) and went blind for about two minutes while 46VUgtAK was rugged (2026-10-07).
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS jup_latest (mint TEXT PRIMARY KEY, at REAL NOT NULL, "
            "price REAL NOT NULL)")
        self.db.commit()
        self._last: dict[str, tuple[float, float]] = {}

    def due(self, row: Sequence[Any], heartbeat_seconds: float) -> bool:
        at, mint, price = float(row[0]), str(row[2]), float(row[3])
        last = self._last.get(mint)
        return last is None or price != last[1] or at - last[0] >= heartbeat_seconds

    def add(self, rows: Iterable[Sequence[Any]], heartbeat_seconds: float) -> int:
        rows = list(rows)
        if rows:
            self.db.executemany(
                "INSERT OR REPLACE INTO jup_latest VALUES (?,?,?)",
                [(str(r[2]), float(r[0]), float(r[3])) for r in rows])
            self.db.commit()
        fresh = [r for r in rows if self.due(r, heartbeat_seconds)]
        if fresh:
            self.db.executemany("INSERT INTO jup_prices VALUES (?,?,?,?,?)", fresh)
            self.db.commit()
            for r in fresh:
                self._last[str(r[2])] = (float(r[0]), float(r[3]))
        return len(fresh)

    def prune(self, older_than: float) -> int:
        cursor = self.db.execute("DELETE FROM jup_prices WHERE at < ?", (older_than,))
        self.db.commit()
        return cursor.rowcount

    def close(self) -> None:
        self.db.close()


class BatchFetcher:
    """One Jupiter price request per call. With `use_key` (the recorder only, FAST_PRICES_USE_KEY=1) it uses the
    keyed endpoint and the JUPITER_API_KEY from the environment (10 requests per 10 s on the free plan), which
    keeps the shared price cache fresh while the keyless lite endpoint is rate limited for everyone."""

    def __init__(self, timeout_seconds: float = 15.0, use_key: bool = False) -> None:
        import certifi

        self._ssl = ssl.create_default_context(cafile=certifi.where())
        self._timeout = timeout_seconds
        self._key = os.getenv("JUPITER_API_KEY", "") if use_key else ""

    def fetch(self, mints: Sequence[str]) -> Any:
        headers = {"Accept": "application/json", "User-Agent": "launch-guard-fast"}
        if self._key:
            headers["x-api-key"] = self._key
        request = urllib.request.Request(
            (JUPITER_KEYED_PRICE_URL if self._key else JUPITER_PRICE_URL) + ",".join(mints), headers=headers)
        with urllib.request.urlopen(
            request, timeout=self._timeout, context=self._ssl
        ) as response:
            return json.loads(response.read().decode("utf-8"))


def next_interval(current: float, base: float, *, rate_limited: bool) -> float:
    """Double on a 429 (capped), return to the base interval on success."""
    return min(max(current, base) * 2, MAX_BACKOFF_SECONDS) if rate_limited else base


def run_cycle(
    store: FastPriceStore, fetcher: Any, mints: Sequence[str], *,
    heartbeat_seconds: float, clock: Any = time.time,
) -> int:
    """Price `mints` in batches and store the rows; raises HTTPError on a 429."""
    stored = 0
    for start in range(0, len(mints), BATCH_SIZE):
        batch = list(mints[start:start + BATCH_SIZE])
        began = clock()
        payload = fetcher.fetch(batch)
        done = clock()
        rows = parse_rows(payload, batch, at=done, latency_ms=(done - began) * 1000)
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
    # 100 = two 50-id Jupiter requests per cycle, the same as 60 took.
    cap = int(_env_float("FAST_PRICES_MAX_MINTS", 100))
    heartbeat = _env_float("FAST_PRICES_HEARTBEAT_SECONDS", 30.0)
    keep_seconds = _env_float("FAST_PRICES_KEEP_DAYS", 7.0) * 86400
    track_hours = _env_float("FAST_PRICES_TRACK_TRADED_HOURS", 6.0)
    grad_minutes = _env_float("FAST_PRICES_TRACK_GRADUATED_MINUTES", 30.0)
    grad_path = os.getenv("GRADUATION_LOG_PATH", "launch_guard_graduations.jsonl")
    leader_minutes = _env_float("FAST_PRICES_TRACK_LEADER_MINUTES", 60.0)
    leader_path = os.getenv("LEADER_ENTRY_LOG_PATH", "launch_guard_leader_entries.jsonl")
    snapshot_path = os.getenv(
        "RECOMMENDATION_SNAPSHOT_PATH", "launch_guard_recommendations.json")
    store = FastPriceStore(args.db)
    fetcher = BatchFetcher(use_key=_env_float("FAST_PRICES_USE_KEY", 0.0) > 0)
    interval, last_prune = base, 0.0
    LOGGER.warning("fast prices: %s every %gs, tokens under %g min old, up to %d",
                   args.db, base, max_age, cap)
    while True:
        rate_limited = False
        try:
            now = time.time()
            held = held_mints(book_paths())
            # Order is priority under the cap: open positions, then graduations of the last
            # FAST_PRICES_NEW_GRADUATED_MINUTES (grad-take buys 30 s after graduation and
            # logs the path before it), then the board (young/momentum entry filters), then
            # history: tokens already sold, older graduations, leader buys.
            graduated = recent_graduated_mints(grad_path, now, grad_minutes)
            new_cut = now - _env_float("FAST_PRICES_NEW_GRADUATED_MINUTES", 5.0) * 60
            fresh_grads = recent_graduated_mints(grad_path, now, (now - new_cut) / 60)
            kept = recently_traded_mints(book_paths(), now, track_hours)
            leaders = recent_leader_mints(leader_path, now, leader_minutes)
            mints = select_mints(
                _read_snapshot(snapshot_path), held + fresh_grads, now,
                max_age_minutes=max_age, cap=cap, after=graduated + kept + leaders)
            if mints:
                run_cycle(store, fetcher, mints, heartbeat_seconds=heartbeat)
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
