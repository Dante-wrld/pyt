import sqlite3
import unittest

from solana_launch_guard.evaluation import Observation, TrackedDecision
from solana_launch_guard.holdout import BASE, COSTS, cohorts, pnl, study


def sample(*prices: float) -> list[TrackedDecision]:
    path = tuple(Observation(i, p, 5000, True) for i, p in enumerate(prices))
    return [TrackedDecision("s", str(i), 0, "a", (), path) for i in range(100)]


class HoldoutTests(unittest.TestCase):
    def test_boundaries(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE tracked_decisions(source, label, mint, decided_at);
            CREATE TABLE observations(
                id, mint, observed_at, price_usd, liquidity_usd, found
            );
            INSERT INTO tracked_decisions VALUES
                ('s','a','old',0), ('s','a','old',100001),
                ('s','a','overlap',99999), ('s','a','new',100000),
                ('s','a','late',199990), ('s','a','missing',1);
            INSERT INTO observations VALUES
                (1,'old',0,1,5000,1), (2,'old',100001,5,5000,1),
                (3,'new',100000,1,5000,1), (4,'late',200000,1,5000,1);
        """)
        train, test, counts = cohorts(db, "s", "a", 100000)
        self.assertEqual([d.mint for d in train], ["old"])
        self.assertEqual(len(train[0].observations), 1)
        self.assertEqual([d.mint for d in test], ["new"])
        self.assertEqual(counts, {"purged": 1, "immature": 1, "no_entry_train": 1})

    def test_missing_exit(self):
        self.assertEqual(pnl(sample(1, 1.1), BASE, COSTS[0]), [-5] * 100)

    def test_no_edge(self):
        self.assertEqual(study(sample(1, 0.5), [])["status"], "no_train_candidate")

    def test_reversal(self):
        # Prefer an early partial on retracements, then test on stronger rallies.
        train = sample(1, 1.19, 1.21, 1.06)
        self.assertEqual(study(train, train[:99])["status"], "insufficient")
        self.assertEqual(study(train, train)["status"], "paper_only")
        result = study(train, sample(1, 1.19, 1.9, 1.6))
        self.assertEqual(result["selected"], "half_at_15")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(study(train, sample(1, 0.5))["status"], "failed")
