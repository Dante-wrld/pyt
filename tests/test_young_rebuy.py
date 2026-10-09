"""young-rebuy-v1: re-buy a stopped-out token after its pullback bounces."""
from __future__ import annotations

import pytest
from solana_launch_guard.young_rebuy import (
    REBUY_DECISION,
    RebuyConfig,
    RebuyWatcher,
    execute_rebuy,
)
from solana_launch_guard.young_trail_shadow import (
    REBUY_AGENT_ID,
    YoungRebuyCapitalBook,
)

M = "R" * 44
T0 = 1_800_000_000.0


def _watcher(tmp_path=None, **cfg):
    path = tmp_path / "watches.json" if tmp_path else None
    return RebuyWatcher(RebuyConfig(**cfg), path)


def _stop(w, **changes):
    args = dict(mint=M, symbol="RRR", exit_price=1.0, exit_at=T0, return_pct=-11.0,
                was_rebuy=False)
    args.update(changes)
    return w.on_exit(**args)


def test_defaults_come_from_the_environment_and_are_validated(monkeypatch):
    config = RebuyConfig.from_env()
    assert (config.window_minutes, config.min_pullback_pct, config.max_pullback_pct,
            config.bounce_pct, config.min_loss_pct, config.max_loss_pct) == (60.0, 5.0, 60.0, 10.0, 9.0, 40.0)
    monkeypatch.setenv("YOUNG_REBUY_BOUNCE_PCT", "0")
    with pytest.raises(ValueError):
        RebuyConfig.from_env()
    monkeypatch.setenv("YOUNG_REBUY_BOUNCE_PCT", "10")
    monkeypatch.setenv("YOUNG_REBUY_MAX_LOSS_PCT", "5")
    with pytest.raises(ValueError):
        RebuyConfig.from_env()
    monkeypatch.setenv("YOUNG_REBUY_MAX_LOSS_PCT", "40")
    monkeypatch.setenv("YOUNG_REBUY_MAX_PULLBACK_PCT", "3")
    with pytest.raises(ValueError):
        RebuyConfig.from_env()


def test_only_a_real_loss_that_is_not_a_rebuy_starts_a_watch():
    w = _watcher()
    assert _stop(w, return_pct=-4.0) is False                 # small loss: not a stop-out
    assert _stop(w, was_rebuy=True) is False                  # no chains of re-buys
    assert _stop(w, exit_price=0) is False
    assert _stop(w, return_pct=-96.0) is False                # a rug sold at -96%: nothing to re-buy
    assert _stop(w, return_pct=-41.0) is False
    assert _stop(w) is True and w.active
    assert _stop(w) is False                                  # already watching it


def test_it_buys_once_the_pullback_has_bounced_off_its_low():
    w = _watcher()
    _stop(w)
    assert w.step({M: 0.97}, T0 + 5) == []                    # only 3% under the exit: no pullback yet
    assert w.step({M: 0.90}, T0 + 10) == []                   # 10% under: pullback, no bounce
    assert w.step({M: 0.95}, T0 + 15) == []                   # +5.6% off the 0.90 low: not enough
    (trigger,) = w.step({M: 0.99}, T0 + 20)                   # +10% off the low
    assert trigger["mint"] == M and trigger["price"] == 0.99 and trigger["low"] == 0.90
    assert trigger["pullback_pct"] == pytest.approx(10.0)
    assert not w.active                                       # one re-buy per stop-out


def test_a_fall_past_the_rug_limit_drops_the_watch():
    w = _watcher()
    _stop(w)
    assert w.step({M: 0.35}, T0 + 5) == [] and not w.active   # 65% under the exit
    assert w.step({M: 0.90}, T0 + 10) == []                   # a later bounce is ignored


def test_the_watch_expires_after_the_window():
    w = _watcher(window_minutes=10)
    _stop(w)
    assert w.step({M: 0.90}, T0 + 100) == []
    assert w.step({M: 0.99}, T0 + 700) == [] and not w.active


