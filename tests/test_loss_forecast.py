import unittest
from dataclasses import replace

from solana_launch_guard.loss_forecast import WINDOW, Example, metrics, walk


class ForecastTests(unittest.TestCase):
    def test_future_and_current_outcomes_cannot_change_prediction(self):
        rows = [Example(i * 100, 5000 + i, i, None, i % 2 * 2 - 1, -1.2)
                for i in range(30)]
        now = rows[-1].at + WINDOW
        current = Example(now, 8000, 0, None, -3, -4)
        self.assertEqual(list(walk(rows + [current])), [])
        current = replace(current, at=now + 1)
        prediction = list(walk(rows + [current]))[0][1]
        future = replace(current, at=now + 100, net=2)
        later = list(walk(rows + [replace(current, net=3), future]))
        self.assertEqual(prediction, later[0][1])

    def test_all_skipped_reports_missed_winner(self):
        winner = Example(0, 5000, 0, None, 2, 1)
        loss = replace(winner, net=-1)
        result = metrics([(winner, True), (loss, True)])
        self.assertEqual(result["kept"], 0)
        self.assertEqual(result["winners_skipped"], 1)
        self.assertEqual(result["severe_flagged"], 1)
