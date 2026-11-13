# Handoff: PYT paper-trading bot (`solana_launch_guard`)

Read this first if you are taking over from Claude (or from the previous agent). Everything here is **paper only**.
Last updated 2026-10-15 ~06:00 local (MST). Full change history: `.away_log.md` (untracked, never commit it).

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
* `scripts/status_report.py` expects **18 processes** (also sends the phone notification: running it pushes).

* Archive: old data moved off the Mac lives on the external USB drive "nyash" at `/Volumes/nyash/pyt_archive/<date>/` (README per folder). 2026-10-18: the full-resolution `launch_guard_pool_ticks.db.pre_thin` (2026-10-09..10-18) and the first curve-recorder test DB. Copy back next to the bot for per-swap autopsies older than 2 days.

* Rugger watch list: `python3 scripts/rugger_watch.py` (read-only; writes rugger_watch_report.md). Shows every rug wallet's tokens at +10%/-2% and the real cost, and flags EXEMPT-READY at 30+ entries, 89%+ hit, rug rate under 8%, positive in both halves. Watching AcGLjWVZ and 3hDAFWWi (named 2026-10-18). Exempting by hit rate alone was tested time-aware and loses (see 2026-10-18 notes), so nothing changes a book until a wallet is flagged.

* After a reboot or crash: `scripts/bot.sh start` brings back every paper process (safe to run twice; `scripts/bot.sh status` lists any that are down; it never starts live_trial.py). The books keep their open positions in their ledger files, so a restart only costs the ticks missed meanwhile.

* **2026-10-19: all books retired except trimlite** (owner request; every ledger backed up in `.book_backups/*20261019_retire_all*`; old-swing left 65+10 paper positions open, frozen at their last prices). Running now: trimlite (3% cost, glitch guard) and `grad-trimorig-v1` (the same rules with the original 1.2% cost and no glitch guard, own ledger, so old-style numbers can be compared), plus the recorders and the app. `scripts/bot.sh` lists exactly these.

* Position holder watch (started 2026-10-19): `position_holder_watch` reads the top wallets of each token trimlite/trimorig hold every 5 s (and 40 s after exit) into `launch_guard_position_holders.jsonl`; `python3 scripts/holder_precursor_report.py` checks whether the dumping wallet moves before a pull (needs ~20 pulls, about 4-5 days). Research only.

* `grad-trim6-v1` (2026-10-19 16:16 local): trimdump v7's entry rules (busy/volume screens, rug-rate wallet list, $100k pool cap) with a +6% take and -2% stop; replay on 305 trimlite entries +$20.39 (both halves positive). Forward test only; compare with trimlite with `scripts/book_update.py`.

