#!/bin/bash
# Start, stop or list the paper bot's processes (never live_trial.py: that is real money and is started by hand only).
#
#   scripts/bot.sh start     # starts every process that is not already running (safe to run twice)
#   scripts/bot.sh stop      # stops them all (the books keep their open positions in their ledger files)
#   scripts/bot.sh status    # which are up
#
# The list matches HANDOFF.md "What is running" (30 processes: the app starts its own portfolio-display window).
# Retired books (trimlow, trimbig, trimbigpool, runner, latepool, combo, momentum-take, hunter-style extras) are NOT here.
cd "$(dirname "$0")/.." || exit 1
PY=${PY:-python3}

# name | log file | arguments after "python3"
PROCS=(
  "app|app.log|-m solana_launch_guard.app --mode launches --portfolio-window"
  "agent_cli|agent_cli.log|-m solana_launch_guard.agent_cli --shadow-core-loop"
  "tracker|tracker_stdout.log|coin_tracker.py"
  "eval_tracker|eval_tracker.log|-m solana_launch_guard.eval_cli track --dense-window 21600"
  "fast_prices|fast_prices.log|-m solana_launch_guard.fast_prices"
  "pool_ticks|pool_ticks.log|-m solana_launch_guard.pool_ticks"
  "older_tokens|older_tokens.log|-m solana_launch_guard.older_tokens"
  "holder_watch|holder_watch.log|-m solana_launch_guard.holder_watch"
  "rug_autopsy|rug_autopsy.log|-m solana_launch_guard.rug_autopsy"
  "graduation_crosscheck|graduation_crosscheck.log|-m solana_launch_guard.graduation_crosscheck"
  "curve_trades|curve_trades.log|-m solana_launch_guard.curve_trades"
  "base_pools|base_pools.log|-m solana_launch_guard.base_pools"
  "swap_quote_watch|swap_quote_watch.log|-m solana_launch_guard.swap_quote_watch"
  "grad_shadow|grad_shadow_shadow.log|-m solana_launch_guard.grad_take_shadow --variant shadow"
  "grad_late|grad_late_shadow.log|-m solana_launch_guard.grad_take_shadow --variant late"
  "grad_trim|grad_trim_shadow.log|-m solana_launch_guard.grad_take_shadow --variant trim"
  "grad_trimlite|grad_trimlite_shadow.log|-m solana_launch_guard.grad_take_shadow --variant trimlite"
  "grad_trimcreator|grad_trimcreator_shadow.log|-m solana_launch_guard.grad_take_shadow --variant trimcreator"
  "grad_trimbigwallet|grad_trimbigwallet_shadow.log|-m solana_launch_guard.grad_take_shadow --variant trimbigwallet"
  "grad_trimdump|grad_trimdump_shadow.log|-m solana_launch_guard.grad_take_shadow --variant trimdump"
  "grad_trimquiet|grad_trimquiet_shadow.log|-m solana_launch_guard.grad_take_shadow --variant trimquiet"
  "grad_trimboth|grad_trimboth_shadow.log|-m solana_launch_guard.grad_take_shadow --variant trimboth"
  "young_big|young_big_shadow.log|-m solana_launch_guard.young_big_shadow"
  "young_trail|young_trail_shadow.log|-m solana_launch_guard.young_trail_shadow --variant trail"
  "young_dip|young_dip_shadow.log|-m solana_launch_guard.young_trail_shadow --variant dip"
  "young_combo|young_combo_shadow.log|-m solana_launch_guard.young_trail_shadow --variant combo"
  "old_swing|old_swing_shadow.log|-m solana_launch_guard.old_swing_shadow"
  "old_swing_trail|old_swing_trail_shadow.log|-m solana_launch_guard.old_swing_shadow --variant trail"
  "copy_lowliq|copy_lowliq_shadow.log|-m solana_launch_guard.copy_lowliq_shadow"
)

running() { pgrep -f -- "$1\$" >/dev/null 2>&1; }

case "${1:-status}" in
  start)
    for entry in "${PROCS[@]}"; do
      IFS='|' read -r name log args <<<"$entry"
      if running "$args"; then echo "up       $name"; continue; fi
      nohup $PY $args >> "$log" 2>&1 &
      echo "started  $name"
      sleep 2                              # stagger: the first minute of startup is the heaviest
    done ;;
  stop)
    for entry in "${PROCS[@]}"; do
      IFS='|' read -r name log args <<<"$entry"
      pkill -f -- "$args\$" && echo "stopped  $name"
    done
    pkill -f "solana_launch_guard.app --portfolio-display" ;;
  status)
    up=0
    for entry in "${PROCS[@]}"; do
      IFS='|' read -r name log args <<<"$entry"
      if running "$args"; then up=$((up+1)); else echo "DOWN     $name"; fi
    done
    echo "$up of ${#PROCS[@]} up (the app's portfolio window is the 30th process)" ;;
  *) echo "usage: $0 start|stop|status"; exit 2 ;;
esac
