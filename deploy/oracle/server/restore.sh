#!/usr/bin/env bash
# prestop-restore <file.dump>: replace the database with a backup. Needs root.
#
# The live database is not touched until the backup has been restored beside it, into prestop_restore, and checked.
# Then the services stop, the two are renamed in one transaction and the services start again. The database that was
# live stays, as prestop_before_<time>: nothing here ever deletes it.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 1; }
file="${1:?usage: prestop-restore /var/backups/prestop/prestop-YYYY-MM-DD.dump}"
[ -r "$file" ] || { echo "cannot read $file" >&2; exit 1; }
file="$(realpath "$file")"
cd /

db=prestop
new=prestop_restore
old="prestop_before_$(date +%Y%m%d_%H%M%S)"
SERVICES=(prestop-web prestop-collector prestop-push prestop-ingest)
# The watchdog would restart the API in the middle of the swap, the others would write to the database.
TIMED=(prestop-watchdog prestop-backup prestop-nightly prestop-shapes prestop-szpdf prestop-citytt-check)

say() { printf '%s\n' "$*"; }
die() { printf '%s\n' "$*" >&2; exit 1; }
sql() { runuser -u postgres -- psql -X -q -t -A -v ON_ERROR_STOP=1 "$@"; }
exists() { [ "$(sql -d postgres -c "SELECT 1 FROM pg_database WHERE datname = '$1'")" = 1 ]; }
rows() {  # rows <database>: "table count" for every table of its public schema
  sql -d "$1" -F ' ' -c "SELECT c.relname, (xpath('/row/n/text()', query_to_xml(format('SELECT count(*) AS n FROM public.%I', c.relname),
    false, true, '')))[1]::text FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p') ORDER BY 1"
}

work="$(mktemp -d)"
chmod 0755 "$work"
stopped=()
made=0
finish() {
  status=$?
  trap - EXIT
  # The copy made here, not the live database: a failed or cancelled restore gives its space back.
  if [ "$made" = 1 ] && exists "$new"; then runuser -u postgres -- dropdb "$new" || say "drop it by hand: dropdb $new" >&2; fi
  if [ "${#stopped[@]}" -gt 0 ]; then
    say "starting ${stopped[*]}"
    for unit in "${stopped[@]}"; do systemctl start "$unit" || say "did NOT start: $unit" >&2; done
  fi
  rm -rf "$work"
  exit "$status"
}
trap finish EXIT
trap 'exit 130' INT TERM HUP

# 1. The file: a dump of this database, and room to hold it beside the live one.
runuser -u postgres -- pg_restore -l <"$file" >"$work/all" || die "$file is not a database dump"
for table in django_migrations prestop_statistics_tripdelay; do
  grep -q " TABLE DATA public $table " "$work/all" || die "$file holds no $table: not a KamGre database"
done
# PostGIS fills spatial_ref_sys itself, and the role that restores may not write it.
grep -v ' TABLE DATA public spatial_ref_sys ' "$work/all" >"$work/list"
chmod 0644 "$work/list"

data_dir="$(sql -d postgres -c 'SHOW data_directory')"
live=0
! exists "$db" || live="$(sql -d postgres -c "SELECT pg_database_size('$db')")"
need=$(($(stat -c %s "$file") * 8))
[ "$need" -ge "$live" ] || need="$live"
need=$((need + 1000000000))
free="$(df -B1 --output=avail "$data_dir" | tail -1 | tr -d ' ')"
if [ "$free" -lt "$need" ]; then
  say "Not enough disk for a second copy: $((free / 1000000)) MB free, about $((need / 1000000)) MB needed." >&2
  say "Databases here (an old prestop_before_... can go: sudo -u postgres dropdb <name>):" >&2
  sql -d postgres -c "SELECT datname || '  ' || pg_size_pretty(pg_database_size(datname)) FROM pg_database WHERE datname LIKE 'prestop%'" >&2
  exit 1
fi

# 2. Restore beside the live database. A prestop_restore left by a run that was killed is only a copy of a dump.
say "==> restoring into $new (the live database is untouched; this takes some minutes)"
runuser -u postgres -- dropdb --if-exists "$new"
made=1
runuser -u postgres -- createdb -O prestop "$new"
sql -d "$new" -c 'CREATE EXTENSION IF NOT EXISTS postgis; CREATE EXTENSION IF NOT EXISTS hstore; CREATE EXTENSION IF NOT EXISTS pg_prewarm;'
runuser -u postgres -- pg_restore -d "$new" -L "$work/list" --no-owner --no-comments --role=prestop --exit-on-error <"$file"

say "==> migrations of the code that is deployed, on the restored copy"
runuser -u prestop -- bash -c 'set -a; . /etc/prestop/prestop.env; set +a; export POSTGRES_DB="$1"; cd /opt/prestop/app
  exec /opt/prestop/venv/bin/python manage.py migrate --noinput -v 0' migrate "$new"
sql -d "$new" -c 'ANALYZE'

# 3. Check it: every table the dump lists is there, and the rows beside the live ones.
rows "$new" >"$work/new"
while read -r table; do
  grep -q "^$table " "$work/new" || die "the restored copy has no table $table; nothing was changed"
done < <(awk '{ for (i = 1; i < NF - 2; i++) if ($i == "TABLE" && $(i + 1) == "DATA" && $(i + 2) == "public") print $(i + 3) }' "$work/list")
awk '$1 == "django_migrations" && $2 > 0 { ok = 1 } END { exit !ok }' "$work/new" || die "the restored copy is empty; nothing was changed"
: >"$work/live"
! exists "$db" || rows "$db" >"$work/live" || say "(the live database cannot be counted)"
say "==> rows per table where the two differ (backup | live now)"
awk 'NR == FNR { live[$1] = $2; next } { was = ($1 in live) ? live[$1] : "-"; if (was != $2) { printf "  %-44s %12s | %s\n", $1, $2, was; n++ } }
  END { if (!n) print "  none: the same numbers of rows" }' "$work/live" "$work/new"

say "Everything recorded after this backup (delay statistics too) is only in the database that is live now."
read -r -p "This REPLACES the live database with $file. Type 'restore' to continue: " answer
[ "$answer" = restore ] || die "cancelled; nothing was changed"

# 4. Swap. Only now do the services stop; `finish` starts them again whatever happens.
for name in "${TIMED[@]}"; do
  if systemctl is-active -q "$name.timer"; then
    stopped+=("$name.timer")
    systemctl stop "$name.timer"
  fi
  systemctl stop "$name.service"
done
stopped+=("${SERVICES[@]}")
systemctl stop "${SERVICES[@]}"

others="SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname IN ('$db', '$new') AND pid <> pg_backend_pid()"
if exists "$db"; then
  sql -d postgres -c "$others" >/dev/null
  sql -d postgres -1 -c "ALTER DATABASE $db RENAME TO $old" -c "ALTER DATABASE $new RENAME TO $db"
else
  old=""
  sql -d postgres -c "ALTER DATABASE $new RENAME TO $db"
fi
made=0
say "restored $file"
if [ -n "$old" ]; then
  say "The database that was live is kept as $old. When you are sure, free its space with:"
  say "  sudo -u postgres dropdb $old"
fi
