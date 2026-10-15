"""Where a paper entry was bought: on pump.fun's bonding curve, or graduated.

A pump.fun token trades on its bonding curve ("pumpfun" on DEX Screener) until
it graduates to a PumpSwap or Raydium pool, and the two behave differently
(the new pool, the selling that follows). DEX Screener's pair `dexId` says
which stage a token is in, but nothing stored it, and a pair's age is not always
the token's age: for some tokens it is when the pool was created. So each paper
entry now looks up the venue and writes a line to launch_guard_entry_context.jsonl
with the venue, the pair age and how long our launch feed had already seen the
token, to split results by stage after enough trades.

`VenueLookup` is also used to prefer graduated tokens when several are ready.
Lookups are cached for a minute, never raise, and a failed lookup is "unknown"
(ranked between graduated and still-on-the-curve), so an outage cannot block
an entry.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from .fast_prices import _env_float

LOGGER = logging.getLogger("solana_launch_guard.entry_context")

DEFAULT_CONTEXT_PATH = "launch_guard_entry_context.jsonl"
DEFAULT_EXIT_CONTEXT_PATH = "launch_guard_exit_context.jsonl"
DEFAULT_LEADER_ENTRY_PATH = "launch_guard_leader_entries.jsonl"
DEFAULT_FLOOR_SKIP_PATH = "launch_guard_floor_skips.jsonl"
DEXSCREENER_BATCH_URL = "https://api.dexscreener.com/tokens/v1/solana/"
CURVE_VENUES = frozenset({"pumpfun"})


def is_graduated(venue: str | None) -> bool | None:
    """True once the token trades on a pool, False on the bonding curve,
    None when the venue is unknown."""
    if not venue:
        return None
    return venue.lower() not in CURVE_VENUES


def venue_rank(venue: str | None) -> int:
    """2 graduated, 1 unknown, 0 still on the bonding curve."""
    graduated = is_graduated(venue)
    return 1 if graduated is None else (2 if graduated else 0)


def pick_preferring_graduated(
    ready: list[tuple[dict[str, Any], str | None]],
    venues: dict[str, str | None],
) -> tuple[dict[str, Any], str | None]:
    """Highest-ranked venue first, then the highest signal score."""
    return max(ready, key=lambda item: (
        venue_rank(venues.get(str(item[0].get("mint")))),
        float(item[0].get("signal_score") or 0)))


class VenueLookup:
    """dexId of a mint's deepest DEX Screener pair, cached for a minute."""

    def __init__(self, fetcher: Callable[[str], Any] | None = None,
                 ttl_seconds: float = 60.0) -> None:
        self._fetch = fetcher or self._http_fetch
        self._ttl = ttl_seconds
        self._cache: dict[str, tuple[float, str | None]] = {}

    @staticmethod
    def _http_fetch(mint: str) -> Any:
        import ssl
        import urllib.request

        import certifi

        request = urllib.request.Request(
            DEXSCREENER_BATCH_URL + mint,
            headers={"Accept": "application/json", "User-Agent": "launch-guard-venue"})
        context = ssl.create_default_context(cafile=certifi.where())
        with urllib.request.urlopen(request, timeout=8, context=context) as response:
            return json.loads(response.read().decode("utf-8"))

    @staticmethod
    def venue_from(payload: Any, mint: str) -> str | None:
        best, best_liquidity = None, -1.0
        for pair in payload if isinstance(payload, list) else []:
            if not isinstance(pair, dict) or pair.get("chainId") != "solana":
                continue
            if (pair.get("baseToken") or {}).get("address") != mint:
                continue
            try:
                liquidity = float((pair.get("liquidity") or {}).get("usd") or 0.0)
            except (TypeError, ValueError):
                liquidity = 0.0
            if liquidity > best_liquidity and pair.get("dexId"):
                best, best_liquidity = str(pair["dexId"]), liquidity
        return best

    async def __call__(self, mint: str) -> str | None:
        now = time.time()
        cached = self._cache.get(mint)
        if cached is not None and now - cached[0] < self._ttl:
            return cached[1]
        try:
            payload = await asyncio.to_thread(self._fetch, mint)
            venue = self.venue_from(payload, mint)
        except Exception as exc:  # noqa: BLE001 - unknown venue, never a blocker
            LOGGER.warning("venue lookup failed for %s: %s", mint[:8], exc)
            venue = None
        self._cache[mint] = (now, venue)
        return venue


