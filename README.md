# Paper-trading trial data

Completed paper trades from a Solana memecoin paper-trading bot (no real money). One CSV per strategy book in `trades/`, plus `books_summary.json` (totals, starting capital, cash, open positions).

Position size: $10 per trade (hunter-v1 $5). The wide/young/momentum books charge a flat 1.2% round-trip cost; hunter-v1 and copy-v1 charge none. Times are UTC.

## Columns
`opened_at`, `closed_at`, `mint`, `symbol`, `entry_price`, `return_pct` (after cost), `realized_pnl_usd`, `entry_value_usd`, `holding_seconds`, then, for entries made after the entry log existed (Oct 4 09:32 local): `venue` (pumpswap = graduated), `pair_age_min` (minutes since the DEX pair was created), `first_seen_min` (minutes since our launch feed first saw the token), `chg_60s_pct` (price change in the minute before entry), `volume_m5_usd`, `vol_30s_pct` (volatility of the last ~30 s), `entry_premium_pct` (entry price vs the median of the prior ~35 s). Blank = not available.

## Books
- momentum-take-v1: MOMENTUM BUY signals, take profit +2% (+5% from Oct 5), stop -10%, 5 min max hold.
- young-big-v1: same signals, only tokens under 12 min old (30 min before Oct 5), take +15%, stop -10%.
- hunter-v1: rules-based entries on the board, the live test's exit rules (stop -20%, trailing, 5-min stagnation exit); a reference book.
- wide-v1 / wide-fresh-v1 / swing-v1: older experiments. copy-v1: copies leader wallets; no trades yet.

## Rule changes over the period (local time)
- Oct 3 ~20:07: pump-chase guard (skip young tokens up 45%+ in 5 min), re-buy/rug rules.
- Oct 4 ~09:17: young-big-v1 prices positions from a 5-second feed; Oct 4 ~15:20: 12-minute age cap; Oct 5 ~20:07: momentum-take-v1 also uses fresh prices.
- Oct 5: filters added on both momentum books: skip if price moved >25% since the signal's quote, up >5% in the last minute (young-big only), 30-second volatility >=10% (>=6% from ~13:37), entry >1% above the prior 35-second median (~15:50).
- Before those changes entries were priced from a quote up to ~30 s old, so early results are optimistic in some cases and include a few trades "bought" after the token had already rugged.

## Price paths and replay
`prices/price_paths.csv` (`mint, epoch_seconds, price_usd, source`) holds the ~5-second Jupiter price samples recorded around each momentum-take-v1, young-big-v1 and hunter-v1 trade (167 mints). `source` is `jupiter_5s` (Jupiter price feed, ~5 s apart) or `board_33s` (DexScreener board snapshots, ~30 s apart; older, coarser). It is only the window around our own entries, not a full market history.

`python3 replay.py` (standard library only) prints, from the CSVs and the price paths:
1. actual results per book (dollar totals use `realized_pnl_usd` and match `books_summary.json`),
2. a grid of take-profit levels (+2/+5/+8/+15/+30%, stop -10%, 1.2% cost) replayed on the 5-second entries,
3. results split by 30-second volatility before entry (replay vs what the books actually got),
4. results split by entry price vs the prior ~35 s median,
5. hunter-v1: would selling at once on an X% fall from a +20% peak (no sell-pressure confirmation) have beaten the actual exits?
Replay returns use the first price sample that crosses the take, stop or max-hold line, so gaps through a stop are captured at the sampled price, not the stop level. Sections 3-4 dollar figures assume $10 per trade.

## Not included
Leader-wallet signals, raw wallet trades, logs, and entry contexts from before Oct 4 are not in this branch, and price paths exist only for the three books above. Samples per bucket are small (14-52 trades); treat differences as hints, not findings.

## Capital top-ups (why cash does not equal starting capital + P&L)
Paper cash was topped up when a book ran dry: momentum-take-v1 got three +$30 top-ups ($90) and hunter-v1 one (+$30). `books_summary.json` now lists `capital_topups_usd`; for example momentum-take-v1: 40 + 90 - 86.45 = 43.55 cash. Trade P&L is unaffected by top-ups, so per-trade analysis is fine; do not compute book return from cash vs starting capital without them. (The summary was taken a few trades before the latest status numbers, so totals differ slightly from live reports.)
