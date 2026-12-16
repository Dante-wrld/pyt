"""grad-take-v1: buy high-start graduates shortly after graduation, small take, tight stop."""
from __future__ import annotations

import json
import sqlite3
import time

import pytest

from solana_launch_guard.grad_take_shadow import (
    GRAD_TAKE_AGENT_ID,
    CreateIndex,
    GradTakeCapitalBook,
    close_due_positions,
    entry_block_reason,
    grad_take_policy,
    read_graduations,
    try_entry,
)

MINT = "G" * 44
NOW = time.time()
GRAD = NOW - 35


def _book(tmp_path):
    book = GradTakeCapitalBook(tmp_path / "grad.json")
    book.initialize(40)
    return book


class _Index:
    def __init__(self, **info):
        self._info = {"created_at": GRAD - 10, "creator_sol": 85.0, "creator": "C", "creator_launches": 1}
        self._info.update(info)

    def info(self, mint):
        return self._info if mint == MINT else None


def _enter(book, index=None, *, price=1.0, pool=22_000.0, final=False, skip=None, **kw):
    args = dict(index=index or _Index(), prices={MINT: price} if price else {},
                liquidity_of=lambda m: {"liquidity_usd": pool, "symbol": "GGG"} if pool is not None else None,
                skip_log=skip, now=NOW, order_usd=10.0, max_open=4, min_liquidity_usd=20_000.0,
                max_graduation_age_s=60.0, min_creator_sol=10.0, max_creator_launches=1, final=final)
    args.update(kw)
    return try_entry(book, MINT, GRAD, **args)


def test_the_profile_rules():
    ok = dict(max_graduation_age_s=60, min_creator_sol=10, max_creator_launches=1)
    info = {"created_at": 100.0, "creator_sol": 85.0, "creator": "C", "creator_launches": 1}
    assert entry_block_reason(info, 130.0, **ok) is None
    assert "after creation" in entry_block_reason(info, 200.0, **ok)             # graduated slowly
    assert "SOL" in entry_block_reason(dict(info, creator_sol=0.5), 130.0, **ok)  # small creator buy
    assert "launched" in entry_block_reason(dict(info, creator_launches=4), 130.0, **ok)
    assert "no create" in entry_block_reason(None, 130.0, **ok)


def test_a_fitting_token_is_bought_with_impact_in_the_price(tmp_path):
    book = _book(tmp_path)
    outcome, detail = _enter(book)
    assert outcome == "bought"
    assert detail["entry_price"] > 1.0                                          # impact raised it
    assert detail["entry_price"] < 1.01                                         # ~0.06% in a $22k pool
    assert MINT in book.load()["agents"][GRAD_TAKE_AGENT_ID]["positions"]


def test_a_thin_pool_is_skipped_and_logged(tmp_path):
    seen = []
    outcome, detail = _enter(_book(tmp_path), pool=12_000.0, skip=lambda c, f: seen.append((c["liquidity_usd"], f)))
    assert outcome == "skip" and "floor" in detail["reason"]
    assert seen == [(12_000.0, 20_000.0)]


def test_a_missing_price_or_pool_waits_then_gives_up(tmp_path):
    book = _book(tmp_path)
    assert _enter(book, price=None)[0] == "wait"
    assert _enter(book, pool=None)[0] == "wait"
    assert _enter(book, price=None, final=True)[0] == "skip"
    assert _enter(book, pool=None, final=True)[0] == "skip"
    assert not book.load()["agents"][GRAD_TAKE_AGENT_ID]["positions"]


def test_a_floor_of_zero_skips_the_pool_lookup(tmp_path):
    outcome, _ = _enter(_book(tmp_path), pool=None, min_liquidity_usd=0.0)
    assert outcome == "bought"


def test_slots_and_one_position_per_token(tmp_path):
    book = _book(tmp_path)
    assert _enter(book)[0] == "bought"
    outcome, detail = _enter(book)
    assert outcome == "skip" and detail["reason"] == "already held"
    assert _enter(book, max_open=1)[0] == "skip"


def test_take_stop_and_hold(tmp_path):
    policy = grad_take_policy()
    assert (policy.early_take_pct, policy.stop_loss_pct, policy.max_hold_seconds) == (5.0, 5.0, 600.0)
    for price, exits in ((1.0, False), (1.05, True), (0.94, True)):
        book = GradTakeCapitalBook(tmp_path / f"b{price}.json")
        book.initialize(40)
        assert _enter(book, pool=1e9, min_liquidity_usd=0.0)[0] == "bought"
        entry = book.load()["agents"][GRAD_TAKE_AGENT_ID]["positions"][MINT]["entry_price"]
        sold = close_due_positions(book, {MINT: entry * price}, policy, order_usd=10.0, cost_pct=1.2, now=NOW)
        assert bool(sold) is exits
    # a hold that ran out
    book = GradTakeCapitalBook(tmp_path / "hold.json")
    book.initialize(40)
    _enter(book)
    entry = book.load()["agents"][GRAD_TAKE_AGENT_ID]["positions"][MINT]["entry_price"]
    assert close_due_positions(book, {MINT: entry}, policy, order_usd=10.0, cost_pct=1.2, now=NOW + 700)


def test_the_graduation_tail_reads_recent_rows_only(tmp_path):
    path = tmp_path / "g.jsonl"
    rows = [{"at": NOW - 500, "mint": "OLD"}, {"at": NOW - 40, "mint": "A"}, {"at": NOW - 10, "mint": "B"}]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n")
    assert [m for _, m in read_graduations(path, NOW, 120)] == ["A", "B"]
    assert read_graduations(tmp_path / "missing.jsonl", NOW, 120) == []


def _events_db(path, rows):
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, received_at TEXT NOT NULL, "
                       "event_kind TEXT NOT NULL, mint TEXT, payload_json TEXT NOT NULL)")
    for kind, mint, creator, sol, age in rows:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(NOW - age))
        connection.execute("INSERT INTO events (received_at, event_kind, mint, payload_json) VALUES (?,?,?,?)",
                           (stamp, kind, mint, json.dumps({"traderPublicKey": creator, "solAmount": sol})))
    connection.commit()
    connection.close()


def test_the_create_index_counts_creator_launches_and_reads_incrementally(tmp_path):
    db = tmp_path / "events.db"
    _events_db(db, [("CREATE", "M1", "serial", 85.0, 600), ("CREATE", "M2", "serial", 2.0, 300),
                    ("CREATE", "M3", "once", 85.0, 120), ("LEADER_SELL", "M3", "x", 0, 100),
                    ("CREATE", "OLD", "serial", 85.0, 5 * 86400)])
    index = CreateIndex(db)
    assert index.refresh(NOW) == 3                                              # the 5-day-old one is outside the window
    assert index.info("M3")["creator_launches"] == 1 and index.info("M3")["creator_sol"] == 85.0
    assert index.info("M1")["creator_launches"] == 2
    assert index.info("OLD") is None and index.info("NOPE") is None
    connection = sqlite3.connect(db)
    connection.execute("INSERT INTO events (received_at, event_kind, mint, payload_json) VALUES (?,?,?,?)",
                       (time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(NOW)), "CREATE", "M4",
                        json.dumps({"traderPublicKey": "once", "solAmount": 90})))
    connection.commit()
    connection.close()
    assert index.refresh(NOW + 1) == 1
    assert index.info("M4")["creator_launches"] == 2                            # "once" has launched again


def test_the_launch_window_starts_at_the_first_event_inside_it(tmp_path):
    from solana_launch_guard.grad_take_shadow import _last_id_before

    db = tmp_path / "ordered.db"
    _events_db(db, [("CREATE", f"M{i}", "c", 1.0, age) for i, age in
                    enumerate((9000, 7000, 5000, 3000, 1000, 10))])          # ids 1..6, oldest first
    connection = sqlite3.connect(db)
    try:
        assert _last_id_before(connection, NOW - 4000) == 3                   # ids 1-3 are older
        assert _last_id_before(connection, NOW - 99999) == 0                  # nothing older
        assert _last_id_before(connection, NOW + 1) == 6                      # everything older
    finally:
        connection.close()


def test_bursts_count_only_other_fitting_graduations_shortly_before():
    from solana_launch_guard.grad_take_shadow import FitGraduations

    fits = FitGraduations()
    for mint, at in (("A", 1000.0), ("B", 1050.0), ("C", 1100.0), ("D", 1300.0)):
        fits.add(mint, at)
    assert fits.prior("C", 1100.0) == 2            # A and B came within 2 minutes before
    assert fits.prior("D", 1300.0) == 0            # C was 200 s earlier
    assert fits.prior("A", 1000.0) == 0
    fits.prune(now=1000.0 + 3600 + 1)
    assert "A" not in fits.at and "D" in fits.at


def test_a_buy_writes_its_entry_line(tmp_path):
    from solana_launch_guard.grad_take_shadow import record_graduate_entry

    fast = tmp_path / "fast.db"
    connection = sqlite3.connect(fast)
    connection.execute("CREATE TABLE jup_prices (at REAL, latency_ms REAL, mint TEXT, price REAL, block_id INT)")
    for i in range(7):
        connection.execute("INSERT INTO jup_prices VALUES (?, 50, ?, ?, NULL)", (GRAD + 5 * i, MINT, 1 + i / 100))
    connection.commit()
    connection.close()
    out = tmp_path / "entries.jsonl"
    detail = {"mint": MINT, "symbol": "GGG", "price": 1.06, "entry_price": 1.0606, "liquidity": 52087.4,
              "creator_sol": 85.0, "creator_launches": 1, "graduation_age_s": 4.2,
              "seconds_after_graduation": 33.0}
    line = record_graduate_entry(out, detail, graduated_at=GRAD, fit_before=3, fast_db=fast, now=GRAD + 33)
    assert line["agent"] == GRAD_TAKE_AGENT_ID and line["pool_usd"] == 52087
    assert (line["creator_sol"], line["creator_launches"], line["fit_graduations_prior_2min"]) == (85.0, 1, 3)
    assert line["price_updates_since_graduation"] == 7
    assert json.loads(out.read_text())["mint"] == MINT
    # an unreadable price database never stops the buy
    bad = record_graduate_entry(tmp_path / "x.jsonl", detail, graduated_at=GRAD, fit_before=0,
                                fast_db=tmp_path / "missing.db", now=GRAD + 33)
    assert bad["price_updates_since_graduation"] is None


def test_the_exit_carries_the_entry_pool_size(tmp_path):
    book = _book(tmp_path)
    assert _enter(book, pool=52_000.0)[0] == "bought"
    entry = book.load()["agents"][GRAD_TAKE_AGENT_ID]["positions"][MINT]["entry_price"]
    sold = close_due_positions(book, {MINT: entry * 1.06}, grad_take_policy(), order_usd=10.0,
                               cost_pct=1.2, now=NOW)
    assert sold and sold[0]["entry_liquidity_usd"] == 52_000.0


