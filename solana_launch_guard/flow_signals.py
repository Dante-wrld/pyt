"""Time-bounded input features for the six experimental paper books."""
from __future__ import annotations

import json
import math
import os
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from statistics import fmean
from typing import Any
from urllib.parse import urlsplit

from .attention_watch import hot_themes
from .copyfomo_report import _payment, clean_leader_trades, load_trades, per_token

Tick = dict[str, Any]


def number(row: Tick, key: str) -> float:
    try:
        value = float(row.get(key))
    except (ValueError, TypeError, OverflowError):
        return math.nan
    return value if math.isfinite(value) else math.nan


def histories(path: Path, now: float) -> dict[str, list[Tick]]:
    """Jupiter recorder appends batches. Read recent mints then use its mint index."""
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        mints = db.execute(
            "SELECT DISTINCT mint FROM (SELECT mint,at FROM older_ticks "
            "ORDER BY rowid DESC LIMIT 5000) WHERE at BETWEEN ? AND ?",
            (now - 120, now),
        )
        out = {}
        for (mint,) in mints:
            if not isinstance(mint, str) or not mint:
                continue
            rows = db.execute(
                "SELECT * FROM older_ticks WHERE mint=? AND at BETWEEN ? AND ? "
                "ORDER BY at,rowid", (mint, now - 1800, now),
            )
            ticks = {row["at"]: dict(row) for row in rows}
            if ticks:
                start = db.execute(
                    "SELECT MIN(at) FROM older_ticks WHERE mint=?", (mint,)
                ).fetchone()[0]
                path_rows = list(ticks.values())
                path_rows[-1]["tracked_seconds"] = now - start
                out[mint] = path_rows
        return out


def leaders(path: Path, now: float) -> dict[str, int]:
    """Require a profitable track record in the currency of the current buy."""
    excluded = {os.getenv(key, "").strip() for key in
                ("SOLANA_WALLET_ADDRESS", "WALLET_WATCH_ADDRESS")}
    excluded.update(w.strip() for w in os.getenv("SMARTMONEY_EXCLUDE_WALLETS", "").split(","))
    # Only load full histories for wallets with a recent buy.
    since = datetime.fromtimestamp(now - 300, UTC).isoformat()
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        wallets = [w for (w,) in db.execute(
            "SELECT DISTINCT wallet FROM wallet_trades "
            "WHERE side='BUY' AND seen_at >= ? ORDER BY wallet", (since,)
        ) if w and w not in excluded]
    signals: dict[str, set[str]] = defaultdict(set)
    for wallet in wallets:
        trades, _ = clean_leader_trades(
            [t for t in load_trades(path, wallet) if t.seen_at <= now]
        )
        past = per_token([t for t in trades if t.seen_at < now - 300])
        qualified = set()
        for currency in ("SOL", "USDC"):
            closed = [p for p in past if p.status == "CLOSED" and p.currency == currency]
            if (len({p.mint for p in closed}) >= 5
                    and math.fsum(p.received - p.spent for p in closed) > 0
                    and sum(p.received > p.spent for p in closed) * 2 > len(closed)):
                qualified.add(currency)
        if not qualified:
            continue
        recent = [t for t in trades if t.seen_at >= now - 300]
        sold = {t.mint for t in recent if t.side == "SELL"}
        signatures = defaultdict(set)
        for t in recent:
            signatures[t.signature].add(t.mint)
        votes = {}
        for t in recent:
            payment = _payment(t)
            if (t.side == "BUY" and payment and payment[0] in qualified
                    and t.mint not in sold and t.signature
                    and len(signatures[t.signature]) == 1 and t.token_delta > 0):
                votes.setdefault(t.mint, t.signature)
        for mint, signature in votes.items():
            signals[mint].add(signature)
    return {mint: len(votes) for mint, votes in signals.items()}