def first_seen_minutes(db_path: str | Path, mint: str, now: float) -> float | None:
    """Minutes since our launch feed first logged a decision for this mint."""
    try:
        connection = sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro",
                                     uri=True, timeout=5)
        try:
            row = connection.execute(
                "SELECT MIN(decided_at) FROM decisions WHERE mint = ?", (mint,)
            ).fetchone()
        finally:
            connection.close()
        if not row or not row[0]:
            return None
        return (now - datetime.fromisoformat(row[0]).timestamp()) / 60
    except (sqlite3.Error, OSError, ValueError):
        return None


def _read_only(path: str | Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True,
                           timeout=5)


POLL_FRESH_SECONDS = 15.0


def polled_grid(connection: sqlite3.Connection, mint: str, now: float, window_seconds: float,
                step: float = 5.0) -> list[float] | None:
    """The token's price on a `step`-second grid over the last `window_seconds`, for a token the recorder is
    polling right now. jup_prices only stores a row when the price changes (or every 30 s), so a calm token has a
    few rows and no row means 'unchanged', not 'unknown': each grid point carries the last stored price forward,
    and after the newest row the price is jup_latest's (it is updated on every poll). None when the recorder is not
    polling the token (no jup_latest row within POLL_FRESH_SECONDS), when there is no stored price for the start of the
    window, or when the table is missing: those stay unreadable."""
    try:
        latest = connection.execute("SELECT at, price FROM jup_latest WHERE mint = ?", (mint,)).fetchone()
        if not latest or now - latest[0] > POLL_FRESH_SECONDS or latest[1] <= 0:
            return None
        start = now - window_seconds
        before = connection.execute(
            "SELECT at, price FROM jup_prices WHERE mint = ? AND at <= ? ORDER BY at DESC LIMIT 1",
            (mint, start)).fetchone()
        rows = connection.execute(
            "SELECT at, price FROM jup_prices WHERE mint = ? AND at > ? AND at <= ? ORDER BY at",
            (mint, start, now + 1)).fetchall()
    except sqlite3.Error:
        return None
    if before is None or start - before[0] > 120 or before[1] <= 0:
        return None
    series = [before, *rows]
    grid: list[float] = []
    index = 0
    for k in range(int(window_seconds // step) + 1):
        t = start + step * k
        while index + 1 < len(series) and series[index + 1][0] <= t:
            index += 1
        grid.append(series[index][1])
    if series[-1][0] < now - 1:      # nothing changed since the newest stored row
        grid[-1] = float(latest[1])
    return grid if all(price > 0 for price in grid) else None


def change_over_last_minute(
    fast_db_path: str | Path, mint: str, now: float, *, seconds: float = 60.0,
) -> float | None:
    """% price change over the `seconds` before `now`, from the fast Jupiter
    recorder (launch_guard_fast_prices.db). Needs a reading within 20 s of now
    and one from at most 2 minutes before the start of the window; None
    otherwise (the recorder not running, or the token not being recorded yet)."""
    try:
        connection = _read_only(fast_db_path)
        try:
            latest = connection.execute(
                "SELECT at, price FROM jup_prices WHERE mint = ? AND at <= ? "
                "ORDER BY at DESC LIMIT 1", (mint, now + 2)).fetchone()
            if latest and now - latest[0] > 20:       # a calm token stores a row only every 30 s: use the last poll
                polled = connection.execute("SELECT at, price FROM jup_latest WHERE mint = ?", (mint,)).fetchone()
                if polled and now - polled[0] <= POLL_FRESH_SECONDS and polled[1] > 0:
                    latest = polled
            then = connection.execute(
                "SELECT at, price FROM jup_prices WHERE mint = ? AND at <= ? "
                "ORDER BY at DESC LIMIT 1", (mint, now - seconds)).fetchone()
        finally:
            connection.close()
        if not latest or not then or latest[1] <= 0 or then[1] <= 0:
            return None
        if now - latest[0] > 20 or (now - seconds) - then[0] > 120:
            return None
        return (latest[1] / then[1] - 1) * 100
    except (sqlite3.Error, OSError):
        return None


def recent_volatility(
    fast_db_path: str | Path, mint: str, now: float, *, window_seconds: float = 40.0,
    steps: int = 6,
) -> float | None:
    """Standard deviation (in %) of the last `steps` price-to-price moves in the
    `window_seconds` before `now`, from the fast Jupiter recorder, or None when
    the recorder has under 5 readings in that window (it only stores a reading
    when the price changes, so a token with no readings is flat - unknown here
    never blocks). Across 35,692 five-second steps of young tokens the next
    step was a 15%+ crash 0.8% of the time at under 1% volatility and 8.9% at
    over 10%."""
    try:
        connection = _read_only(fast_db_path)
        try:
            grid = polled_grid(connection, mint, now, window_seconds)
            rows = connection.execute(
                "SELECT at, price FROM jup_prices WHERE mint = ? AND at BETWEEN ? AND ? "
                "ORDER BY at", (mint, now - window_seconds, now + 1)).fetchall()
        finally:
            connection.close()
    except (sqlite3.Error, OSError):
        return None
    if grid is not None:
        window = grid[-(steps + 1):]
        moves = [(window[i] / window[i - 1] - 1) * 100 for i in range(1, len(window))]
        mean = sum(moves) / len(moves)
        return (sum((m - mean) ** 2 for m in moves) / len(moves)) ** 0.5
    rows = rows[-(steps + 1):]
    if len(rows) < 5 or any(price <= 0 for _, price in rows):
        return None
    moves = [(rows[i][1] / rows[i - 1][1] - 1) * 100 for i in range(1, len(rows))]
    mean = sum(moves) / len(moves)
    return (sum((m - mean) ** 2 for m in moves) / len(moves)) ** 0.5


def entry_premium(
    fast_db_path: str | Path, mint: str, price: float, now: float, *,
    window_seconds: float = 40.0,
) -> float | None:
    """% by which `price` sits above the median of the token's prior readings in
    the last `window_seconds` (the newest reading is left out, as in the study),
    or None with under 5 readings. Of 116 MOMENTUM BUY entries (both books) the
    57 bought at or below that median averaged -0.6% (-$3.47 in total) and the 59
    bought above it lost $49: buying a one-tick spike."""
    try:
        connection = _read_only(fast_db_path)
        try:
            grid = polled_grid(connection, mint, now, window_seconds)
            rows = connection.execute(
                "SELECT at, price FROM jup_prices WHERE mint = ? AND at BETWEEN ? AND ? "
                "ORDER BY at", (mint, now - window_seconds, now + 1)).fetchall()
        finally:
            connection.close()
    except (sqlite3.Error, OSError):
        return None
    if grid is not None and price > 0:
        rows = [(0.0, p) for p in grid]
    if len(rows) < 5 or price <= 0:
        return None
    prior = sorted(p for _, p in rows[:-1] if p > 0)
    if not prior:
        return None
    mid = len(prior) // 2
    median = prior[mid] if len(prior) % 2 else (prior[mid - 1] + prior[mid]) / 2
    return (price / median - 1) * 100


def latest_volume_m5(db_path: str | Path, mint: str, now: float) -> float | None:
    """The board's latest 5-minute volume for this mint (board_samples), if it
    was sampled within the last 2 minutes."""
    try:
        connection = _read_only(db_path)
        try:
            row = connection.execute(
                "SELECT at, volume_m5_usd FROM board_samples WHERE mint = ? "
                "AND at <= ? ORDER BY at DESC LIMIT 1", (mint, now + 5)).fetchone()
        finally:
            connection.close()
        if not row or now - row[0] > 120:
            return None
        return float(row[1])
    except (sqlite3.Error, OSError, TypeError, ValueError):
        return None


JUPITER_FLOW_URL = "https://lite-api.jup.ag/tokens/v2/search?query="


def jupiter_flow_fields(mint: str, *, fetch: Callable[[str], Any] | None = None) -> dict[str, Any]:
    """Who was trading the token in the last 5 minutes, from Jupiter's token API (one call per logged entry):
    traders, buys, sells, net buyers, buy volume, the buy share of trades, holders and Jupiter's liquidity. Research
    columns for the young and swing books, which gate on price and liquidity only. Empty when the API fails; never
    raises."""
    def default_fetch(url: str) -> Any:
        import ssl
        import urllib.request

        import certifi

        request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "launch-guard-flow"})
        # 4 s, not 8: this runs inside the young books' loop right after a buy, before the next exit check
        with urllib.request.urlopen(request, timeout=4, context=ssl.create_default_context(
                cafile=certifi.where())) as response:
            return json.loads(response.read().decode("utf-8"))

    try:
        rows = (fetch or default_fetch)(JUPITER_FLOW_URL + mint)
        token = next((t for t in rows or [] if isinstance(t, dict) and t.get("id") == mint), None)
    except Exception as exc:  # noqa: BLE001 - research data only; the entry stands
        LOGGER.info("flow fields for %s failed: %s", str(mint)[:8], exc)
        return {}
    if token is None:
        return {}
    m5 = token.get("stats5m") or {}
    buys, sells = m5.get("numBuys"), m5.get("numSells")
    share = None
    if isinstance(buys, (int, float)) and isinstance(sells, (int, float)) and buys + sells > 0:
        share = round(buys / (buys + sells), 3)
    volume = m5.get("buyVolume")
    return {
        "flow_traders_5m": m5.get("numTraders"), "flow_buys_5m": buys, "flow_sells_5m": sells,
        "flow_net_buyers_5m": m5.get("numNetBuyers"),
        "flow_buy_volume_5m": round(float(volume)) if isinstance(volume, (int, float)) else None,
        "flow_buy_share": share, "flow_holders": token.get("holderCount"),
        "flow_jup_liquidity_usd": round(float(token["liquidity"])) if isinstance(token.get("liquidity"), (int, float)) else None,
    }