def test_solo_skips_a_graduation_that_came_in_a_burst(tmp_path):
    from solana_launch_guard.grad_take_shadow import GRAD_SOLO_AGENT_ID, GradSoloCapitalBook

    book = GradSoloCapitalBook(tmp_path / "solo.json")
    book.initialize(40)
    outcome, detail = _enter(book, agent_id=GRAD_SOLO_AGENT_ID, prior_fits=1, max_prior_fits=0)
    assert outcome == "skip" and detail["reason"].startswith("burst")
    outcome, _ = _enter(book, agent_id=GRAD_SOLO_AGENT_ID, prior_fits=0, max_prior_fits=0)
    assert outcome == "bought"
    assert MINT in book.load()["agents"][GRAD_SOLO_AGENT_ID]["positions"]
    sold = close_due_positions(book, {MINT: 2.0}, grad_take_policy(), order_usd=10.0, cost_pct=1.2,
                               now=NOW, agent_id=GRAD_SOLO_AGENT_ID)
    assert sold and not book.load()["agents"][GRAD_SOLO_AGENT_ID]["positions"]


def test_grad_take_ignores_bursts(tmp_path):
    assert _enter(_book(tmp_path), prior_fits=3)[0] == "bought"        # no limit set: the control


def test_a_profile_miss_stays_quiet_even_in_a_burst(tmp_path):
    outcome, detail = _enter(_book(tmp_path), _Index(creator_sol=0.5), prior_fits=2, max_prior_fits=0)
    assert outcome == "skip" and detail["quiet"] and "SOL" in detail["reason"]


def test_the_token_snapshot_reads_holders_and_flow():
    from solana_launch_guard.grad_take_shadow import token_snapshot

    row = {"id": MINT, "holderCount": 21, "organicScore": 0, "organicScoreLabel": "low",
           "liquidity": 51000.4,
           "audit": {"topHoldersPercentage": 58.78, "devMints": 1, "devMigrations": 1},
           "stats5m": {"numTraders": 45, "numBuys": 341, "numSells": 305, "numNetBuyers": 23,
                       "buyVolume": 400.0, "buyOrganicVolume": 100.0}}
    snap = token_snapshot(MINT, fetch=lambda url: [{"id": "other"}, row])
    assert (snap["holder_count"], snap["top_holders_pct"], snap["dev_mints"]) == (21, 58.8, 1)
    assert (snap["traders_5m"], snap["buys_5m"], snap["sells_5m"]) == (45, 341, 305)
    assert snap["organic_buy_share_5m"] == 0.25 and snap["jup_liquidity_usd"] == 51000
    assert token_snapshot(MINT, fetch=lambda url: [{"id": "other"}]) == {}

    def broken(url):
        raise OSError("down")
    assert token_snapshot(MINT, fetch=broken) == {}


def test_the_snapshot_lands_in_the_entry_line(tmp_path):
    from solana_launch_guard.grad_take_shadow import record_graduate_entry

    line = record_graduate_entry(tmp_path / "e.jsonl", {"mint": MINT, "price": 1.0}, graduated_at=GRAD,
                                 fit_before=0, fast_db=tmp_path / "none.db", now=GRAD + 30,
                                 snapshot={"holder_count": 21, "top_holders_pct": 58.8})
    assert line["holder_count"] == 21 and line["top_holders_pct"] == 58.8


def test_the_shadow_takes_every_fitting_graduation_with_no_slot_limit(tmp_path):
    from solana_launch_guard.grad_take_shadow import (
        GRAD_SHADOW_AGENT_ID,
        SHADOW_CASH_USD,
        SHADOW_MAX_OPEN,
        VARIANTS,
        GradShadowCapitalBook,
    )

    assert VARIANTS["shadow"][0] == GRAD_SHADOW_AGENT_ID
    book = GradShadowCapitalBook(tmp_path / "shadow.json")
    book.initialize(SHADOW_CASH_USD)

    class Many:
        def info(self, mint):
            return {"created_at": GRAD - 5, "creator_sol": 85.0, "creator": "C", "creator_launches": 1}

    bought = 0
    for i in range(12):                                          # twelve graduations at once, all bursts
        mint = f"S{i:02d}" + "x" * 41
        outcome, _ = try_entry(
            book, mint, GRAD, index=Many(), prices={mint: 1.0},
            liquidity_of=lambda m: {"liquidity_usd": 52_000.0, "symbol": "SSS"}, skip_log=None, now=NOW,
            order_usd=10.0, max_open=SHADOW_MAX_OPEN, min_liquidity_usd=20_000.0, max_graduation_age_s=60.0,
            min_creator_sol=10.0, max_creator_launches=1, final=False, agent_id=GRAD_SHADOW_AGENT_ID,
            prior_fits=11, max_prior_fits=None)
        bought += outcome == "bought"
    assert bought == 12
    assert len(book.load()["agents"][GRAD_SHADOW_AGENT_ID]["positions"]) == 12


def test_the_early_snapshot_is_compared_with_the_one_at_the_buy():
    from solana_launch_guard.grad_take_shadow import early_fields

    early = {"holder_count": 20, "traders_5m": 10, "buys_5m": 12, "sells_5m": 2, "net_buyers_5m": 8,
             "top_holders_pct": 90.0, "_at_offset": 10.4}
    now = {"holder_count": 55, "traders_5m": 31, "buys_5m": 40, "sells_5m": 9, "net_buyers_5m": 22,
           "top_holders_pct": 93.1}
    out = early_fields(early, now)
    assert out["early_holder_count"] == 20 and out["holder_count_change"] == 35 and out["early_seconds"] == 10.4
    assert out["sells_5m_change"] == 7 and out["top_holders_pct_change"] == 3.1
    assert early_fields(None, now) == {}
    assert "holder_count_change" not in early_fields({"holder_count": None}, now)


def test_the_filter_variant_skips_tokens_with_few_pool_updates_and_buys_the_rest(tmp_path):
    from solana_launch_guard.grad_take_shadow import (
        GRAD_FILTER_AGENT_ID,
        SHADOW_CASH_USD,
        VARIANTS,
        GradFilterCapitalBook,
    )

    assert VARIANTS["filter"][0] == GRAD_FILTER_AGENT_ID
    book = GradFilterCapitalBook(tmp_path / "filter.json")
    book.initialize(SHADOW_CASH_USD)

    class One:
        def info(self, mint):
            return {"created_at": GRAD - 5, "creator_sol": 85.0, "creator": "C", "creator_launches": 1}

    def attempt(mint, ticks):
        return try_entry(
            book, mint, GRAD, index=One(), prices={mint: 1.0},
            liquidity_of=lambda m: {"liquidity_usd": 52_000.0, "symbol": "SSS"}, skip_log=None, now=NOW,
            order_usd=10.0, max_open=60, min_liquidity_usd=20_000.0, max_graduation_age_s=60.0,
            min_creator_sol=10.0, max_creator_launches=1, final=False, agent_id=GRAD_FILTER_AGENT_ID,
            min_pool_ticks=10, pool_ticks_of=lambda m, now: ticks)

    outcome, detail = attempt("F1" + "x" * 42, 4)
    assert outcome == "skip" and "4 pool updates" in detail["reason"]
    assert attempt("F2" + "x" * 42, 10)[0] == "bought"                          # 10 is enough
    assert attempt("F3" + "x" * 42, None)[0] == "bought"                        # recorder down: never blocks
    assert set(book.load()["agents"][GRAD_FILTER_AGENT_ID]["positions"]) == {"F2" + "x" * 42, "F3" + "x" * 42}


def test_pool_tick_count_counts_the_window_and_is_none_when_the_recorder_is_stale(tmp_path):
    import os
    import sqlite3
    import time

    from solana_launch_guard.grad_take_shadow import pool_tick_count

    db = tmp_path / "ticks.db"
    connection = sqlite3.connect(db)
    connection.execute("CREATE TABLE pool_ticks (at REAL, mint TEXT, slot INTEGER, base_reserve REAL, "
                       "quote_reserve REAL, price_sol REAL)")
    now = time.time()
    connection.executemany("INSERT INTO pool_ticks VALUES (?, 'M', 1, 1, 1, 1)",
                           [(now - 3 - i,) for i in range(5)] + [(now - 40,)])
    connection.commit()
    connection.close()
    assert pool_tick_count("M", now, db_path=db) == 5 and pool_tick_count("other", now, db_path=db) == 0
    os.utime(db, (now - 600, now - 600))
    assert pool_tick_count("M", now, db_path=db) is None                       # not written for 10 minutes
    assert pool_tick_count("M", now, db_path=tmp_path / "missing.db") is None


def test_two_peak_sells_inside_the_band_and_holds_a_rush_for_the_target_with_a_peak_floor(tmp_path):
    from solana_launch_guard.grad_take_shadow import TwoPeak, two_peak_exit

    rule = TwoPeak()
    held = lambda gain, peak: {"entry_price": 1.0, "current_price": 1 + gain / 100,                 # noqa: E731
                               "highest_price_since_entry": 1 + peak / 100}
    assert "two-peak take" in two_peak_exit(held(5.2, 5.2), rule)           # first reading inside 5-5.5
    assert two_peak_exit(held(4.9, 4.9), rule) is None                       # not there yet
    assert two_peak_exit(held(6.5, 6.5), rule) is None                       # rushed past the band: hold
    assert two_peak_exit(held(6.0, 6.8), rule) is None                       # 6.0 is above 80% of 6.8 (5.44)
    assert "two-peak floor" in two_peak_exit(held(5.4, 6.8), rule)           # fell under 80% of the peak
    assert two_peak_exit(held(8.5, 8.9), rule) is None                       # the policy's 8% take handles it


def test_two_peak_exit_runs_through_close_due_positions(tmp_path):
    import dataclasses

    from solana_launch_guard.grad_take_shadow import TwoPeak

    rule = TwoPeak()
    policy = dataclasses.replace(grad_take_policy(), early_take_pct=rule.target)
    for name, prices, sells in (("band", [1.052], True), ("rush_hold", [1.065], False),
                                ("rush_floor", [1.07, 1.054], True), ("rush_target", [1.065, 1.09], True)):
        book = GradTakeCapitalBook(tmp_path / f"{name}.json")
        book.initialize(40)
        assert _enter(book, pool=1e9, min_liquidity_usd=0.0)[0] == "bought"
        entry = book.load()["agents"][GRAD_TAKE_AGENT_ID]["positions"][MINT]["entry_price"]
        sold = []
        for factor in prices:
            sold = close_due_positions(book, {MINT: entry * factor}, policy, order_usd=10.0, cost_pct=1.2,
                                       now=NOW, two_peak=rule)
        assert bool(sold) is sells, name
        if sold and name == "rush_floor":
            assert "two-peak floor" in sold[0]["reasons"][-1]