def test_missing_prices_leave_the_watch_waiting():
    w = _watcher()
    _stop(w)
    assert w.step({}, T0 + 5) == [] and w.active
    assert w.step({M: 0.0}, T0 + 10) == [] and w.active


def test_the_low_is_tracked_across_steps_and_restarts(tmp_path):
    w = _watcher(tmp_path)
    _stop(w)
    w.step({M: 0.90}, T0 + 5)
    again = _watcher(tmp_path)                                # a restarted process
    assert again.active and again.watches[M]["low"] == 0.90
    assert again.step({M: 0.99}, T0 + 10)                     # still triggers off the saved low


def test_execute_rebuy_opens_a_paper_position_marked_as_a_rebuy(tmp_path):
    book = YoungRebuyCapitalBook(tmp_path / "rebuy.json")
    book.initialize(40)
    trigger = {"mint": M, "symbol": "RRR", "price": 0.99}
    position = execute_rebuy(book, REBUY_AGENT_ID, trigger, order_usd=10.0, max_open=4)
    assert position is not None
    held = book.load()["agents"][REBUY_AGENT_ID]["positions"][M]
    assert held["allocated_usd"] == 10.0 and held["entry_price"] == 0.99
    assert held["decision"] == REBUY_DECISION
    assert execute_rebuy(book, REBUY_AGENT_ID, trigger, order_usd=10.0, max_open=4) is None   # already held


def test_execute_rebuy_respects_the_slot_and_cash_limits(tmp_path):
    book = YoungRebuyCapitalBook(tmp_path / "rebuy2.json")
    book.initialize(40)
    for i in range(4):
        assert execute_rebuy(book, REBUY_AGENT_ID,
                             {"mint": f"{i}" * 44, "symbol": "X", "price": 1.0},
                             order_usd=10.0, max_open=4)
    assert execute_rebuy(book, REBUY_AGENT_ID, {"mint": M, "symbol": "X", "price": 1.0},
                         order_usd=10.0, max_open=4) is None                # no free slot


# --- the whole loop: stop-out -> watch -> bounce -> re-buy -------------------------------

def test_the_loop_stops_out_watches_and_rebuys(tmp_path, monkeypatch):
    import json
    import time

    from solana_launch_guard import wide_shadow, young_trail_shadow as shadow

    mint = "Q" * 44
    book_path = tmp_path / "rebuy_loop.json"
    book = YoungRebuyCapitalBook(book_path)
    book.initialize(40)
    book.reserve_shadow_buy(agent_id=REBUY_AGENT_ID, mint=mint, symbol="QQQ", amount_usd=10.0,
                            entry_price=1.0, price_currency="USD", max_order_usd=10.0)
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps({"generated_at": time.time(), "candidates": []}))
    monkeypatch.setenv("RECOMMENDATION_SNAPSHOT_PATH", str(snapshot))
    monkeypatch.setenv("YOUNG_REBUY_WATCH_PATH", str(tmp_path / "watches.json"))
    monkeypatch.setenv("ENTRY_VENUE_LOOKUP", "0")
    monkeypatch.setattr("solana_launch_guard.eval_cli._load_dotenv", lambda: None)
    wide_shadow._STEP_BREACHES.clear()
    prices = {"now": 0.0}

    class FakeJupiter:
        def __init__(self):
            self.board_rows = {}

        async def quotes(self, mints):
            return {m: {"price": prices["now"], "price_currency": "USD"} for m in mints}

        async def entry_price(self, mint):
            return None

    monkeypatch.setattr(shadow, "JupiterQuotes", FakeJupiter)
    monkeypatch.setattr(shadow, "jupiter_prices",
                        lambda mints: {m: prices["now"] for m in mints})

    def run():
        shadow.main(["--variant", "rebuy", "--once", "--book", str(book_path)])

    def account():
        return RebuyAccount(book_path)

    prices["now"] = 0.88            # under the -10% stop (floor 0.90), not a deep gap: poll 1
    run()
    assert mint in account().positions
    run()                           # poll 2: sold
    assert mint not in account().positions
    watches = json.loads((tmp_path / "watches.json").read_text())
    assert mint in watches and watches[mint]["exit_price"] == pytest.approx(0.88)
    prices["now"] = 0.80            # the pullback keeps going: new low
    run()
    assert json.loads((tmp_path / "watches.json").read_text())[mint]["low"] == pytest.approx(0.80)
    prices["now"] = 0.89            # +11% off the low, 9% under the exit... pullback >= 5%: buy
    run()
    held = account().positions
    assert mint in held and held[mint]["decision"] == REBUY_DECISION
    assert held[mint]["entry_price"] == pytest.approx(0.89)
    assert mint not in json.loads((tmp_path / "watches.json").read_text())


