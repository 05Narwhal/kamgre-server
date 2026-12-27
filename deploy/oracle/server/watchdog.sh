#!/usr/bin/env bash
# prestop-watchdog.timer: restart the API after 3 failed health checks in a row (about 6 minutes), and start the
# database when it does not answer at all: its package gives it no restart of its own, so a crashed one stayed down.
set -uo pipefail
count_file=/run/prestop-watchdog/failures
silent_file=/run/prestop-watchdog/database-silent
health=/run/prestop-watchdog/health.json
# 45 s: under a flood the answer waits behind other requests for a long while (26 s on the test copy), and restarting
# the API then only drops them all and starts it cold. A hung API answers in no time at all, however long one waits.
if curl -fsS --max-time 45 -o "$health" http://127.0.0.1:8066/api/v1/health; then
  echo 0 > "$count_file"
  echo 0 > "$silent_file"
  # An SŽ source down for more than 30 min (prestop_api/views.outages): one journal line per check while it lasts.
  jq -r '.outages[]? | "SŽ source \(.id) \(.status) for \(.minutes) min (last answer \(.since // "none since start"))"' "$health" 2>/dev/null
  exit 0
fi
failures=$(( $(cat "$count_file" 2>/dev/null || echo 0) + 1 ))
echo "$failures" > "$count_file"
echo "health check failed ($failures in a row)"
# 2: no answer at all. 1 (starting up, recovering after a crash) is left alone, however long it takes.
database=0
pg_isready -q -t 10 -h /var/run/postgresql -p 5432 || database=$?
silent=0
[ "$database" != 2 ] || silent=$(( $(cat "$silent_file" 2>/dev/null || echo 0) + 1 ))
echo "$silent" > "$silent_file"
if [ "$silent" -gt 0 ]; then
  action=start
  # Silent three times in a row (not only the API failing that often): systemd may think it is running.
  if [ "$silent" -ge 3 ]; then action=restart; echo 0 > "$silent_file"; fi
  echo "the database does not answer: $action"
  systemctl "$action" postgresql@18-main || echo "the database did not $action (journalctl -u postgresql@18-main)"
fi
if [ "$failures" -ge 3 ]; then
  echo "restarting prestop-web"
  systemctl restart prestop-web
  echo 0 > "$count_file"
fi
