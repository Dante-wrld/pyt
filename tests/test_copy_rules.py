"""copy-v1 and portfolio-v1 decide locally (no OpenAI call): copy a leader's
fresh buy unless the copy is late, and manage a copy-v1 position's exit."""
from __future__ import annotations

import json
import time

import pytest
from solana_launch_guard.agent_capital import CapitalBook
from solana_launch_guard.agent_cli import HunterRulesModel, shadow_once
from solana_launch_guard.agents import AgentRole

from test_hunter_shadow_strategy import MINT, candidate


def _signal(**changes):
    row = {"leader": "Rowdy", "leader_wallet": "W", "mint": MINT, "chain": "solana",
           "symbol": "AAA", "price": 0.9, "price_currency": "USD", "liquidity_usd": 50000,
           "price_move_since_entry_pct": 2.0, "quoted_at": time.time(),
           "detected_at": time.time() - 20}
    row.update(changes)
    return row


def _model():
    return HunterRulesModel()


def test_the_rules_model_has_no_api_fallback():
    assert not hasattr(HunterRulesModel(), "fallback")


def test_portfolio_v1_never_calls_a_model():
    out = _model().propose(role=AgentRole.PORTFOLIO_MANAGER,
                           context={"owned_position": {"mint": "X"}, "all_holdings": [1]})
    assert out["action"] == "HOLD" and "no model call" in out["thesis"]


def test_copy_v1_copies_a_fresh_leader_buy():
    out = _model().propose(role=AgentRole.COPY_TRADER,
                           context={"observed_leader_trade": _signal()})
    assert out["action"] == "BUY" and out["mint"] == MINT
    assert out["requested_usd"] == 5.0 and out["confidence"] >= 0.65
    assert "Rowdy" in out["thesis"]


@pytest.mark.parametrize("changes, why", [
    ({"detected_at": time.time() - 900}, "old"),                       # too late
    ({"price_move_since_entry_pct": 25.0}, "above"),                   # already ran: chasing
    ({"price_move_since_entry_pct": -30.0}, "below"),                  # leader is underwater
    ({"mint": ""}, "no leader signal"),
])
def test_copy_v1_holds_when_the_copy_is_late_or_bad(changes, why):
    out = _model().propose(role=AgentRole.COPY_TRADER,
                           context={"observed_leader_trade": _signal(**changes)})
    assert out["action"] == "HOLD" and why in out["thesis"]


def test_copy_v1_holds_without_a_signal():
    out = _model().propose(role=AgentRole.COPY_TRADER, context={"observed_leader_trade": {}})
    assert out["action"] == "HOLD"


def test_copy_thresholds_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("COPY_RULE_MAX_RISE_PCT", "30")
    out = _model().propose(role=AgentRole.COPY_TRADER,
                           context={"observed_leader_trade": _signal(price_move_since_entry_pct=25.0)})
    assert out["action"] == "BUY"


def _run(tmp_path, monkeypatch, leader, book=None, candidates=None):
    snap = tmp_path / "snapshot.json"
    snap.write_text(json.dumps({"generated_at": time.time(),
                                "candidates": candidates if candidates is not None
                                else [candidate(mint=MINT, price=0.9)]}))
    copy = tmp_path / "copy.json"
    copy.write_text(json.dumps({"generated_at": time.time(), "signals": [leader]}))
    monkeypatch.setenv("RECOMMENDATION_SNAPSHOT_PATH", str(snap))
    monkeypatch.setenv("PORTFOLIO_SNAPSHOT_PATH", str(tmp_path / "missing.json"))
    monkeypatch.setenv("AGENT_COPY_SIGNAL_PATH", str(copy))
    monkeypatch.setenv("AGENT_DECISION_LOG_PATH", str(tmp_path / "log.jsonl"))
    monkeypatch.setenv("FAST_PRICES_DB", str(tmp_path / "none.db"))
    book = book or CapitalBook(tmp_path / "capital.json")
    book.initialize(30)
    result = shadow_once(_model(), book, core_only=True)
    return result, book


def _copy_row(result):
    return next(r for r in result["agents"] if r["agent_id"] == "copy-v1")


def test_a_fresh_leader_buy_opens_a_copy_v1_position_without_any_model_call(tmp_path, monkeypatch):
    result, book = _run(tmp_path, monkeypatch, _signal())
    row = _copy_row(result)
    assert row["arbitration"]["approved"] is True, row["arbitration"]
    assert MINT in book.load()["agents"]["copy-v1"]["positions"]


def test_copy_v1_buys_a_token_that_is_not_on_the_board_using_the_signals_own_quote(tmp_path, monkeypatch):
    # The scorer rejected it, so no board quote: every copy buy used to be blocked.
    result, book = _run(tmp_path, monkeypatch, _signal(), candidates=[])
    row = _copy_row(result)
    assert row["arbitration"]["approved"] is True, row["arbitration"]
    position = book.load()["agents"]["copy-v1"]["positions"][MINT]
    assert position["entry_price"] == 0.9 and position["price_currency"] == "USD"


