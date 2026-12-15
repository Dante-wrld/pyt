"""Export recent mature launch decisions with matched quotes, offline.

Run python3 scripts/export_replay.py launch_guard_outcomes.db
The source is read-only. No wallet information or original mints are exported.
"""

import argparse
import sqlite3
from contextlib import closing
from pathlib import Path


def export(source: Path, target: Path, limit: int = 600) -> None:
    if limit < 1:
        raise ValueError("limit must be positive")
    uri = source.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as src:
        src.execute("BEGIN")
        end = src.execute("SELECT MAX(observed_at) FROM observations").fetchone()[0]
        if end is None:
            raise ValueError("No observations")
        window = 86400 + 300
        rows = src.execute(
            "SELECT mint, MIN(decided_at) AS at FROM tracked_decisions "
            "WHERE source='launch' AND label='ACCEPTED' "
            "GROUP BY mint HAVING MIN(decided_at)<=? ORDER BY at DESC,mint LIMIT ?",
            (end - window, limit),
        ).fetchall()
        if not rows:
            raise ValueError("No mature launch ACCEPTED decisions")
        target.touch(exist_ok=False)
        try:
            with closing(sqlite3.connect(target)) as dst:
                dst.executescript("""
                    CREATE TABLE tracked_decisions(
                        source TEXT, source_id INTEGER, mint TEXT, decided_at REAL,
                        label TEXT, accepted INTEGER, reasons_json TEXT
                    );
                    CREATE TABLE observations(
                        id INTEGER PRIMARY KEY, mint TEXT, observed_at REAL,
                        price_usd REAL, liquidity_usd REAL, found INTEGER
                    );
                    CREATE INDEX quotes ON observations(mint, observed_at);
                """)
                paired = entries = total = 0
                for i, (mint, at) in enumerate(rows, 1):
                    alias = f"token{i}"
                    dst.execute(
                        "INSERT INTO tracked_decisions VALUES "
                        "('launch',?,?,?,'ACCEPTED',1,'[]')", (i, alias, at)
                    )
                    quotes = src.execute(
                        "SELECT observed_at,price_usd,liquidity_usd,found "
                        "FROM observations WHERE mint=? AND observed_at BETWEEN "
                        "? AND ? ORDER BY observed_at,id", (mint, at, at + window)
                    ).fetchall()
                    dst.executemany(
                        "INSERT INTO observations VALUES (NULL,?,?,?,?,?)",
                        ((alias, *quote) for quote in quotes),
                    )
                    total += len(quotes)
                    for t, price, liq, found in quotes:
                        if (t <= at + 300 and found and (price or 0) > 0
                                and (liq or 0) >= 1000):
                            entries += 1
                            paired += int(quotes[-1][0] > t)
                            break
                if not paired:
                    raise ValueError("No usable entry with follow-up. Check source DB.")
                # Preserve the original collection horizon for maturity checks.
                dst.execute(
                    "INSERT INTO observations VALUES "
                    "(NULL,'__end__',?,NULL,NULL,0)", (end,)
                )
                dst.commit()
                if dst.execute("PRAGMA quick_check").fetchone() != ("ok",):
                    raise ValueError("Output failed integrity check")
        except BaseException:
            target.unlink(missing_ok=True)
            raise
    print(f"{target}: {len(rows)} decisions, {total} quotes, "
          f"{entries} entries, {paired} with follow-up")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--output", type=Path, default=Path("replay.db"))
    parser.add_argument("--limit", type=int, default=600)
    args = parser.parse_args()
    export(args.source, args.output, args.limit)