def record_entry(
    path: str | Path, agent_id: str, entry: dict[str, Any], *,
    db_path: str | Path = "launch_guard.db",
    fast_db_path: str | Path = "launch_guard_fast_prices.db",
    now: float | None = None,
    flow_fn: Callable[[str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Append one line describing this entry and return it. `flow_fn(mint)` (jupiter_flow_fields) adds the
    last 5 minutes' trading columns."""
    at = time.time() if now is None else now
    created = entry.get("pair_created_at_ms")
    pair_age = ((at * 1000 - float(created)) / 60_000
                if isinstance(created, (int, float)) and created > 0 else None)
    venue = entry.get("venue")
    line = {
        "at": datetime.fromtimestamp(at).astimezone().isoformat(timespec="seconds"),
        "agent": agent_id, "mint": entry.get("mint"), "symbol": entry.get("symbol"),
        "decision": entry.get("decision"), "price": entry.get("price"),
        "board_price": entry.get("board_price"), "venue": venue,
        "graduated": is_graduated(venue),
        "pair_age_min": None if pair_age is None else round(pair_age, 1),
        "first_seen_min": (lambda v: None if v is None else round(v, 1))(
            first_seen_minutes(db_path, str(entry.get("mint")), at)),
        # The two entry features the dead trades shared (price rising into the
        # entry, and heavy volume); logged to watch before filtering on them.
        "chg_60s_pct": (lambda v: None if v is None else round(v, 1))(
            change_over_last_minute(fast_db_path, str(entry.get("mint")), at)),
        "volume_m5_usd": (lambda v: None if v is None else round(v))(
            latest_volume_m5(db_path, str(entry.get("mint")), at)),
        "vol_30s_pct": (lambda v: None if v is None else round(v, 1))(
            recent_volatility(fast_db_path, str(entry.get("mint")), at)),
        "entry_premium_pct": (lambda v: None if v is None else round(v, 1))(
            entry_premium(fast_db_path, str(entry.get("mint")),
                          float(entry.get("price") or 0), at)),
    }
    if flow_fn is not None:
        line.update(flow_fn(str(entry.get("mint"))) or {})
    try:
        with Path(path).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(line) + "\n")
    except OSError as exc:
        LOGGER.warning("entry context not written: %s", exc)
    return line


def context_path() -> str:
    import os

    return os.getenv("ENTRY_CONTEXT_PATH", DEFAULT_CONTEXT_PATH)


def leader_entry_path() -> str:
    import os

    return os.getenv("LEADER_ENTRY_LOG_PATH", DEFAULT_LEADER_ENTRY_PATH)


def record_leader_entry(
    path: str | Path, leader: str, trade: Any, quote: Any, *,
    spent_usd: float = 0.0, value_usd: float = 0.0, now: float | None = None,
) -> dict[str, Any]:
    """Append one line describing the market a leader bought into, from the quote
    the copy monitor already fetched for that trade (no extra API call): pair age,
    liquidity, market cap, the 5-minute price move, volume and trade counts, the
    leader's size and its fill price against the quote. `value_usd` is the buy's size
    however it is known (the USDC spent, else the tokens at the quote's price), so
    leaders who do not pay in USDC still get a size. Never raises."""
    at = time.time() if now is None else now
    created = getattr(quote, "pair_created_at_ms", None) if quote else None
    tokens = float(getattr(trade, "token_delta", 0) or 0)
    fill = spent_usd / tokens if spent_usd > 0 and tokens > 0 else None
    price = getattr(quote, "price_usd", None) if quote else None

    def rounded(value: Any, digits: int = 1) -> Any:
        return None if value is None else round(float(value), digits)

    line = {
        "at": datetime.fromtimestamp(at).astimezone().isoformat(timespec="seconds"),
        "leader": leader, "mint": getattr(trade, "mint", None),
        "symbol": getattr(quote, "symbol", None) if quote else None,
        "spent_usd": rounded(spent_usd, 2) if spent_usd else None,
        "value_usd": rounded(value_usd, 2) if value_usd else None,
        "fill_price_usd": fill, "quote_price_usd": price,
        "fill_vs_quote_pct": (rounded((fill / price - 1) * 100) if fill and price else None),
        "pair_age_min": (rounded((at * 1000 - float(created)) / 60_000)
                         if isinstance(created, (int, float)) and created > 0 else None),
        "liquidity_usd": rounded(getattr(quote, "liquidity_usd", None), 0) if quote else None,
        "market_cap_usd": rounded(getattr(quote, "market_cap_usd", None), 0) if quote else None,
        "change_m5_pct": rounded(getattr(quote, "price_change_m5_pct", None)) if quote else None,
        "volume_m5_usd": rounded(getattr(quote, "volume_m5_usd", None), 0) if quote else None,
        "volume_h1_usd": rounded(getattr(quote, "volume_h1_usd", None), 0) if quote else None,
        "volume_h24_usd": rounded(getattr(quote, "volume_h24_usd", None), 0) if quote else None,
        "buys_m5": getattr(quote, "buys_m5", None) if quote else None,
        "sells_m5": getattr(quote, "sells_m5", None) if quote else None,
        "buys_h1": getattr(quote, "buys_h1", None) if quote else None,
        "sells_h1": getattr(quote, "sells_h1", None) if quote else None,
    }
    try:
        with Path(path).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(line) + "\n")
    except OSError as exc:
        LOGGER.warning("leader entry not written: %s", exc)
    return line


class FloorSkipLog:
    """Writes one line for each entry a pool-size floor blocked (at most one per token per
    `cooldown_seconds`), so what those skipped trades WOULD have done can be replayed later from
    the price recorder, which follows every board token for a few hours."""

    def __init__(self, agent_id: str, path: str | Path | None = None, cooldown_seconds: float = 900.0) -> None:
        import os

        self.agent_id = agent_id
        self.path = Path(path or os.getenv("FLOOR_SKIP_LOG_PATH", DEFAULT_FLOOR_SKIP_PATH))
        self.cooldown = cooldown_seconds
        self._last: dict[str, float] = {}

    def __call__(self, candidate: dict[str, Any], floor: float, *, now: float | None = None) -> None:
        at = time.time() if now is None else now
        mint = str(candidate.get("mint"))
        if at - self._last.get(mint, -1e18) < self.cooldown:
            return
        self._last[mint] = at
        line = {"at": datetime.fromtimestamp(at).astimezone().isoformat(timespec="seconds"), "ts": round(at, 1),
                "agent": self.agent_id, "mint": mint, "symbol": candidate.get("symbol"),
                "decision": candidate.get("decision"), "price": candidate.get("price"),
                "liquidity_usd": candidate.get("liquidity_usd"), "floor_usd": floor,
                "pair_created_at_ms": candidate.get("pair_created_at_ms")}
        try:
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(line) + "\n")
        except OSError as exc:
            LOGGER.warning("floor skip not written: %s", exc)