def test_price_disagreement_flags_a_stale_jupiter_price_and_fails_open(tmp_path):
    import sqlite3

    from solana_launch_guard.grad_take_shadow import price_disagreement

    db = tmp_path / "ticks.db"
    connection = sqlite3.connect(db)
    connection.execute("CREATE TABLE pool_ticks (at REAL, mint TEXT, slot INTEGER, base_reserve REAL, "
                       "quote_reserve REAL, price_sol REAL)")
    connection.execute("INSERT INTO pool_ticks VALUES (?, 'M', 1, 1, 1, 3.3e-6)", (NOW - 2,))
    connection.commit()
    connection.close()
    reference = lambda now: 120.0                                                                   # noqa: E731
    check = lambda price, **k: price_disagreement("M", price, NOW, max_pct=20, reference=reference,   # noqa: E731
                                                  db_path=db, **k)
    assert check(0.000396) is None                                    # 3.3e-6 x 120 = 0.000396: agree
    assert check(0.000380) is None                                    # 4% off is fine
    assert "-66%" in check(0.000134)                                  # the stale low price of 851Hy9az
    assert "+50%" in check(0.000594)                                  # a stale high price over a dumping pool
    assert price_disagreement("other", 0.5, NOW, max_pct=20, reference=reference, db_path=db) is None   # no tick yet
    assert price_disagreement("M", 0.000134, NOW, max_pct=20, reference=lambda n: None, db_path=db) is None
    assert price_disagreement("M", 0.000134, NOW, max_pct=20, reference=reference, db_path=tmp_path / "no.db") is None


def test_try_entry_waits_on_a_price_disagreement_and_skips_at_the_end(tmp_path):
    book = _book(tmp_path)
    kwargs = dict(price_check=lambda mint, price, now: "Jupiter's price is -66% from the pool's own price")
    outcome, detail = _enter(book, final=False, **kwargs)
    assert outcome == "wait" and "Jupiter" in detail["reason"]
    outcome, detail = _enter(book, final=True, **kwargs)
    assert outcome == "skip" and "-66%" in detail["reason"]
    assert _enter(book, price_check=lambda mint, price, now: None)[0] == "bought"


def test_usd_per_sol_reference_is_the_median_ratio_and_none_without_enough_tokens(tmp_path):
    import sqlite3

    from solana_launch_guard import grad_take_shadow as g

    ticks, fast = tmp_path / "t.db", tmp_path / "f.db"
    a = sqlite3.connect(ticks)
    a.execute("CREATE TABLE pool_ticks (at REAL, mint TEXT, slot INTEGER, base_reserve REAL, quote_reserve REAL, price_sol REAL)")
    b = sqlite3.connect(fast)
    b.execute("CREATE TABLE jup_prices (at REAL, latency_ms REAL, mint TEXT, price REAL, block_id INTEGER)")
    for i in range(7):
        a.execute("INSERT INTO pool_ticks VALUES (?, ?, 1, 1, 1, 1e-6)", (NOW - 20, f"M{i}"))
        b.execute("INSERT INTO jup_prices VALUES (?, 0, ?, ?, 0)", (NOW - 20, f"M{i}", 117.5e-6))
    a.commit(); b.commit()
    g._REFERENCE[:] = [0.0, 0.0]
    assert g.usd_per_sol_reference(NOW, ticks_db=ticks, fast_db=fast) is None          # only 7 tokens
    for i in range(7, 10):
        a.execute("INSERT INTO pool_ticks VALUES (?, ?, 1, 1, 1, 1e-6)", (NOW - 20, f"M{i}"))
        b.execute("INSERT INTO jup_prices VALUES (?, 0, ?, ?, 0)", (NOW - 20, f"M{i}", 117.5e-6 if i < 9 else 40e-6))
    a.commit(); b.commit()
    value = g.usd_per_sol_reference(NOW, ticks_db=ticks, fast_db=fast)
    assert abs(value - 117.5) < 0.01                                                   # one stale outlier ignored
    g._REFERENCE[:] = [0.0, 0.0]


def test_late_variant_skips_a_token_already_down_since_the_normal_entry_time(tmp_path):
    from solana_launch_guard.grad_take_shadow import GRAD_LATE_AGENT_ID, VARIANTS, GradLateCapitalBook

    assert VARIANTS["late"][0] == GRAD_LATE_AGENT_ID
    book = GradLateCapitalBook(tmp_path / "late.json")
    book.initialize(100_000)
    kwargs = dict(agent_id=GRAD_LATE_AGENT_ID, max_open=60)
    # the normal-entry price was 1.10, the token now 1.0: -9% since then
    outcome, detail = _enter(book, ref_price_of=lambda m: 1.10, **kwargs)
    assert outcome == "skip" and "since the normal entry time" in detail["reason"]
    assert _enter(book, ref_price_of=lambda m: 1.02, **kwargs)[0] == "bought"          # -2% is fine
    book2 = GradLateCapitalBook(tmp_path / "late2.json")
    book2.initialize(100_000)
    assert _enter(book2, ref_price_of=lambda m: None, final=False, **kwargs)[0] == "wait"
    assert _enter(book2, ref_price_of=lambda m: None, final=True, **kwargs)[0] == "skip"


def test_price_near_picks_the_closest_reading_within_range(tmp_path):
    import sqlite3

    from solana_launch_guard.grad_take_shadow import price_near

    db = tmp_path / "f.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE jup_prices (at REAL, latency_ms REAL, mint TEXT, price REAL, block_id INTEGER)")
    c.executemany("INSERT INTO jup_prices VALUES (?, 0, 'M', ?, 0)", [(100.0, 1.0), (104.0, 1.1), (140.0, 2.0)])
    c.commit(); c.close()
    assert price_near(db, "M", 105.0) == 1.1 and price_near(db, "M", 125.0) is None
    assert price_near(tmp_path / "none.db", "M", 105.0) is None


def test_combo_variant_is_registered_and_stacks_the_filters(tmp_path):
    from solana_launch_guard.grad_take_shadow import (
        GRAD_COMBO_AGENT_ID,
        UNLIMITED_VARIANTS,
        VARIANTS,
        GradComboCapitalBook,
    )

    assert VARIANTS["combo"][0] == GRAD_COMBO_AGENT_ID and "combo" in UNLIMITED_VARIANTS
    book = GradComboCapitalBook(tmp_path / "combo.json")
    book.initialize(100_000)
    common = dict(agent_id=GRAD_COMBO_AGENT_ID, max_open=60, min_pool_ticks=10, ref_price_of=lambda m: 1.0,
                  price_check=lambda m, p, n: None)
    # healthy since the normal entry time, but too quiet in the first seconds: the pool-updates rule skips it
    outcome, detail = _enter(book, pool_ticks_of=lambda m, now: 4, **common)
    assert outcome == "skip" and "4 pool updates" in detail["reason"]
    # busy enough but already down 9% since the normal entry time: the late screen skips it
    outcome, detail = _enter(book, pool_ticks_of=lambda m, now: 30, **{**common, "ref_price_of": lambda m: 1.10})
    assert outcome == "skip" and "since the normal entry time" in detail["reason"]
    assert _enter(book, pool_ticks_of=lambda m, now: 30, **common)[0] == "bought"


def test_a_pool_update_cap_skips_heavy_churn_and_the_floor_can_be_off(tmp_path):
    from solana_launch_guard.grad_take_shadow import GRAD_COMBO_AGENT_ID, GradComboCapitalBook

    book = GradComboCapitalBook(tmp_path / "combo2.json")
    book.initialize(100_000)
    common = dict(agent_id=GRAD_COMBO_AGENT_ID, max_open=60, min_pool_ticks=None, max_pool_ticks=60,
                  price_check=lambda m, p, n: None)
    outcome, detail = _enter(book, pool_ticks_of=lambda m, now: 97, **common)
    assert outcome == "skip" and "limit 60" in detail["reason"]
    assert _enter(book, pool_ticks_of=lambda m, now: 3, **common)[0] == "bought"          # no floor: quiet is fine
    book2 = GradComboCapitalBook(tmp_path / "combo3.json")
    book2.initialize(100_000)
    assert _enter(book2, pool_ticks_of=lambda m, now: 59, **common)[0] == "bought"        # 59 passes, 60 does not
    assert _enter(book2, pool_ticks_of=lambda m, now: None, **common)[0] in ("bought", "skip")   # recorder down: no skip for it


def test_the_combo_needs_a_pool_measurement_and_names_its_window(tmp_path):
    from solana_launch_guard.grad_take_shadow import GRAD_COMBO_AGENT_ID, GradComboCapitalBook

    book = GradComboCapitalBook(tmp_path / "combo4.json")
    book.initialize(100_000)
    common = dict(agent_id=GRAD_COMBO_AGENT_ID, max_open=60, min_pool_ticks=None, max_pool_ticks=60,
                  require_pool_data=True, window_label="between 20 s and 32 s after graduation",
                  price_check=lambda m, p, n: None)
    for ticks in (None, 0):                                           # recorder down, or nothing measured
        outcome, detail = _enter(book, pool_ticks_of=lambda m, now, t=ticks: t, **common)
        assert outcome == "skip" and "no pool data" in detail["reason"]
    outcome, detail = _enter(book, pool_ticks_of=lambda m, now: 90, **common)
    assert outcome == "skip" and "between 20 s and 32 s after graduation" in detail["reason"]
    assert _enter(book, pool_ticks_of=lambda m, now: 25, **common)[0] == "bought"


def test_the_combo_exits_like_the_late_book_unless_told_otherwise(monkeypatch):
    from solana_launch_guard.grad_take_shadow import two_peak_enabled

    for key in ("GRAD_COMBO_TWO_PEAK", "GRAD_FILTER_TWO_PEAK"):
        monkeypatch.delenv(key, raising=False)
    assert two_peak_enabled("combo") is False                 # default: the plain exit, same as grad-late-v1
    assert two_peak_enabled("late") is False and two_peak_enabled("shadow") is False
    assert two_peak_enabled("filter") is True                 # the filter keeps its two-peak exit
    monkeypatch.setenv("GRAD_COMBO_TWO_PEAK", "1")
    assert two_peak_enabled("combo") is True
    monkeypatch.setenv("GRAD_FILTER_TWO_PEAK", "0")
    assert two_peak_enabled("filter") is False


