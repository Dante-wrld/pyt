import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.export_signals import export, sample
from solana_launch_guard.holdout import cohorts


class ExportTests(unittest.TestCase):
    def test_spread(self):
        self.assertEqual(sample(list(range(101)), 3), [0, 50, 100])

    def test_replay(self):
        with TemporaryDirectory() as folder:
            source = Path(folder) / "archive.db"
            target = Path(folder) / "signals.db"
            db = sqlite3.connect(source)
            db.executescript("""
                CREATE TABLE tracked_decisions(source,label,mint,decided_at);
                CREATE TABLE observations(id INTEGER PRIMARY KEY,mint,observed_at,
                                          price_usd,liquidity_usd,found);
                CREATE INDEX quotes ON observations(mint,observed_at);
                INSERT INTO tracked_decisions VALUES
                  ('signal','BUY NOW','a',1),('signal','BUY NOW','a',2),
                  ('signal','BUY NOW','b',1),('signal','BUY NOW','c',1),
                  ('scored','CORE','a',1),('scored','REJECT','d',1);
                INSERT INTO observations VALUES
                  (1,'a',1,1,1000,1),(2,'a',61,2,2000,1),
                  (3,'b',901,1,2000,1),(4,'c',1,1,0,1),
                  (5,'d',200000,1,2000,1);
            """)
            db.close()
            original = source.read_bytes()
            export(source, target)
            self.assertEqual(original, source.read_bytes())
            with self.assertRaises(FileExistsError):
                export(source, target)
            out = sqlite3.connect(target)
            try:
                self.assertEqual(out.execute(
                    "SELECT COUNT(*) FROM observations"
                ).fetchone(), (5,))
                train, test, skipped = cohorts(out, "signal", "BUY NOW", 0)
                self.assertEqual((len(train), len(test)), (0, 1))
                self.assertEqual(skipped["no_entry_test"], 2)
                self.assertEqual(len(test[0].observations), 2)
            finally:
                out.close()
