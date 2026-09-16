#!/bin/bash
# Watches ~/jarvis for changes to any .py file and restarts jarvis.service
# automatically. Covers: git pull, manual edits, or moving a new file in
# from Downloads (however the code actually gets updated).
#
# Debounced: editors/git often touch multiple files in one operation, so
# this waits half a second after the last change before restarting, to
# avoid restarting several times in a row for one deploy.

WATCH_DIR="$HOME/jarvis"

echo "Watching $WATCH_DIR for .py changes..."

while true; do
  inotifywait -q -e close_write -e moved_to --format '%f' "$WATCH_DIR" | grep -q '\.py$'
  if [ $? -eq 0 ]; then
    sleep 0.5  # debounce: let any other files in the same deploy land first
    echo "$(date): change detected, restarting jarvis.service"
    sudo systemctl restart jarvis.service
  fi
done
