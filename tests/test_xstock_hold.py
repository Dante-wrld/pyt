"""xstock-hold-v1 / xstock-guard-v1: paper holding books on tokenized stocks."""
from solana_launch_guard.xstock_hold_shadow import Ledger, guard_wants_to_hold


def test_guard_holds_until_a_drop_from_the_peak_and_rebuys_above_the_average():
    assert guard_wants_to_hold(True, 95.0, 100.0, [], drop_pct=20, rebuy_hours=3)          # 5% under the peak: keep
    assert not guard_wants_to_hold(True, 79.0, 100.0, [], drop_pct=20, rebuy_hours=3)      # 21% under: sell
    assert not guard_wants_to_hold(False, 90.0, None, [100.0, 95.0], drop_pct=20, rebuy_hours=3)   # not enough history
    assert not guard_wants_to_hold(False, 90.0, None, [100.0, 95.0, 92.0], drop_pct=20, rebuy_hours=3)  # under the average
    assert guard_wants_to_hold(False, 99.0, None, [100.0, 95.0, 92.0], drop_pct=20, rebuy_hours=3)      # above it: rebuy


def test_ledger_charges_half_the_cost_each_way_and_keeps_the_book_shape(tmp_path):
    book = Ledger(tmp_path / "b.json", "xstock-guard-v1", 200.0)
    book.buy("NVDAx", "M", 100.0, 10.0, 0.5)
    assert abs(book.agent["positions"]["M"]["units"] - 100.0 * 0.9975 / 10.0) < 1e-9
    assert abs(book.value({"M": 10.0}) - (100.0 + 99.75)) < 1e-9
    t = book.sell("M", 11.0, 0.5, "test")
    assert abs(t["exit_value_usd"] - 9.975 * 11.0 * 0.9975) < 1e-9 and t["return_pct"] > 9
    assert book.agent["completed_trades"][-1]["closed_at"] and book.agent["stock_cash_usd"]["M"] == t["exit_value_usd"]
    book.save()
    again = Ledger(tmp_path / "b.json", "xstock-guard-v1", 200.0)
    assert again.agent["completed_trades"][0]["symbol"] == "NVDAx"
