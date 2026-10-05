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