def test_an_off_board_copy_still_needs_liquidity_and_a_fresh_signal_quote(tmp_path, monkeypatch):
    result, book = _run(tmp_path, monkeypatch, _signal(liquidity_usd=800), candidates=[])
    assert _copy_row(result)["arbitration"]["approved"] is False
    result, book = _run(tmp_path, monkeypatch, _signal(quoted_at=time.time() - 60), candidates=[])
    row = _copy_row(result)
    assert row["arbitration"]["approved"] is False
    assert any("fresh watched quote" in r for r in row["arbitration"]["reasons"])
    assert not book.load()["agents"]["copy-v1"]["positions"]


def test_copy_v1_buy_is_blocked_by_the_post_exit_cooldown(tmp_path, monkeypatch):
    monkeypatch.setenv("HUNTER_REENTRY_COOLDOWN_MINUTES", "60")
    book = CapitalBook(tmp_path / "capital.json")
    book.initialize(30)
    book.reserve_shadow_buy(agent_id="copy-v1", mint=MINT, symbol="AAA", amount_usd=5,
                            entry_price=0.85, price_currency="USD")
    book.mark_shadow_position("copy-v1", MINT, 0.9)
    book.close_shadow_position("copy-v1", MINT)
    result, book = _run(tmp_path, monkeypatch, _signal(), book=book)
    row = _copy_row(result)
    assert row["arbitration"]["approved"] is False
    assert any("copy block: sold this mint" in r for r in row["arbitration"]["reasons"])


def test_copy_v1_buy_is_blocked_in_a_violent_moment(tmp_path, monkeypatch):
    import sqlite3
    db = tmp_path / "fast.db"
    now = time.time()
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE jup_prices (at REAL, latency_ms REAL, mint TEXT, price REAL, block_id INT)")
    prices = [1.0, 1.3, 0.9, 1.2, 0.8, 1.1, 0.7]
    c.executemany("INSERT INTO jup_prices VALUES (?, 50, ?, ?, NULL)",
                  [(now - 30 + 5 * i, MINT, p) for i, p in enumerate(prices)])
    c.commit(); c.close()
    monkeypatch.setattr("solana_launch_guard.agent_cli.recent_volatility",
                        lambda path, mint, at, **k: 22.0)
    result, book = _run(tmp_path, monkeypatch, _signal())
    row = _copy_row(result)
    assert row["arbitration"]["approved"] is False
    assert any("copy block: 30-second volatility" in r for r in row["arbitration"]["reasons"])
    assert not book.load()["agents"]["copy-v1"]["positions"]


def test_a_copy_v1_position_is_marked_and_exited_by_the_hunter_rules(tmp_path, monkeypatch):
    book = CapitalBook(tmp_path / "capital.json")
    book.initialize(30)
    book.reserve_shadow_buy(agent_id="copy-v1", mint=MINT, symbol="AAA", amount_usd=5,
                            entry_price=1.0, price_currency="USD")
    # the board now quotes it 40% down: the hard stop (20%) must close the copy-v1 position
    monkeypatch.setenv("HUNTER_SHADOW_IGNORE_FREEZE", "true")
    result, book = _run(tmp_path, monkeypatch, _signal(mint="OTHER" * 8 + "OOOO"),
                        book=book, candidates=[candidate(mint=MINT, price=0.6)])
    account = book.load()["agents"]["copy-v1"]
    assert MINT not in account["positions"] and len(account["completed_trades"]) == 1
    assert account["completed_trades"][0]["return_pct"] < -20


# --- fresh Jupiter prices, copy exits and the faster loop ---------------------------

def _fake_jupiter(monkeypatch, prices):
    monkeypatch.setenv("COPY_RULE_FRESH_PRICE", "1")
    monkeypatch.setattr("solana_launch_guard.agent_cli.jupiter_prices",
                        lambda mints: {m: prices[m] for m in mints if m in prices})


def test_the_copy_rule_uses_the_fresh_price_not_the_boards_stale_one(tmp_path, monkeypatch):
    # the board quote says +2% since the leader's fill (fill = 0.9 / 1.02), but Jupiter
    # shows the token already ran: 1.0 is +13% over that fill, past the +10% limit
    _fake_jupiter(monkeypatch, {MINT: 1.0})
    result, book = _run(tmp_path, monkeypatch, _signal(price=0.9, price_move_since_entry_pct=2.0))
    row = _copy_row(result)
    assert row["proposal"]["action"] == "HOLD" and "above" in row["proposal"]["thesis"]
    assert not book.load()["agents"]["copy-v1"]["positions"]


