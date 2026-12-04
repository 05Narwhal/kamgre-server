#!/usr/bin/env bash
# prestop-nightly.service (02:05-02:55): the heavy reads while no train runs, each step on its own so one failing
# leaves the others. Live polls are untouched (small and continuous, in the API itself).
#   1. today's SŽ closures added to the ghost-trip rule's closure days (prestop_api/gps_habit.py, B1)
#   1b. OJPP's own position history older than 30 days deleted in batches, 5 minutes at most (prestop_data/retention.py),
#       before the rollups so the unit's 45 minutes are never spent on it after they stop at 02:50
#   2. SŽ train and station rollups of yesterday, then earlier days without rows until 02:50 (prestop_statistics/rollup.py)
#   3. Sundays: each train's usual track per station from 90 days of the track scraper (prestop_api/tracks.py)
# With 1 also: the day's train class lists kept and each train's usual type rebuilt from them (prestop_api/usual_sets.py).
set -uo pipefail
cd /opt/prestop/app
manage() { /opt/prestop/venv/bin/python manage.py "$@"; }
failed=0
manage gps_habit --learn || failed=1  # first: a minute at most, the rollups stop at 02:50 on their own
manage sz_train_sets || failed=1  # before the rollups too: the class lists on disk are gone after 8 days
manage prune_vehicle_locations --days 30 --max-seconds 300 || failed=1  # nothing reads that table; the nightly dump grew with it
manage rollup_stats --backfill 90 --until 02:50 || failed=1
if [ "$(date +%u)" = 7 ]; then manage sz_tracks --days 90 || failed=1; fi
exit $failed
