"""Read-only sample of signal and scored histories for offline replay.

Use the latest inserted quote as the collection watermark (tracker append order).
Select evenly spaced ranks within each group over the last 14 mature days.
First decision per mint per group within that period. Keep failures in the sample.
Aliases are shared between groups. Never sum groups as independent portfolios.
"""

import argparse
import json
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

WINDOW = 86400 + 300
QUERY = (
    "SELECT id, observed_at, price_usd, liquidity_usd, found "
    "FROM observations WHERE mint=? AND observed_at BETWEEN ? AND ? "
    "ORDER BY observed_at, id"
)


def sample(rows, limit):
    if len(rows) <= limit:
        return rows
    return [rows[i * (len(rows) - 1) // (limit - 1)] for i in range(limit)]


def usable(row):
    _, _, price, liquidity, found = row
    return found and (price or 0) > 0 and (liquidity or 0) >= 1000


def collect(src, dst, limit, days):
    src.execute("BEGIN")
    plan = src.execute("EXPLAIN QUERY PLAN " + QUERY, ("", 0, 1))
    if not any("SEARCH observations" in r[3] and "mint=?" in r[3] for r in plan):
        raise ValueError("Missing indexed mint lookup. Stopping before a full scan.")
    last = src.execute(
        "SELECT observed_at FROM observations ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if not last:
        raise ValueError("Empty observations table")
    end = last[0]
    groups = {}
    for source in ("signal", "scored"):
        rows = src.execute(
            "SELECT label, mint, MIN(decided_at) FROM tracked_decisions "
            "WHERE source=? AND decided_at BETWEEN ? AND ? "
            "AND (source='signal' OR label IN ('CORE','MOONSHOT')) "
            "GROUP BY label,mint ORDER BY label,3,mint",
            (source, end - WINDOW - days * 86400, end - WINDOW),
        )
        for label, mint, at in rows:
            groups.setdefault((source, label), []).append((mint, at))
    if not groups:
        raise ValueError("No mature signal or CORE/MOONSHOT rows. Try --days 60.")
    dst.executescript("""
        CREATE TABLE tracked_decisions(source,source_id,mint,decided_at,label,
                                       accepted,reasons_json);
        CREATE TABLE observations(id INTEGER PRIMARY KEY,mint,observed_at,
                                  price_usd,liquidity_usd,found);
        CREATE INDEX quotes ON observations(mint,observed_at);
    """)
    aliases = {}
    count = 0
    for (source, label), rows in groups.items():
        selected = sample(rows, limit)
        stats = Counter(available=len(rows), sampled=len(selected), entries=0,
                        follow_up=0, usable_follow_up=0)
        for mint, at in selected:
            alias = aliases.setdefault(mint, f"token{len(aliases)}")
            count += 1
            dst.execute(
                "INSERT INTO tracked_decisions VALUES (?,?,?,?,?,NULL,'[]')",
                (source, count, alias, at, label),
            )
            quotes = src.execute(QUERY, (mint, at, at + WINDOW)).fetchall()
            dst.executemany(
                "INSERT OR IGNORE INTO observations VALUES (?,?,?,?,?,?)",
                ((qid, alias, t, p, liq, ok) for qid, t, p, liq, ok in quotes),
            )
            early = [r for r in quotes if r[1] <= at + 300]
            entry = next((r for r in early if usable(r)), None)
            if entry is None:
                if not early:
                    stats["no_early_observation"] += 1
                elif any(r[4] and (r[2] or 0) > 0 for r in early):
                    stats["low_or_unknown_liquidity"] += 1
                else:
                    stats["no_early_price"] += 1
                continue
            later = [r for r in quotes if r[1] > entry[1]]
            stats["entries"] += 1
            stats["follow_up"] += bool(later)
            stats["usable_follow_up"] += any(map(usable, later))
        print(source, label, json.dumps(stats), flush=True)
    # Reserved watermark for holdout.cohorts, never a decision mint.
    dst.execute("INSERT INTO observations VALUES (NULL,'__end__',?,NULL,NULL,0)",
                (end,))
    dst.commit()
    if dst.execute("PRAGMA quick_check").fetchone() != ("ok",):
        raise ValueError("Output integrity check failed")


def export(source: Path, target: Path, limit: int = 600, days: int = 14) -> None:
    if limit < 2 or days < 1:
        raise ValueError("Use limit >= 2 and days >= 1")
    uri = source.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as src:
        target.touch(exist_ok=False)
        try:
            with closing(sqlite3.connect(target)) as dst:
                collect(src, dst, limit, days)
        except BaseException:
            target.unlink(missing_ok=True)
            raise
    print("Saved", target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--output", type=Path, default=Path("signals.db"))
    parser.add_argument("--limit", type=int, default=600)
    parser.add_argument("--days", type=int, default=14)
    args = parser.parse_args()
    export(args.source, args.output, args.limit, args.days)
