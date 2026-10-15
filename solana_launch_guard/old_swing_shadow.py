"""old-swing-v1: a swing book for older tokens, held for days and sold after a profit (paper only).

Every other book trades tokens minutes old, where the pool's operator decides the outcome. This one
trades tokens at least 6 hours old with real liquidity (the older-token recorder's universe, up to
tokens more than a year old; solana_launch_guard/older_tokens.py), holds them for days and sells
once they are in profit and turn down. It is a shadow: $10 per entry, no cash or slot limit (like
grad-shadow-v1), every entry tagged with its signal and the token's age band, so a few days show
which signal and which age band is worth anything before any of it is a real book.

Everything is scaled to the token's own typical movement, because a token a year old moves 0.5% an
hour and one a week old 5%: u = the median absolute 1-hour change over its last 24 hours
(OLD_SWING_MIN_SCALE_PCT 0.3 .. OLD_SWING_MAX_SCALE_PCT 25).

Entries (one position per token, no re-entry within OLD_SWING_COOLDOWN_HOURS = 24 of an exit):
  breakout  the previous 120 minutes stayed inside a range of at most 3u, and the price breaks above
            the range's high by 1u (accumulation, then a confirmed break);
  dip       the price is at least 3u under the last 4 hours' high while the 24-hour change is not
            below -10% (a pullback inside a token that is not collapsing). OFF since 2026-10-15
            (OLD_SWING_ALLOW_DIP=1 turns it back on).
Both need: fresh data (under 3 minutes old), at least 120 minutes of history, the mint and freeze
authorities not live where known, and the top holders not above OLD_SWING_MAX_TOP_HOLDERS_PCT (70).

Exit (checked every cycle on the latest price):
  - before the first checkpoint: a disaster stop at OLD_SWING_STOP_PCT (30) below the entry;
  - checkpoints every max(OLD_SWING_MIN_STEP_PCT 5, OLD_SWING_STEP_MULT 6 x u) percent of the entry;
    once the peak reaches the first one the floor is the entry plus OLD_SWING_COST_BUFFER_PCT (1),
    so a trade that has shown a profit is never sold at a loss; from the second checkpoint the
    floor is the previous checkpoint (the v4 design). A price under the floor for
    OLD_SWING_CONFIRM_CYCLES (2) cycles in a row sells, or at once if it is 5u under it;
  - the pool losing OLD_SWING_LIQUIDITY_EXIT_PCT (50) of its entry liquidity sells;
  - a hold past OLD_SWING_MAX_HOLD_DAYS (30) sells whatever it is worth.

Each fill pays OLD_SWING_COST_PCT (default 0.5) plus the pool's price impact. It never trades real money.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sqlite3
import statistics
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from .agent_capital import CapitalBook
from .agents import AgentRole
from .copy_lowliq_shadow import impact_pct
from .entry_context import exit_context_path, record_exit
from .momentum_take_shadow import _env_float

LOGGER = logging.getLogger("solana_launch_guard.old_swing")

OLD_SWING_AGENT_ID = "old-swing-v1"
DEFAULT_OLD_SWING_BOOK = "launch_guard_old_swing_capital.json"
DEFAULT_META_PATH = "launch_guard_old_swing_meta.json"
OLDER_TICKS_DB = os.getenv("OLDER_TICKS_DB", "launch_guard_older_ticks.db")
SHADOW_CASH_USD = 100_000.0
BAND_EDGES = ((0.25, 7.0, "6h-1w"), (7.0, 30.0, "1-4w"), (30.0, 365.0, "1-12m"), (365.0, 1e9, "1y+"))


OLD_SWING_TRAIL_AGENT_ID = "old-swing-trail-v1"
DEFAULT_TRAIL_BOOK = "launch_guard_old_swing_trail_capital.json"
DEFAULT_TRAIL_META_PATH = "launch_guard_old_swing_trail_meta.json"


class OldSwingTrailCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (OLD_SWING_TRAIL_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


class OldSwingCapitalBook(CapitalBook):
    AGENTS: tuple[tuple[str, AgentRole], ...] = (
        (OLD_SWING_AGENT_ID, AgentRole.OPPORTUNITY_HUNTER),
    )


def age_band(age_days: float | None) -> str:
    if age_days is None:
        return "unknown"
    for low, high, label in BAND_EDGES:
        if low <= age_days < high:
            return label
    return "unknown"


def typical_move(changes_1h: Sequence[float | None], *, floor: float | None = None,
                 ceiling: float | None = None) -> float | None:
    """u: the median absolute 1-hour change, clipped. None until there is a day of readings' worth."""
    values = [abs(c) for c in changes_1h if c is not None]
    if len(values) < 120:
        return None
    low = _env_float("OLD_SWING_MIN_SCALE_PCT", 0.3) if floor is None else floor
    high = _env_float("OLD_SWING_MAX_SCALE_PCT", 25.0) if ceiling is None else ceiling
    return min(max(statistics.median(values), low), high)


