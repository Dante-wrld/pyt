from __future__ import annotations

import importlib.util
from pathlib import Path


def _load():
    spec = importlib.util.spec_from_file_location("tax_export", Path(__file__).resolve().parents[1] / "scripts" / "tax_export.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_buys_after_the_last_sale_are_open_lots():
    tax = _load()
    buy = lambda at, sig: {"status": "CONFIRMED", "actual_output_raw": 2_000_000, "output_decimals": 6, "token_address": "T",
                           "created_at": at, "input_usdc_raw": 4_000_000, "signature": sig, "symbol": "TOK"}
    sell = {"status": "CONFIRMED", "token_address": "T", "created_at": "2026-10-02T00:00:00", "requested_raw": 2_000_000,
            "expected_output_raw": 5_000_000, "signature": "s1", "symbol": "TOK"}
    rows, open_rows, _ = tax.build([buy("2026-10-01T00:00:00", "b1"), buy("2026-10-03T00:00:00", "b2")], [sell])
    assert len(rows) == 1 and rows[0][4] == "4.00" and rows[0][5] == "1.00"
    assert len(open_rows) == 1 and open_rows[0][4] == "b2"          # bought after the only sale: still open