def test_trim_reasons_busy_window_falling_volume_and_no_data():
    from solana_launch_guard.grad_take_shadow import trim_reason

    calm = {"buys_32_75": 8.0, "sells_32_75": 1.0, "vol_20_32": 1.0, "vol_32_75": 4.0}   # 4/43 vs 1/12: about 1.0x
    assert trim_reason(calm) is None
    assert "no pool data" in trim_reason(None)
    assert "buys" in trim_reason({**calm, "buys_32_75": 22.0})                              # more than 21 buys
    assert trim_reason({**calm, "buys_32_75": 21.0}) is None                                # 21 is allowed
    assert "sells" in trim_reason({**calm, "sells_32_75": 7.0})
    assert "volume falling" in trim_reason({**calm, "vol_32_75": 1.0})                      # 1/43 vs 1/12 = 0.28x


def test_pool_activity_counts_buys_sells_and_volume_per_window(tmp_path):
    import sqlite3
    import time

    from solana_launch_guard.grad_take_shadow import pool_activity

    db = tmp_path / "t.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE pool_ticks (at REAL, mint TEXT, slot INTEGER, base_reserve REAL, quote_reserve REAL, price_sol REAL)")
    g = time.time() - 80
    reserve = 100.0
    rows = []
    for i in range(30):                           # one tick a second from +20 s: a buy of 1 SOL every third second after +32 s
        t = g + 20 + i
        if i >= 12 and i % 3 == 0:
            reserve += 1.0
        if i == 40:
            reserve -= 1.0
        rows.append((t, "M", 1, 1, reserve, 1))
    c.executemany("INSERT INTO pool_ticks VALUES (?, ?, ?, ?, ?, ?)", rows)
    c.commit(); c.close()
    act = pool_activity("M", g, db_path=db)
    assert act["buys_32_75"] == 5.0 and act["sells_32_75"] == 0.0 and act["vol_32_75"] == 5.0
    assert act["vol_20_32"] == 1.0                      # the +1 step into the +32 s tick belongs to the early window
    assert pool_activity("other", g, db_path=db) is None                                     # fewer than 10 updates


def test_trim_floors_on_five_minute_trading_need_a_snapshot():
    from solana_launch_guard.grad_take_shadow import SnapshotWorker, trim_reason

    calm = {"buys_32_75": 8.0, "sells_32_75": 1.0, "vol_20_32": 1.0, "vol_32_75": 4.0}
    busy_enough = {"buys_5m": 40.0, "traders_5m": 30.0, "sells_5m": 20.0}
    kw = dict(require_snapshot=True)
    assert trim_reason(calm, snapshot=busy_enough, **kw) is None
    assert "no Jupiter 5-minute data" in trim_reason(calm, snapshot={}, **kw)
    assert "no Jupiter 5-minute data" in trim_reason(calm, snapshot=None, **kw)
    assert "buys in 5 min" in trim_reason(calm, snapshot={**busy_enough, "buys_5m": 16.0}, **kw)
    assert trim_reason(calm, snapshot={**busy_enough, "buys_5m": 17.0}, **kw) is None
    assert "traders in 5 min" in trim_reason(calm, snapshot={**busy_enough, "traders_5m": 14.0}, **kw)
    assert "sells in 5 min" in trim_reason(calm, snapshot={**busy_enough, "sells_5m": 2.0}, **kw)
    assert trim_reason(calm, snapshot={}, require_snapshot=False) is None            # the floors are off unless asked for
    import time
    worker = SnapshotWorker(fetch=lambda mint: {"buys_5m": 50.0})
    worker.request("M")
    for _ in range(50):
        if worker.get("M"):
            break
        time.sleep(0.02)
    assert worker.get("M") == {"buys_5m": 50.0} and worker.get("other") == {}


def test_trimlite_is_registered_and_has_no_snapshot_floors():
    from solana_launch_guard.grad_take_shadow import GRAD_TRIMLITE_AGENT_ID, UNLIMITED_VARIANTS, VARIANTS, trim_reason

    assert VARIANTS["trimlite"][0] == GRAD_TRIMLITE_AGENT_ID and "trimlite" in UNLIMITED_VARIANTS
    calm = {"buys_32_75": 8.0, "sells_32_75": 1.0, "vol_20_32": 1.0, "vol_32_75": 4.0}
    assert trim_reason(calm, snapshot=None, require_snapshot=False) is None           # no floors for trimlite


def test_trimbig_is_registered():
    from solana_launch_guard.grad_take_shadow import GRAD_TRIMBIG_AGENT_ID, UNLIMITED_VARIANTS, VARIANTS

    assert VARIANTS["trimbig"][0] == GRAD_TRIMBIG_AGENT_ID and "trimbig" in UNLIMITED_VARIANTS


def test_select_take_flags_the_high_mover_signature_and_defaults_to_the_small_take():
    from solana_launch_guard.grad_take_shadow import select_take

    act = {"pool_growth_pct": 1.6}
    assert select_take(act, {"sells_5m": 120.0}) == (10.0, True)
    assert select_take({"pool_growth_pct": 1.39}, {"sells_5m": 120.0}) == (5.0, False)     # pool not growing enough
    assert select_take(act, {"sells_5m": 49.0}) == (5.0, False)                           # not enough two-way trading
    assert select_take(act, {}) == (5.0, False) and select_take(None, {"sells_5m": 200.0}) == (5.0, False)
    assert select_take(act, {"sells_5m": 120.0}, big=12.0) == (12.0, True)


def test_a_position_can_have_its_own_take(tmp_path):
    import dataclasses

    from solana_launch_guard.grad_take_shadow import load_take_map, save_take_map

    policy = grad_take_policy()
    book = _book(tmp_path)
    assert _enter(book, pool=1e9, min_liquidity_usd=0.0)[0] == "bought"
    entry = book.load()["agents"][GRAD_TAKE_AGENT_ID]["positions"][MINT]["entry_price"]
    big = dataclasses.replace(policy, early_take_pct=10.0)
    # +6% reaches the normal +5% take but not a +10% one
    assert close_due_positions(book, {MINT: entry * 1.06}, policy, order_usd=10.0, cost_pct=1.2, now=NOW,
                               policy_for=lambda m: big) == []
    sold = close_due_positions(book, {MINT: entry * 1.11}, policy, order_usd=10.0, cost_pct=1.2, now=NOW,
                               policy_for=lambda m: big)
    assert sold and "early take-profit" in sold[0]["reasons"][-1]
    path = tmp_path / "takes.json"
    save_take_map(path, {"M": 10.0})
    assert load_take_map(path) == {"M": 10.0} and load_take_map(tmp_path / "none.json") == {}


def test_select_take_flat_gives_every_token_the_big_take():
    from solana_launch_guard.grad_take_shadow import select_take
    assert select_take(None, None, small=5.0, big=7.0, flat=True) == (7.0, False)
    assert select_take({"pool_growth_pct": 9.0}, {"sells_5m": 400}, small=5.0, big=7.0, flat=True) == (7.0, False)
    assert select_take(None, None, small=5.0, big=7.0) == (5.0, False)


def test_runner_only_takes_slow_or_unrecorded_graduations(tmp_path):
    from solana_launch_guard.grad_take_shadow import runner_block_reason

    assert runner_block_reason(None) is not None                                    # fits the fast profile: other books
    assert runner_block_reason("graduated 175s after creation (limit 60s)") is None
    assert runner_block_reason("no create event seen for it") is None
    assert runner_block_reason("graduated -5s after creation (limit 60s)") is not None
    assert runner_block_reason("creator bought 2.00 SOL (needs 10)") is not None
    assert runner_block_reason("creator launched 4 tokens recently (limit 1)") is not None
    book = _book(tmp_path)
    assert _enter(book, slow_only=True)[0] == "skip"                                  # a fitting token
    slow = _Index(created_at=GRAD - 300)
    assert _enter(book, slow, slow_only=True)[0] == "bought"
    assert _enter(_book(tmp_path / "x") if False else book, slow)[0] == "skip"       # the fast books still refuse it


def test_runner_policy_has_no_take_a_stop_and_a_trailing_ratchet():
    from solana_launch_guard.grad_take_shadow import GRAD_RUNNER_AGENT_ID, UNLIMITED_VARIANTS, VARIANTS, grad_runner_policy

    p = grad_runner_policy()
    assert p.early_take_pct == 0 and p.stop_loss_pct == 5 and p.ratchet_arm_pct == 20 and p.ratchet_trail_pct == 12
    assert VARIANTS["runner"][0] == GRAD_RUNNER_AGENT_ID and "runner" in UNLIMITED_VARIANTS


def test_runner_exits_stop_ratchet_and_hold_and_never_takes():
    import time as _t

    from solana_launch_guard.grad_take_shadow import grad_runner_policy
    from solana_launch_guard.hunter_shadow_strategy import assess_exit
    from test_momentum_take import position

    policy = grad_runner_policy()

    def go(price, age, peak):
        now = _t.time()
        pos = position(opened_at=now - age, highest_price_since_entry=peak)
        return assess_exit(pos, {"price": price, "liquidity_usd": 50000, "price_change_m5_pct": 1}, policy, now=now)

    assert go(1.30, 60, 1.30)["state"] != "EXIT"                    # +30%: no take, it runs
    assert go(1.60, 120, 1.60)["state"] != "EXIT"
    assert "ratchet" in " ".join(go(1.40, 120, 1.60)["reasons"])    # peak +60%, 20 points back: sold
    assert go(1.50, 120, 1.60)["state"] != "EXIT"                   # 10 points back: held
    assert go(1.10, 120, 1.15)["state"] != "EXIT"                   # peak never reached the +20% arm
    assert go(0.94, 30, 1.0)["state"] == "EXIT"                      # -6%: the -5% stop
    assert "max hold" in " ".join(go(1.05, 1300, 1.05)["reasons"])


def test_latepool_marks_positions_by_the_pool_price_move_and_falls_back_to_jupiter():
    from solana_launch_guard.grad_take_shadow import GRAD_LATEPOOL_AGENT_ID, UNLIMITED_VARIANTS, VARIANTS, pool_exit_prices

    assert VARIANTS["latepool"][0] == GRAD_LATEPOOL_AGENT_ID and "latepool" in UNLIMITED_VARIANTS
    positions = {"A": {"entry_price": 2.0}, "B": {"entry_price": 1.0}, "C": {"entry_price": 1.0}, "D": {"entry_price": 0.0}}
    refs = {"A": 100.0, "B": 50.0, "D": 10.0}                       # C has no reference
    ticks = {"A": 105.0, "B": None, "C": 7.0, "D": 11.0}            # B has no fresh tick

    out = pool_exit_prices(positions, refs, now=1000.0, price_of=lambda m, now, max_age: ticks[m])
    assert out == {"A": 2.1}                                         # +5% pool move on a 2.0 entry
    # B (no fresh tick), C (no reference) and D (no entry price) are left for Jupiter


