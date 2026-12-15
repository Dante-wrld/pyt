#!/bin/bash
# Start, stop or list the paper bot's processes (never live_trial.py: that is real money and is started by hand only).
#
#   scripts/bot.sh start     # starts every process that is not already running (safe to run twice)
#   scripts/bot.sh stop      # stops them all (the books keep their open positions in their ledger files)
#   scripts/bot.sh status    # which are up
#
# The list matches HANDOFF.md "What is running" (21 processes: the app starts its own portfolio-display window).
# Since 2026-11-11 only trimlite10, trimrc10, trimrcwide, trimwallet, trimwallet45 and the two xstock books trade (trimlite and trimrc retired 11-11, trimorig and trim6 10-23); the few-holders books were retired 2026-10-21;
# every other book is retired and NOT here.
cd "$(dirname "$0")/.." || exit 1
PY=${PY:-python3}

# name | log file | arguments after "python3"
PROCS=(
  "app|app.log|-m solana_launch_guard.app --mode launches --portfolio-window"
  "tracker|tracker_stdout.log|coin_tracker.py"
  "eval_tracker|eval_tracker.log|-m solana_launch_guard.eval_cli track --dense-window 21600"
  "fast_prices|fast_prices.log|-m solana_launch_guard.fast_prices"
  "pool_ticks|pool_ticks.log|-m solana_launch_guard.pool_ticks"
  "older_tokens|older_tokens.log|-m solana_launch_guard.older_tokens"
  "holder_watch|holder_watch.log|-m solana_launch_guard.holder_watch"
  "position_holder_watch|position_holder_watch.log|-m solana_launch_guard.position_holder_watch"
  "rug_autopsy|rug_autopsy.log|-m solana_launch_guard.rug_autopsy"
  "graduation_crosscheck|graduation_crosscheck.log|-m solana_launch_guard.graduation_crosscheck"
  "curve_trades|curve_trades.log|-m solana_launch_guard.curve_trades"
  "base_pools|base_pools.log|-m solana_launch_guard.base_pools"
  "swap_quote_watch|swap_quote_watch.log|-m solana_launch_guard.swap_quote_watch"
  "grad_trimlite10|grad_trimlite10_shadow.log|-m solana_launch_guard.grad_take_shadow --variant trimlite10"
  "grad_trimrc10|grad_trimrc10_shadow.log|-m solana_launch_guard.grad_take_shadow --variant trimrc10"
  "grad_trimrcwide|grad_trimrcwide_shadow.log|-m solana_launch_guard.grad_take_shadow --variant trimrcwide"
  "grad_trimwallet|grad_trimwallet_shadow.log|-m solana_launch_guard.grad_take_shadow --variant trimwallet"
  "grad_trimwallet45|grad_trimwallet45_shadow.log|-m solana_launch_guard.grad_take_shadow --variant trimwallet45"
  "xstock_hold|xstock_hold.log|-m solana_launch_guard.xstock_hold_shadow --rule hold"
  "xstock_guard|xstock_guard.log|-m solana_launch_guard.xstock_hold_shadow --rule guard"
  "wallet_watch|wallet_watch.log|-m solana_launch_guard.wallet_watch"
  "attention_watch|attention_watch.log|-m solana_launch_guard.attention_watch"
)

running() { pgrep -f -- "$1\$" >/dev/null 2>&1; }
# keeps the Mac awake while the bot runs (2026-11-12: one blip on battery put it to sleep for ~23 h; the battery
# idle-sleep is 1 minute). macOS's own caffeinate: no settings change; stops with `bot.sh stop`.
CAFF="caffeinate -ims"

# The controls own the shared market-data collectors. Start them first.
# bash scripts/bot.sh challengers {start|status|stop}
if [[ "$1" == challengers ]]; then
  action=${2:-status}
  case "$action" in start|stop|status) ;; *) echo "usage: $0 challengers {start|status|stop}"; exit 2 ;; esac
  for entry in "${PROCS[@]}"; do
    IFS='|' read -r name log args <<<"$entry"
    case "$name" in grad_*|xstock_*) ;; *) continue ;; esac
    args="$args --challenger"
    log="${log%.log}_challenger.log"
    case "$action" in
      start)
        if running "$args"; then echo "up $name challenger"; continue; fi
        nohup "$PY" $args >> "$log" 2>&1 &
        echo "started $name challenger"
        sleep 2 ;;
      stop) pkill -f -- "$args\$" && echo "stopped $name challenger" ;;
      status) if running "$args"; then echo "up $name challenger"; else echo "DOWN $name challenger"; fi ;;
    esac
  done
  exit 0
fi

case "${1:-status}" in
  start)
    if running "$CAFF"; then echo "up       caffeinate"; else nohup $CAFF >/dev/null 2>&1 & echo "started  caffeinate"; fi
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
    pkill -f -- "$CAFF\$" && echo "stopped  caffeinate"
    pkill -f "solana_launch_guard.app --portfolio-display" ;;
  status)
    up=0
    for entry in "${PROCS[@]}"; do
      IFS='|' read -r name log args <<<"$entry"
      if running "$args"; then up=$((up+1)); else echo "DOWN     $name"; fi
    done
    running "$CAFF" || echo "DOWN     caffeinate (the Mac can sleep)"
    echo "$up of ${#PROCS[@]} up (the app opens its own portfolio window, the 23rd process)" ;;
  *) echo "usage: $0 start|stop|status"; exit 2 ;;
esac
