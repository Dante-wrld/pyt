"""xstock-hold-v1 and xstock-guard-v1: paper-only holding books on tokenized stocks (xStocks on Solana).

The memecoin books lose to rugs and a ~3% round trip. Tokenized big stocks quote a 0.0-0.17% round trip on Jupiter (live
check 2026-10-25) and cannot be rugged, so these books test holding them. A replay on ~3 years of hourly prices of the 8
stocks below (an equal share in each, 0.5% round trip, rules chosen on the older 60% and scored on the newest 40%):
plain buy-and-hold +79.4% / +18.6%; the best rule with an exit (sell after a 20% fall from the peak, buy back once the price
is above its 70-hour average) +49.1% / +10.3%, with no smaller worst drop; every bot-style trading rule (dip buys,
momentum, take/stop) did worse than holding on the newest data. So:

  hold    buy an equal dollar amount of each stock once, never sell (the main book).
  guard   starts in the stocks that are above their 70-hour average (as in the replay) and buys the rest when they turn
          up; then holds, but sells a stock after it falls XSTOCK_GUARD_DROP_PCT (20) below its peak since the buy, and buy it back
          when its price is above the average of its last XSTOCK_GUARD_REBUY_HOURS (70) hourly prices.

Prices: Jupiter's price API every XSTOCK_INTERVAL_SECONDS (300); one price per hour per stock is kept in
launch_guard_xstock_hours.jsonl (seeded from Yahoo's hourly closes of the underlying share on the first start, which the
xStock tracks 1:1). Costs: XSTOCK_COST_PCT (0.5) round trip, half on each side. Paper only: it never signs or sends
anything and never touches live settings.

    python -m solana_launch_guard.xstock_hold_shadow --rule hold|guard [--status]
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import ssl
import statistics
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .book_challengers import challenger_path, stock_entry
from .momentum_take_shadow import _env_float

LOGGER = logging.getLogger("solana_launch_guard.xstock_hold")
XSTOCKS = {  # verified xStocks (Jupiter token search, 2026-10-25)
    "NVDAx": "Xsc9qvGR1efVDFGLrVsmkzv3qi45LTBjeUKSPmx9qEh", "TSLAx": "XsDoVfqeBukxuZHWhdvWHBhgEHjGNst4MLodqsJHzoB",
    "AAPLx": "XsbEhLAtcf6HdfpFZ5xEMdqW8nfAvcsP5bdudRLJzJp", "SPYx": "XsoCS1TfEyfFhfvj8EtZ528L3CaKBDBRqRapnBbDF2W",
    "MSFTx": "XspzcW1PRtgf6Wj92HCiZdjzKCyFekVD8P5Ueh3dRMX", "AMZNx": "Xs3eBt7uRfJX8QUs4suhyU8p2M6DoUDrJyWBa8LLZsg",
    "METAx": "Xsa62P5mvPszXL1krVUnU5ar38bBSVcWAB6fmPCo5Zu", "GOOGLx": "XsCPL9dNWBMvFtTmwcCA5v3xWPSMEBCszbQdiLLq6aN",
}
UNDERLYING = {s: s[:-1] for s in XSTOCKS}          # NVDAx -> NVDA (Yahoo symbol of the share it tracks)
AGENTS = {"hold": "xstock-hold-v1", "guard": "xstock-guard-v1"}
BOOKS = {"hold": "launch_guard_xstock_hold_capital.json", "guard": "launch_guard_xstock_guard_capital.json"}
HOURS_PATH = "launch_guard_xstock_hours.jsonl"


def _ctx() -> ssl.SSLContext:
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:  # noqa: BLE001
        return ssl.create_default_context()


def _get(url: str, tries: int = 4) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    for i in range(tries):
        try:
            return json.load(urllib.request.urlopen(req, timeout=30, context=_ctx()))
        except Exception:  # noqa: BLE001 - Jupiter's free API answers 429 when busy: back off and retry
            if i == tries - 1:
                raise
            time.sleep(5 * (i + 1))


def jupiter_usd_prices(mints: list[str]) -> dict[str, float]:
    data = _get("https://lite-api.jup.ag/price/v3?ids=" + ",".join(mints))
    return {m: float(v["usdPrice"]) for m, v in (data or {}).items() if v and v.get("usdPrice")}


def guard_wants_to_hold(holding: bool, price: float, peak: float | None, hours: list[float], *, drop_pct: float,
                        rebuy_hours: int) -> bool:
    """xstock-guard-v1: keep holding unless the price is drop_pct below its peak since the buy; when out, buy back once the
    price is above the average of the last rebuy_hours hourly prices (no history yet: stay out)."""
    if holding:
        return peak is None or price > peak * (1 - drop_pct / 100)
    if len(hours) < rebuy_hours:
        return False
    return price > statistics.fmean(hours[-rebuy_hours:])


class Ledger:
    """A small JSON ledger in the same shape as the other books (agents -> positions / completed_trades)."""

    def __init__(self, path: str | Path, agent_id: str, start_usd: float) -> None:
        self.path, self.agent_id = Path(path), agent_id
        if self.path.exists():
            self.data = json.loads(self.path.read_text())
        else:
            self.data = {"version": 1, "mode": "shadow", "live_execution": False, "created_at": _now_iso(),
                         "agents": {agent_id: {"starting_capital_usd": start_usd, "cash_usd": start_usd,
                                               "realized_pnl_usd": 0.0, "positions": {}, "completed_trades": []}}}
        self.agent = self.data["agents"][agent_id]

    def save(self) -> None:
        self.data["updated_at"] = _now_iso()
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2))
        tmp.replace(self.path)

    def buy(self, symbol: str, mint: str, usd: float, price: float, cost_pct: float) -> None:
        units = usd * (1 - cost_pct / 200) / price
        self.agent["cash_usd"] -= usd
        self.agent["positions"][mint] = {"symbol": symbol, "units": units, "entry_value_usd": usd, "entry_price": price,
                                         "peak_price": price, "opened_at": _now_iso()}

    def sell(self, mint: str, price: float, cost_pct: float, reason: str) -> dict[str, Any]:
        pos = self.agent["positions"].pop(mint)
        out = pos["units"] * price * (1 - cost_pct / 200)
        pnl = out - pos["entry_value_usd"]
        self.agent["cash_usd"] += out
        self.agent["realized_pnl_usd"] += pnl
        self.agent.setdefault("stock_cash_usd", {})[mint] = out      # a guard rebuy reinvests this stock's own proceeds
        trade = {"mint": mint, "symbol": pos["symbol"], "entry_value_usd": pos["entry_value_usd"], "exit_value_usd": out,
                 "realized_pnl_usd": pnl, "return_pct": (out / pos["entry_value_usd"] - 1) * 100,
                 "opened_at": pos["opened_at"], "closed_at": _now_iso(), "reason": reason}
        self.agent["completed_trades"].append(trade)
        return trade

    def value(self, prices: dict[str, float]) -> float:
        held = sum(p["units"] * prices.get(m, p["entry_price"]) for m, p in self.agent["positions"].items())
        return self.agent["cash_usd"] + held


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_hours(path: str | Path) -> dict[str, list[tuple[float, float]]]:
    out: dict[str, list[tuple[float, float]]] = {s: [] for s in XSTOCKS}
    try:
        for line in Path(path).read_text().splitlines():
            r = json.loads(line)
            if r.get("symbol") in out:
                out[r["symbol"]].append((float(r["at"]), float(r["price"])))
    except OSError:
        pass
    for v in out.values():
        v.sort()
    return out


def seed_hours(path: str | Path) -> int:
    """First start only: the last ~3 months of Yahoo hourly closes of each underlying share."""
    rows = 0
    with Path(path).open("a") as handle:
        for sym, ticker in UNDERLYING.items():
            try:
                d = _get(f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval=1h&range=3mo")
                r = d["chart"]["result"][0]
                for t, c in zip(r["timestamp"], r["indicators"]["quote"][0]["close"]):
                    if c:
                        handle.write(json.dumps({"symbol": sym, "at": t, "price": c, "source": "yahoo"}) + "\n")
                        rows += 1
            except Exception as exc:  # noqa: BLE001 - the guard only waits longer without a seed
                LOGGER.warning("xstock: no hourly seed for %s: %s", sym, exc)
            time.sleep(1)
    return rows


def main(argv: list[str] | None = None) -> None:
    from .eval_cli import _load_dotenv

    _load_dotenv()
    parser = argparse.ArgumentParser(prog="xstock-hold", description="paper-only holding books on tokenized stocks")
    parser.add_argument("--rule", choices=sorted(AGENTS), default="hold")
    parser.add_argument("--challenger", action="store_true", help="require a rising trend at entry")
    parser.add_argument("--status", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    agent_id = AGENTS[args.rule]
    per_stock = _env_float("XSTOCK_USD_PER_STOCK", 100.0)
    cost = _env_float("XSTOCK_COST_PCT", 0.5)
    drop = _env_float("XSTOCK_GUARD_DROP_PCT", 20.0)
    rebuy = int(_env_float("XSTOCK_GUARD_REBUY_HOURS", 70))
    every = max(30.0, _env_float("XSTOCK_INTERVAL_SECONDS", 300.0))
    path = os.getenv(f"XSTOCK_{args.rule.upper()}_BOOK_PATH", BOOKS[args.rule])
    book = Ledger(challenger_path(path) if args.challenger else path, agent_id, per_stock * len(XSTOCKS))
    hours_path = os.getenv("XSTOCK_HOURS_PATH", HOURS_PATH)
    if args.status:
        prices = jupiter_usd_prices(list(XSTOCKS.values()))
        start = book.agent["starting_capital_usd"]
        print(json.dumps({"agent": agent_id, "value_usd": round(book.value(prices), 2), "start_usd": start,
                          "return_pct": round((book.value(prices) / start - 1) * 100, 2),
                          "held": sorted(p["symbol"] for p in book.agent["positions"].values()),
                          "trades": len(book.agent["completed_trades"])}, indent=2))
        return
    if args.rule == "guard" and not args.challenger and not Path(hours_path).exists():
        LOGGER.warning("xstock: seeded %d hourly prices from Yahoo", seed_hours(hours_path))
    LOGGER.warning("%s (paper only): %s, $%g per stock in %s, %.1f%% round trip%s", agent_id, args.rule, per_stock,
                   ", ".join(XSTOCKS), cost,
                   f"; sell {drop:g}% under the peak, rebuy above the {rebuy}-hour average" if args.rule == "guard" else "")
    last_hour = int(time.time() // 3600)
    while True:
        try:
            prices = jupiter_usd_prices(list(XSTOCKS.values()))
            hour = int(time.time() // 3600)
            if hour != last_hour and args.rule == "guard" and not args.challenger:       # one price per stock per hour, written by the guard book
                with Path(hours_path).open("a") as handle:
                    for sym, mint in XSTOCKS.items():
                        if mint in prices:
                            handle.write(json.dumps({"symbol": sym, "at": time.time(), "price": prices[mint],
                                                     "source": "jupiter"}) + "\n")
                last_hour = hour
            hours = load_hours(hours_path) if args.rule == "guard" or args.challenger else {}
            changed = False
            for sym, mint in XSTOCKS.items():
                price = prices.get(mint)
                if not price:
                    continue
                pos = book.agent["positions"].get(mint)
                if pos:
                    if price > pos["peak_price"]:
                        pos["peak_price"] = price; changed = True
                if args.rule == "hold":
                    want = True
                else:
                    want = guard_wants_to_hold(pos is not None, price, pos["peak_price"] if pos else None,
                                               [p for _, p in hours.get(sym, [])], drop_pct=drop, rebuy_hours=rebuy)
                if args.challenger and not pos:
                    want = stock_entry(args.rule, price, hours.get(sym, []), time.time(), rebuy)
                amount = book.agent.get("stock_cash_usd", {}).get(mint, per_stock)
                if want and not pos and book.agent["cash_usd"] >= amount * 0.999:
                    book.agent.get("stock_cash_usd", {}).pop(mint, None)
                    book.buy(sym, mint, amount, price, cost)
                    LOGGER.info("%s BUY %s at $%.2f", agent_id, sym, price); changed = True
                elif not want and pos:
                    t = book.sell(mint, price, cost, f"{drop:g}% under the peak ${pos['peak_price']:.2f}")
                    LOGGER.info("%s SELL %s at $%.2f: %+.1f%% (%s)", agent_id, sym, price, t["return_pct"], t["reason"])
                    changed = True
            if changed:
                book.save()
        except Exception as exc:  # noqa: BLE001 - keep running; a missed minute does not matter for a holding book
            LOGGER.info("%s cycle skipped: %s", agent_id, exc)
        time.sleep(every)


if __name__ == "__main__":
    main()
