# Handoff: PYT paper-trading bot (`solana_launch_guard`)

Read this first if you are taking over from Claude (or from the previous agent). Everything here is **paper only**.
Last updated 2026-10-12 ~03:10 local (MST). Full change history: `.away_log.md` (untracked, never commit it).

## Goal and rules from the owner

* Find a paper book that **loses less and is profitable** before spending on new services or going live.
  Rugs (about -50% to -99% each) are the whole loss; one rug erases about 22 wins of about +$0.42.
* **No real money.** Never start `live_trial.py` and never touch `ENTRY_*`, `AUTO_BUY_*`, `AGENT_LIVE_*`
  settings without asking the owner first. No live until rugs are reduced.
* No new paid services until a book is profitable; prefer free data. Do not add Geyser/gRPC, Jito, extra models.
* Paper books' daily loss limits stay **off** (turn on at go-live).
* Report **only each book's current version** (since the date in `scripts/book_versions.json`, UTC). Whenever a
  book's entry, exit or filter rules change: back up its ledger, update `book_versions.json`, add a line to
  `.away_log.md`. Reset the ledger only when the owner wants old amounts gone.
* Retire a variant that does not beat its parent after about 50 trades (keep the best two); back up, check flat.
* Updates: run `python3 scripts/book_update.py [hours]`. It prints each book's P&L with the rug count, rug rate, the highest rate the
  data allows (95% bound) against the break-even rate, the paired comparisons on the same tokens and the creator-screen scoreboard.
  One rug (~$8.3) costs about 25 ordinary trades (~$0.33), so judge books by the rug bound, not P&L: a book is only 'under break-even'
  when its bound is below break-even (about 59 clean trades at a 4% break-even). `scripts/status_report.py` prints the same fields.
* Quote the P&L split from `tracker.log` ("PNL split": before 20:32 / since 20:32 / total) alongside book figures.
* The owner reads on a phone: short, plain, clear updates.

## Safety and hygiene

* Back up before changing a book: `cp <ledger> .book_backups/<ledger>.<date>_<reason>` (also `.env` -> `.env.bak_*`).
* Restart a book **only when it is flat** (no open positions). Pattern: wait until the ledger's `positions` is
  empty, back up, `pkill -f "grad_take_shadow --variant <v>$"`, then
  `nohup python3 -m solana_launch_guard.grad_take_shadow --variant <v> >> grad_<v>_shadow.log 2>&1 &`.
* **Never `git stash -u` with live processes** (it deleted live SQLite wal/shm files once, 2026-10-01).
* Before every commit: apply the diff in a clean `git worktree` and run the full suite
  (`python3 -m pytest -q`). Commit locally; **push only when the owner asks**.
* `.env` and `.book_backups/` are git-ignored.
* Prices: the recorder (`fast_prices`) uses the Jupiter API key (`FAST_PRICES_USE_KEY=1`, free plan, 10 requests
  per 10 s); the books stay on the keyless endpoint as a fallback and read the recorder's cache first. Without the key
  the keyless endpoint was rate limited for 2 hours on 2026-10-12 and every book stalled. Do not point the books at
  the key: they would use up its limit. `.env` holds a private Helius RPC URL: never print it or paste it.
* Python: `/Library/Frameworks/Python.framework/Versions/3.13/bin/python3`. A foreground `sleep` is blocked in the
  Claude harness; use an until-loop or a background script.
* `scripts/status_report.py` expects **24 processes** (also sends the phone notification: running it pushes).

## What is running (24 processes)

Core: `app`, `agent_cli`, `tracker` (coin_tracker), `fast_prices` (Jupiter every ~5 s, cap 100 mints),
`pool_ticks` (websocket pool reserves for fitting graduations), `older_tokens`, `graduation_crosscheck`,
`eval_tracker`, `rug_autopsy` and `holder_watch` (research logging only: `launch_guard_rug_autopsy.jsonl`, `launch_guard_holder_watch.jsonl`).
Paper books (ledger `launch_guard_<name>_capital.json`):

| Book | What it is | Status |
|---|---|---|
| grad-shadow-v1 | control: every fitting graduation, buy +30 s, +5%/-1%/10 min | big loser, kept as the comparison |
| grad-late-v1 | buy +75 s with a "not already down 3%" screen (read from the pool feed since 2026-10-12) | positive |
| grad-trim-v1 | late + trim skips + 5-minute floors | positive, 1 rug |
| grad-trimlite-v1 | late + trim skips (busy window, falling volume), no floors | best so far, ~1 rug in 94 |
| grad-trimbig-v1 | trimlite entries, flat +7% take | RETIRED 2026-10-12: behind trimlite (-6.06 vs +10.38 on 59 same tokens, 4 rugs vs 1); holding for 7% waits into dumps |
| grad-trimcreator-v1 | trimlite entries + skip when the top wallets hold <80% at the late holder look (the creator already sold) | forward test vs trimlite, same tokens |
| grad-trimlow-v1 | exactly trimlite, but +3% take when a wallet with 3+ earlier autopsy rugs (`repeat_rug_wallets`) holds 10%+ at the late holder look (`listed_wallet_take`); started 2026-10-13 ~20:47 local | forward test vs trimlite, same tokens; replay on trimlite's 47 listed-wallet trades: about -$9.7 -> -$0.5 |
| grad-runner-v1 | slow (>60 s) or unrecorded graduations; stop 5%, ratchet 20/12, no take | lottery test, few trades |
| grad-latepool-v1 | late entries, exits marked by the pool's own price updates (1 s loop) | RETIRED 2026-10-12: behind late (+0.03 vs +10.26 on 93 same tokens, 5 rugs vs 2) |
| old-swing-v1 / old-swing-trail-v1 | older tokens, calm rule + typical hourly move <= 3%; stepped floor vs a floor always 10% under the peak | few closed trades yet |
| momentum-take-v1, young-big/trail/dip/combo-v1 | young-token books | nearly idle |
| copy-v1, copy-lowliq-v1 | follow leader buys, 120 s max hold | small, $5 trades |