def test_a_copy_buy_fills_at_the_fresh_price(tmp_path, monkeypatch):
    _fake_jupiter(monkeypatch, {MINT: 0.92})                     # +4.3% over the leader's fill
    result, book = _run(tmp_path, monkeypatch, _signal(price=0.9, price_move_since_entry_pct=2.0))
    assert _copy_row(result)["arbitration"]["approved"] is True
    assert book.load()["agents"]["copy-v1"]["positions"][MINT]["entry_price"] == 0.92


def test_a_copy_position_takes_profit_at_15_percent_on_the_fresh_price(tmp_path, monkeypatch):
    book = CapitalBook(tmp_path / "capital.json")
    book.initialize(30)
    book.reserve_shadow_buy(agent_id="copy-v1", mint=MINT, symbol="AAA", amount_usd=5,
                            entry_price=1.0, price_currency="USD")
    _fake_jupiter(monkeypatch, {MINT: 1.2})                      # the board still quotes 0.9
    _run(tmp_path, monkeypatch, _signal(mint="OTHER" * 8 + "OOOO"), book=book)
    account = book.load()["agents"]["copy-v1"]
    assert MINT not in account["positions"]
    assert account["completed_trades"][0]["return_pct"] > 15


def test_a_copy_position_stops_at_10_percent_not_the_hunter_20(tmp_path, monkeypatch):
    book = CapitalBook(tmp_path / "capital.json")
    book.initialize(30)
    book.reserve_shadow_buy(agent_id="copy-v1", mint=MINT, symbol="AAA", amount_usd=5,
                            entry_price=1.0, price_currency="USD")
    _fake_jupiter(monkeypatch, {MINT: 0.88})
    _run(tmp_path, monkeypatch, _signal(mint="OTHER" * 8 + "OOOO"), book=book)
    account = book.load()["agents"]["copy-v1"]
    assert MINT not in account["positions"] and account["completed_trades"][0]["return_pct"] < -10


def test_the_shadow_loop_refuses_an_interval_under_five_seconds(tmp_path):
    from solana_launch_guard.agent_cli import shadow_core_loop

    with pytest.raises(ValueError):
        shadow_core_loop(CapitalBook(tmp_path / "capital.json"), interval_seconds=4)


def test_jupiter_prices_never_raise(monkeypatch):
    from solana_launch_guard import jupiter_quotes

    class Boom:
        def fetch(self, mints):
            raise OSError("429")

    monkeypatch.setattr(jupiter_quotes, "_SYNC_FETCHER", Boom())
    assert jupiter_quotes.jupiter_prices(["A"]) == {}
    assert jupiter_quotes.jupiter_prices([]) == {}

    class Ok:
        def fetch(self, mints):
            return {"A": {"usdPrice": 2.5, "blockId": 1}}

    monkeypatch.setattr(jupiter_quotes, "_SYNC_FETCHER", Ok())
    assert jupiter_quotes.jupiter_prices(["A", "B"]) == {"A": 2.5}


def test_a_hunter_position_on_a_token_that_left_the_board_is_exited_from_jupiter(tmp_path, monkeypatch):
    book = CapitalBook(tmp_path / "capital.json")
    book.initialize(30)
    book.reserve_shadow_buy(agent_id="hunter-v1", mint=MINT, symbol="AAA", amount_usd=5,
                            entry_price=1.0, price_currency="USD", entry_liquidity_usd=50000)
    _fake_jupiter(monkeypatch, {MINT: 0.7})                      # -30%: the hard stop
    monkeypatch.setenv("HUNTER_SHADOW_IGNORE_FREEZE", "true")
    # the board no longer lists the token at all
    _run(tmp_path, monkeypatch, _signal(mint="OTHER" * 8 + "OOOO"), book=book,
         candidates=[candidate(mint="Z" * 44, price=0.5)])
    account = book.load()["agents"]["hunter-v1"]
    assert MINT not in account["positions"], account["positions"]
    assert account["completed_trades"][0]["return_pct"] < -20


def test_without_jupiter_an_off_board_hunter_position_still_holds(tmp_path, monkeypatch):
    book = CapitalBook(tmp_path / "capital.json")
    book.initialize(30)
    book.reserve_shadow_buy(agent_id="hunter-v1", mint=MINT, symbol="AAA", amount_usd=5,
                            entry_price=1.0, price_currency="USD", entry_liquidity_usd=50000)
    _fake_jupiter(monkeypatch, {})                               # Jupiter has no price
    _run(tmp_path, monkeypatch, _signal(mint="OTHER" * 8 + "OOOO"), book=book,
         candidates=[candidate(mint="Z" * 44, price=0.5)])
    assert MINT in book.load()["agents"]["hunter-v1"]["positions"]
