from solana_launch_guard.swap_quote_watch import buy_quote, compare_entry, compare_exit, sell_quote


def test_buy_and_sell_quotes_turn_jupiter_answers_into_prices():
    calls = []

    def get(url):
        calls.append(url)
        if "inputMint=So111" in url:                     # $10 at $100/SOL = 0.1 SOL = 100,000,000 lamports
            return {"outAmount": "5000000000", "priceImpactPct": "0.004", "routePlan": [{"swapInfo": {"label": "Pump.fun Amm"}}]}
        return {"outAmount": "95000000", "priceImpactPct": "0.01"}
    q = buy_quote("MINT", 10.0, 100.0, get=get)
    assert "amount=100000000" in calls[0] and q["tokens_raw"] == 5_000_000_000
    assert abs(q["eff_price_usd"] - 10.0 / 5000.0) < 1e-12 and abs(q["impact_pct"] - 0.4) < 1e-9 and q["route"] == ["Pump.fun Amm"]
    s = sell_quote("MINT", q["tokens_raw"], 100.0, get=get)
    assert abs(s["usd_out"] - 9.5) < 1e-9


def test_comparisons_show_the_gap_against_the_paper_fill():
    entry = compare_entry({"entry_price": 0.002}, {"eff_price_usd": 0.00201})
    assert abs(entry["entry_gap_pct"] - 0.5) < 1e-6                         # live pays 0.5% more per token
    assert compare_entry({"entry_price": 0}, {"eff_price_usd": 1.0})["entry_gap_pct"] is None
    ex = compare_exit({"realized_pnl_usd": 0.40, "return_pct": 4.0}, 10.0, 10.25)
    assert ex["live_pnl_usd"] == 0.25 and ex["live_minus_paper_usd"] == -0.15
    assert compare_exit({"realized_pnl_usd": -8.0}, 10.0, None)["live_pnl_usd"] is None   # no route (drained pool)
