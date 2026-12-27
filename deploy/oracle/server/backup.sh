#!/usr/bin/env bash
# Nightly backup (prestop-backup.timer). Runs as the prestop user. In /var/backups/prestop:
#   prestop-DATE.dump          the database
#   prestop-state-DATE.tar.gz  what /var/lib/prestop holds that a new server could not rebuild or read again
#   prestop-env-DATE           /etc/prestop/prestop.env (secret key, Web Push keys); it never leaves this server
# A second run on the same day adds the time to the name: it never writes over the night's copy.
set -euo pipefail
dir=/var/backups/prestop
state=/var/lib/prestop
keep="${BACKUP_KEEP_DAYS:-7}"

# A backup that failed or was killed leaves its half-written file, which would keep a full disk full.
rm -f "$dir"/*.part
trap 'rm -f "$dir"/*.part' EXIT

stamp="$(date +%F)"
[ ! -e "$dir/prestop-$stamp.dump" ] || stamp="$(date +%F-%H%M%S)"
file="$dir/prestop-$stamp.dump"
# The largest dump so far: one of less than half that means the database lost rows, so no old copy may go.
largest="$(find "$dir" -name 'prestop-*.dump' -printf '%s\n' | sort -n | tail -1)"

pg_dump -h /var/run/postgresql -d prestop -Fc -Z 6 -f "$file.part"
mv "$file.part" "$file"
echo "backup: $file ($(du -h "$file" | cut -f1))"

failed=0

# Everything except what is served again from the code, temporary, or wrong to bring back: the egress guard's
# counters (an old one could let traffic past the cap), the deploy's markers and the SŽ reader's own folders.
archive="$dir/prestop-state-$stamp.tar.gz"
status=0
tar -C "$state" --warning=no-file-changed --warning=no-file-removed \
  --exclude=./static --exclude=./tmp --exclude=./szsite --exclude=./warp --exclude=./traffic --exclude='./egress-*' \
  --exclude=./maintenance.json --exclude='./.deploy-sum-*' --exclude=./.pipfile-lock --exclude=./.requirements-prestop \
  --exclude=./requirements.txt --exclude=./constraints.txt --exclude=./.gtfs-imported \
  -czf "$archive.part" . || status=$?
if [ "$status" -le 1 ]; then   # 1: a file changed while it was read
  mv "$archive.part" "$archive"
  echo "state: $archive ($(du -h "$archive" | cut -f1))"
else
  echo "state files NOT backed up (tar ended with $status)" >&2
  failed=1
fi

env_file="${PRESTOP_ENV_FILE:-/etc/prestop/prestop.env}"
if install -m 0600 "$env_file" "$dir/prestop-env-$stamp.part" && mv "$dir/prestop-env-$stamp.part" "$dir/prestop-env-$stamp"; then
  echo "settings: $dir/prestop-env-$stamp"
else
  echo "settings NOT backed up ($env_file)" >&2
  failed=1
fi

shrunk=0
if [ -n "$largest" ] && [ "$(stat -c %s "$file")" -lt $((largest / 2)) ]; then
  shrunk=1 failed=1
  echo "this dump is less than half the size of an earlier one: NOTHING old is deleted. If the database is meant to" \
    "be this small, remove the large dumps in $dir by hand." >&2
else
  find "$dir" \( -name 'prestop-*.dump' -o -name 'prestop-state-*.tar.gz' -o -name 'prestop-env-*' \) -mtime +"$keep" -delete
fi

if [ -n "${BACKUP_RCLONE_REMOTE:-}" ]; then
  remote() { rclone --config /etc/prestop/rclone.conf "$@"; }
  # Object storage is free only up to a size (R2 10 GB, Oracle 20 GB): nothing is copied past BACKUP_REMOTE_MAX_GB,
  # counting everything there now: old copies go only after the upload, and not at all when the dump has shrunk.
  # If that cannot be read, nothing is copied either.
  max=$(( ${BACKUP_REMOTE_MAX_GB:-9} * 1000000000 ))
  held="$(remote size --json "$BACKUP_RCLONE_REMOTE" | jq -e .bytes)" || held=""
  new=$(stat -c %s "$file")
  [ ! -f "$archive" ] || new=$(( new + $(stat -c %s "$archive") ))
  prune=1  # not when no copy can ever follow: deleting then would leave nothing there after BACKUP_KEEP_DAYS
  if [ -z "$held" ]; then
    echo "off-server copy NOT made: the size of $BACKUP_RCLONE_REMOTE cannot be read" >&2
    failed=1
    prune=0
  elif [ $(( held + new )) -gt "$max" ]; then
    echo "off-server copy NOT made: it would hold $(( (held + new) / 1000000 )) MB, more than BACKUP_REMOTE_MAX_GB" \
      "(${BACKUP_REMOTE_MAX_GB:-9}). Lower BACKUP_KEEP_DAYS, or raise it only for storage that is free at that size." >&2
    failed=1
    [ "$new" -le "$max" ] || prune=0
  else
    remote copy "$file" "$BACKUP_RCLONE_REMOTE"
    [ ! -f "$archive" ] || remote copy "$archive" "$BACKUP_RCLONE_REMOTE"
    echo "copied to $BACKUP_RCLONE_REMOTE (not the settings file)"
  fi
  [ "$shrunk" = 1 ] || [ "$prune" = 0 ] || remote delete --min-age "${keep}d" "$BACKUP_RCLONE_REMOTE"
fi
exit $failed
