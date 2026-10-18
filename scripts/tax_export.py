#!/usr/bin/env python3
"""Tax-ready export of the REAL trades the bot made (read-only; not tax advice).

    python3 scripts/tax_export.py [--db launch_guard.db] [--out tax_export]

Reads the confirmed on-chain executions in launch_guard.db (auto_buy_executions and auto_sell_executions: the portfolio
manager's real buys and sells; paper books are never included) and matches each sale to earlier buys of the same token
first-in-first-out. Writes, next to each other:

  <out>_8949.csv      one row per matched piece of a sale, in Form 8949 order: description, date acquired, date sold,
                      proceeds, cost basis, gain or loss, term, plus the buy and sell transaction signatures and a note
  <out>_open_lots.csv buys not yet sold (should line up with owned_holdings)
  <out>_summary.txt   totals and the checks to do before filing

Limits to know before filing (a crypto-experienced CPA should confirm all of them):
  * Proceeds on a sale are the bot's expected_output at the time of the sale (USDC), not the final settled amount. The
    signature column lets each one be checked on a block explorer.
  * Buys cost the USDC the bot spent. Network fees and gas are not included: add them from the signatures.
  * A sale with no earlier buy in the database (a position bought some other way) is written with cost basis 0 and a
    NO BASIS note, so it is never missed. Fill the real basis in before filing.
  * Everything here is short term (holds of seconds to days). Sales that never settled (PENDING, CLEARED_NO_TRANSACTION)
    and failed buys are left out and listed in the summary.
"""
import argparse
import csv
import sqlite3
from collections import defaultdict, deque
from datetime import datetime


def load(db_path):
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    buys = con.execute("SELECT * FROM auto_buy_executions WHERE chain='solana' ORDER BY created_at").fetchall()
    sells = con.execute("SELECT * FROM auto_sell_executions WHERE chain='solana' ORDER BY created_at").fetchall()
    holdings = con.execute("SELECT token_address, symbol, quantity, cost_amount FROM owned_holdings WHERE quantity > 0").fetchall()
    return buys, sells, holdings


def day(text):
    return datetime.fromisoformat(text).strftime("%m/%d/%Y")


def build(buys, sells):
    decimals = {}
    skipped = defaultdict(int)
    for b in buys:
        if b["status"] != "CONFIRMED" or not b["actual_output_raw"]:
            skipped[f"buy {b['status']}"] += 1
        else:
            decimals[b["token_address"]] = int(b["output_decimals"] or 6)
    events = [("sell", s["created_at"], s) for s in sells]
    rows, notes = [], []
    # replay in time order so a sale only uses buys that came before it
    pending_buys = sorted((b for b in buys if b["status"] == "CONFIRMED" and b["actual_output_raw"]), key=lambda b: b["created_at"])
    lots = defaultdict(deque)           # token -> deque of [date, quantity left, cost left, signature, symbol]
    bi = 0

    def add_buys_until(when):
        nonlocal bi
        while bi < len(pending_buys) and (when is None or pending_buys[bi]["created_at"] <= when):
            b = pending_buys[bi]
            bi += 1
            dec = int(b["output_decimals"] or 6)
            lots[b["token_address"]].append([b["created_at"], b["actual_output_raw"] / 10 ** dec, b["input_usdc_raw"] / 1e6,
                                             b["signature"] or "", b["symbol"]])

    for _, when, s in sorted(events, key=lambda e: e[1]):
        add_buys_until(when)
        if s["status"] != "CONFIRMED":
            skipped[f"sell {s['status']}"] += 1
            continue
        dec = decimals.get(s["token_address"], 6)
        qty, proceeds = s["requested_raw"] / 10 ** dec, (s["expected_output_raw"] or 0) / 1e6
        total_qty = qty
        queue = lots[s["token_address"]]
        while qty > 1e-9:
            if queue:
                lot = queue[0]
                take = min(qty, lot[1])
                cost = lot[2] * take / lot[1] if lot[1] else 0.0
                share = proceeds * take / total_qty if total_qty else 0.0
                rows.append([f"{take:,.4f} {s['symbol']}", day(lot[0]), day(s["created_at"]), f"{share:.2f}", f"{cost:.2f}",
                             f"{share - cost:.2f}", "short", lot[3], s["signature"] or "", "proceeds = expected output at sale"])
                lot[1] -= take
                lot[2] -= cost
                qty -= take
                if lot[1] <= 1e-9:
                    queue.popleft()
            else:
                share = proceeds * qty / total_qty if total_qty else 0.0
                rows.append([f"{qty:,.4f} {s['symbol']}", "VARIOUS", day(s["created_at"]), f"{share:.2f}", "0.00",
                             f"{share:.2f}", "short", "", s["signature"] or "", "NO BASIS: no earlier buy in the database, fill in"])
                qty = 0.0
    add_buys_until(None)                # buys after the last sale are still open lots
    open_rows = [[lot[4], day(lot[0]), f"{lot[1]:,.4f}", f"{lot[2]:.2f}", lot[3]]
                 for q in lots.values() for lot in q if lot[1] > 1e-9]
    return rows, open_rows, skipped


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default="launch_guard.db")
    parser.add_argument("--out", default="tax_export")
    args = parser.parse_args()
    buys, sells, holdings = load(args.db)
    rows, open_rows, skipped = build(buys, sells)
    with open(f"{args.out}_8949.csv", "w", newline="") as handle:
        w = csv.writer(handle)
        w.writerow(["description", "date_acquired", "date_sold", "proceeds_usd", "cost_basis_usd", "gain_or_loss_usd", "term",
                    "buy_signature", "sell_signature", "note"])
        w.writerows(rows)
    with open(f"{args.out}_open_lots.csv", "w", newline="") as handle:
        w = csv.writer(handle)
        w.writerow(["symbol", "date_acquired", "quantity", "cost_basis_usd", "buy_signature"])
        w.writerows(open_rows)
    proceeds = sum(float(r[3]) for r in rows)
    cost = sum(float(r[4]) for r in rows)
    nobasis = [r for r in rows if r[9].startswith("NO BASIS")]
    lines = [
        f"Real Solana trades in {args.db} (confirmed only)",
        f"  confirmed buys: {sum(1 for b in buys if b['status'] == 'CONFIRMED')} costing ${sum(b['input_usdc_raw'] for b in buys if b['status'] == 'CONFIRMED') / 1e6:,.2f}",
        f"  confirmed sells: {sum(1 for s in sells if s['status'] == 'CONFIRMED')}",
        f"  8949 rows: {len(rows)} | proceeds ${proceeds:,.2f} | cost basis ${cost:,.2f} | net gain/loss ${proceeds - cost:,.2f} (all short term)",
        f"  rows with NO BASIS (cost 0, proceeds ${sum(float(r[3]) for r in nobasis):,.2f}): {len(nobasis)}; fill these in or the gain is overstated",
        f"  open lots (bought, not sold): {len(open_rows)} costing ${sum(float(r[3]) for r in open_rows):,.2f}; owned_holdings shows {len(holdings)} positions costing ${sum((h['cost_amount'] or 0) for h in holdings):,.2f}",
        f"  left out: {dict(skipped) or 'nothing'}",
        "Before filing: check proceeds against the signatures, add network fees, and have a crypto-aware CPA review. Paper books are not included and are not reportable.",
    ]
    text = "\n".join(lines)
    open(f"{args.out}_summary.txt", "w").write(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
