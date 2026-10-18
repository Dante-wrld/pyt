#!/usr/bin/env python3
"""Rebuild launch_guard_pool_ticks.db into a smaller file without stopping the recorder (disk cleanup, 2026-10-18).

    python3 scripts/rebuild_pool_ticks.py build [keep_days=2]   # phase 1: writes launch_guard_pool_ticks.db.new
    python3 scripts/rebuild_pool_ticks.py check                 # integrity check of the new file (slow: do it before the swap)
    python3 scripts/rebuild_pool_ticks.py swap                  # phase 2 (after 'check' says ok): stop the recorder, add the rows written since, swap; restart it by hand

The recorder thins rows older than POOL_TICKS_KEEP_DAYS in place, but SQLite never gives the freed space back to the disk.
This copies the rows into a fresh file: every tick from the last `keep_days` days at full resolution, and from older rows
the last tick of each token in each 5 s slot (the same rule as TickStore.thin, so the 5 s grid every study uses is
unchanged). Nothing is deleted from the old file: the swap renames it to launch_guard_pool_ticks.db.pre_thin, to be removed
by hand once the new file has been checked.
"""
import os
import sqlite3
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
OLD, NEW, KEPT = "launch_guard_pool_ticks.db", "launch_guard_pool_ticks.db.new", "launch_guard_pool_ticks.db.pre_thin"
MARK = "launch_guard_pool_ticks.db.new.mark"


def build(keep_days: float) -> None:
    if os.path.exists(NEW):
        sys.exit(f"{NEW} exists: remove it first")
    cutoff = time.time() - keep_days * 86400
    con = sqlite3.connect(f"file:{NEW}", uri=True)
    con.execute("PRAGMA journal_mode=OFF")
    con.execute("PRAGMA synchronous=OFF")
    con.execute("CREATE TABLE pool_ticks (at REAL NOT NULL, mint TEXT NOT NULL, slot INTEGER, base_reserve REAL, quote_reserve REAL, price_sol REAL)")
    con.execute(f"ATTACH DATABASE 'file:{OLD}?mode=ro' AS old")
    top = con.execute("SELECT MAX(rowid) FROM old.pool_ticks").fetchone()[0]
    open(MARK, "w").write(str(top))
    t0 = time.time()
    con.execute("INSERT INTO pool_ticks SELECT at, mint, slot, base_reserve, quote_reserve, price_sol FROM old.pool_ticks "
                "WHERE rowid <= ? AND at >= ? ORDER BY at", (top, cutoff))
    recent = con.execute("SELECT COUNT(*) FROM pool_ticks").fetchone()[0]
    con.execute("INSERT INTO pool_ticks SELECT at, mint, slot, base_reserve, quote_reserve, price_sol FROM old.pool_ticks "
                "WHERE rowid IN (SELECT MAX(rowid) FROM old.pool_ticks WHERE rowid <= ? AND at < ? "
                "GROUP BY mint, CAST(at / 5.0 AS INTEGER))", (top, cutoff))
    con.commit()
    total = con.execute("SELECT COUNT(*) FROM pool_ticks").fetchone()[0]
    con.execute("CREATE INDEX idx_pool_ticks_mint ON pool_ticks(mint, at)")
    con.execute("CREATE INDEX idx_pool_ticks_at ON pool_ticks(at)")
    con.commit()
    con.close()
    print(f"built {NEW}: {recent:,} recent rows + {total - recent:,} thinned older rows in {time.time() - t0:.0f} s, "
          f"{os.path.getsize(NEW) / 1e9:.2f} GB (marker rowid {top})")


CHECKED = "launch_guard_pool_ticks.db.new.checked"


def swap() -> None:
    # the integrity check reads the whole file (10+ minutes on a loaded Mac), so it runs BEFORE the recorder is stopped
    if not os.path.exists(CHECKED) or open(CHECKED).read().strip() != "ok":
        sys.exit("run 'check' first and wait for 'quick_check: ok' (the recorder keeps running meanwhile)")
    top = int(open(MARK).read())
    subprocess.run(["pkill", "-f", "solana_launch_guard.pool_ticks"], check=False)
    time.sleep(2)
    old = sqlite3.connect(OLD)
    old.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    old.close()
    con = sqlite3.connect(NEW)
    con.execute(f"ATTACH DATABASE '{OLD}' AS old")
    con.execute("INSERT INTO pool_ticks SELECT at, mint, slot, base_reserve, quote_reserve, price_sol FROM old.pool_ticks "
                "WHERE rowid > ? ORDER BY at", (top,))
    added = con.total_changes
    con.commit()
    ok = "ok"            # checked by 'check' before the recorder stopped; the rows copied since are plain inserts
    n = con.execute("SELECT COUNT(*) FROM pool_ticks").fetchone()[0]
    con.close()
    print(f"copied {added:,} rows written since the build; quick_check {ok}; {n:,} rows")
    if ok != "ok":
        sys.exit("new file failed its check: nothing was swapped; restart the recorder by hand")
    os.rename(OLD, KEPT)
    for suffix in ("-wal", "-shm"):
        if os.path.exists(OLD + suffix):
            os.rename(OLD + suffix, KEPT + suffix)
    os.rename(NEW, OLD)
    for done in (MARK, CHECKED):
        if os.path.exists(done):
            os.remove(done)
    print(f"swapped: old file kept as {KEPT} ({os.path.getsize(KEPT) / 1e9:.2f} GB), new file {os.path.getsize(OLD) / 1e9:.2f} GB")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "build":
        build(float(sys.argv[2]) if len(sys.argv) > 2 else 2.0)
    elif len(sys.argv) > 1 and sys.argv[1] == "check":
        result = sqlite3.connect(f"file:{NEW}?mode=ro", uri=True).execute("PRAGMA quick_check").fetchone()[0]
        open(CHECKED, "w").write(result)
        print("quick_check:", result)
    elif len(sys.argv) > 1 and sys.argv[1] == "swap":
        swap()
    else:
        sys.exit(__doc__)