class RebuyAccount:
    def __init__(self, path):
        import json
        self.data = json.loads(path.read_text())["agents"][REBUY_AGENT_ID]
        self.positions = self.data.get("positions", {})


# --- young-combo-v1: watch after wins too, in a band of peaks ------------------------------

def _combo(tmp_path=None):
    return RebuyWatcher(RebuyConfig.combo_from_env(), tmp_path / "combo.json" if tmp_path else None)


def test_the_combo_rules_default_and_validate(monkeypatch):
    config = RebuyConfig.combo_from_env()
    assert (config.window_minutes, config.min_pullback_pct, config.max_pullback_pct, config.bounce_pct,
            config.max_loss_pct, config.watch_wins, config.min_peak_pct, config.max_peak_pct) == (
        60.0, 10.0, 60.0, 10.0, 40.0, True, 10.0, 30.0)
    monkeypatch.setenv("YOUNG_COMBO_REBUY_MAX_PEAK_PCT", "5")
    with pytest.raises(ValueError):
        RebuyConfig.combo_from_env()
    assert RebuyConfig.from_env().watch_wins is False             # young-rebuy-v1 is unchanged


def test_the_combo_watches_wins_and_losses_that_ran_but_not_big_pumps():
    w = _combo()
    assert _stop(w, return_pct=+13.8, peak_pct=18.0) is True       # a +15% take that peaked +18%
    w = _combo()
    assert _stop(w, return_pct=-11.0, peak_pct=15.0) is True       # ran to +15% then stopped us out
    w = _combo()
    assert _stop(w, return_pct=-11.0, peak_pct=4.0) is False       # never worked: no re-buy
    assert _stop(w, return_pct=+13.8, peak_pct=45.0) is False      # a big pump: a different strategy
    assert _stop(w, return_pct=+13.8, peak_pct=None) is False      # no peak known: no evidence
    assert _stop(w, return_pct=-55.0, peak_pct=20.0) is False      # the sale itself was a collapse
    assert _stop(w, return_pct=+13.8, peak_pct=18.0, was_rebuy=True) is False


def test_young_rebuys_rule_ignores_the_peak():
    w = _watcher()
    assert _stop(w, peak_pct=2.0) is True                          # a stop-out is watched whatever its peak