def test_pool_tick_price_reads_the_newest_tick_and_ignores_stale_ones(tmp_path):
    import sqlite3

    from solana_launch_guard.grad_take_shadow import pool_tick_price

    db = tmp_path / "t.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE pool_ticks (at REAL, mint TEXT, slot INTEGER, base_reserve REAL, quote_reserve REAL, price_sol REAL)")
    con.executemany("INSERT INTO pool_ticks VALUES (?,?,?,?,?,?)", [(100.0, "M", 1, 1, 1, 0.5), (110.0, "M", 2, 1, 1, 0.6)])
    con.commit()
    con.close()
    assert pool_tick_price("M", now=111.0, db=db) == 0.6
    assert pool_tick_price("M", now=111.0, at_or_before=105.0, db=db) == 0.5
    assert pool_tick_price("M", now=200.0, max_age=4.0, db=db) is None       # too old
    assert pool_tick_price("X", now=111.0, db=db) is None


def test_entry_runup_is_the_pool_price_move_from_its_first_tick_to_the_buy(tmp_path):
    import sqlite3

    from solana_launch_guard.grad_take_shadow import entry_runup_fields

    db = tmp_path / "t.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE pool_ticks (at REAL, mint TEXT, slot INTEGER, base_reserve REAL, quote_reserve REAL, price_sol REAL)")
    con.executemany("INSERT INTO pool_ticks VALUES (?,?,?,?,?,?)",
                    [(1022.0, "M", 1, 1, 1, 1.00), (1050.0, "M", 2, 1, 1, 1.02), (1076.0, "M", 3, 1, 1, 1.04)])
    con.commit()
    con.close()
    out = entry_runup_fields("M", 1000.0, 1077.0, db=db)
    assert out == {"pool_runup_since_grad_pct": 4.0, "pool_first_tick_s": 22.0}
    assert entry_runup_fields("M", 1000.0, 1077.0, db=tmp_path / "missing.db") == {}
    assert entry_runup_fields("X", 1000.0, 1077.0, db=db) == {}


def test_the_late_screen_reads_the_pool_feed_first_and_falls_back_to_jupiter(tmp_path):
    import sqlite3

    from solana_launch_guard.grad_take_shadow import pool_move_since

    db = tmp_path / "t.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE pool_ticks (at REAL, mint TEXT, slot INTEGER, base_reserve REAL, quote_reserve REAL, price_sol REAL)")
    con.executemany("INSERT INTO pool_ticks VALUES (?,?,?,?,?,?)",
                    [(1029.0, "M", 1, 1, 1, 1.00), (1075.0, "M", 2, 1, 1, 0.95)])
    con.commit()
    con.close()
    assert round(pool_move_since("M", 1030.0, 1076.0, db=db), 2) == -5.0
    assert pool_move_since("M", 1100.0, 1101.0, db=db) is None              # nothing near the reference time
    book = _book(tmp_path)
    # the pool says -5%: skipped even though the Jupiter reference would pass
    out = _enter(book, final=True, move_since_ref_of=lambda m: -5.0, ref_price_of=lambda m: 1.0)
    assert out[0] == "skip" and "pool feed" in out[1]["reason"]
    # no pool reading: the Jupiter reference decides, as before
    assert _enter(_book(tmp_path / "b"), final=True, move_since_ref_of=lambda m: None, ref_price_of=lambda m: 1.0)[0] == "bought"
    assert _enter(_book(tmp_path / "c"), final=True, move_since_ref_of=lambda m: 1.0, ref_price_of=lambda m: None)[0] == "bought"


def test_trimcreator_skips_a_token_whose_creator_has_already_sold_and_waits_for_the_look(tmp_path):
    from solana_launch_guard.grad_take_shadow import (
        GRAD_TRIMCREATOR_AGENT_ID, UNLIMITED_VARIANTS, VARIANTS, creator_stack_reason)

    assert VARIANTS["trimcreator"][0] == GRAD_TRIMCREATOR_AGENT_ID and "trimcreator" in UNLIMITED_VARIANTS
    assert creator_stack_reason({"hf_wallets_pct": 93.0}, 80.0) is None                      # the creator still holds
    assert "creator already sold" in creator_stack_reason({"hf_wallets_pct": 14.0}, 80.0)    # only the sniper is left
    assert creator_stack_reason({"hf_wallets_pct": 80.0}, 80.0) is None                      # boundary: needs 80%
    assert creator_stack_reason({}, 80.0).startswith("wait: ") and creator_stack_reason(None, 80.0).startswith("wait: ")
    book = _book(tmp_path)
    gate = lambda m: creator_stack_reason(None, 80.0)
    out = _enter(book, final=False, entry_gate=gate)
    assert out[0] == "wait" and "not ready" in out[1]["reason"]                              # retried next cycle
    out = _enter(book, final=True, entry_gate=gate)
    assert out[0] == "skip" and "by the last attempt" in out[1]["reason"]
    assert _enter(_book(tmp_path / "s"), final=True, entry_gate=lambda m: creator_stack_reason({"hf_wallets_pct": 14.0}, 80.0))[0] == "skip"
    assert _enter(_book(tmp_path / "k"), final=True, entry_gate=lambda m: creator_stack_reason({"hf_wallets_pct": 93.0}, 80.0))[0] == "bought"


def test_trimcreator_uses_the_look_just_before_the_buy_and_waits_briefly_for_it():
    from solana_launch_guard.grad_take_shadow import newest_holder_look

    class Holders:
        def __init__(self, looks):
            self.looks = looks

        def get(self, mint, key=None):
            return self.looks.get(key or mint, {})

    late, buy = {"hf_wallets_pct": 93.0}, {"hf_wallets_pct": 14.0}
    assert newest_holder_look(Holders({"M@late": late, "M@buy": buy}), "M", 1000.0, 1076.0, 75.0) == buy
    assert newest_holder_look(Holders({"M@late": late}), "M", 1000.0, 1078.0, 75.0) is None        # waits for it
    assert newest_holder_look(Holders({"M@late": late}), "M", 1000.0, 1084.0, 75.0) == late        # then the late look
    assert newest_holder_look(Holders({}), "M", 1000.0, 1090.0, 75.0) is None


def test_a_failed_holder_read_is_queued_again():
    import queue

    from solana_launch_guard.holder_forensics import HolderWorker

    w = HolderWorker.__new__(HolderWorker)
    w.results, w._queued, w._queue = {}, set(), queue.Queue()
    w.request("M", "C", key="M@late")
    assert w._queue.qsize() == 1
    w._queued.discard("M@late")          # what _run does after an empty (failed) read
    w.request("M", "C", key="M@late")
    assert w._queue.qsize() == 2


def _autopsy_file(tmp_path, rows):
    path = tmp_path / "autopsy.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows) + "not json\n")
    return str(path)


def test_repeat_rug_wallets_counts_only_earlier_rugs_and_never_the_creator(tmp_path):
    from solana_launch_guard.grad_take_shadow import repeat_rug_wallets

    rows = ([{"seller": "A", "closed_at": 100.0 + i, "sol_taken": 150.0} for i in range(3)]
            + [{"seller": "B", "closed_at": 100.0, "sol_taken": 150.0}, {"seller": "B", "closed_at": 101.0, "sol_taken": 150.0}]
            + [{"seller": "C", "closed_at": 100.0 + i, "seller_is_creator": True, "sol_taken": 150.0} for i in range(4)]
            + [{"error": "no pool"}, {"seller": None, "closed_at": 5.0}])
    path = _autopsy_file(tmp_path, rows)
    assert repeat_rug_wallets(path, 3) == {"A"}                       # B has two rugs, the creator never counts
    assert repeat_rug_wallets(path, 2) == {"A", "B"}
    assert repeat_rug_wallets(path, 3, before=102.0) == set()         # a replay knows only the rugs before the entry
    assert repeat_rug_wallets(path, 3, before=103.0) == {"A"}
    assert repeat_rug_wallets(str(tmp_path / "missing.jsonl"), 3) == set()


def test_trimlow_takes_3_percent_only_when_a_listed_wallet_holds_10_percent():
    from solana_launch_guard.grad_take_shadow import (
        GRAD_TRIMLOW_AGENT_ID, UNLIMITED_VARIANTS, VARIANTS, listed_wallet_take)

    assert VARIANTS["trimlow"][0] == GRAD_TRIMLOW_AGENT_ID and "trimlow" in UNLIMITED_VARIANTS
    look = {"hf_top_wallets": [["CREATOR", 79.4], ["A", 14.3], ["B", 0.2]]}
    assert listed_wallet_take(look, {"A"}) == (3.0, "A")
    assert listed_wallet_take(look, {"B"}) == (5.0, None)             # listed but holds under 10%
    assert listed_wallet_take(look, {"X"}) == (5.0, None)             # nobody listed: exactly trimlite
    assert listed_wallet_take({"hf_top_wallets": [["A", 10.0]]}, {"A"}) == (3.0, "A")      # boundary: 10% counts
    assert listed_wallet_take({"hf_top_wallets": [["A", 9.9]]}, {"A"}) == (5.0, None)
    assert listed_wallet_take(None, {"A"}) == (5.0, None) and listed_wallet_take({}, {"A"}) == (5.0, None)
    assert listed_wallet_take(look, {"A"}, small=5.0, low=2.0) == (2.0, "A")
    assert listed_wallet_take(look, set()) == (5.0, None)


def test_trimdump_skips_a_repeat_rugger_and_never_loses_a_trade_to_a_missing_look(tmp_path):
    from solana_launch_guard.grad_take_shadow import (
        GRAD_TRIMDUMP_AGENT_ID, UNLIMITED_VARIANTS, VARIANTS, repeat_rugger_reason)

    assert VARIANTS["trimdump"][0] == GRAD_TRIMDUMP_AGENT_ID and "trimdump" in UNLIMITED_VARIANTS
    look = {"hf_top_wallets": [["CREATOR", 79.4], ["A", 13.3], ["B", 0.2]]}
    assert "repeat rugger A" in repeat_rugger_reason(look, {"A"})
    assert repeat_rugger_reason(look, {"B"}) is None                                  # listed but holds 0.2%
    assert repeat_rugger_reason(look, set()) is None                                  # nobody listed: trimlite
    assert repeat_rugger_reason({"hf_top_wallets": [["A", 10.0]]}, {"A"}) is not None  # boundary: 10% counts
    assert repeat_rugger_reason(None, {"A"}, waited_out=False).startswith("wait: ")   # retried while it waits
    assert repeat_rugger_reason(None, {"A"}, waited_out=True) is None                  # then bought without the check
    gate = lambda m: repeat_rugger_reason(look, {"A"})
    assert _enter(_book(tmp_path / "s"), final=True, entry_gate=gate)[0] == "skip"
    assert _enter(_book(tmp_path / "b"), final=True, entry_gate=lambda m: repeat_rugger_reason(look, {"X"}))[0] == "bought"


