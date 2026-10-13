from __future__ import annotations

from solana_launch_guard.rug_stats import break_even_rate, rug_summary, upper_bound, verdict


def test_upper_bound_matches_the_rule_of_three_for_no_rugs():
    assert abs(upper_bound(0, 59) - 0.0497) < 0.002           # 59 clean trades: just under 5%
    assert abs(upper_bound(0, 18) - 0.153) < 0.003
    assert upper_bound(1, 71) > upper_bound(0, 71) and upper_bound(0, 100) < upper_bound(0, 50)
    assert upper_bound(0, 0) == 1.0 and upper_bound(5, 5) == 1.0


def test_break_even_rate_is_how_many_winners_one_rug_costs():
    assert abs(break_even_rate(0.34, 8.17) - 0.0399) < 0.001
    assert break_even_rate(0.0, 8.0) == 0.0


def test_a_book_with_one_rug_in_71_trades_is_unproven():
    returns = [4.5] * 70 + [-82.0]
    pnl = [0.34] * 70 + [-8.17]
    s = rug_summary(returns, pnl)
    assert s["rugs"] == 1 and s["trades"] == 71 and abs(s["rate"] - 1 / 71) < 1e-9
    assert verdict(s) == "unproven"                             # the upper bound (6.5%) is above break-even (3.9%)
    clean = rug_summary([4.5] * 150, [0.34] * 150)
    assert verdict(clean) == "under break-even"
    assert verdict(rug_summary([], [])) == "no trades"