def themes(path: Path, now: float) -> set[str]:
    """Count distinct profile handles per theme, ignoring boost-only listings."""
    rows = []
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or not now - 21600 <= number(row, "at") <= now:
                continue
            if not isinstance(row.get("kinds"), list) or not isinstance(row.get("mint"), str):
                continue
            if "profile" not in row["kinds"] and "takeover" not in row["kinds"]:
                continue
            if not isinstance(row.get("x"), str):
                continue
            try:
                url = urlsplit(row["x"])
            except ValueError:
                continue
            handle = url.path.strip("/").split("/")[0].lower()
            if (url.hostname in {"x.com", "twitter.com", "www.x.com", "www.twitter.com"}
                    and handle and handle not in {"i", "intent", "search", "share"}):
                rows.append(dict(row, x=handle, at=number(row, "at"),
                                 name=str(row.get("name") or ""),
                                 description=str(row.get("description") or "")))
    links = {r["mint"]: r["x"] for r in rows}
    active = hot_themes(rows, now=now, hours=6, min_tokens=3)
    return {mint for group in active.values() if len({links[m] for m in group}) >= 3
            for mint in group}


def selling(row: Tick) -> bool:
    """Selling with declining top-holder share is a distribution proxy."""
    return (number(row, "sell_vol5m") > 1.5 * number(row, "buy_vol5m") >= 0
            and number(row, "buyers_net5m") < 0)


def distribution(rows: list[Tick]) -> bool:
    last = rows[-1]
    return selling(last) and any(
        240 <= last["at"] - r["at"] <= 420
        and number(r, "top_holders_pct") - number(last, "top_holders_pct") >= 1
        for r in rows
    )


def candidates(rows: list[Tick], votes: int, hot: bool) -> list[str]:
    last = rows[-1]
    price = number(last, "price")
    liquidity = number(last, "liquidity")
    if not (price > 0 and liquidity >= 50000 and last.get("mint_auth_off") == 1
            and last.get("freeze_auth_off") == 1 and number(last, "buyers_net5m") > 0
            and number(last, "organic_buyers5m") >= 3
            and number(last, "buy_vol5m") > number(last, "sell_vol5m") >= 0):
        return []
    def age(r: Tick) -> float:
        return last["at"] - r["at"]

    prior = [r for r in rows if 300 <= age(r) <= 420]
    if not prior:
        return []
    ref = prior[-1]
    previous = number(ref, "price")
    if not (previous > 0 and 0.97 <= price / previous <= 1.15
            and 0 < number(ref, "liquidity") <= liquidity / 0.95):
        return []
    volume = number(last, "vol5m")
    old_volume = number(ref, "vol5m")
    picks = []
    if votes >= 2:
        picks.append("smartmoney")
    if (number(last, "holders") > number(ref, "holders") > 0
            and liquidity >= number(ref, "liquidity")
            and number(last, "top_holders_pct") <= number(ref, "top_holders_pct")
            and number(last, "buy_vol5m") >= 1.25 * number(last, "sell_vol5m")):
        picks.append("accumulation")
    # Resistance precedes the breakout, which precedes the retest.
    base = [number(r, "price") for r in rows if 360 <= age(r) <= 1200]
    burst = [r for r in rows if 60 <= age(r) <= 300]
    if len(base) >= 5 and all(p > 0 for p in base):
        level = max(base)
        if level <= price <= 1.02 * level and any(
            number(r, "price") >= 1.03 * level
            and number(r, "vol5m") >= 1.5 * old_volume > 0 for r in burst
            if r["at"] > ref["at"]
        ):
            picks.append("breakout")
    if (price > previous and liquidity >= number(ref, "liquidity")
            and any(300 <= age(r) <= 600 and distribution(rows[:i + 1])
                    for i, r in enumerate(rows))):
        picks.append("distribution")
    if hot and volume >= 1.5 * old_volume > 0 and price > previous:
        picks.append("narrative")
    if (number(last, "tracked_seconds") >= 86400 and len(base) >= 5
            and all(p > 0 for p in base) and price > fmean(base)
            and price > previous and volume >= 1.25 * old_volume > 0
            and number(last, "chg1h") > 0):
        picks.append("maturecoin")
    return picks