2026-10-15 notes: young-combo-v1 v3 (re-buy skips a token up >3% in the last minute). trimdump / trimhalf were NOT built:
trimlow's live data (42 tokens with the +3% take, 0 rugs, +$10.03 vs trimlite's +$16.53 on the same tokens) shows the repeat-rug
wallet trigger has not caught a rug yet, so skipping or halving those tokens would only give up profit. wallet_take_tracker.py
(scripts/, writes wallet_take_report.md) shows 2w3nD9Vd (on the rug list) is the one wallet whose tokens do better with a 10% take.

2026-10-15: old swing dip buy removed (OLD_SWING_ALLOW_DIP, default off); young books now log 5-minute trading (flow_* columns in the entry context via jupiter_flow_fields).
Retired 2026-10-15 (stopped, ledgers backed up in .book_backups): grad-runner-v1 (-27.66 on 69 trades) and momentum-take-v1 (-15.68 on 87).
Retired (stopped, ledgers kept): grad-filter-v1, grad-combo-v1, grad-trimbig-v1, grad-latepool-v1.

## Where things are

* Main grad code: `solana_launch_guard/grad_take_shadow.py` (variants in `VARIANTS`). Exit engine:
  `hunter_shadow_strategy.py` (`assess_exit`, `ShadowRecoveryPolicy`). Old swing: `old_swing_shadow.py`.
* Data: `launch_guard_fast_prices.db` (`jup_prices`), `launch_guard_pool_ticks.db` (`pool_ticks`),
  `launch_guard_older_ticks.db`, `launch_guard_graduations.jsonl`, `launch_guard_entry_context.jsonl`,
  `launch_guard_exit_context.jsonl`, `launch_guard_rug_autopsy.jsonl`, `launch_guard.db` (events).
* Reports and replays in `scripts/`: `status_report.py`, `combo_vs_late.py`, `entry_trim_search.py`,
  `size_simulation.py` (the owner asked for "not ready" replies until every book reaches 50 trades), `trade_replay.py`
  (builds `replay_out/` for the claude.ai replay page; the hourly publish needs a Claude session).
* Cost model: flat 1.2% round trip plus impact 0.71 x order / (liquidity / 2).

## Findings already established (do not re-test without a new reason)

* Rugs mostly happen in the first minute; buying at +75 s with the health screen halves them.
* Rugs are one-transaction swaps by a large non-creator holder into a pool with a lot of SOL (autopsy, 4 so far);
  one wallet (`2w3nD9Vd...`) did it twice with the same token amount. Creator is not the seller; the creator's
  share is about 79% at +14 s; in the few tokens checked it was ~0 from +47 s on (one token still had a wallet at
  70% at +66 s), so creator share is not a usable signal.
* No entry signal separated rugs: pool size, holder count, top-holder share, price flatness in the last minute,
  pool net flow / sell ratio before entry, early pool-update counts beyond the 60+ cap.
* Exits that did not help: 2-minute / 90-second forced sells, flat-for-N-seconds exits, trailing/ratchet/peak rules
  on grad books, holding past the +5% take (even on "rising" signals), a small runner (replay loses at every size),
  rebuying after a rug, staged entry (mixed), faster than 5 s Jupiter polling for rug protection.
* Best flat take looks like +6-7%; +10% adds rugs. Trimbig is the live test of 7%.
* Rugs are mostly sniper wallets that buy ~13.5% of supply in the graduation block and sell it all in one swap
  (first sale median ~6 min; a quarter within 2 min, the ones that hit us, at only +2-4% over their cost). They
  hold in almost every token, so their presence is not a signal. Pausing after a rug did not hold up (the control's
  47 rugs show no clustering).
* Old swing: tokens whose typical hourly move is >= 10% lose 15%+ about 83% of the time; the cap is 3%.

## Open work, in priority order

1. Let trim, trimlite, trimbig, runner, latepool reach ~50 trades each; report the paired comparison with their
   parent on the same mints (late vs latepool; trimlite vs trimbig).
2. Creator-stack filter (grad-trimcreator-v1): on 123 tokens, top wallets <80% at the late look (the creator's ~79% stack gone) rugged 4/50 vs 2/73 and the late-family books lost $10-21 on them vs +$5-18 on the rest. Found among ~40 features on one session of data, so compare trimcreator with trimlite on the same tokens before trusting it.
3. Rug autopsy: read `launch_guard_rug_autopsy.jsonl` after ~10 rugs. Check whether known dumper wallets show up
   in `hf_top_wallets` / `hf_late_known_dumper_pct` in the entry context; only then consider a skip rule.
3. Old swing: compare the stepped and trailing books on tokens both took at ~30 closed trades each.
   Both books are capped at 10 open positions (`OLD_SWING_MAX_POSITIONS=10`): the 150+ / 90+ positions opened earlier are
   kept on purpose as a study set for rugs and rise/fall behaviour. Do not close them. Their minute prices are copied to
   `launch_guard_old_swing_study.db` by `scripts/archive_old_swing_paths.py` (the live tick DB prunes after 14 days);
   re-run it every few days (a session job runs it every 6 hours while a Claude session is open).
4. If trim results hold, apply "too hot" trims to young-big (candidates from `scripts/young_trim_search.py`).
5. Optional cost cleanup the owner may approve later: disable FEED_LAUNCHLAB, drop idle API keys.