def test_holder_watch_look_reads_the_newest_finished_look_from_the_end_of_the_file(tmp_path):
    from solana_launch_guard.grad_take_shadow import holder_watch_look

    path = tmp_path / "hw.jsonl"
    rows = [{"mint": "M", "offset_s": 31.0, "top_wallets": [["A", 13.0]], "wallets_pct": 92.0},
            {"mint": "M", "offset_s": 61.0, "top_wallets": [["A", 13.1]], "wallets_pct": 92.5},
            {"mint": "M", "offset_s": 76.0, "top_wallets": [["A", 0.0]], "wallets_pct": 79.0},
            {"mint": "OTHER", "offset_s": 70.0, "top_wallets": [["Z", 50.0]], "wallets_pct": 50.0}]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows) + "broken line\n")
    look = holder_watch_look("M", 1000.0, 1070.0, path=str(path))         # +70 s: the +76 s look is not taken yet
    assert look["hf_top_wallets"] == [["A", 13.1]] and look["hf_look_offset_s"] == 61.0
    assert holder_watch_look("M", 1000.0, 1080.0, path=str(path))["hf_look_offset_s"] == 76.0
    assert holder_watch_look("M", 1000.0, 1040.0, path=str(path)) is None    # only the +31 s look: too early
    assert holder_watch_look("NONE", 1000.0, 1080.0, path=str(path)) is None
    assert holder_watch_look("M", 1000.0, 1080.0, path=str(tmp_path / "missing.jsonl")) is None


def test_trimbigwallet_takes_15_percent_on_a_big_take_wallets_tokens_and_the_rug_screens_leave_it_out(monkeypatch):
    from solana_launch_guard.grad_take_shadow import (
        DEFAULT_BIG_TAKE_WALLETS, GRAD_TRIMBIGWALLET_AGENT_ID, UNLIMITED_VARIANTS, VARIANTS, big_take_wallets,
        listed_wallet_take)

    assert VARIANTS["trimbigwallet"][0] == GRAD_TRIMBIGWALLET_AGENT_ID and "trimbigwallet" in UNLIMITED_VARIANTS
    monkeypatch.delenv("GRAD_BIG_TAKE_WALLETS", raising=False)
    big = big_take_wallets()
    assert big == {DEFAULT_BIG_TAKE_WALLETS} and DEFAULT_BIG_TAKE_WALLETS.startswith("2w3nD9Vd")
    look = {"hf_top_wallets": [["CREATOR", 79.4], [DEFAULT_BIG_TAKE_WALLETS, 13.5]]}
    assert listed_wallet_take(look, big, small=5.0, low=15.0, min_hold_pct=3.0) == (15.0, DEFAULT_BIG_TAKE_WALLETS)
    assert listed_wallet_take({"hf_top_wallets": [["OTHER", 13.5]]}, big, small=5.0, low=15.0, min_hold_pct=3.0) == (5.0, None)
    assert listed_wallet_take(None, big, small=5.0, low=15.0, min_hold_pct=3.0) == (5.0, None)
    assert ({DEFAULT_BIG_TAKE_WALLETS, "RUGGER"} - big) == {"RUGGER"}            # the rug screens drop it
    monkeypatch.setenv("GRAD_BIG_TAKE_WALLETS", "A, B,")
    assert big_take_wallets() == {"A", "B"}
    monkeypatch.setenv("GRAD_BIG_TAKE_WALLETS", "")
    assert big_take_wallets() == set()


def test_a_one_reading_price_glitch_is_held_back_one_cycle_unless_the_pool_confirms_it():
    from solana_launch_guard.grad_take_shadow import drop_price_glitches

    opened = "2026-10-15T18:46:42+00:00"
    held = {"A": {"entry_price": 1.0, "opened_at": opened}, "B": {"entry_price": 1.0, "opened_at": opened},
            "C": {"entry_price": 1.0, "opened_at": opened}}
    prices = {"A": 0.62, "B": 0.62, "C": 0.99}                       # A and B read -38%, C is fine
    pool = {"A": 4.0, "B": -60.0, "C": 1.0}                           # the pool is flat for A, collapsed for B
    skips: dict[str, int] = {}
    out, skipped = drop_price_glitches(prices, held, now=0.0, pool_move_of=lambda m, o: pool[m], skips=skips)
    assert out == {"B": 0.62, "C": 0.99} and skipped == ["A"] and skips == {"A": 1}   # the pool-confirmed rug (B) exits at once
    out, skipped = drop_price_glitches(prices, held, now=0.0, pool_move_of=lambda m, o: pool[m], skips=skips)
    assert out["A"] == 0.62 and skipped == [] and skips == {}          # still down one reading later: it is real
    # a glitch: the next reading is back above the line, which clears the count
    skips = {"A": 1}
    out, skipped = drop_price_glitches({"A": 0.99}, {"A": held["A"]}, now=0.0, pool_move_of=lambda m, o: 0.0, skips=skips)
    assert out == {"A": 0.99} and skips == {}
    # no fresh pool data: it still waits one reading, then trusts it
    skips = {}
    out, skipped = drop_price_glitches({"A": 0.62}, {"A": held["A"]}, now=0.0, pool_move_of=lambda m, o: None, skips=skips)
    assert out == {} and skipped == ["A"]
    out, _ = drop_price_glitches({"A": 0.62}, {"A": held["A"]}, now=0.0, pool_move_of=lambda m, o: None, skips=skips)
    assert out == {"A": 0.62}
    # a pool drop of 10% (past the 7.5% agreement line) lets the exit through at once
    out, _ = drop_price_glitches({"A": 0.62}, {"A": held["A"]}, now=0.0, pool_move_of=lambda m, o: -10.0, skips={})
    assert out == {"A": 0.62}
    # the -1% stop is untouched: a reading only 3% under the entry is never held back
    out, _ = drop_price_glitches({"A": 0.97}, {"A": held["A"]}, now=0.0, pool_move_of=lambda m, o: 4.0, skips={})
    assert out == {"A": 0.97}


def test_pool_move_since_ignores_a_stale_last_update_when_asked(tmp_path):
    import sqlite3

    from solana_launch_guard.grad_take_shadow import pool_move_since

    db = tmp_path / "t.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE pool_ticks (at REAL, mint TEXT, slot INTEGER, base_reserve REAL, quote_reserve REAL, price_sol REAL)")
    con.execute("INSERT INTO pool_ticks VALUES (100, 'M', 1, 1, 1, 1.0)")
    con.execute("INSERT INTO pool_ticks VALUES (130, 'M', 2, 1, 1, 0.9)")
    con.commit()
    con.close()
    assert abs(pool_move_since("M", 100.0, 135.0, db=db) + 10.0) < 1e-9
    assert abs(pool_move_since("M", 100.0, 135.0, db=db, max_age=15.0) + 10.0) < 1e-9
    assert pool_move_since("M", 100.0, 200.0, db=db, max_age=15.0) is None       # the newest update is 70 s old


def test_a_variant_can_override_the_take_and_the_stop_from_its_own_env_settings(monkeypatch):
    from solana_launch_guard.grad_take_shadow import grad_take_policy, variant_exit_policy

    for name in ("GRAD_TRIMDUMP_TAKE_PCT", "GRAD_TRIMDUMP_STOP_PCT"):
        monkeypatch.delenv(name, raising=False)
    base = grad_take_policy()
    assert variant_exit_policy("trimdump", base) == base                      # unset: the shared settings
    monkeypatch.setenv("GRAD_TRIMDUMP_TAKE_PCT", "10")
    monkeypatch.setenv("GRAD_TRIMDUMP_STOP_PCT", "2")
    out = variant_exit_policy("trimdump", base)
    assert out.early_take_pct == 10.0 and out.stop_loss_pct == 2.0
    assert variant_exit_policy("trimlite", base) == base                      # other books are untouched
    monkeypatch.setenv("GRAD_TRIMDUMP_STOP_PCT", "150")                       # nonsense is ignored
    assert variant_exit_policy("trimdump", base).stop_loss_pct == base.stop_loss_pct


def test_trimquiet_skips_a_token_that_was_already_crowded_at_the_early_look():
    from solana_launch_guard.grad_take_shadow import (
        GRAD_TRIMQUIET_AGENT_ID, UNLIMITED_VARIANTS, VARIANTS, crowd_reason)

    assert VARIANTS["trimquiet"][0] == GRAD_TRIMQUIET_AGENT_ID and "trimquiet" in UNLIMITED_VARIANTS
    assert "crowded: 31 buys" in crowd_reason({"buys_5m": 31}, 24.0)
    assert crowd_reason({"buys_5m": 24}, 24.0) is None and crowd_reason({"buys_5m": 10}, 24.0) is None   # boundary passes
    assert crowd_reason(None, 24.0) is None and crowd_reason({}, 24.0) is None                          # no early look: not skipped
    assert crowd_reason({"buys_5m": None}, 24.0) is None
    # v2: a late look (429 retries, a restart) counts more buys, so it is not used
    assert "crowded" in crowd_reason({"buys_5m": 126, "_at_offset": 19.9}, 24.0)
    assert crowd_reason({"buys_5m": 126, "_at_offset": 24.0}, 24.0) is None
    assert crowd_reason({"buys_5m": 126, "_at_offset": 24.0}, 24.0, max_look_s=30.0) is not None