def exit_context_path() -> str:
    import os

    return os.getenv("EXIT_CONTEXT_PATH", DEFAULT_EXIT_CONTEXT_PATH)


def _board_row_near(connection: sqlite3.Connection, mint: str, at: float,
                    window: float) -> tuple[Any, ...] | None:
    return connection.execute(
        "SELECT at, liquidity_usd, volume_m5_usd, buys_m5, sells_m5 FROM board_samples "
        "WHERE mint = ? AND at BETWEEN ? AND ? ORDER BY ABS(at - ?) LIMIT 1",
        (mint, at - window, at + window, at)).fetchone()


def record_exit(
    path: str | Path, agent_id: str, review: dict[str, Any], *,
    db_path: str | Path = "launch_guard.db",
    fast_db_path: str | Path = "launch_guard_fast_prices.db",
) -> dict[str, Any] | None:
    """Append one line describing a closed paper position: why it exited, the
    pool's liquidity and trading at entry and at exit, the best gain it reached
    and its 5-second price path as % from the entry price, to tell a liquidity
    pull from a big seller from a slow bleed. Never raises; None when the review
    has no fill."""
    fill = review.get("fill")
    if not isinstance(fill, dict):
        return None
    mint = str(review.get("mint") or fill.get("mint"))
    try:
        opened = datetime.fromisoformat(str(fill["opened_at"])).timestamp()
        closed = datetime.fromisoformat(str(fill["closed_at"])).timestamp()
    except (KeyError, ValueError, TypeError):
        return None
    entry_price = float(fill.get("entry_price") or 0)
    track: list[list[float]] = []
    entry_row = exit_row = None
    try:
        connection = _read_only(fast_db_path)
        try:
            for at, price in connection.execute(
                    "SELECT at, price FROM jup_prices WHERE mint = ? AND at BETWEEN ? "
                    "AND ? ORDER BY at", (mint, opened - 5, closed + 5)):
                if entry_price > 0:
                    track.append([round(at - opened, 1),
                                 round((float(price) / entry_price - 1) * 100, 1)])
        finally:
            connection.close()
    except (sqlite3.Error, OSError, TypeError, ValueError):
        pass
    try:
        connection = _read_only(db_path)
        try:
            entry_row = _board_row_near(connection, mint, opened, 90)
            exit_row = _board_row_near(connection, mint, closed, 90)
        finally:
            connection.close()
    except (sqlite3.Error, OSError):
        pass
    # A book that knows its pool at entry (grad-take: tokens off the board) passes it.
    entry_liquidity = review.get("entry_liquidity_usd") or (entry_row[1] if entry_row else None)
    exit_liquidity = review.get("liquidity_usd") or (exit_row[1] if exit_row else None)
    peak = review.get("post_entry_peak")
    reasons = review.get("reasons") or []
    line = {
        "at": datetime.fromtimestamp(closed).astimezone().isoformat(timespec="seconds"),
        "agent": agent_id, "mint": mint, "state": review.get("state"),
        "reason": str(reasons[-1])[:200] if reasons else None,
        "return_pct": round(float(fill.get("return_pct") or 0), 2),
        "hold_s": round(float(fill.get("holding_seconds") or 0)),
        "peak_gain_pct": (round((float(peak) / entry_price - 1) * 100, 1)
                          if peak and entry_price > 0 else None),
        "liquidity_entry_usd": None if entry_liquidity is None else round(entry_liquidity),
        "liquidity_exit_usd": None if not exit_liquidity else round(float(exit_liquidity)),
        "liquidity_change_pct": (
            round((float(exit_liquidity) / float(entry_liquidity) - 1) * 100, 1)
            if entry_liquidity and exit_liquidity else None),
        "buys_m5_exit": exit_row[3] if exit_row else None,
        "sells_m5_exit": exit_row[4] if exit_row else None,
        "volume_m5_exit_usd": None if not exit_row else round(float(exit_row[2])),
        "path_5s": track[-40:],
    }
    try:
        with Path(path).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(line) + "\n")
    except OSError as exc:
        LOGGER.warning("exit context not written: %s", exc)
    return line


def lookups_enabled() -> bool:
    """ENTRY_VENUE_LOOKUP (default on): 0 turns the lookups and the graduated
    preference off."""
    return _env_float("ENTRY_VENUE_LOOKUP", 1.0) > 0