def entry_signal(prices: Sequence[float], scale: float, change_24h: float | None, *, allow_dip: bool = True) -> str | None:
    """"breakout", "dip" or None for a token whose last price is prices[-1] (one price a minute,
    oldest first, at least 121 of them). See the module docstring for the rules."""
    if len(prices) < 121 or scale <= 0:
        return None
    price = prices[-1]
    window = prices[-121:-1]
    low, high = min(window), max(window)
    if low > 0 and (high / low - 1) * 100 <= 3 * scale and price >= high * (1 + scale / 100):
        return "breakout"
    recent = prices[-240:]
    if allow_dip and (1 - price / max(recent)) * 100 >= 3 * scale and (change_24h is None or change_24h >= -10.0):
        return "dip"
    return None


def checkpoint_step(scale: float) -> float:
    return max(_env_float("OLD_SWING_MIN_STEP_PCT", 5.0), _env_float("OLD_SWING_STEP_MULT", 6.0) * scale)


def exit_floor(entry: float, peak: float, step_pct: float, *, stop_pct: float, cost_buffer_pct: float) -> tuple[float, int]:
    """(the floor price, the checkpoint level reached). Level 0 is the disaster stop; level 1 the
    entry plus a cost buffer; level k >= 2 the previous checkpoint."""
    level = int(max(0.0, (peak / entry - 1) * 100) // step_pct)
    if level == 0:
        return entry * (1 - stop_pct / 100), 0
    if level == 1:
        return entry * (1 + cost_buffer_pct / 100), 1
    return entry * (1 + (level - 1) * step_pct / 100), level


def exit_decision(
    meta: dict[str, Any], price: float, entry: float, *, now: float, liquidity: float | None,
    stop_pct: float, cost_buffer_pct: float, confirm_cycles: int, liquidity_exit_pct: float,
    max_hold_days: float, deep_multiple: float = 5.0, trail_pct: float = 0.0,
) -> tuple[str | None, str]:
    """Update meta (peak, consecutive cycles under the floor) and return (reason or None, text).
    With `trail_pct` > 0 (old-swing-trail-v1) the floor is not stepped: it is always trail_pct under the highest
    price since entry (never under the disaster stop) and the first price at or under it sells."""
    meta["peak"] = max(float(meta.get("peak") or entry), price, entry)
    if trail_pct > 0:
        floor = max(entry * (1 - stop_pct / 100), meta["peak"] * (1 - trail_pct / 100))
        entry_liquidity = float(meta.get("liquidity") or 0)
        if entry_liquidity > 0 and liquidity is not None and liquidity > 0 and (
                liquidity < entry_liquidity * (1 - liquidity_exit_pct / 100)):
            return "liquidity", f"the pool lost over {liquidity_exit_pct:g}% of its entry liquidity"
        if now - float(meta["entered_at"]) >= max_hold_days * 86400:
            return "max hold", f"held {max_hold_days:g} days"
        if price <= floor:
            return "trail", (f"price {(price / entry - 1) * 100:+.1f}% touched its trailing floor "
                             f"({(floor / entry - 1) * 100:+.1f}%, {trail_pct:g}% under the peak "
                             f"{(meta['peak'] / entry - 1) * 100:+.1f}%)")
        return None, ""
    floor, level = exit_floor(entry, meta["peak"], float(meta["step_pct"]), stop_pct=stop_pct,
                              cost_buffer_pct=cost_buffer_pct)
    scale = float(meta.get("scale") or 1.0)
    entry_liquidity = float(meta.get("liquidity") or 0)
    if entry_liquidity > 0 and liquidity is not None and liquidity > 0 and (
            liquidity < entry_liquidity * (1 - liquidity_exit_pct / 100)):
        return "liquidity", f"the pool lost over {liquidity_exit_pct:g}% of its entry liquidity"
    if now - float(meta["entered_at"]) >= max_hold_days * 86400:
        return "max hold", f"held {max_hold_days:g} days"
    if price <= floor:
        meta["below"] = int(meta.get("below") or 0) + 1
        deep = price <= floor * (1 - deep_multiple * scale / 100)
        if level == 0 or meta["below"] >= confirm_cycles or deep:
            return ("stop" if level == 0 else "floor"), (
                f"price {(price / entry - 1) * 100:+.1f}% under its "
                f"{'disaster stop' if level == 0 else f'checkpoint {level} floor'} ({(floor / entry - 1) * 100:+.1f}%)")
    else:
        meta["below"] = 0
    return None, ""


def load_meta(path: str | Path) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(Path(path).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_meta(path: str | Path, meta: dict[str, dict[str, Any]]) -> None:
    tmp = Path(str(path) + ".tmp")
    try:
        tmp.write_text(json.dumps(meta))
        tmp.replace(path)
    except OSError as exc:
        LOGGER.warning("old-swing meta not saved: %s", exc)


def latest_rows(connection: sqlite3.Connection, since: float) -> dict[str, tuple[Any, ...]]:
    """mint -> (at, symbol, price, liquidity, chg24h, top_holders_pct, mint_auth_off, freeze_auth_off,
    buy_vol5m, sell_vol5m) of each token's newest row since `since`."""
    out: dict[str, tuple[Any, ...]] = {}
    for row in connection.execute(
            "SELECT mint, at, symbol, price, liquidity, chg24h, top_holders_pct, mint_auth_off, freeze_auth_off, "
            "buy_vol5m, sell_vol5m FROM older_ticks WHERE at >= ? ORDER BY at", (since,)):
        out[row[0]] = row[1:]
    return out


def history(connection: sqlite3.Connection, mint: str, now: float, hours: float = 24.0) -> tuple[list[float], list[float | None]]:
    prices, changes = [], []
    for price, change in connection.execute(
            "SELECT price, chg1h FROM older_ticks WHERE mint = ? AND at >= ? AND price > 0 ORDER BY at",
            (mint, now - hours * 3600)):
        prices.append(float(price))
        changes.append(change)
    return prices, changes


def passes_entry_rules(liquidity: float | None, change_24h: float | None, *, min_liquidity_usd: float,
                       max_change_24h_pct: float) -> bool:
    """The calm-token rule (2026-10-10): of 211 entries, the 27 disaster stops were all small-pool tokens
    that had just exploded (a 24 h change of hundreds or thousands of percent); pool >= $150k with a 24 h
    change under 30% kept 129 entries, 1 disaster stop and +$40.56 where all 211 made -$4.94. Either limit
    at 0 (or below) is off; an unknown 24 h change passes."""
    if min_liquidity_usd > 0 and (liquidity or 0) < min_liquidity_usd:
        return False
    return not (max_change_24h_pct > 0 and change_24h is not None and change_24h >= max_change_24h_pct)


def passes_scale(scale: float, max_scale_pct: float) -> bool:
    """The token's own typical hourly move (the median absolute 1-hour change, `scale`) must be at most
    `max_scale_pct` (0 = no cap). On 251 old-swing positions 83% of the tokens moving 10%+ an hour fell 15% or
    more (avg -16.4%), against 2% of those under 1% and none between 1% and 3% (avg +6.9%)."""
    return max_scale_pct <= 0 or scale <= max_scale_pct


def passes_safety(top_holders_pct: float | None, mint_auth_off: int | None, freeze_auth_off: int | None,
                  max_top_holders: float) -> bool:
    """False if the mint or freeze authority is known to be live or the top holders own too much;
    an unknown value (None) is allowed."""
    if mint_auth_off == 0 or freeze_auth_off == 0:
        return False
    return not (top_holders_pct is not None and top_holders_pct > max_top_holders)


def run_cycle(
    book: CapitalBook, connection: sqlite3.Connection, meta: dict[str, dict[str, Any]], *, now: float,
    age_lookup: Callable[[str], float | None], order_usd: float, cost_pct: float,
    fallback_prices: Callable[[list[str]], dict[str, float]] | None = None,
    agent_id: str = OLD_SWING_AGENT_ID, trail_pct: float = 0.0,
) -> dict[str, list[dict[str, Any]]]:
    stop_pct = _env_float("OLD_SWING_STOP_PCT", 30.0)
    cost_buffer = _env_float("OLD_SWING_COST_BUFFER_PCT", 1.0)
    confirm = int(_env_float("OLD_SWING_CONFIRM_CYCLES", 2))
    liquidity_exit = _env_float("OLD_SWING_LIQUIDITY_EXIT_PCT", 50.0)
    max_hold = _env_float("OLD_SWING_MAX_HOLD_DAYS", 30.0)
    cooldown = _env_float("OLD_SWING_COOLDOWN_HOURS", 24.0) * 3600
    max_top = _env_float("OLD_SWING_MAX_TOP_HOLDERS_PCT", 70.0)
    min_entry_liquidity = _env_float("OLD_SWING_MIN_ENTRY_LIQUIDITY_USD", 0.0)
    max_entry_change = _env_float("OLD_SWING_MAX_ENTRY_CHANGE_24H_PCT", 0.0)
    max_positions = int(_env_float("OLD_SWING_MAX_POSITIONS", 300))
    max_entry_scale = _env_float("OLD_SWING_MAX_ENTRY_SCALE_PCT", 0.0)
    # 2026-10-15: the dip buy is off. Replayed over 6 days of ticks (1,168 tokens) it lost -3.2% a trade with stepped
    # floors (-$92) and -3.7% with the 10% trail (-$125), and no buyer/seller activity feature rescued it.
    allow_dip = _env_float("OLD_SWING_ALLOW_DIP", 0.0) > 0
    fresh = latest_rows(connection, now - 180)
    account = (book.load() or {}).get("agents", {}).get(agent_id, {})
    positions = dict(account.get("positions", {}))
    result: dict[str, list[dict[str, Any]]] = {"bought": [], "sold": []}
    missing = [m for m in positions if m not in fresh]
    fallback = fallback_prices(missing) if (missing and fallback_prices) else {}
    for mint, position in positions.items():
        row = fresh.get(mint)
        price = float(row[2]) if row and row[2] else fallback.get(mint)
        if not price or price <= 0 or mint not in meta:
            continue
        book.mark_shadow_position(agent_id, mint, price)
        reason, text = exit_decision(
            meta[mint], price, float(position["entry_price"]), now=now,
            liquidity=float(row[3]) if row and row[3] else None, stop_pct=stop_pct,
            cost_buffer_pct=cost_buffer, confirm_cycles=confirm, liquidity_exit_pct=liquidity_exit,
            max_hold_days=max_hold, trail_pct=trail_pct)
        if reason:
            liquidity = float(position.get("entry_liquidity_usd") or 0)
            fill = book.close_shadow_position(
                agent_id, mint, fraction=1.0, stage="EXIT",
                slippage_pct=min(cost_pct + impact_pct(order_usd, liquidity), 99.0))
            sold = {"mint": mint, "reason": reason, "text": text, "fill": fill, "state": "EXIT",
                    "reasons": [text], "post_entry_peak": meta[mint]["peak"], "mode": meta[mint].get("mode"),
                    "band": meta[mint].get("band"), "entry_liquidity_usd": liquidity or None}
            meta[mint]["closed_at"] = now
            result["sold"].append(sold)
    held = set((book.load() or {}).get("agents", {}).get(agent_id, {}).get("positions", {}))
    for mint, row in fresh.items():
        if mint in held or len(held) >= max_positions:
            continue
        previous = meta.get(mint) or {}
        if previous.get("closed_at") and now - float(previous["closed_at"]) < cooldown:
            continue
        if not passes_safety(row[5], row[6], row[7], max_top):
            continue
        if not passes_entry_rules(row[3], row[4], min_liquidity_usd=min_entry_liquidity,
                                  max_change_24h_pct=max_entry_change):
            continue
        prices, changes = history(connection, mint, now)
        scale = typical_move(changes)
        if scale is None or len(prices) < 121 or not passes_scale(scale, max_entry_scale):
            continue
        signal = entry_signal(prices, scale, row[4], allow_dip=allow_dip)
        if signal is None:
            continue
        price, liquidity = float(row[2]), float(row[3] or 0)
        age = age_lookup(mint)
        entry_price = price * (1 + impact_pct(order_usd, liquidity) / 100) if liquidity > 0 else price
        try:
            position = book.reserve_shadow_buy(
                agent_id=agent_id, mint=mint, symbol=str(row[1] or mint[:8]), amount_usd=order_usd,
                entry_price=entry_price, price_currency="USD", entry_liquidity_usd=liquidity,
                max_order_usd=order_usd, max_open_positions=max_positions, decision=f"OLD {signal.upper()}")
        except ValueError as exc:
            LOGGER.info("old-swing: %s not bought: %s", mint[:8], exc)
            continue
        step = checkpoint_step(scale)
        meta[mint] = {"mode": signal, "band": age_band(age), "age_days": age, "scale": scale, "step_pct": step,
                      "entered_at": now, "peak": entry_price, "below": 0, "liquidity": liquidity,
                      "buy_vol5m": row[8], "sell_vol5m": row[9], "chg24h": row[4]}
        held.add(mint)
        result["bought"].append({"mint": mint, "symbol": row[1], "signal": signal, "band": age_band(age),
                                 "scale": scale, "step": step, "price": price, "position": position})
    return result


def main(argv: Sequence[str] | None = None) -> None:
    import ssl
    import urllib.request
    from calendar import timegm

    import certifi

    from .eval_cli import _load_dotenv
    from .jupiter_quotes import jupiter_prices

    _load_dotenv()
    parser = argparse.ArgumentParser(prog="launch-guard-old-swing",
                                     description="old-swing-v1: paper-only swing shadow on older tokens")
    parser.add_argument("--variant", choices=("stepped", "trail"), default="stepped",
                        help="trail = old-swing-trail-v1: a floor always OLD_SWING_TRAIL_PCT under the peak")
    parser.add_argument("--book", default=None)
    parser.add_argument("--interval", type=float, default=_env_float("OLD_SWING_INTERVAL_SECONDS", 60.0))
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--status", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    trail = args.variant == "trail"
    agent_id = OLD_SWING_TRAIL_AGENT_ID if trail else OLD_SWING_AGENT_ID
    trail_pct = _env_float("OLD_SWING_TRAIL_PCT", 10.0) if trail else 0.0
    if trail and trail_pct <= 0:
        raise ValueError("OLD_SWING_TRAIL_PCT must be positive")
    if args.book is None:
        args.book = (os.getenv("OLD_SWING_TRAIL_BOOK_PATH", DEFAULT_TRAIL_BOOK) if trail
                     else os.getenv("OLD_SWING_BOOK_PATH", DEFAULT_OLD_SWING_BOOK))
    book = (OldSwingTrailCapitalBook if trail else OldSwingCapitalBook)(args.book)
    book.initialize(SHADOW_CASH_USD)
    if args.status:
        payload = book.load() or {}
        print(json.dumps({**book.performance(agent_id), "open": len(payload.get("agents", {}).get(
            agent_id, {}).get("positions", {}))}, indent=2))
        return
    meta_path = (os.getenv("OLD_SWING_TRAIL_META_PATH", DEFAULT_TRAIL_META_PATH) if trail
                 else os.getenv("OLD_SWING_META_PATH", DEFAULT_META_PATH))
    meta = load_meta(meta_path)
    order_usd = _env_float("OLD_SWING_ORDER_USD", 10.0)
    cost_pct = _env_float("OLD_SWING_COST_PCT", 0.5)
    ctx = ssl.create_default_context(cafile=certifi.where())

    def age_lookup(mint: str) -> float | None:
        try:
            request = urllib.request.Request(
                "https://lite-api.jup.ag/tokens/v2/search?query=" + mint,
                headers={"Accept": "application/json", "User-Agent": "launch-guard-old-swing"})
            with urllib.request.urlopen(request, timeout=10, context=ctx) as response:
                for token in json.loads(response.read().decode("utf-8")):
                    if token.get("id") == mint:
                        created = (token.get("firstPool") or {}).get("createdAt") or token.get("createdAt")
                        return (time.time() - timegm(time.strptime(str(created)[:19], "%Y-%m-%dT%H:%M:%S"))) / 86400
        except Exception as exc:  # noqa: BLE001 - the age is a label, not a gate
            LOGGER.info("old-swing: age of %s unknown: %s", mint[:8], exc)
        return None

    LOGGER.warning(
        "%s (paper only, $%g per entry, at most %d open): breakout entries (dips only with OLD_SWING_ALLOW_DIP=1) on tokens "
        "6 h to over a year old, scaled to each token's own move, %s "
        "(disaster stop %g%%, max hold %g days)", agent_id, order_usd, int(_env_float("OLD_SWING_MAX_POSITIONS", 300)),
        (f"sold when the price touches a floor {trail_pct:g}% under its peak" if trail else "held until a profit and a turn down"),
        _env_float("OLD_SWING_STOP_PCT", 30.0), _env_float("OLD_SWING_MAX_HOLD_DAYS", 30.0))
    while True:
        try:
            connection = sqlite3.connect(f"file:{OLDER_TICKS_DB}?mode=ro", uri=True, timeout=10)
            try:
                result = run_cycle(book, connection, meta, now=time.time(), age_lookup=age_lookup,
                                   order_usd=order_usd, cost_pct=cost_pct, fallback_prices=jupiter_prices,
                                   agent_id=agent_id, trail_pct=trail_pct)
            finally:
                connection.close()
            for sold in result["sold"]:
                record_exit(exit_context_path(), agent_id, sold)
                LOGGER.info("OLD-SWING SELL %s [%s %s] %s: %s -> %+.1f%%", sold["mint"][:8], sold["mode"],
                            sold["band"], sold["reason"], sold["text"], float(sold["fill"].get("return_pct") or 0))
            for bought in result["bought"]:
                LOGGER.info("OLD-SWING BUY %s [%s, age band %s] u=%.2f%% step=%.1f%% @ %.6g", str(bought["symbol"]),
                            bought["signal"], bought["band"], bought["scale"], bought["step"], bought["price"])
            if result["sold"] or result["bought"]:
                save_meta(meta_path, meta)
        except (ValueError, OSError, RuntimeError, sqlite3.Error) as exc:
            LOGGER.warning("old-swing cycle skipped: %s", exc)
        if args.once:
            return
        time.sleep(max(args.interval, 30.0))


if __name__ == "__main__":
    main()
