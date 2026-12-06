import importlib.util
import json
from pathlib import Path

import pytest
from solana_launch_guard import wallet_watch as ww

SPEC = importlib.util.spec_from_file_location(
    "wallet_report", Path(__file__).resolve().parent.parent / "scripts" / "wallet_report.py")
wallet_report = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(wallet_report)


def acct(mint, amount):
    return {"account": {"data": {"parsed": {"info": {"mint": mint, "tokenAmount": {"uiAmount": amount}}}}}}


def pair(mint, price, liq, sym="TOK", vol24=1000.0, buys=10, sells=5):
    return {"baseToken": {"address": mint, "symbol": sym}, "priceUsd": str(price), "liquidity": {"usd": liq},
            "marketCap": 1e6, "volume": {"h1": vol24 / 24, "h24": vol24}, "priceChange": {"h1": 1.0, "h24": -2.0},
            "txns": {"h1": {"buys": 2, "sells": 1}, "h24": {"buys": buys, "sells": sells}}, "pairAddress": "P" + mint,
            "dexId": "raydium"}


def test_balances_sum_both_programs_and_skip_empty_accounts():
    calls = []

    def rpc(method, params):
        calls.append(params[1]["programId"])
        if params[1]["programId"] == ww.TOKEN_PROGRAMS[0]:
            return {"value": [acct("A", 5.0), acct("A", 2.5), acct("B", 0)]}
        return {"value": [acct("C", 1.0)]}

    assert ww.wallet_balances("OWNER", rpc) == {"A": 7.5, "C": 1.0}
    assert calls == list(ww.TOKEN_PROGRAMS)


def test_markets_take_the_deepest_pair_and_batch_by_30():
    urls = []

    def get(url):
        urls.append(url)
        return [pair("M0", 1.0, 100.0), pair("M0", 1.1, 900.0)] if "M0" in url else []

    found = ww.markets([f"M{i}" for i in range(31)], get)
    assert found["M0"]["liquidity"]["usd"] == 900.0 and len(urls) == 2


def test_alerts_on_hour_drop_and_liquidity_pull_only():
    row = ww.snapshot_row(10_000.0, "A", 100.0, pair("A", 0.6, 4000.0))
    hour_ago = ww.snapshot_row(10_000.0 - 3600, "A", 100.0, pair("A", 1.0, 10_000.0))
    reasons = ww.alert_reasons(row, [hour_ago], drop_pct=30, liq_pct=50)
    assert len(reasons) == 2 and "down 40%" in reasons[0] and "liquidity down 60%" in reasons[1]
    calm = ww.snapshot_row(10_000.0, "A", 100.0, pair("A", 0.95, 9500.0))
    assert ww.alert_reasons(calm, [hour_ago], drop_pct=30, liq_pct=50) == []


def test_cycle_logs_holdings_above_the_floor_and_alerts_once_an_hour(tmp_path):
    log = tmp_path / "w.jsonl"
    old = ww.snapshot_row(10_000.0 - 3600, "A", 100.0, pair("A", 1.0, 10_000.0, "AAA"))
    log.write_text(json.dumps(old) + "\n")

    def rpc(method, params):
        return {"value": [acct("A", 100.0), acct("DUST", 1.0)]} if params[1]["programId"] == ww.TOKEN_PROGRAMS[0] else {}

    def get(url):
        return [pair("A", 0.5, 10_000.0, "AAA"), pair("DUST", 0.01, 50.0, "DST")]

    sent, alerted = [], {}
    rows = ww.cycle("OWNER", rpc, get, now=10_000.0, log_path=log, min_usd=0.5, drop_pct=30, liq_pct=50,
                    alerted=alerted, alert=sent.append)
    assert [r["symbol"] for r in rows] == ["AAA"] and rows[0]["value_usd"] == 50.0
    assert len(sent) == 1 and "AAA down 50%" in sent[0]
    ww.cycle("OWNER", rpc, get, now=10_600.0, log_path=log, min_usd=0.5, drop_pct=30, liq_pct=50,
             alerted=alerted, alert=sent.append)
    assert len(sent) == 1                                   # no second alert within the hour
    assert len(log.read_text().splitlines()) == 3


def test_report_summary_shows_best_moment_and_what_changed():
    rows = [ww.snapshot_row(t, "A", 10.0, pair("A", p, liq, "AAA", vol, b, s))
            for t, p, liq, vol, b, s in [(1, 1.0, 5000, 20000, 300, 100), (2, 2.0, 8000, 90000, 900, 300),
                                         (3, 0.5, 3000, 4000, 80, 160)]]
    s = wallet_report.summarize(rows)
    assert s["best_at"] == 2 and s["from_best_pct"] == pytest.approx(-75.0)
    assert s["vol_ratio"] == pytest.approx(4000 / 90000) and s["buy_sell_best"] == 3.0 and s["buy_sell_now"] == 0.5
    assert wallet_report.summarize([]) is None
