import math
import sqlite3
import tempfile
import unittest
from pathlib import Path

from solana_launch_guard.book_challengers import (
    POOL_WINDOWS,
    challenger_path,
    pool_rejection,
    stock_entry,
)
from solana_launch_guard.grad_take_shadow import pool_move_since


class ChallengerTests(unittest.TestCase):
    def test_pool_rules_at_entry(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "ticks.db"
            connection = sqlite3.connect(db)
            connection.execute("CREATE TABLE pool_ticks(mint, at, price_sol)")
            for variant, (seconds, low, high) in POOL_WINDOWS.items():
                connection.executemany("INSERT INTO pool_ticks VALUES (?,?,?)", [
                    (variant, 100 - seconds, 1), (variant, 99, 1.01),
                    (variant, 101, 0.01),
                ])
                connection.commit()
                move = pool_move_since(variant, 100 - seconds, 100, db=db,
                                       within=2, max_age=3)
                self.assertIsNone(pool_rejection(variant, move))
                for bad in (low - 0.1, high + 0.1, None, math.nan):
                    self.assertIsNotNone(pool_rejection(variant, bad))
            connection.close()

    def test_stock_entries(self):
        bars = [(i * 3600, 100 + i) for i in range(75)]
        now = 75 * 3600
        self.assertTrue(stock_entry("hold", 156, bars, now, 70))
        self.assertFalse(stock_entry("hold", 180, bars, now, 70))
        self.assertTrue(stock_entry("guard", 180, bars, now, 70))
        self.assertFalse(stock_entry("guard", 120, bars, now, 70))
        self.assertFalse(stock_entry("guard", 180, bars, now + 7200, 70))
        self.assertFalse(stock_entry("guard", 180, bars[-1:] * 100, now, 70))
        self.assertTrue(stock_entry("guard", 180, bars + [(now, 1e12)], now, 70))

    def test_isolated_files(self):
        for path in ("test/grad.json", "test/wallet_takes.json", "test/stock.json"):
            self.assertNotEqual(challenger_path(path), Path(path))
            self.assertEqual(challenger_path(path).parent, Path(path).parent)

    def test_graduation_cli_routes_every_ledger(self):
        from contextlib import redirect_stdout
        from io import StringIO

        from solana_launch_guard import grad_take_shadow as grad

        with tempfile.TemporaryDirectory() as directory, redirect_stdout(StringIO()):
            for name in POOL_WINDOWS:
                path = Path(directory) / f"{name}.json"
                grad.main(["--variant", name, "--book", str(path), "--status",
                           "--challenger"])
                self.assertTrue(challenger_path(path).is_file())
                self.assertFalse(path.exists())

    def test_stock_runner_routes_and_buys(self):
        import json
        import os
        from unittest.mock import patch

        from solana_launch_guard import xstock_hold_shadow as stock

        with tempfile.TemporaryDirectory() as directory:
            for rule, price in (("hold", 156), ("guard", 180)):
                path = Path(directory) / f"{rule}.json"
                mint = stock.XSTOCKS["NVDAx"]
                bars = [(i * 3600, 100 + i) for i in range(75)]
                with (patch.dict(os.environ, {f"XSTOCK_{rule.upper()}_BOOK_PATH": str(path)}),
                      patch.object(stock, "jupiter_usd_prices", return_value={mint: price}),
                      patch.object(stock, "load_hours", return_value={"NVDAx": bars}),
                      patch.object(stock.time, "time", return_value=75 * 3600),
                      patch.object(stock.time, "sleep", side_effect=KeyboardInterrupt),
                      self.assertRaises(KeyboardInterrupt)):
                    stock.main(["--rule", rule, "--challenger"])
                self.assertFalse(path.exists())
                ledger = json.loads(challenger_path(path).read_text())
                self.assertIn(mint, ledger["agents"][stock.AGENTS[rule]]["positions"])
