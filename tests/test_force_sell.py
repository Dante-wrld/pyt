import asyncio
import io
import json
from types import SimpleNamespace

import pytest

from solana_launch_guard import force_sell as fs

MINT = "So1aNaTokenMint1111111111111111111111111111"[:44]
WALLET = "8Kyk1cN2yjAiQU5n6v6YShaKib3jiUjRTCpDbi9PU4Cy"


class Rpc:
    def __init__(self, raws):
        self.raws = list(raws)

    async def token_holdings(self, wallet):
        raw = self.raws.pop(0) if len(self.raws) > 1 else self.raws[0]
        return [SimpleNamespace(mint=MINT, raw_amount=raw, decimals=6)]


class Seller:
    def __init__(self, out_raw=2_000_000, fail=False):
        self.out_raw, self.fail, self.executed = out_raw, fail, 0

    async def preflight(self, intent, rpc):
        prepared = SimpleNamespace(intent=intent, input_amount_raw=intent.amount_raw,
                                   expected_output_raw=self.out_raw, minimum_output_raw=int(self.out_raw * .99),
                                   quoted_price_impact_pct=1.2, quoted_slippage_bps=100, router="test")
        return SimpleNamespace(prepared=prepared)

    async def execute(self, prepared):
        self.executed += 1
        if self.fail:
            raise RuntimeError("broadcast timed out")
        return SimpleNamespace(signature="Sig123", input_amount_raw=prepared.input_amount_raw,
                               output_amount_raw=self.out_raw)


class Store:
    def __init__(self):
        self.calls = []

    def begin_auto_sell_execution(self, **kw):
        self.calls.append(("begin", kw["event_key"]))
        return True

    def complete_auto_sell_execution(self, **kw):
        self.calls.append(("complete", kw["signature"]))

    def freeze_auto_sell_execution(self, **kw):
        self.calls.append(("freeze", kw["error"]))


SETTINGS = SimpleNamespace(solana_wallet_address=WALLET, jupiter_api_key="k", solana_rpc_http_url="x")


def run(seller, *, confirm=lambda p, e: True, raws=(5_000_000,), tmp_path=None, **kw):
    store = Store()
    journal = str(tmp_path / "j.jsonl")
    result = asyncio.run(fs.force_sell(SETTINGS, store, MINT, rpc=Rpc(raws), seller=seller, confirm=confirm,
                                       journal_path=journal, print_fn=lambda s: None, **kw))
    return result, store, [json.loads(l) for l in open(journal)]


def test_confirmed_sale_runs_once_and_is_journaled(tmp_path):
    seller = Seller()
    result, store, log = run(seller, tmp_path=tmp_path)
    assert result["status"] == "CONFIRMED" and result["usdc_received"] == 2.0 and seller.executed == 1
    assert [c[0] for c in store.calls] == ["begin", "complete"]
    assert [r["status"] for r in log] == ["PENDING", "CONFIRMED"]


def test_cancel_sends_nothing(tmp_path):
    seller = Seller()
    result, store, log = run(seller, confirm=lambda p, e: False, tmp_path=tmp_path)
    assert result["status"] == "CANCELLED" and seller.executed == 0 and store.calls == []


def test_partial_fraction_and_dust_and_limits(tmp_path):
    seller = Seller()
    result, *_ = run(seller, fraction=.5, tmp_path=tmp_path)
    assert result["tokens_sold"] == 2.5
    with pytest.raises(ValueError, match="Burn it"):
        run(Seller(out_raw=10_000), tmp_path=tmp_path)
    with pytest.raises(ValueError):
        run(Seller(), max_impact_pct=80, tmp_path=tmp_path)
    with pytest.raises(ValueError):
        run(Seller(), fraction=1.5, tmp_path=tmp_path)


def test_balance_change_aborts_before_broadcast(tmp_path):
    seller = Seller()
    with pytest.raises(ValueError, match="balance changed"):
        run(seller, raws=(5_000_000, 4_000_000), tmp_path=tmp_path)
    assert seller.executed == 0


def test_failed_broadcast_is_frozen_not_retried(tmp_path):
    seller = Seller(fail=True)
    store = Store()
    with pytest.raises(RuntimeError, match="unknown"):
        asyncio.run(fs.force_sell(SETTINGS, store, MINT, rpc=Rpc([5_000_000]), seller=seller,
                                  confirm=lambda p, e: True, journal_path=str(tmp_path / "j"),
                                  print_fn=lambda s: None))
    assert seller.executed == 1 and store.calls[-1][0] == "freeze"


def test_confirmation_needs_a_real_terminal_and_the_exact_phrase():
    with pytest.raises(ValueError, match="interactive terminal"):
        fs.interactive_confirm("? ", "SELL abc", stdin=io.StringIO("SELL abc\n"), stdout=io.StringIO())
    tty = io.StringIO("SELL abc\n")
    tty.isatty = lambda: True
    assert fs.interactive_confirm("? ", "SELL abc", stdin=tty, stdout=io.StringIO())
    tty = io.StringIO("yes\n")
    tty.isatty = lambda: True
    assert not fs.interactive_confirm("? ", "SELL abc", stdin=tty, stdout=io.StringIO())
