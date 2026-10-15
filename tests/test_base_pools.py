from __future__ import annotations

from solana_launch_guard.base_pools import BaseStore, Tracker, parse_dex_pair, parse_pool, poll_once

NOW = 1_800_000_000.0


def _row(addr="0xAbC", age=120.0, liq="6191.5", symbol="FOMS", buys=19):
    import datetime as dt
    created = dt.datetime.fromtimestamp(NOW - age, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"id": f"base_{addr}", "attributes": {
        "address": addr, "name": f"{symbol} / ETH", "pool_created_at": created, "reserve_in_usd": liq,
        "fdv_usd": "120000", "base_token_price_usd": "0.00012",
        "price_change_percentage": {"m5": "1.5", "h1": "-3.2"},
        "transactions": {"m5": {"buys": buys, "sells": 8, "buyers": 15, "sellers": 4}},
        "volume_usd": {"m5": "17359.1"}},
        "relationships": {"dex": {"data": {"id": "uniswap-v4-base"}},
                          "base_token": {"data": {"id": f"base_0xTOKEN{addr[-3:]}"}}}}


def test_parse_pool_flattens_one_row_and_rejects_a_broken_one():
    tick = parse_pool(_row(), NOW)
    assert tick["pool"] == "0xabc" and tick["token"] == "0xtokenabc" and tick["symbol"] == "FOMS"
    assert tick["dex"] == "uniswap-v4-base" and tick["liq_usd"] == 6191.5 and tick["buys5"] == 19
    assert tick["buyers5"] == 15 and tick["chg1h"] == -3.2 and abs(tick["created"] - (NOW - 120.0)) < 1
    assert parse_pool({"attributes": {}}, NOW) is None
    sparse = _row()
    sparse["attributes"]["reserve_in_usd"] = None
    assert parse_pool(sparse, NOW)["liq_usd"] is None


def test_tracker_follows_new_pools_for_an_hour_and_keeps_the_newest_when_full():
    tracker = Tracker(track_seconds=3600.0, max_pools=2)
    ticks = [parse_pool(_row("0xaaa", age=100), NOW), parse_pool(_row("0xbbb", age=4000), NOW)]
    assert tracker.discover(ticks, NOW) == 1                      # the 4000 s old pool is not followed
    assert tracker.discover([parse_pool(_row("0xaaa", age=100), NOW)], NOW) == 0     # already followed
    tracker.discover([parse_pool(_row("0xccc", age=50), NOW), parse_pool(_row("0xddd", age=10), NOW)], NOW)
    assert set(tracker.pools) == {"0xccc", "0xddd"}               # over the cap: the oldest drops
    tracker.expire(NOW + 3590)
    assert set(tracker.pools) == {"0xddd"}                        # 0xccc is now over an hour old
    big = Tracker(max_pools=500)
    for i in range(65):
        big.pools[f"0x{i:03d}"] = NOW - i
    for pool in list(big.pools):
        big.tokens[pool] = f"0xt{pool}"
    assert [len(b) for b in big.batches()] == [30, 30, 5]


def _pair(addr="0xAbC", token="0xTOKENabc", age=120.0, buys=25, liq=6000.0):
    return {"pairAddress": addr, "dexId": "uniswap", "baseToken": {"address": token, "symbol": "FOMS"},
            "priceUsd": "0.00013", "liquidity": {"usd": liq}, "fdv": 130000, "pairCreatedAt": int((NOW - age) * 1000),
            "txns": {"m5": {"buys": buys, "sells": 9}}, "volume": {"m5": 5000.5},
            "priceChange": {"m5": 2.5, "h1": -1.0}}


def test_parse_dex_pair_gives_the_same_columns_without_buyer_counts():
    tick = parse_dex_pair(_pair(), NOW)
    assert tick["pool"] == "0xabc" and tick["token"] == "0xtokenabc" and tick["liq_usd"] == 6000.0
    assert tick["buys5"] == 25 and tick["sells5"] == 9 and tick["buyers5"] is None and tick["chg5"] == 2.5
    assert abs(tick["created"] - (NOW - 120.0)) < 1
    assert parse_dex_pair({"baseToken": {}}, NOW) is None
    assert parse_dex_pair({"pairAddress": "0x1", "pairCreatedAt": None}, NOW) is None


def test_a_cycle_discovers_with_geckoterminal_then_polls_with_dexscreener(tmp_path):
    calls = []

    def get(url):
        calls.append(url)
        if "new_pools" in url:
            return {"data": [_row("0xaaa", age=60)]}
        return [_pair("0xaaa", "0xTOKENaaa", buys=25), _pair("0xzzz", "0xTOKENaaa", buys=99)]   # another pair of the token

    store, tracker = BaseStore(tmp_path / "b.db"), Tracker()
    assert poll_once(store, tracker, get, NOW, discover=True) == 2        # one from discovery, one from the poll
    assert sum("new_pools" in u for u in calls) == 1 and sum("dexscreener.com/tokens/v1/base/0xtokenaaa" in u for u in calls) == 1
    assert poll_once(store, tracker, get, NOW + 30, discover=False) == 1  # no discovery this time
    assert sum("new_pools" in u for u in calls) == 1
    rows = store.db.execute("SELECT buys5 FROM base_ticks ORDER BY at, buys5").fetchall()
    assert [r[0] for r in rows] == [19, 25, 25]                           # the other pair of the token is not recorded
    store.prune(NOW + 10)
    assert store.db.execute("SELECT COUNT(*) FROM base_ticks").fetchone()[0] == 1


def test_a_rate_limited_discovery_still_polls_the_pools_already_followed(tmp_path):
    import urllib.error

    def get(url):
        if "new_pools" in url:
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)
        return [_pair("0xaaa", "0xTOKENaaa")]

    store, tracker = BaseStore(tmp_path / "b.db"), Tracker()
    tracker.pools["0xaaa"], tracker.tokens["0xaaa"] = NOW - 60, "0xtokenaaa"
    assert poll_once(store, tracker, get, NOW, discover=True) == 1
    assert tracker.discovery_ok is False                                  # the next cycle tries discovery again
