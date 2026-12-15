import sqlite3
import unittest

from solana_launch_guard.signal_audit import audit


class SignalAuditTests(unittest.TestCase):
    def test_first_before_filtering(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE tracked_decisions(source,source_id,mint,decided_at,label);
            CREATE TABLE observations(id,mint,observed_at,price_usd,
                                      liquidity_usd,found);
            INSERT INTO tracked_decisions VALUES
                ('signal',1,'a',1,'X'), ('signal',2,'a',500,'Y'),
                ('signal',3,'b',1,'X'), ('signal',4,'b',2,'Y');
            INSERT INTO observations VALUES
                (1,'a',500,1,2000,1), (2,'b',2,1,2000,1),
                (3,'b',603,0.02,2000,1), (4,'end',100000,NULL,NULL,0);
        """)
        result = audit(db)["first_signal"]
        self.assertEqual(result["entries"], 1)
        self.assertEqual(result["unique_mints"], 2)
        self.assertEqual(result["median_next_usable_seconds"], 601)
        self.assertEqual(result["stop_drops_at_least_90pct"], {"X": 1})