def test_inflow_screen_measures_buyer_sol_since_the_opening_tick_and_skips_above_the_limit(tmp_path):
    import sqlite3
    import time

    from solana_launch_guard.grad_take_shadow import (
        GRAD_TRIMBOTH_AGENT_ID, UNLIMITED_VARIANTS, VARIANTS, inflow_reason, pool_inflow_sol)

    assert VARIANTS["trimboth"][0] == GRAD_TRIMBOTH_AGENT_ID and "trimboth" in UNLIMITED_VARIANTS
    db = tmp_path / "ticks.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE pool_ticks (at REAL, mint TEXT, slot INTEGER, base_reserve REAL, quote_reserve REAL, price_sol REAL)")
    grad = time.time() - 80
    # the first update already holds the opener's ~150 SOL; buyers then add 13 SOL; a later tick must not count
    con.executemany("INSERT INTO pool_ticks VALUES (?,?,?,?,?,?)",
                    [(grad + 3, "M", 1, 1.0, 236.0, 1.0), (grad + 40, "M", 2, 1.0, 241.0, 1.0),
                     (grad + 70, "M", 3, 1.0, 249.0, 1.0), (grad + 200, "M", 4, 1.0, 400.0, 1.0)])
    con.commit()
    con.close()
    assert pool_inflow_sol("M", grad, grad + 75, db_path=db) == 13.0
    assert pool_inflow_sol("M", grad, grad + 50, db_path=db) == 5.0
    assert pool_inflow_sol("OTHER", grad, grad + 75, db_path=db) is None          # no ticks: unknown, never skipped
    assert pool_inflow_sol("M", grad - 100, grad + 75, db_path=db) is None        # no tick in the first 30 s
    assert pool_inflow_sol("M", grad, grad + 75, db_path=db, max_stale_seconds=-1) is None   # recorder looks down
    assert "inflow: 13.0 SOL" in inflow_reason(13.0, 12.0)
    assert inflow_reason(12.0, 12.0) is None and inflow_reason(None, 12.0) is None


def test_trimdump_pool_cap_and_trimbigpool_hold_override(monkeypatch):
    from solana_launch_guard.grad_take_shadow import (
        GRAD_TRIMBIGPOOL_AGENT_ID, UNLIMITED_VARIANTS, VARIANTS, grad_take_policy, variant_exit_policy)

    assert VARIANTS["trimbigpool"][0] == GRAD_TRIMBIGPOOL_AGENT_ID and "trimbigpool" in UNLIMITED_VARIANTS
    base = grad_take_policy()
    monkeypatch.setenv("GRAD_TRIMBIGPOOL_TAKE_PCT", "10")
    monkeypatch.setenv("GRAD_TRIMBIGPOOL_STOP_PCT", "2")
    monkeypatch.setenv("GRAD_TRIMBIGPOOL_HOLD_SECONDS", "1800")
    p = variant_exit_policy("trimbigpool", base)
    assert (p.early_take_pct, p.stop_loss_pct, p.max_hold_seconds) == (10.0, 2.0, 1800.0)
    assert p.stagnation_window_seconds >= 3600.0
    assert variant_exit_policy("trimlite", base) == base                       # no override: unchanged


def test_trimdump_skips_a_pool_over_the_cap(tmp_path):
    outcome, detail = _enter(_book(tmp_path), pool=150_000.0, max_liquidity_usd=100_000.0)
    assert outcome == "skip" and "over the $100,000 cap" in detail["reason"]
    (tmp_path / "a").mkdir(), (tmp_path / "b").mkdir()
    assert _enter(_book(tmp_path / "a"), pool=60_000.0, max_liquidity_usd=100_000.0)[0] == "bought"
    assert _enter(_book(tmp_path / "b"), pool=150_000.0)[0] == "bought"              # no cap set: unchanged


def test_rug_rate_wallets_lists_only_wallets_with_a_high_rug_rate(tmp_path):
    import json

    from solana_launch_guard.grad_take_shadow import rug_rate_wallets

    aut, hw = tmp_path / "a.jsonl", tmp_path / "h.jsonl"
    aut.write_text("\n".join(json.dumps(r) for r in [
        {"seller": "CLEANISH", "sol_taken": 150.0}, {"seller": "BAD", "sol_taken": 150.0}, {"seller": "BAD", "sol_taken": 150.0},
        {"seller": "NOLOOK", "sol_taken": 150.0}, {"seller": "CREATOR", "seller_is_creator": True, "sol_taken": 150.0}]) + "\n")
    looks = [{"mint": f"M{i}", "target_s": 75.0, "top_wallets": [["CLEANISH", 13.5]]} for i in range(80)]
    looks += [{"mint": f"B{i}", "target_s": 75.0, "top_wallets": [["BAD", 13.4]]} for i in range(10)]
    looks += [{"mint": "X", "target_s": 60.0, "top_wallets": [["BAD", 13.4]]}]            # only the +75 s look counts
    hw.write_text("\n".join(json.dumps(r) for r in looks) + "\n")
    listed = rug_rate_wallets(0.02, autopsy_path=str(aut), holder_path=str(hw), cache_seconds=0)
    assert listed == {"BAD", "NOLOOK"}            # 1/80 = 1.25% comes back; 2/10 stays; no look on record = 100%


def test_trimorig_is_registered_with_its_own_ledger():
    from solana_launch_guard.grad_take_shadow import GRAD_TRIMORIG_AGENT_ID, UNLIMITED_VARIANTS, VARIANTS

    assert VARIANTS["trimorig"][0] == GRAD_TRIMORIG_AGENT_ID and "trimorig" in UNLIMITED_VARIANTS
    assert VARIANTS["trimorig"][3] == "launch_guard_grad_trimorig_capital.json"
    assert VARIANTS["trimorig"][3] != VARIANTS["trimlite"][3]


def test_trim6_is_registered_and_takes_six_with_a_two_percent_stop(monkeypatch):
    from solana_launch_guard.grad_take_shadow import GRAD_TRIM6_AGENT_ID, UNLIMITED_VARIANTS, VARIANTS, grad_take_policy, variant_exit_policy

    assert VARIANTS["trim6"][0] == GRAD_TRIM6_AGENT_ID and "trim6" in UNLIMITED_VARIANTS
    assert VARIANTS["trim6"][3] == "launch_guard_grad_trim6_capital.json"
    monkeypatch.setenv("GRAD_TRIM6_TAKE_PCT", "6")
    monkeypatch.setenv("GRAD_TRIM6_STOP_PCT", "2")
    p = variant_exit_policy("trim6", grad_take_policy())
    assert (p.early_take_pct, p.stop_loss_pct) == (6.0, 2.0)


def test_a_book_can_set_its_own_order_size(monkeypatch):
    from solana_launch_guard.grad_take_shadow import _env_float

    monkeypatch.setenv("GRAD_TAKE_ORDER_USD", "10")
    monkeypatch.setenv("GRAD_TRIM6_ORDER_USD", "20")
    assert (_env_float("GRAD_TRIM6_ORDER_USD", 0.0) or _env_float("GRAD_TAKE_ORDER_USD", 10.0)) == 20.0
    assert (_env_float("GRAD_TRIMLITE_ORDER_USD", 0.0) or _env_float("GRAD_TAKE_ORDER_USD", 10.0)) == 10.0


def test_trimwallet_plan_sells_below_the_wallets_usual_pull_level():
    from solana_launch_guard.grad_take_shadow import GRAD_TRIMWALLET_AGENT_ID, VARIANTS, wallet_exit_plan

    assert VARIANTS["trimwallet"][0] == GRAD_TRIMWALLET_AGENT_ID
    now = 10_000.0
    times = {"RUG": [100.0, 200.0, 300.0], "NEW": [9_000.0]}
    gains = {"RUG": [(100.0, 6.0), (200.0, 8.0), (300.0, 10.0)]}
    look = [["CURVE", 79.4], ["RUG", 13.5]]
    take, wallet, why = wallet_exit_plan(look, times, gains, now, 1.0, 1.02)       # median 8% -> 80% = 6.4% over first
    assert wallet == "RUG" and abs(take - ((1.064 / 1.02) - 1) * 100) < 1e-6           # about +4.3% above our entry
    assert wallet_exit_plan(look, times, gains, now, 1.0, 1.04)[0] is None              # +2.3% room: under the 3.5% needed
    assert "no repeat-rug wallet" in wallet_exit_plan([["CLEAN", 13.5]], times, gains, now, 1.0, 1.0)[2]
    assert "earlier pulls" in wallet_exit_plan([["NEW", 13.0]], times, gains, now, 1.0, 1.0)[2]   # no pull history yet
    late = {"RUG": [(9_800.0, 6.0), (9_850.0, 8.0), (9_900.0, 10.0)]}                  # pulls not known 700 s before now
    assert wallet_exit_plan(look, times, late, now, 1.0, 1.0)[0] is None
    assert wallet_exit_plan(look, times, gains, now, 1.0, 1.0, exempt={"RUG"})[0] is None


def test_pool_first_and_now_reads_the_recorder(tmp_path):
    import sqlite3
    import time

    from solana_launch_guard.grad_take_shadow import pool_first_and_now

    db = tmp_path / "t.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE pool_ticks (at REAL, mint TEXT, slot INTEGER, base_reserve REAL, quote_reserve REAL, price_sol REAL)")
    g = time.time() - 40
    con.executemany("INSERT INTO pool_ticks VALUES (?,?,?,?,?,?)",
                    [(g + 3, "M", 1, 1.0, 236.0, 2.0), (g + 30, "M", 2, 1.0, 240.0, 2.1), (g + 39, "M", 3, 1.0, 241.0, 2.2)])
    con.commit(); con.close()
    assert pool_first_and_now("M", g, g + 40, db_path=db) == (2.0, 236.0, 2.2)
    assert pool_first_and_now("M", g, g + 100, db_path=db) is None                       # newest reading too old
    assert pool_first_and_now("X", g, g + 40, db_path=db) is None


def test_pool_recorder_liquidity_keeps_a_paper_exit_from_booking_100_percent_impact(tmp_path):
    import sqlite3
    import time

    from solana_launch_guard.copy_lowliq_shadow import impact_pct
    from solana_launch_guard.grad_take_shadow import pool_recorder_liquidity

    db = tmp_path / "t.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE pool_ticks (at REAL, mint TEXT, slot INTEGER, base_reserve REAL, quote_reserve REAL, price_sol REAL)")
    now = time.time()
    con.execute("INSERT INTO pool_ticks VALUES (?,?,?,?,?,?)", (now - 3, "M", 1, 1.0, 240.0, 2.0))
    con.commit(); con.close()
    pool = pool_recorder_liquidity("M", now, db_path=db, reference=lambda _t: 117.5)
    assert abs(pool["liquidity_usd"] - 2 * 240.0 * 117.5) < 1e-6                         # about $56k
    assert impact_pct(10.0, pool["liquidity_usd"]) < 0.1                                 # a $10 order barely moves it
    assert impact_pct(10.0, 0.0) == 100.0                                                # the bug: zero size = 100% impact
    assert pool_recorder_liquidity("X", now, db_path=db, reference=lambda _t: 117.5) is None
    assert pool_recorder_liquidity("M", now + 60, db_path=db, reference=lambda _t: 117.5) is None   # reading too old
    assert pool_recorder_liquidity("M", now, db_path=db, reference=lambda _t: None) is None
    # no SOL reference (it could not be computed): the stand-in price still gives a size, so the book is not blind
    stand_in = pool_recorder_liquidity("M", now, db_path=db, reference=lambda _t: None, default_sol_usd=100.0)
    assert abs(stand_in["liquidity_usd"] - 2 * 240.0 * 100.0) < 1e-6
    assert pool_recorder_liquidity("X", now, db_path=db, reference=lambda _t: None, default_sol_usd=100.0) is None