* `grad-trimwallet-v1` (2026-10-20 00:56 local): trades the tokens the wallet list skips. Buys at +40 s when a repeat-rug wallet with 3+ earlier pulls holds 10%+ (holder_watch's +30 s look), and sells at 80% of that wallet's median gain-at-pull over the pool's first price (`wallet_pull_gains`, `wallet_exit_plan`, `pool_first_and_now`), -2% stop. Retest +$46-54 on ~300 trades but neighbouring settings lose: a fragile forward test. Its tokens are also followed by position_holder_watch.
* **2026-11-12 22:45 local: `bot.sh start` also runs `caffeinate -ims` (owner OK).** On 11-11 at 23:48 the Mac ran on battery for a moment, idle-slept (battery sleep = 1 min) and stayed asleep ~23 h apart from brief maintenance wakes; the books saw ~1/3 of graduations and made no trades. `bot.sh status` prints DOWN for caffeinate if it is missing; `bot.sh stop` stops it. Lid-closed sleep is not prevented.
* **2026-11-11 21:30 local: `grad-trimrcwide-v1` started; trimlite and trimrc RETIRED (owner OK).** Book review: rugs are the whole loss (trimlite wins +$254, small losses -$45, 41 rugs -$322); on trimlite10's 97 entries since 10-26 the 19 RugCheck-clean ones made +$17.79 with 0 rugs and the 78 flagged ones -$20.64 with all 5 rugs; +10/-3 beat +5/-1 on identical entries (trimrc10 +$18.12 vs trimrc +$0.62 on 19). trimrcwide = trimrc10 with creator buy 3+ SOL and pool $12k+ (`GRAD_TRIMRCWIDE_MIN_CREATOR_BUY_SOL`, `GRAD_TRIMRCWIDE_MIN_POOL_USD`); the recorder watches 3+ SOL creators (`POOL_TICKS_MIN_CREATOR_SOL=3`). trimlite10 is now the baseline. Ledgers in `.book_backups/*20261111_212726_retire`. The wallet books have not traded since Helius was capped (10-26); left running. A +50% take replay lost in both sets (-$641 on 743, -$31 on 60), do not raise takes.
* **2026-10-26 19:50 local: the pool recorder runs on the public RPC.** Helius hit its usage cap at 16:39 ("usage cap exceeded", then HTTP 429 on everything), the first time ever. `pool_ticks` stopped, and every trimlite-family book skipped every token with "no pool data to measure the late window" for ~3 hours while `bot.sh status` showed all processes up. `POOL_TICKS_RPC_HTTP_URL` / `POOL_TICKS_RPC_WS_URL` (`recorder_rpc_urls`) now point only the recorder at `api.mainnet-beta.solana.com`. Holder forensics, holder_watch, graduation_crosscheck and the app's wallet feed stay on Helius and log 429s until it resets. To go back, delete the two lines from `.env` and restart `pool_ticks`.
* **NEW 2026-10-26: `grad-trimrc-v1` / `grad-trimrc10-v1`**: trimlite's entries minus tokens RugCheck flags "High market cap per holder" (`rugcheck_risk_reason`, `RC_BLOCK_RISKS`), with trimlite's +5/-1 and trimlite10's +10/-3 exits. From a 35-feature rug search on trimlite's live trades (only this flag and a 3-5% run-up at the buy held in both periods; the flag is the cleaner one). Compare trimrc with trimlite and trimrc10 with trimlite10 on the same days.
* **NEW 2026-10-25: tokenized-stock books** `xstock-hold-v1` and `xstock-guard-v1` (`solana_launch_guard/xstock_hold_shadow.py --rule hold|guard`, ledgers `launch_guard_xstock_{hold,guard}_capital.json`, hourly prices `launch_guard_xstock_hours.jsonl`). Paper only, Jupiter price API every 5 min. Why: live Jupiter round trips on xStocks quote 0.0-0.17% (vs 2.6-3% on pump graduates) and they cannot be rugged; a 3-year hourly replay of the 8 underlying stocks found plain holding beat every trading rule (dip, momentum, take/stop) and every exit rule on the newest 40%. `--status` prints the marked value.
* **NEW 2026-10-25: `grad-trimlite10-v1`**: trimlite's entries with a +10% take and -3% stop (`GRAD_TRIMLITE10_*`). Cost re-measure the same day: live Jupiter quotes on 437 trimlite round trips give a median 2.40% in-quote cost, about 2.6% with Jupiter's fee and about 3% with real fill drift; trimlite breaks even near 2%. The replay puts +10/-3 at +$10 (2.6%) / -$19 (3%) on 723 trades vs -$47 / -$76 for +5/-1.
* **2026-10-24: full-detail pool ticks for wallet-book candidates.** The wallet books add every token where a listed rug wallet holds 10%+ to `launch_guard_full_ticks_keep.txt` (`keep_full_ticks`); `pool_ticks` never thins those tokens (`TickStore(full_keep_path=...)`, env `POOL_TICKS_FULL_KEEP_PATH`), so every buy and sell before a pull stays for study. Seeded with 256 candidates from the last 2 days. Why: openers pull into bursts of buyer SOL (memory note), and C36emcQd showed matched 0.22 SOL buy/sell pairs every ~2 s before its pull, a possible volume-bot tell that thinned history cannot show. Costs a few tens of MB a day.
* **NEW 2026-10-23 21:10 local: `grad-trimwallet45-v1`**: trimwallet v4 with the buy at +45 s (`WALLET_VARIANTS`, `GRAD_TRIMWALLET45_ENTRY_DELAY_SECONDS`), shares the `GRAD_TRIMWALLET_*` plan settings; replay +$33.86 / 144 trades / 1 big loss vs +$4.28 / 7 at +40 s. Forward test beside trimwallet on the same tokens.
* **RETIRED 2026-10-23 16:30 local: trimorig (-$40.18 on 342, 12 rugs) and trim6 (-$20.91 on 88 since v3, 5 rugs).** Running now: trimlite (baseline) and trimwallet v4 (the only positive book). `dumped_pool_reason` / `GRAD_<VARIANT>_MIN_POOL_RATIO` stays in the code (off for every running book). Ledgers in `.book_backups/*20261023_retire*`.
* **RETIRED 2026-10-21 18:40 local: the few-holders books failed forward** (fewholders -$14.88 on 84 trades with 6 rugs = 7%, fewlist -$13.86 on 34, fewwide -$7.96 on 89; the replay said ~2% rugs; the 3 rugs that hit all books on 10-20 evening and 4+ since had 29-131 holders at the buy, so holder count is not a rug filter; ledgers backed up in `.book_backups/*20261021_retire*`). Kept in the code (`holder_count_reason`, variants fewholders/fewlist/fewwide). Original notes: **Few-holders books (2026-10-20 21:40 local)**: `grad-fewholders-v1`, `grad-fewlist-v1`, `grad-fewwide-v1`. trimlite's entry screens, then buy only when Jupiter counts at most `GRAD_FEW_MAX_HOLDERS` (250) holders at the buy (`holder_count_reason`, fetched before the buy, retried every 3 s while missing); +8% take, -2% stop, 10 min, 3% cost. fewlist adds trim6's 2% rug-rate wallet list; fewwide also buys when the count never arrives if outside buyers added at most 7 SOL to the pool. Why: rug tokens carry a holder spike (median 1,170 holders at the buy vs 446). Replay on 742 trimlite entries 10-13..10-20 (Jupiter 5 s paths, 3% cost; `scripts/few_holders/`): fewholders +$43.73 on 238, 5 rugs (2.1%), positive 7 of 8 days; fewlist +$38.54 on 157, 1 rug; fewwide +$37.55 on 337, 10 rugs; vs trimlite -$90.97 (27 rugs, 3.6%) and trim6 +$20.71 (12 rugs, 3.5%) in the same replay. 160-300 holders all worked, 400+ failed in the later half. The replay is harsher on rugs than the live book (live trimlite sold 10 tokens at +5% within 5 s just before they rugged, which the recorded prices do not show), so compare books with each other, not with the live totals.

## What is running (21 processes)

Core: `app`, `agent_cli`, `tracker` (coin_tracker), `fast_prices` (Jupiter every ~5 s, cap 100 mints),
`pool_ticks` (websocket pool reserves for fitting graduations), `older_tokens`, `graduation_crosscheck`,
`eval_tracker`, `curve_trades` (pump.fun bonding-curve trades before graduation: wallet, side, SOL, curve level, from the free public Solana websocket, NOT the Helius key; a token's trades are stored once its curve passes 30 SOL, dust under 0.05 SOL is counted not stored; `launch_guard_curve_trades.db`, tables `curve_trades` and `curve_tokens`; research only, started 2026-10-16 for the follow-the-early-wallets test), `swap_quote_watch` (asks Jupiter for a real $10 swap quote whenever trimlite opens or closes, into `launch_guard_swap_quotes.jsonl`: the live-vs-paper cost and timing check before going live; quotes only, never swaps), `base_pools` (new Base pools every ~30 s for their first hour into `launch_guard_base_pools.db`, GeckoTerminal free API; research only, the start of a possible Base book), `rug_autopsy` and `holder_watch` (research logging only: `launch_guard_rug_autopsy.jsonl`, `launch_guard_holder_watch.jsonl`).
Paper books (ledger `launch_guard_<name>_capital.json`):

| Book | What it is | Status (2026-10-15 06:00 local) |
|---|---|---|
| grad-shadow-v1 | control: every fitting graduation, buy +30 s, +5%/-1%/10 min | big loser (-$162, 96 rugs), kept as the comparison |
| grad-late-v1 | buy +75 s with a "not already down 3%" screen (read from the pool feed since 2026-10-12) | about break-even, 27 rugs |
| grad-trim-v1 | late + trim skips + 5-minute floors (needs Jupiter's 5-minute stats) | +$37 on 179, 4 rugs; cleanest per trade |
| grad-trimlite-v1 | late + trim skips (busy window, falling volume), no floors | lead book: +$57 on 352, 9 rugs, under break-even |
| grad-trimcreator-v1 | trimlite entries + skip when the top wallets hold <80% at the late holder look (the creator already sold) | +$22 on 198; screen not proven |
| grad-trimdump-v1 | v7 (2026-10-18 22:52): rug list by rate, a wallet is skipped only if its rugs / tokens held 9%+ at the +75 s look is 2%+ (`GRAD_TRIMDUMP_MIN_RUG_RATE`, `rug_rate_wallets`). v6: skips pools over $100k (`GRAD_TRIMDUMP_MAX_POOL_USD`). trimlite + skip when a wallet with 1+ earlier autopsy rug (v5 2026-10-16 20:02 local, `GRAD_TRIMDUMP_MIN_RUGS=1` in .env, was 3; also used by trimquiet) (`repeat_rug_wallets`, big-take wallets exempt) holds 10%+ at the holder look, with a **+10% take and -2% stop** since 2026-10-16 (`variant_exit_policy`, GRAD_TRIMDUMP_TAKE_PCT / STOP_PCT) | the forward test of the best real-cost replay: trimlite entries + rugger skip +10%/-2% = +$49 on 357 trades, positive Mon-Wed, negative Thu; compare with trimlite (+5%/-1%, same tokens) |
| grad-trimbigpool-v1 | RETIRED 2026-10-19 (-$48.18 on 31 trades, 5 rugs; big pools stay flat even at 30 min); was: new 2026-10-18: trimdump's entry rules on pools of $100k+ only (trimdump v6 now skips them), +10%/-2%, 30-minute hold (`GRAD_TRIMBIGPOOL_*`); big pools rarely move 10% in 10 minutes |
| grad-trimquiet-v1 | v4 (2026-10-16 21:58 local): trimdump v5 rules plus the inflow screen: skip when outside buyers already added more than `GRAD_MAX_POOL_INFLOW_SOL` (12) SOL to the pool before the buy (`pool_inflow_sol` from pool_ticks, `inflow_reason`). The crowd screen moved to trimboth. Why: rugs are an 85 SOL whole-curve buy plus a ~150 SOL pool opener who dumps once buyers add ~9 SOL (median of 72 autopsied pulls) |
| grad-trimboth-v1 | new 2026-10-16 21:58 local: trimdump v5 rules plus both the crowd screen (`crowd_reason`, >24 buys at the +10 s early look) and the inflow screen; +10%/-2% via GRAD_TRIMBOTH_TAKE_PCT / STOP_PCT |
| grad-trimbigwallet-v1 | exactly trimlite, but a +15% take when a big-take wallet (`big_take_wallets`, default 2w3nD9Vd) holds 3%+ at the holder look | new 2026-10-15; replay on its 53 trimlite tokens: +9.3% a trade at +15% vs +2.2% at +5% (no exit lag in the replay, so an upper bound) |
| old-swing-v1 / old-swing-trail-v1 | older tokens, breakouts only since 2026-10-15 (dip buy off); stepped floor vs a floor 10% under the peak | idle; positions opened before 2026-10-12 are a study set, never close them by hand |
| young-big/trail/dip/combo-v1 | young-token books; entries log `flow_*` 5-minute trading columns since 2026-10-15 | nearly idle; no edge found for 3-12 min tokens |
| copy-v1, copy-lowliq-v1 | follow leader buys, 120 s max hold | small, $5 trades |

Notes 2026-10-15: young-combo-v1 v3 (re-buy skips a token up >3% in the last minute). trimdump / trimhalf were NOT built:
the repeat-rug wallet tokens earned money for trimlite even after the one listed-wallet rug (GuQgRvao, pulled 5 s after
the buy), so skipping or halving them gives up profit. Study scripts (read-only): `scripts/wallet_take_tracker.py`,
`scripts/chain_wallet_flow_test.py` (per-wallet buys from the chain: one sniper ~$20k + dust, no crowd signal at graduation),
`scripts/old_swing_backtest.py`, `scripts/old_swing_flow_scan.py`, `scripts/old_swing_flow_signal_sim.py` (no old-swing
signal beat costs). pool_ticks and older_tokens now prune hourly (they pruned only at startup; disk was 91% full).
Price-glitch guard (2026-10-15 19:29, all grad books, `drop_price_glitches`): Jupiter's feed gave one-poll readings of -37% / -21% (KLV3dFbi, 3HU9JAyG) that the books sold and booked as rugs; a reading -15% or worse is now held back one cycle unless the pool's own price already shows the drop. Those two trades stay in the ledgers as booked (they are not real rugs: the pool never moved), so trimlite's true rug count before the guard is 9 of 408, not 11. `scripts/swap_gap_report.py` summarizes `launch_guard_swap_quotes.jsonl`; first 17 trades: median live-minus-paper -$0.14 a trade, almost all of it on buys with Jupiter impact over 2%.
Retired 2026-10-15 (stopped, ledgers backed up in .book_backups): grad-runner-v1 (-27.66 on 69 trades), momentum-take-v1 (-15.68 on 87) and grad-trimlow-v1 (the +3% take on repeat-rugger wallets: behind trimlite on the same tokens, never met a rug; `listed_wallet_take` stays in the code for trimbigwallet).
Retired 2026-10-12: grad-trimbig-v1 (flat +7% take, behind trimlite), grad-latepool-v1 (pool-feed exits, behind late).
Retired (stopped, ledgers kept): grad-filter-v1, grad-combo-v1, grad-trimbig-v1, grad-latepool-v1.

## Real trading costs (researched 2026-10-15; this decides go-live)

* PumpSwap fees since Project Ascend depend on market cap (pump.fun/docs/fees): graduates trade at about 2,500-4,500 SOL
  market cap, where the total pool fee is 1.05-1.10% PER SIDE (creator 0.80-0.85%, LP 0.20%, protocol 0.05%).
* Jupiter's /order route (what `execution.py` uses, api.jup.ag/swap/v2) charges a platform fee: the docs say 50 bps per side for tokens
  under 24 hours old, but a live check on 6 recent graduates (2026-10-16) showed `feeBps` = 10 on every one, which matches the 0.1%
  seen on the owner's older trades. /build charges no Jupiter fee: the same $10 quoted on both gave /build +0.10% more tokens where
  the quotes were stable. So /build saves only about 0.2% per round trip (~$0.02 a $10 trade), not 1%.
* True price impact of $10-$30 in a ~240 SOL pool is tiny (0.04-0.1%): quotes from 0.001 to 0.3 SOL differ by ~0.1%. Size is
  not the problem; fees and the 3-5 s price drift are. (Earlier "scaling makes it worse" estimates in chat were wrong.)
* Round trip: about 3% via /build (2.1% pool fees + ~0.9% entry drift) and about 3.2% via /order (+0.2% Jupiter fee), against the paper books' 1.2%.
  The quote watcher agrees (median live-minus-paper -$0.17 a $10 trade before the Jupiter fee).
* Replay of trimlite's 409 trades on its own price paths: +$45 with the paper's 1.2%, but -$28 (/build) and -$69 (/order) at
  real costs, and every take from +5% to +20% is negative. trimlite is NOT profitable live as built; do not go live on it.
* 2026-10-15 23:15-23:20 local: the grad, young and copy-lowliq books now charge 3.0% round trip (GRAD_TAKE_COST_PCT,
  YOUNG_ROUND_TRIP_COST_PCT, COPY_LOWLIQ_COST_PCT in .env); every affected book started a new version then. Old swing keeps 0.5% per fill.
* `scripts/replay_real_costs.py` (2026-10-16): trimlite's and late's real entries at 3% with screens and takes combined. Best:
  trimlite + repeat-rugger skip + 10% take, +$30.62 on 356 trades (+$0.09 a trade), but +$40.55 in the first half and -$9.93 in the
  second; no combination is positive in both halves. The repeat-rugger skip helps every take; the creator screen hurts trimlite;
  +10% beats +5% once costs are real; big-take-wallet tokens were strong in the first half only.
* Exit shapes tested at 3% on trimlite entries + rugger skip (2026-10-16): ladders (1/2 @+5 & +10, 1/3 steps), timed cash-outs and trailing stops all
  earned less than the single +10% / -2% (+$45.80); trailing stops lose heavily (-$56 to -$85) because 5 s price noise stops them out.
  Cutting rugs at a bigger take has to come from entry screens, not exit shapes.
* `launch_guard_pool_ticks.db` price_sol (vault SOL / vault tokens) sits 7-17% under the tradable price on live pools; only
  ratios of it (health screen, glitch guard) are safe to use.

## Go-live and tax checklist (not tax advice)

* The first real swap is the first reportable event; paper books are never reportable. Every sale or swap is a taxable
  disposal (all short term here); net losses still get reported and offset gains (plus up to $3,000 a year of other income).
* `python3 scripts/tax_export.py` writes `tax_export_8949.csv`, `tax_export_open_lots.csv` and `tax_export_summary.txt` from the
  real confirmed buys and sells in `launch_guard.db` (`auto_buy_executions` / `auto_sell_executions`), FIFO-matched. Run it at
  year end and after any live stretch. Known gaps: proceeds are the bot's expected output (check each signature), network fees are
  not included, and sales of positions bought another way show as NO BASIS (cost 0) until a basis is filled in. First run
  (2026-10-15): 94 rows, 45 with no basis ($150.84 of proceeds), 14 open lots vs 32 owned_holdings.
* Before the first live trade: one dedicated wallet for the bot, keep signatures, and see a crypto-aware CPA once (trader status,
  how to treat rugged tokens that are still in the wallet, state tax, quarterly estimates).
* Only one or two live books, and never two that trade the same tokens (a rug would hit both): trimlite is the owner's choice.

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

0. Base (owner wants a second chain before going live with trimlite): `base_pools` is collecting. After 3-4 days replay trimlite-style rules on `base_ticks` (entry +75 s..+5 min, +5% take, -1% stop, Uniswap fees ~1% each way so costs are higher than Solana's 1.2% round trip) and look at how Base rugs differ (honeypots, deployer dumps). No Base trading code exists; the app's EVM code only watches the owner's own wallet.

1. Go-live decision (the owner's): watch trimlite over the weekend. A book is only "under break-even" while its rug
   bound is below break-even; one rug (~$6.80) costs ~20 ordinary trades (~$0.34). Never start live without the owner.
2. trimdump vs trimlite and trimbigwallet vs trimlite on the same tokens (the weekend reports): trimdump is the rug fix, trimbigwallet the profit test.
3. Creator screen (trimcreator) and the repeat-rug wallet list: keep scoring them in `scripts/book_update.py`; the list
   (3+ autopsy rugs) only matters for pulls after the +75 s buy, and its tokens have still been profitable overall.
4. Young books: wait for ~50 entries with the new `flow_*` columns, then test whether trading breadth separates winners.
   The replays say neither the +15%/-10% exit nor trim's exit makes 3-12 min entries pay; a tighter stop cuts the loss.
5. Old swing: breakouts only; the stepped and trail books still hold the pre-2026-10-12 study set (do not close it).
   Their minute prices are archived to `launch_guard_old_swing_study.db` by `scripts/archive_old_swing_paths.py`
   (a session job runs it every 6 hours while a Claude session is open; run it by hand every few days otherwise).
6. Holder-look rate limits: every grad book and holder_watch call the Helius RPC for the same tokens (getTokenLargestAccounts
   429s, ~4-6% of buys miss the late look). A shared look cache would cut the calls ~6x; not done yet.
7. Optional cleanup the owner may approve later (touches the app, which feeds the graduations): the app logs ~870 "base
   wallet feed unavailable" warnings a day (an EVM feed); disable FEED_LAUNCHLAB / the base feed, drop idle API keys,
   rotate app.log and agent_cli.log (~450 MB each). launch_guard.db (3.2 GB, 7.9M notification_events) is never pruned.
