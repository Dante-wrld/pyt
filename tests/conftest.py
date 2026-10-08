import pytest


@pytest.fixture(autouse=True)
def _isolate_copy_signal_path(tmp_path, monkeypatch):
    """shadow_once always reads AGENT_COPY_SIGNAL_PATH (default
    launch_guard_copy_signals.json, relative to cwd) even for a test that
    only cares about hunter or portfolio. Since copy-v1 joined core_only's
    inputs (it used to be excluded outright), a test run from the repo root
    with the live copy-signal feed actually running would pick up that real,
    live-updated file and unexpectedly ask a fake model for a copy-trader
    proposal it was never written to handle. Any test that wants a specific
    copy-signal fixture overrides this with its own monkeypatch.setenv call
    later in the same test body - last write wins."""
    monkeypatch.setenv(
        "AGENT_COPY_SIGNAL_PATH", str(tmp_path / "unset_copy_signals.json")
    )


@pytest.fixture(autouse=True)
def _no_ambient_paper_min_age(monkeypatch):
    """The live .env turns the paper minimum-token-age guard on, and some
    test imports load .env into the process; tests that care set it
    themselves, the rest must see the code default (off)."""
    monkeypatch.delenv("PAPER_MIN_TOKEN_AGE_MINUTES", raising=False)
    monkeypatch.delenv("MOMENTUM_TAKE_MIN_TOKEN_AGE_MINUTES", raising=False)


@pytest.fixture(autouse=True)
def _no_ambient_hunter_daily_loss_override(monkeypatch):
    """Same reason as above: the live .env sets this, tests that care set it."""
    monkeypatch.delenv("HUNTER_SHADOW_IGNORE_DAILY_LOSS", raising=False)


@pytest.fixture(autouse=True)
def _no_ambient_momentum_take_exits(monkeypatch):
    """momentum-take-v1's exit settings live in the real .env; tests that care
    set them, the rest must see the code defaults."""
    for name in ("MOMENTUM_TAKE_PCT", "MOMENTUM_TAKE_STAGNATION_SECONDS",
                 "MOMENTUM_TAKE_STOP_LOSS_PCT", "MOMENTUM_TAKE_INTERVAL_SECONDS",
                 "MOMENTUM_TAKE_MAX_HOLD_SECONDS", "MOMENTUM_TAKE_YOUNG_MINUTES",
                 "MOMENTUM_TAKE_YOUNG_TAKE_PCT", "MOMENTUM_TAKE_YOUNG_TRAIL_PCT", "MOMENTUM_TAKE_YOUNG_FLOOR_PCT",
                 "MOMENTUM_TAKE_YOUNG_MAX_HOLD_SECONDS", "YOUNG_BIG_MAX_TOKEN_AGE_MINUTES", "MOMENTUM_TAKE_MAX_ENTRY_PREMIUM_PCT",
                 "YOUNG_BIG_MAX_ENTRY_PREMIUM_PCT", "MOMENTUM_TAKE_MAX_VOLATILITY_PCT",
                 "YOUNG_BIG_MAX_VOLATILITY_PCT", "HUNTER_REENTRY_COOLDOWN_MINUTES", "YOUNG_BIG_MAX_PRIOR_RISE_PCT", "MOMENTUM_TAKE_MAX_ENTRY_DEVIATION_PCT",
                 "MOMENTUM_TAKE_FAST_INTERVAL_SECONDS", "YOUNG_BIG_MAX_ENTRY_DEVIATION_PCT",
                 "YOUNG_BIG_FAST_INTERVAL_SECONDS", "MOMENTUM_TAKE_MAX_TOKEN_AGE_MINUTES",
                 "YOUNG_BIG_TAKE_PCT", "YOUNG_BIG_STOP_LOSS_PCT",
                 "YOUNG_BIG_MAX_HOLD_SECONDS", "YOUNG_BIG_BOOK_PATH"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _isolate_shared_quotes_path(tmp_path, monkeypatch):
    """dexscreener_quotes reads the shared price file in the repo root by
    default; tests must not pick up the live one."""
    monkeypatch.setenv("SHARED_QUOTES_PATH", str(tmp_path / "no_shared_quotes.json"))


@pytest.fixture(autouse=True)
def _no_ambient_rug_block(monkeypatch):
    """The live .env enables the paper rug block; tests that care set it."""
    monkeypatch.delenv("PAPER_RUG_BLOCK_HOURS", raising=False)
    monkeypatch.delenv("PAPER_RUG_LOSS_PCT", raising=False)
    monkeypatch.delenv("PAPER_CHASE_MAX_M5_PCT", raising=False)
    monkeypatch.delenv("PAPER_CHASE_YOUNG_MINUTES", raising=False)
    monkeypatch.delenv("PAPER_YOUNG_BUY_MINUTES", raising=False)
    monkeypatch.delenv("PAPER_YOUNG_REBUY_AFTER_MINUTES", raising=False)



@pytest.fixture(autouse=True)
def _no_live_jupiter_in_the_shadow_loop(monkeypatch):
    """The shadow loop asks Jupiter for copy-v1's fresh prices; tests stay offline
    and the few that cover it turn it on with a fake."""
    monkeypatch.setenv("COPY_RULE_FRESH_PRICE", "0")


@pytest.fixture(autouse=True)
def _isolate_context_logs(tmp_path, monkeypatch):
    """The copy monitor and the paper books append context lines to jsonl files in
    the repo root by default; tests must never write fake rows into the live ones."""
    monkeypatch.setenv("LEADER_ENTRY_LOG_PATH", str(tmp_path / "leader_entries.jsonl"))
    monkeypatch.setenv("EXIT_CONTEXT_PATH", str(tmp_path / "exit_context.jsonl"))
    monkeypatch.setenv("ENTRY_CONTEXT_PATH", str(tmp_path / "entry_context.jsonl"))
    monkeypatch.setenv("FLOOR_SKIP_LOG_PATH", str(tmp_path / "floor_skips.jsonl"))


@pytest.fixture(autouse=True)
def _isolate_shared_prices(tmp_path, monkeypatch):
    """The books read the recorder's latest prices from launch_guard_fast_prices.db before asking
    Jupiter; tests must never pick up the live file (and the 8-second window is set per test)."""
    monkeypatch.setenv("FAST_PRICES_DB", str(tmp_path / "no_fast_prices.db"))