def test_only_real_pulls_put_a_wallet_on_the_rug_lists(tmp_path):
    import json

    from solana_launch_guard.grad_take_shadow import is_real_pull, repeat_rug_wallets

    assert is_real_pull({"seller": "A", "sol_taken": 150.0, "share_of_pool_sol_pct": 70.0})
    assert is_real_pull({"seller": "B", "sol_taken": 121.4, "share_of_pool_sol_pct": 11.2})          # a big-pool pull
    assert not is_real_pull({"seller": "C", "sol_taken": 0.1, "share_of_pool_sol_pct": 0.1})         # a bystander
    assert not is_real_pull({"seller": "D", "sol_taken": 150.0, "seller_is_creator": True})
    assert not is_real_pull({"seller": "E", "sol_taken": 150.0, "invalid": "paper bug"})
    path = tmp_path / "a.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in [{"seller": "A", "sol_taken": 150.0, "closed_at": 1.0},
                                                       {"seller": "C", "sol_taken": 0.1, "closed_at": 2.0}]) + "\n")
    assert repeat_rug_wallets(str(path), min_rugs=1) == {"A"}


def test_trimwallet_plans_around_the_listed_holder_that_pulls_lowest():
    from solana_launch_guard.grad_take_shadow import wallet_exit_plan

    now = 10_000.0
    times = {"HIGH": [100.0], "LOW": [100.0], "NEW": [100.0]}
    gains = {"HIGH": [(100.0, 10.0), (200.0, 10.0), (300.0, 10.0)], "LOW": [(100.0, 6.0), (200.0, 6.0), (300.0, 6.0)]}
    take, wallet, _ = wallet_exit_plan([["HIGH", 13.5], ["LOW", 11.0]], times, gains, now, 1.0, 1.0)
    assert wallet == "LOW" and abs(take - 4.8) < 1e-9                     # 80% of LOW's +6%, not HIGH's +10%
    take, wallet, why = wallet_exit_plan([["HIGH", 13.5], ["NEW", 11.0]], times, gains, now, 1.0, 1.0)
    assert take is None and wallet == "NEW" and "earlier pulls" in why    # a listed holder with no history: skip


def test_few_holder_books_are_registered_and_unlimited():
    from solana_launch_guard.grad_take_shadow import FEW_VARIANTS, UNLIMITED_VARIANTS, VARIANTS
    for variant in FEW_VARIANTS:
        assert variant in VARIANTS and variant in UNLIMITED_VARIANTS
    assert len({VARIANTS[v][0] for v in FEW_VARIANTS}) == 3 and len({VARIANTS[v][3] for v in FEW_VARIANTS}) == 3


def test_holder_count_reason_buys_few_holders_and_waits_for_a_count():
    from solana_launch_guard.grad_take_shadow import holder_count_reason
    assert holder_count_reason({"holder_count": 250}, 250) is None
    assert "1170 holders" in holder_count_reason({"holder_count": 1170}, 250)
    assert holder_count_reason({}, 250).startswith("wait: ")
    assert holder_count_reason(None, 250).startswith("wait: ")


def test_holder_count_reason_without_a_count_uses_the_inflow_limit_when_set():
    from solana_launch_guard.grad_take_shadow import holder_count_reason
    assert holder_count_reason({}, 250, inflow_sol=6.5, max_unknown_inflow_sol=7.0) is None
    assert "8.0 SOL" in holder_count_reason({}, 250, inflow_sol=8.0, max_unknown_inflow_sol=7.0)
    assert "no pool inflow" in holder_count_reason({}, 250, inflow_sol=None, max_unknown_inflow_sol=7.0)
    # a known count still decides, whatever the inflow
    assert "900 holders" in holder_count_reason({"holder_count": 900}, 250, inflow_sol=1.0, max_unknown_inflow_sol=7.0)


def test_wallet_exit_plan_skips_a_pool_that_has_already_dumped():
    from solana_launch_guard.grad_take_shadow import wallet_exit_plan
    now = 2_000_000.0
    look = [("W" * 44, 13.5)]
    times = {"W" * 44: [now - 5000, now - 4000, now - 3000]}
    gains = {"W" * 44: [(now - 5000, 8.0), (now - 4000, 8.0), (now - 3000, 8.0)]}
    take, wallet, why = wallet_exit_plan(look, times, gains, now, 1.0, 1.02)       # 6.4% over first, +2% now
    assert take is not None and 3.5 <= take <= 15
    take, wallet, why = wallet_exit_plan(look, times, gains, now, 1.0, 0.15)       # price down 85%: a "take" of +600%
    assert take is None and "already dumped" in why


def test_dumped_pool_reason_skips_a_pool_far_below_its_first_price():
    from solana_launch_guard.grad_take_shadow import dumped_pool_reason
    assert dumped_pool_reason((1.0, 230.0, 0.14), 0.5) == "pool price is 0.14x its first price: already dumped"
    assert dumped_pool_reason((1.0, 230.0, 0.98), 0.5) is None          # a normal pool
    assert dumped_pool_reason((1.0, 230.0, 0.14), 0.0) is None          # off by default
    assert dumped_pool_reason(None, 0.5) is None                        # no pool reading: not a reason to skip


def test_trimwallet45_is_a_wallet_variant_with_its_own_book_and_takes():
    from solana_launch_guard.grad_take_shadow import GRAD_TRIMWALLET45_AGENT_ID, UNLIMITED_VARIANTS, VARIANTS, WALLET_VARIANTS
    assert WALLET_VARIANTS == ("trimwallet", "trimwallet45")
    assert "trimwallet45" in VARIANTS and "trimwallet45" in UNLIMITED_VARIANTS
    assert VARIANTS["trimwallet45"][0] == GRAD_TRIMWALLET45_AGENT_ID != VARIANTS["trimwallet"][0]
    assert VARIANTS["trimwallet45"][3] != VARIANTS["trimwallet"][3]


def test_keep_full_ticks_writes_each_mint_once(tmp_path):
    from solana_launch_guard import grad_take_shadow as G
    path = tmp_path / "keep.txt"
    G._FULL_KEEP_SEEN.clear()
    G.keep_full_ticks("A" * 44, path)
    G.keep_full_ticks("A" * 44, path)
    G._FULL_KEEP_SEEN.clear()                                  # a restarted book does not add it twice either
    G.keep_full_ticks("A" * 44, path)
    G.keep_full_ticks("B" * 44, path)
    assert path.read_text().split() == ["A" * 44, "B" * 44]


def test_trimlite10_is_trimlite_with_its_own_book_and_exit():
    import os
    from solana_launch_guard.grad_take_shadow import UNLIMITED_VARIANTS, VARIANTS, grad_take_policy, variant_exit_policy
    assert "trimlite10" in VARIANTS and "trimlite10" in UNLIMITED_VARIANTS
    assert VARIANTS["trimlite10"][3] != VARIANTS["trimlite"][3]
    os.environ["GRAD_TRIMLITE10_TAKE_PCT"], os.environ["GRAD_TRIMLITE10_STOP_PCT"] = "10", "3"
    try:
        policy = variant_exit_policy("trimlite10", grad_take_policy())
        assert policy.early_take_pct == 10 and policy.stop_loss_pct == 3
    finally:
        del os.environ["GRAD_TRIMLITE10_TAKE_PCT"], os.environ["GRAD_TRIMLITE10_STOP_PCT"]


def test_rugcheck_risk_reason_skips_the_market_cap_per_holder_warning_and_waits_for_a_report():
    from solana_launch_guard.grad_take_shadow import RC_VARIANTS, UNLIMITED_VARIANTS, VARIANTS, rugcheck_risk_reason
    flagged = {"rc_score": 65, "rc_risks": ["High market cap per holder:warn", "High ownership:danger"]}
    clean = {"rc_score": 59, "rc_risks": ["High ownership:danger", "Single holder ownership:danger"]}
    assert "High market cap per holder" in rugcheck_risk_reason(flagged)
    assert rugcheck_risk_reason(clean) is None
    assert rugcheck_risk_reason({}).startswith("wait: ") and rugcheck_risk_reason(None).startswith("wait: ")
    for v in RC_VARIANTS:
        assert v in VARIANTS and v in UNLIMITED_VARIANTS
    assert "trimrcwide" in RC_VARIANTS and VARIANTS["trimrcwide"][0] == "grad-trimrcwide-v1"   # own book, wider entries


def test_sol_pool_floor_follows_sols_price():
    from solana_launch_guard.grad_take_shadow import sol_pool_floor_usd
    # 85 SOL is the $20k floor at the $117.5 SOL the books ran on
    assert sol_pool_floor_usd(85, 20000.0, 0.0, reference=lambda now: 117.5) == pytest.approx(19975.0)
    # at $65 SOL the same 85-SOL pool is worth $11,050
    assert sol_pool_floor_usd(85, 20000.0, 0.0, reference=lambda now: 65.0) == pytest.approx(11050.0)
    # 0 keeps the dollar floor; an unknown SOL price falls back to it
    assert sol_pool_floor_usd(0, 20000.0, 0.0, reference=lambda now: 65.0) == 20000.0
    assert sol_pool_floor_usd(85, 20000.0, 0.0, reference=lambda now: None) == 20000.0


def test_sol_floor_still_separates_untouched_from_grown_pools():
    from solana_launch_guard.grad_take_shadow import sol_pool_floor_usd
    floor = sol_pool_floor_usd(85, 20000.0, 0.0, reference=lambda now: 65.0)
    assert 2 * 74 * 65.0 < floor < 2 * 90 * 65.0   # untouched ~74-SOL pool skipped, one with outside buying bought


def test_jupiter_sol_usd_caches_and_keeps_last_good() -> None:
    from solana_launch_guard import grad_take_shadow as g
    g._SOL_USD[:] = [0.0, 0.0]
    calls = []
    def fetch(mints):
        calls.append(mints)
        return {g.SOL_MINT: 64.0} if len(calls) == 1 else {}
    assert g.jupiter_sol_usd(1000.0, fetch=fetch) == 64.0
    assert g.jupiter_sol_usd(1100.0, fetch=fetch) == 64.0 and len(calls) == 1      # cached
    assert g.jupiter_sol_usd(2000.0, fetch=fetch) == 64.0 and len(calls) == 2      # failed fetch keeps last good
    g._SOL_USD[:] = [0.0, 0.0]
