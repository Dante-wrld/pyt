from __future__ import annotations

import csv
import importlib.util
from pathlib import Path


def _load():
    spec = importlib.util.spec_from_file_location("desk_export", Path(__file__).resolve().parents[1] / "scripts" / "desk_export.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _trade(opened, closed, ret, pnl, hold=60.0):
    return {"mint": "M" + opened[-2:], "entry_value_usd": 10.0, "exit_value_usd": 10.0 + pnl, "realized_pnl_usd": pnl,
            "return_pct": ret, "holding_seconds": hold, "opened_at": opened, "closed_at": closed, "stage": "EXIT"}


VERSIONS = {"_note": "x",
            "grad-a-v1": {"since": "2026-11-01T00:00:00", "label": "v1 test book"},
            "grad-old-v1": {"since": "2026-10-01T00:00:00", "label": "RETIRED long ago"}}


def test_export_keeps_current_version_skips_retired_and_glitches(tmp_path):
    desk = _load()
    accounts = {"grad-a-v1": {"positions": {"X": {}}, "completed_trades": [
        _trade("2026-10-31T23:00:00", "2026-10-31T23:05:00+00:00", 5.0, 0.5),         # older version: left out
        _trade("2026-11-02T00:00:00", "2026-11-02T00:05:00+00:00", 7.0, 0.7),
        _trade("2026-11-02T01:00:00", "2026-11-02T01:05:00+00:00", -90.0, -9.0),       # a rug
        _trade("2026-11-02T02:00:00", "2026-11-02T02:01:00+00:00", 400.0, 40.0, 30),   # price glitch: left out
    ]}, "grad-old-v1": {"positions": {}, "completed_trades": [_trade("2026-10-05T00:00:00", "2026-10-05T00:05:00", 5.0, 0.5)]}}
    now = datetime_ts("2026-11-02T12:00:00+00:00")
    count, summaries = desk.export(VERSIONS, tmp_path, 24, now, load=lambda b: accounts[b])
    assert count == 2 and [s["book"] for s in summaries] == ["grad-a-v1"]
    s = summaries[0]
    assert s["rugs"] == 1 and s["wins"] == 1 and s["open"] == 1 and round(s["pnl"], 2) == -8.3 and s["recent_trades"] == 2
    rows = list(csv.reader(open(tmp_path / "desk_trades.csv")))
    assert rows[0] == desk.COLUMNS and [r[10] for r in rows[1:]] == ["no", "yes"]
    text = (tmp_path / "desk_summary.md").read_text()
    assert "grad-a-v1" in text and "grad-old-v1" not in text and "only suggest" in text


def test_missing_ledger_is_skipped(tmp_path):
    desk = _load()

    def load(book):
        raise OSError("no file")

    count, summaries = desk.export(VERSIONS, tmp_path, 24, 0.0, load=load)
    assert count == 0 and summaries == [] and (tmp_path / "desk_summary.md").exists()


def datetime_ts(text):
    from datetime import datetime
    return datetime.fromisoformat(text).timestamp()
