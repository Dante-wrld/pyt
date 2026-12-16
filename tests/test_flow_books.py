import json
import sqlite3
import tempfile
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from solana_launch_guard.flow_books import RULES, FlowBook, cycle
from solana_launch_guard.flow_signals import candidates, histories, leaders, themes
from solana_launch_guard.older_tokens import ALL_COLUMNS, TickStore


def sample(now):
    rows = [dict(at=now - age, mint="A", symbol="ABC", price=100, vol5m=100,
                 buy_vol5m=60, sell_vol5m=40, buyers_net5m=10, organic_buyers5m=8,
                 top_holders_pct=30, liquidity=100000, holders=100, chg1h=2,
                 tracked_seconds=90000, mint_auth_off=1, freeze_auth_off=1)
            for age in range(1200, -1, -60)]
    rows[-6].update(sell_vol5m=90, buy_vol5m=10, buyers_net5m=-5, top_holders_pct=28)
    rows[-3].update(price=104, vol5m=200)
    rows[-1].update(price=101, vol5m=180, holders=105, top_holders_pct=27)
    return rows


class FlowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.book = FlowBook(self.root / "book.json")
        self.book.initialize(30)
        self.now = time.time()
        self.rows = sample(self.now)

    def test_separate_signals(self):
        self.assertEqual(set(candidates(self.rows, 2, True)), set(RULES))
        for key in ("freeze_auth_off", "mint_auth_off", "liquidity", "buyers_net5m"):
            changed = self.rows[:-1] + [{**self.rows[-1], key: None}]
            self.assertFalse(candidates(changed, 2, True))
        self.rows[-1]["tracked_seconds"] = 10
        self.rows[-1]["holders"] = 80
        self.rows[-3]["price"] = 100
        self.rows[-6]["top_holders_pct"] = 30
        self.assertFalse(candidates(self.rows, 1, False))

    def test_persistence_and_exits(self):
        data = {"A": self.rows}
        opened = cycle(self.book, data, {"A": 2}, {"A"}, self.now)
        self.assertEqual(len(opened["events"]), 6)
        book = FlowBook(self.book.path)
        self.assertFalse(cycle(book, data, {"A": 2}, {"A"}, self.now)["events"])
        missing = cycle(book, data, {}, set(), self.now + 180, fallback=lambda _: {})
        self.assertEqual(missing["missing_marks"], ["A"])
        closed = cycle(book, {}, {}, set(), self.now + 181, fallback=lambda _: {"A": 140})
        self.assertEqual(len(closed["events"]), 6)
        expected = (5 - .02) * .969 ** 2 * 140 / 101 - .02 - 5
        for account in book.accounts():
            self.assertAlmostEqual(account.realized_pnl_usd, expected, places=6)
            self.assertEqual(account.open_positions, 0)
        self.assertFalse(cycle(book, data, {"A": 2}, {"A"}, self.now)["events"])

    def make_ticks(self):
        path = self.root / "ticks.db"
        store = TickStore(path)
        self.addCleanup(store.db.close)
        rows = [dict(self.rows[0], at=self.now - 90000), *self.rows,
                dict(self.rows[-1], at=self.now + 150, price=0)]
        store.add([tuple(r.get(k) for k in ALL_COLUMNS) for r in rows])
        return path

    def test_database_time_boundary(self):
        path = self.make_ticks()
        data = histories(path, self.now)
        self.assertEqual(set(candidates(data["A"], 2, True)), set(RULES))
        self.assertEqual(histories(path, self.now + 300), {})

    def test_distribution_exit(self):
        cycle(self.book, {"A": self.rows}, {"A": 2}, {"A"}, self.now)
        row = dict(self.rows[-1], at=self.now + 60, buyers_net5m=-2,
                   sell_vol5m=300, top_holders_pct=21)
        out = cycle(self.book, {"A": self.rows + [row]}, {}, set(), self.now + 60)
        self.assertEqual([x[2] for x in out["events"]], ["DISTRIBUTION"] * 6)

    def test_theme_requires_distinct_links(self):
        path = self.root / "attention.jsonl"
        rows = [dict(at=self.now, mint=m, kinds=["profile"], x="https://x.com/" + m,
                     name="orbit") for m in "ABC"]
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        self.assertEqual(themes(path, self.now), set("ABC"))
        rows[0]["kinds"] = ["boost"]
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        self.assertFalse(themes(path, self.now))

    def make_wallets(self):
        p = self.root / "leaders.db"
        db = sqlite3.connect(p)
        self.addCleanup(db.close)
        db.execute("CREATE TABLE wallet_trades(id INTEGER PRIMARY KEY,wallet,slot,"
                   "seen_at,signature,mint,symbol,side,token_delta,native_sol_delta)")
        for w in "AB":
            for i in range(11):
                at = self.now - 600 + i if i < 10 else self.now
                mint = str(i // 2) if i < 10 else "focus"
                db.execute("INSERT INTO wallet_trades VALUES(NULL,?,?,?,?,?,?,?,?,?)",
                           (w, i, datetime.fromtimestamp(at, UTC).isoformat(),
                            w + str(i), mint, "T", "SELL" if i % 2 else "BUY",
                            5, 2 if i % 2 else -1))
        db.commit()
        return p

    def test_leader_history(self):
        p = self.make_wallets()
        self.assertEqual(leaders(p, self.now + 1), {"focus": 2})
        self.assertFalse(leaders(p, self.now - 1))

    def test_usdc_leaders_and_losses(self):
        p = self.make_wallets()
        with sqlite3.connect(p) as db:
            db.execute("ALTER TABLE wallet_trades ADD COLUMN usdc_delta REAL")
            db.execute("UPDATE wallet_trades SET usdc_delta=native_sol_delta, native_sol_delta=0")
            db.commit()
            self.assertEqual(leaders(p, self.now + 1), {"focus": 2})
            # A still wins four of five positions, but the loss exceeds all wins.
            db.execute("UPDATE wallet_trades SET usdc_delta=-20 WHERE signature='A0'")
            db.commit()
            self.assertEqual(leaders(p, self.now + 1), {"focus": 1})

    def test_currency_histories_do_not_pool_or_transfer(self):
        p = self.make_wallets()
        with sqlite3.connect(p) as db:
            db.execute("ALTER TABLE wallet_trades ADD COLUMN usdc_delta REAL")
            # A has four SOL closes and one USDC. B has five SOL and buys with USDC.
            db.execute("UPDATE wallet_trades SET usdc_delta=native_sol_delta, native_sol_delta=0 "
                       "WHERE signature IN ('A0','A1','B10')")
        self.assertFalse(leaders(p, self.now + 1))

    def test_self_exclusion(self):
        p = self.make_wallets()
        for key in ("SOLANA_WALLET_ADDRESS", "WALLET_WATCH_ADDRESS", "SMARTMONEY_EXCLUDE_WALLETS"):
            with self.subTest(key=key), patch.dict("os.environ", {key: " A "}):
                self.assertEqual(leaders(p, self.now + 1), {"focus": 1})

    def test_cli_full_cycle_and_status(self):
        from contextlib import redirect_stdout
        from io import StringIO

        from solana_launch_guard.flow_books import main

        self.make_ticks()
        self.make_wallets()
        path = self.root / "themes.jsonl"
        path.write_text("".join(
            json.dumps(dict(at=self.now, mint=m, kinds=["profile"],
                            x="https://x.com/" + m, name="orbit")) + "\n"
            for m in "ABC"
        ))
        with sqlite3.connect(self.root / "leaders.db") as db:
            db.execute("UPDATE wallet_trades SET mint='A' WHERE mint='focus'")
        output = StringIO()
        args = ["--ledger", str(self.book.path), "--wallets", str(self.root / "leaders.db"),
                "--attention", str(path), "--ticks", str(self.root / "ticks.db")]
        with redirect_stdout(output):
            main([*args, "--once"])
        result = json.loads(output.getvalue())
        self.assertEqual(result["feed_errors"], [])
        self.assertEqual(len(result["events"]), 6)
        output = StringIO()
        with redirect_stdout(output):
            main([*args, "--status"])
        self.assertEqual(output.getvalue().count("open 1"), 6)

    def test_missing_inputs_do_not_invent_fills(self):
        self.assertEqual(cycle(self.book, {}, {}, set(), self.now)["events"], [])
        self.assertFalse(cycle(self.book, {"A": self.rows}, {"A": 2}, {"A"},
                               self.now + 125)["events"])
