#!/bin/bash
# Launch Guard watchdog, run every 10 minutes by launchd (com.launchguard.watchdog.plist).
#
# Why: on 2026-11-17 the Mac lost its internet and every process stopped; nothing noticed for 19 days.
#   1. Runs `bot.sh start`, which starts only the processes that are down (already-running ones are left
#      alone, so it is safe to repeat). Any restart is written to watchdog.log and shown as a notification.
#   2. If fast prices have not been written for 30 minutes (Mac offline, feed dead, process hung), it shows
#      a notification, at most once an hour while the problem lasts.
# Phone alerts (optional): install the free ntfy app, subscribe to a hard-to-guess topic, and set
# WATCHDOG_NTFY_TOPIC to it in the plist. Without it, alerts are Mac notifications only.
# Never trades, never changes a book: it only starts processes and reads one file's age.
cd "$(dirname "$0")/.." || exit 1
export PY="${PY:-$PWD/.venv/bin/python3}"
LOG=watchdog.log
STALE_SECONDS=${WATCHDOG_STALE_SECONDS:-1800}
ALERT_EVERY=${WATCHDOG_ALERT_EVERY:-3600}
STAMP=.watchdog_last_alert

ts() { date '+%Y-%m-%d %H:%M:%S'; }
notify() {
  echo "$(ts) ALERT: $1" >> "$LOG"
  osascript -e "display notification \"${1//\"/}\" with title \"Launch Guard\" sound name \"Basso\"" 2>/dev/null
  if [ -n "${WATCHDOG_NTFY_TOPIC:-}" ]; then
    curl -s -m 10 -H "Title: Launch Guard" -d "$1" "https://ntfy.sh/$WATCHDOG_NTFY_TOPIC" >/dev/null 2>&1
  fi
}

# 1. Restart anything that is down.
started=$(scripts/bot.sh start 2>&1 | awk '$1 == "started" {print $2}' | grep -v '^caffeinate$' | tr '\n' ' ')
if [ -n "$started" ]; then
  notify "Restarted: $started"
fi

# 2. Is data still flowing? The fast-price recorder writes every 5 s while the bot is healthy.
newest=0
for f in launch_guard_fast_prices.db launch_guard_fast_prices.db-wal; do
  [ -e "$f" ] || continue
  m=$(stat -c %Y "$f" 2>/dev/null || stat -f %m "$f")
  [ "$m" -gt "$newest" ] && newest=$m
done
now=$(date +%s)
age=$(( now - newest ))
if [ "$newest" -gt 0 ] && [ "$age" -gt "$STALE_SECONDS" ]; then
  last=$(cat "$STAMP" 2>/dev/null || echo 0)
  if [ $(( now - last )) -ge "$ALERT_EVERY" ]; then
    notify "No new prices for $(( age / 60 )) min: is the Mac online? Check fast_prices.log."
    echo "$now" > "$STAMP"
  fi
elif [ -e "$STAMP" ]; then
  rm -f "$STAMP"
  echo "$(ts) prices flowing again" >> "$LOG"
fi
