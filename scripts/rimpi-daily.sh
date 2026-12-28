#!/usr/bin/env bash
# RimWorld Logs DB daily job (2026-12-06, Alex: "Let's go daily for the time being").
# 1. List new uploads. 2. Except on Mondays, pack what has arrived of the open week as its next part.
# 3. run: upload any packed part, archive any finished week still waiting, bring the bucket's log index
#    up to date, back up the local index.
# 4. Read Workshop ids and DLLs off the parts not yet read (identify).
# 5. Load the Workshop id pairs into Supabase's mods schema, and refresh Steam's record of up to 12,000
#    items, new ones first, each about weekly (the whole Workshop, once `pull` has listed it), then name
#    the creators due, also weekly (workshop).
# Installed on rimpi as ~/.local/share/rimworld-logs-db/jobs/daily.sh, run by rimworld-logs-db-daily.timer.
# rimworld-logs-db-daily.service starts it again after a failure, except on exit status 10: step 4 or 5
# failed, the logs are archived by then, and the next day's run does what was left.
set -euo pipefail
data="$HOME/.local/share/rimworld-logs-db"
bin="$HOME/rimworld-logs-db/.venv/bin/rimworld-logs-db"
cd "$data"
say() { echo "== $(date -u +%FT%TZ) daily: $*"; }

exec 9>"$data/daily.lock"
if ! flock -n 9; then say "another daily job holds the lock; nothing done"; exit 0; fi
if systemctl --user is-active --quiet rimworld-logs-db-run.service \
   || pgrep -f "rimworld-logs-db (index|fetch|pack|push|log-index|run|remove)" >/dev/null; then
  say "another rimworld-logs-db command is running; nothing done"; exit 0
fi

say "list the uploads since the last listing"
"$bin" index --new
open_week=$(date -u +%G-W%V)
if [ "$(date -u +%u)" != 1 ]; then
  say "fetch and pack what has arrived of the open week $open_week"
  "$bin" fetch --week "$open_week"
  "$bin" pack --week "$open_week" --include-open
else
  say "Monday: the open week $open_week waits a day"
fi
say "upload, archive finished weeks, update the log index, back up the local index"
"$bin" run --since 2024-11-18 --backup-every 1
# Steps 4 and 5 never open the index. They give way to rim-sentinel while it runs, never to this job's
# own unit, which would wait on itself.
say "read Workshop ids and DLLs off the new parts"
"$bin" identify --yield-to rim-sentinel.service || exit 10
say "load the Workshop id pairs and refresh Steam's record of their items"
"$bin" workshop --yield-to rim-sentinel.service --limit 12000 || exit 10
say done
