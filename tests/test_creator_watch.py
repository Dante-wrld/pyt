from __future__ import annotations

from solana_launch_guard.creator_watch import creator_share, due_readings


def _call(amount):
    def call(method, params):
        assert method == "getTokenAccountsByOwner" and params[1] == {"mint": "M"}
        accounts = [] if amount is None else [{"account": {"data": {"parsed": {"info": {"tokenAmount": {"amount": str(amount)}}}}}}]
        return {"value": accounts}
    return call


def test_creator_share_is_the_wallets_percent_of_supply():
    assert creator_share("M", "C", 1_000.0, call=_call(793)) == 79.3
    assert creator_share("M", "C", 1_000.0, call=_call(None)) == 0.0            # no token account: holds nothing
    assert creator_share("M", "C", 0.0, call=_call(5)) is None                  # no supply known


def test_a_failed_read_is_none_not_a_crash():
    def boom(method, params):
        raise ConnectionError("rate limited")
    assert creator_share("M", "C", 1_000.0, call=boom) is None


def test_readings_are_due_inside_the_window_every_interval():
    kw = dict(start=20.0, stop=600.0, interval=10.0)
    assert not due_readings(1000.0, None, 1010.0, **kw)                           # 10 s: too early
    assert due_readings(1000.0, None, 1021.0, **kw)                               # first reading
    assert not due_readings(1000.0, 21.0, 1025.0, **kw)                           # 4 s since the last
    assert due_readings(1000.0, 21.0, 1031.5, **kw)
    assert not due_readings(1000.0, 590.0, 1650.0, **kw)                          # past the window
