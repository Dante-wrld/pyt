#!/usr/bin/env python3
"""Keep the minute prices of every old-swing token for study (read-only on the bot, adds rows to a separate file).

launch_guard_older_ticks.db keeps 14 days (OLDER_TOKENS_KEEP_DAYS). The old-swing books hold positions for days, so
this copies every row of every token either book holds or has closed into launch_guard_old_swing_study.db, which
nothing prunes. Run it whenever (re-running only adds the new rows):
    python3 scripts/archive_old_swing_paths.py
"""
import json
import os
import sqlite3

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
BOOKS = (("launch_guard_old_swing_capital.json", "old-swing-v1"),
         ("launch_guard_old_swing_trail_capital.json", "old-swing-trail-v1"))

mints = set()
for path, agent in BOOKS:
    try:
        account = json.load(open(path))["agents"][agent]
    except (OSError, KeyError, ValueError):
        continue
    mints |= set(account.get("positions", {}))
    mints |= {t["mint"] for t in account.get("completed_trades", [])}

src = sqlite3.connect("file:launch_guard_older_ticks.db?mode=ro", uri=True, timeout=30)
schema = src.execute("SELECT sql FROM sqlite_master WHERE name='older_ticks'").fetchone()[0]
cols = [r[1] for r in src.execute("PRAGMA table_info(older_ticks)")]
dst = sqlite3.connect("launch_guard_old_swing_study.db", timeout=30)
dst.execute(schema.replace("CREATE TABLE older_ticks", "CREATE TABLE IF NOT EXISTS older_ticks"))
dst.execute("CREATE UNIQUE INDEX IF NOT EXISTS study_key ON older_ticks(mint, at)")
before = dst.execute("SELECT COUNT(*) FROM older_ticks").fetchone()[0]
placeholders = ",".join("?" * len(cols))
for mint in sorted(mints):
    rows = src.execute(f"SELECT {','.join(cols)} FROM older_ticks WHERE mint=?", (mint,)).fetchall()
    dst.executemany(f"INSERT OR IGNORE INTO older_ticks ({','.join(cols)}) VALUES ({placeholders})", rows)
dst.commit()
after = dst.execute("SELECT COUNT(*) FROM older_ticks").fetchone()[0]
print(f"{len(mints)} tokens, {after - before} new rows, {after} rows in launch_guard_old_swing_study.db")