def test_the_combo_loop_takes_profit_watches_and_rebuys(tmp_path, monkeypatch):
    import json
    import time

    from solana_launch_guard import wide_shadow, young_trail_shadow as shadow
    from solana_launch_guard.young_trail_shadow import COMBO_AGENT_ID, YoungComboCapitalBook

    mint = "C" * 44
    book_path = tmp_path / "combo_loop.json"
    book = YoungComboCapitalBook(book_path)
    book.initialize(40)
    book.reserve_shadow_buy(agent_id=COMBO_AGENT_ID, mint=mint, symbol="CCC", amount_usd=10.0,
                            entry_price=1.0, price_currency="USD", max_order_usd=10.0)
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps({"generated_at": time.time(), "candidates": []}))
    monkeypatch.setenv("RECOMMENDATION_SNAPSHOT_PATH", str(snapshot))
    monkeypatch.setenv("YOUNG_COMBO_WATCH_PATH", str(tmp_path / "combo_watches.json"))
    monkeypatch.setenv("ENTRY_VENUE_LOOKUP", "0")
    monkeypatch.setattr("solana_launch_guard.eval_cli._load_dotenv", lambda: None)
    wide_shadow._STEP_BREACHES.clear()
    prices = {"now": 0.0}

    class FakeJupiter:
        def __init__(self):
            self.board_rows = {}

        async def quotes(self, mints):
            return {m: {"price": prices["now"], "price_currency": "USD"} for m in mints}

        async def entry_price(self, mint):
            return None

    monkeypatch.setattr(shadow, "JupiterQuotes", FakeJupiter)
    monkeypatch.setattr(shadow, "jupiter_prices", lambda mints: {m: prices["now"] for m in mints})

    def run():
        shadow.main(["--variant", "combo", "--once", "--book", str(book_path)])

    def positions():
        return json.loads(book_path.read_text())["agents"][COMBO_AGENT_ID]["positions"]

    prices["now"] = 1.16            # +16%: young-big's +15% take
    run()
    assert mint not in positions()
    watches = json.loads((tmp_path / "combo_watches.json").read_text())
    assert mint in watches and watches[mint]["exit_price"] == pytest.approx(1.16)
    assert watches[mint]["peak_pct"] == pytest.approx(16.0)
    prices["now"] = 1.00            # 13.8% under the sale: the pullback
    run()
    assert mint not in positions()
    prices["now"] = 1.11            # +11% off the low: re-buy
    run()
    held = positions()
    assert mint in held and held[mint]["decision"] == REBUY_DECISION
    assert held[mint]["entry_price"] == pytest.approx(1.11)


def test_a_partial_sale_never_starts_a_watch(tmp_path, monkeypatch):
    """The 2x stake recovery sells part of a position; the rest is still held, so it must not be
    watched for a re-buy."""
    import json
    import time

    from solana_launch_guard import wide_shadow, young_trail_shadow as shadow
    from solana_launch_guard.young_trail_shadow import COMBO_AGENT_ID, YoungComboCapitalBook

    mint = "P" * 44
    book_path = tmp_path / "partial.json"
    book = YoungComboCapitalBook(book_path)
    book.initialize(40)
    book.reserve_shadow_buy(agent_id=COMBO_AGENT_ID, mint=mint, symbol="PPP", amount_usd=10.0,
                            entry_price=1.0, price_currency="USD", max_order_usd=10.0)
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps({"generated_at": time.time(), "candidates": []}))
    monkeypatch.setenv("RECOMMENDATION_SNAPSHOT_PATH", str(snapshot))
    monkeypatch.setenv("YOUNG_COMBO_WATCH_PATH", str(tmp_path / "w.json"))
    monkeypatch.setenv("ENTRY_VENUE_LOOKUP", "0")
    monkeypatch.setenv("YOUNG_BIG_TAKE_PCT", "500")          # no take, so 2x reaches the stake recovery
    monkeypatch.setenv("YOUNG_COMBO_REBUY_MAX_PEAK_PCT", "1000")
    monkeypatch.setattr("solana_launch_guard.eval_cli._load_dotenv", lambda: None)
    wide_shadow._STEP_BREACHES.clear()

    class FakeJupiter:
        def __init__(self):
            self.board_rows = {}

        async def quotes(self, mints):
            return {m: {"price": 2.2, "price_currency": "USD"} for m in mints}

        async def entry_price(self, mint):
            return None

    monkeypatch.setattr(shadow, "JupiterQuotes", FakeJupiter)
    monkeypatch.setattr(shadow, "jupiter_prices", lambda mints: {m: 2.2 for m in mints})
    shadow.main(["--variant", "combo", "--once", "--book", str(book_path)])
    account = json.loads(book_path.read_text())["agents"][COMBO_AGENT_ID]
    assert mint in account["positions"] and account["completed_trades"]      # part sold, part held
    watches = json.loads((tmp_path / "w.json").read_text()) if (tmp_path / "w.json").exists() else {}
    assert mint not in watches
