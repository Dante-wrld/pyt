import unittest

from solana_launch_guard.grad_take_shadow import rugcheck_risk_reason
from solana_launch_guard.rugcheck_log import pretrade_risk, summarise


class RiskTests(unittest.TestCase):
    def test_rugged_even_without_named_risks(self):
        reason = rugcheck_risk_reason({"rc_risks": [], "rc_rugged": True})
        self.assertIn("rugged", reason or "")
        self.assertTrue(rugcheck_risk_reason({"rc_risks": "broken"}))
        self.assertTrue(rugcheck_risk_reason(
            {"rc_risks": [" high MARKET cap per holder :warn"]}
        ))
        self.assertIsNone(rugcheck_risk_reason({"rc_risks": []}))

    def test_missing_risks_or_holdings(self):
        self.assertEqual(summarise({"score_normalised": 0}), {})
        self.assertEqual(summarise({"score_normalised": 1, "risks": [{}]}), {})
        raw = {"score_normalised": 1, "risks": [], "rugged": False}
        report = dict(summarise(raw), rc_received_at=99)
        self.assertEqual(pretrade_risk(report, 100)["state"], "unknown")

    def test_timing_and_insiders(self):
        raw = {
            "score_normalised": 1, "risks": [], "rugged": False,
            "topHolders": [{"owner": "a", "amount": 50, "pct": 5}],
            "insiderNetworks": [{"currentHolding": 110}],
        }
        report = dict(summarise(raw), rc_received_at=99)
        self.assertEqual(pretrade_risk(report, 100)["flags"], ["rc_insider_pct"])
        for now in (98, 190):
            self.assertEqual(pretrade_risk(report, now)["state"], "unknown")
        report["rc_insider_pct"] = 3
        self.assertEqual(pretrade_risk(report, 100)["state"], "unflagged")
        report["rc_risks"] = ["Freeze Authority:danger"]
        self.assertEqual(pretrade_risk(report, 100)["state"], "flagged")

    def test_score_excludes_late_reports_and_groups_partial_fills(self):
        import json
        import tempfile
        from pathlib import Path

        from scripts.score_pretrade_risk import read_predictions, score

        opened = "2026-01-01T00:00:00+00:00"
        row = {"mint": "a", "agent": "paper", "opened_at": opened}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "signals.jsonl"
            with path.open("w") as handle:
                for mint, when in (("a", 1), ("b", 2000000000)):
                    risk = {"state": "flagged", "version": 1, "assessed_at": when}
                    print(json.dumps(dict(row, mint=mint, pretrade_risk=risk)), file=handle)
            predictions = read_predictions(path)
        trade = dict(row, entry_value_usd=5, realized_pnl_usd=-2)
        result = score("paper", [dict(trade, position_closed=False), trade,
                                 dict(trade, mint="b")], predictions)
        self.assertEqual(result["unscored"], 1)
        self.assertEqual(result["flagged_loss_ge_20pct"], 1)
        self.assertEqual(result["flagged_net_usd"], -4)
