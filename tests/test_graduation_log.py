from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from solana_launch_guard import launch_guard_ingestion
from solana_launch_guard.graduation_log import GraduationLogger, classify, enabled
from solana_launch_guard.launch_guard_ingestion import LaunchIngestionMixin


def test_classify():
    assert classify({"txType": "create"}) == "create"
    assert classify({"txType": "CREATE"}) == "create"
    assert classify({"txType": "migrate"}) == "migrate"
    assert classify({"txType": "Migration"}) == "migrate"
    assert classify({"txType": "buy"}) is None
    assert classify({}) is None


def test_enabled_by_default_and_switchable(monkeypatch):
    assert enabled() is True
    for off in ("0", "false", "No"):
        monkeypatch.setenv("GRADUATION_LOG", off)
        assert enabled() is False
    monkeypatch.setenv("GRADUATION_LOG", "1")
    assert enabled() is True


def test_migrations_are_logged_and_creations_are_not(tmp_path):
    logger = GraduationLogger(tmp_path / "g.jsonl", tmp_path / "raw.jsonl", raw_budget=2)
    assert logger.handle({"txType": "create", "mint": "A"}, now=1.0) is False
    assert logger.handle({"txType": "migrate", "mint": "M1", "signature": "s",
                          "pool": "pump-amm"}, now=2.0) is True
    assert logger.handle({"txType": "migrate"}, now=3.0) is False         # no mint
    rows = [json.loads(line) for line in (tmp_path / "g.jsonl").read_text().splitlines()]
    assert len(rows) == 1 and logger.logged == 1
    assert rows[0]["mint"] == "M1" and rows[0]["pool"] == "pump-amm" and rows[0]["at"] == 2.0
    assert rows[0]["raw"]["signature"] == "s"
    assert not (tmp_path / "raw.jsonl").exists()


def test_unknown_shapes_are_sampled_within_the_budget(tmp_path):
    logger = GraduationLogger(tmp_path / "g.jsonl", tmp_path / "raw.jsonl", raw_budget=2)
    for i in range(5):
        logger.handle({"txType": "weird", "n": i}, now=float(i))
    raw = [json.loads(line) for line in (tmp_path / "raw.jsonl").read_text().splitlines()]
    assert [r["raw"]["n"] for r in raw] == [0, 1]
    assert not (tmp_path / "g.jsonl").exists()


def test_a_write_failure_never_raises(tmp_path):
    bad = tmp_path / "no_such_dir" / "g.jsonl"
    logger = GraduationLogger(bad, tmp_path / "raw.jsonl")
    assert logger.handle({"txType": "migrate", "mint": "M"}) is False


class _FakeSocket:
    def __init__(self, messages):
        self.sent, self._messages = [], messages

    async def send(self, text):
        self.sent.append(json.loads(text))

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        for message in self._messages:
            yield message
        raise asyncio.CancelledError  # end the feed's reconnect loop


class _FakeConnect:
    def __init__(self, socket):
        self.socket = socket

    async def __aenter__(self):
        return self.socket

    async def __aexit__(self, *exc):
        return False


def _run_feed(monkeypatch, tmp_path, messages, *, graduation_log="1"):
    socket = _FakeSocket(messages)
    monkeypatch.setattr(launch_guard_ingestion.websockets, "connect",
                        lambda *a, **k: _FakeConnect(socket))
    monkeypatch.setenv("GRADUATION_LOG", graduation_log)
    monkeypatch.setenv("GRADUATION_LOG_PATH", str(tmp_path / "grad.jsonl"))
    monkeypatch.chdir(tmp_path)
    feed = object.__new__(LaunchIngestionMixin)
    feed.settings = SimpleNamespace(websocket_uri="wss://example.invalid/api/data")
    launches = []

    async def handle_launch(payload):
        launches.append(payload)

    feed.handle_launch = handle_launch  # type: ignore[method-assign]
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(feed.run_launch_feed())
    return socket, launches


def test_the_feed_subscribes_to_migrations_on_the_same_socket(monkeypatch, tmp_path):
    messages = [json.dumps({"txType": "create", "mint": "NEW", "name": "n", "symbol": "s"}),
                json.dumps({"txType": "migrate", "mint": "GRAD", "pool": "pump-amm"}),
                "not json", json.dumps(["list"]),
                json.dumps({"txType": "buy", "mint": "X"})]
    socket, launches = _run_feed(monkeypatch, tmp_path, messages)
    assert socket.sent == [{"method": "subscribeNewToken"}, {"method": "subscribeMigration"}]
    assert [p["mint"] for p in launches] == ["NEW"]          # creations still handled
    rows = [json.loads(line) for line in (tmp_path / "grad.jsonl").read_text().splitlines()]
    assert [r["mint"] for r in rows] == ["GRAD"]
    assert (tmp_path / "launch_guard_graduations_raw.jsonl").exists()   # the "buy" sample


def test_with_logging_off_the_feed_behaves_as_before(monkeypatch, tmp_path):
    messages = [json.dumps({"txType": "create", "mint": "NEW"}),
                json.dumps({"txType": "migrate", "mint": "GRAD"})]
    socket, launches = _run_feed(monkeypatch, tmp_path, messages, graduation_log="0")
    assert socket.sent == [{"method": "subscribeNewToken"}]
    assert [p["mint"] for p in launches] == ["NEW"]
    assert not (tmp_path / "grad.jsonl").exists()
