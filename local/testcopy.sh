#!/usr/bin/env bash
# A test copy of the server in WSL, cut off from everything real. See testcopy/README.md.
#
#   wsl -d kali-linux -u root -- bash backend/local/testcopy.sh start    # build it if needed, start it, http://localhost:8180
#   wsl -d kali-linux -u root -- bash backend/local/testcopy.sh stop     # stop it; its data stays
#   wsl -d kali-linux -u root -- bash backend/local/testcopy.sh remove   # stop it and delete all of it (--keep-recordings)
#   wsl -d kali-linux -u root -- bash backend/local/testcopy.sh check    # prove it reaches nothing real and still answers
#   wsl -d kali-linux -u root -- bash backend/local/testcopy.sh record   # record the outside answers it replays (--fresh)
#   wsl -d kali-linux -u root -- bash backend/local/testcopy.sh status
#   wsl -d kali-linux -u root -- bash backend/local/testcopy.sh exec <command>   # run a command inside the copy
#   wsl -d kali-linux -u root -- bash backend/local/testcopy.sh logs [name]      # its logs, running or not
#
# Root is needed for the namespaces and the cgroup. Nothing of WSL itself is changed: no interface, route or firewall
# rule; the development database is only read (pg_dump), its Redis not at all.
set -euo pipefail

[ "$(id -u)" = 0 ] || { echo "run as root: wsl -d kali-linux -u root -- bash backend/local/testcopy.sh ${1:-start}" >&2; exit 1; }

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
ROOT=/srv/kamgre-testcopy            # fixed on purpose: `remove` deletes exactly this folder and no other
MARKER="$ROOT/.kamgre-testcopy"
CG=/sys/fs/cgroup/kamgre-testcopy
PORT=8180
UID_COPY=6199                        # the copy's `prestop` user; unused in WSL, so no `pkill` of another lane reaches it
CPUS="${TESTCOPY_CPUS:-2}"           # the server: 2 OCPU
MEMORY="${TESTCOPY_MEMORY:-12G}"     # the server: 12 GB
DISK_GB="${TESTCOPY_DISK_GB:-24}"    # one image for database, /var/lib/prestop and backups; sparse
LOG_GB=2                             # the services' logs, on an image of their own: a flood or a full disk stays inside
SPARE_GB=20                          # left free on WSL's disk and on the Windows drive under it, after both images are full
# The server's Caddy (Ubuntu 24.04's), not WSL's newer one: they do not take the same Caddyfile.
CADDY_DEB=http://archive.ubuntu.com/ubuntu/pool/universe/c/caddy/caddy_2.6.2-6ubuntu0.24.04.3_amd64.deb
CADDY_SHA256=3a71aa97c7d85ea7a285717601306bf45d6f701073875ab689e893fabf6a819c
SAFE_PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

say() { printf '%s\n' "$*"; }
die() { printf '%s\n' "$*" >&2; exit 1; }

# The copy's first process (pid 1 of its pid namespace), found in our own cgroup only.
init_pid() {
  local p
  [ -f "$CG/cgroup.procs" ] || return 1
  for p in $(cat "$CG/cgroup.procs"); do
    [ "$(awk '/^NSpid:/{print $NF}' "/proc/$p/status" 2>/dev/null)" = 1 ] && { echo "$p"; return 0; }
  done
  return 1
}
running() { init_pid >/dev/null; }
recording() { [ "$(cat "$ROOT/run/mode" 2>/dev/null)" = record ]; }

# The development Postgres (18/prestop) and Redis: pid and start time. Shown around every start, stop and remove.
dev_services() {
  local p cmd
  for p in $(pgrep -f 'postgres -D /var/lib/postgresql/18/prestop|redis-server 127.0.0.1:6379' || true); do
    grep -q kamgre-testcopy "/proc/$p/cgroup" 2>/dev/null && continue
    cmd="$(tr '\0' ' ' <"/proc/$p/cmdline" | cut -c1-30)"
    say "$p:$(awk '{print $22}' "/proc/$p/stat"):${cmd%% *}"
  done | sort
}
dev_check() {  # dev_check <what was before> <action>
  local now; now="$(dev_services)"
  if [ "$1" = "$now" ]; then say "development Postgres and Redis untouched by $2: $(echo "$now" | tr '\n' ' ')"
  else die "WARNING: development services changed during $2: before [$1] after [$now]"; fi
}

# A command inside the copy's namespaces and cgroup, with an empty environment.
inside() {
  local init; init="$(init_pid)" || die "the copy is not running"
  [ "$(readlink "/proc/$init/ns/net")" != "$(readlink /proc/self/ns/net)" ] || die "refusing: pid $init is not in its own network"
  (
    echo $BASHPID >"$CG/cgroup.procs"
    exec nsenter -t "$init" -m -n -p -i -u -- env -i PATH="/run/testcopy/bin:$SAFE_PATH" LANG=C.UTF-8 HOME=/root "$@"
  )
}

root_folder() {
  if [ -e "$ROOT" ] && [ ! -f "$MARKER" ]; then die "$ROOT exists and is not a test copy of ours; not touching it"; fi
  mkdir -p "$ROOT"
  touch "$MARKER"
  mkdir -p "$ROOT"/{app,deploy,tool,dump,seed,recordings,record,run,logs,etc,etc/prestop,etc/postgresql}
  chown "$UID_COPY:$UID_COPY" "$ROOT/recordings"
}

# The code of this checkout, copied as a deploy copies it (push.sh's exclusions: no .env, no data).
sync_code() {
  local mode=(--chmod=Du=rwx,Dgo=rx,Fu=rw,Fgo=r)
  rsync -a --delete "${mode[@]}" --exclude='/.env' --exclude='/data/' --exclude='/dump.rdb' --exclude='/.idea/' --exclude='.git/' \
    --exclude='__pycache__/' --exclude='*.pyc' --exclude='.venv/' --exclude='venv/' --exclude='*.zip' --exclude='ojpp.sql*' \
    "$REPO/backend/ojpp-django/" "$ROOT/app/"
  rsync -a --delete "${mode[@]}" --exclude='/config.local' --exclude='__pycache__/' "$REPO/backend/deploy/oracle/" "$ROOT/deploy/"
  chmod 0755 "$ROOT"/deploy/server/*.sh
  rsync -a --delete "${mode[@]}" --exclude='__pycache__/' "$HERE/testcopy/" "$ROOT/tool/"
}

# The images are sparse, and WSL's own disk grows on a Windows drive: refuse to start when filling them could fill either,
# which would damage the development database.
room() {
  local used need drive free where
  used="$( (du -cBG "$ROOT"/disk.img "$ROOT"/log.img 2>/dev/null || true) | awk 'END { print $1 + 0 }')"
  need=$((DISK_GB + LOG_GB + SPARE_GB - used))
  drive="$(/mnt/c/Windows/System32/reg.exe query 'HKCU\Software\Microsoft\Windows\CurrentVersion\Lxss' /s /v BasePath 2>/dev/null |
    tr -d '\r' | grep -i kalilinux | grep -oE '[A-Za-z]:' | head -1 | tr -d : | tr 'A-Z' 'a-z' || true)"
  for where in / "/mnt/${drive:-c}"; do
    free="$(df -BG --output=avail "$where" | awk 'END { print $1 + 0 }')"
    [ "$free" -ge "$need" ] || die "only ${free} GB free on $where; the copy needs ${need} GB there (set TESTCOPY_DISK_GB smaller)"
  done
}

image() {  # image <path> <GB>
  truncate -s "$2G" "$1.new"
  mkfs.ext4 -q -F -m 0 "$1.new"
  chmod 600 "$1.new"
  mv "$1.new" "$1"
}

# Once: the disk images, the Python environment, a read-only copy of the development data.
build() {
  if [ ! -f "$ROOT/disk.img" ]; then
    say "==> disk image (${DISK_GB} GB, sparse)"
    image "$ROOT/disk.img" "$DISK_GB"
    rm -f "$ROOT/.database-ready"
  fi
  [ -f "$ROOT/log.img" ] || image "$ROOT/log.img" "$LOG_GB"
  if [ ! -x "$ROOT/server-caddy/caddy" ]; then
    say "==> the server's Caddy"
    rm -rf "$ROOT/server-caddy"; mkdir -p "$ROOT/server-caddy"
    curl -fsS -m 300 -o "$ROOT/server-caddy/caddy.deb" "$CADDY_DEB"
    echo "$CADDY_SHA256  $ROOT/server-caddy/caddy.deb" | sha256sum -c --quiet || die "the Caddy package is not the one expected"
    dpkg-deb -x "$ROOT/server-caddy/caddy.deb" "$ROOT/server-caddy/unpacked"
    install -m 0755 "$ROOT/server-caddy/unpacked/usr/bin/caddy" "$ROOT/server-caddy/caddy"
    chmod 0755 "$ROOT/server-caddy"
    rm -rf "$ROOT/server-caddy/unpacked" "$ROOT/server-caddy/caddy.deb"
  fi
  if [ ! -f "$ROOT/venv/.ready" ]; then
    say "==> Python environment (the development one, copied, plus gunicorn)"
    local home shared
    home="$(getent passwd 1000 | cut -d: -f6)"
    shared="${PRESTOP_VENV:-$home/.venvs/prestop-ojpp}"
    [ -x "$shared/bin/python" ] || die "no development venv at $shared (see backend/local/ojpp.sh)"
    rm -rf "$ROOT/venv"
    python3.12 -m venv "$ROOT/venv"
    cp -a "$shared"/lib/python3.12/site-packages/. "$ROOT/venv/lib/python3.12/site-packages/"
    "$ROOT/venv/bin/python" -m pip install -q gunicorn
    touch "$ROOT/venv/.ready"
  fi
  if [ ! -f "$ROOT/.database-ready" ] && [ ! -f "$ROOT/dump/dev.dump" ]; then
    say "==> reading the development database (pg_dump only; no accounts, sessions, push subscriptions or votes)"
    local table exclude=()
    for table in prestop_push_pushsubscription prestop_push_watch auth_user auth_user_groups auth_user_user_permissions \
      django_session django_admin_log authtoken_token prestop_api_alertvote 'ojpp_beacons_*' \
      spatial_ref_sys; do   # PostGIS fills it itself, and the `prestop` role may not write it
      exclude+=("--exclude-table-data=public.$table")
    done
    (cd / && runuser -u postgres -- pg_dump -p 5433 -Fc -Z 3 --lock-wait-timeout=60s "${exclude[@]}" ojpp) >"$ROOT/dump/dev.dump.part"
    mv "$ROOT/dump/dev.dump.part" "$ROOT/dump/dev.dump"
    say "    $(du -h "$ROOT/dump/dev.dump" | cut -f1)"
  fi
  if [ ! -f "$ROOT/seed/.ready" ]; then
    say "==> server state files from this checkout's data"
    local data="$REPO/backend/ojpp-django/data" item
    for item in gtfs sz-timetables zamudil sz-list.json sz-notices.json ghost-closures.json; do
      [ -e "$data/$item" ] && cp -r "$data/$item" "$ROOT/seed/"
    done
    touch "$ROOT/seed/.ready"
  fi
}

cgroup_up() {
  local last
  echo '+cpu +cpuset +memory +pids' >/sys/fs/cgroup/cgroup.subtree_control
  mkdir -p "$CG"
  echo "$((CPUS * 100000)) 100000" >"$CG/cpu.max"
  last=$(($(nproc) - 1))
  echo "$((last - CPUS + 1))-$last" >"$CG/cpuset.cpus"
  echo "$MEMORY" >"$CG/memory.max"
  echo 2G >"$CG/memory.swap.max"
  echo 4096 >"$CG/pids.max"
}

recorder_up() {
  rm -f "$ROOT/record/recorder.sock"
  chown "$UID_COPY:$UID_COPY" "$ROOT/record"
  # Outside the copy, so it has a way out; it asks only the listed hosts, one request a second (replay.py).
  setsid setpriv --reuid="$UID_COPY" --regid="$UID_COPY" --clear-groups --no-new-privs \
    env -i PATH="$SAFE_PATH" LANG=C.UTF-8 python3 "$ROOT/tool/replay.py" record \
    --socket "$ROOT/record/recorder.sock" --recordings "$ROOT/recordings" >>"$ROOT/logs/recorder.log" 2>&1 </dev/null &
  echo $! >"$ROOT/record/recorder.pid"
}
recorder_down() {
  local pid
  pid="$(cat "$ROOT/record/recorder.pid" 2>/dev/null || true)"
  # Only the process we started, and only while it is still that process.
  if [ -n "$pid" ] && grep -qa 'replay.py' "/proc/$pid/cmdline" 2>/dev/null; then kill "$pid"; fi
  rm -f "$ROOT/record/recorder.pid" "$ROOT/record/recorder.sock"
}

start() {  # start [replay|record]
  local mode="${1:-replay}" before i
  if running; then
    recording && die "it is running in record mode, with a way out; stop it first"
    say "already running: http://localhost:$PORT"
    return 0
  fi
  ss -ltn | awk '{print $4}' | grep -q ":$PORT\$" && die "port $PORT is taken by something else"
  command -v caddy >/dev/null || die "Caddy is missing: apt-get install caddy"
  before="$(dev_services)"
  root_folder
  room
  sync_code
  build
  cgroup_up
  rm -rf "$ROOT/run"; mkdir -p "$ROOT/run"; chmod 0755 "$ROOT/run"; chmod 1777 "$ROOT/run"
  echo "$mode" >"$ROOT/run/mode"
  [ "$mode" = record ] && recorder_up

  say "==> starting (mode: $mode, $CPUS CPUs, $MEMORY)"
  setsid bash -c '
    echo $$ >"$1/cgroup.procs"
    exec env -i PATH="$2" LANG=C.UTF-8 ROOT="$3" MODE="$4" HOST_NET="$(readlink /proc/self/ns/net)" HOST_MNT="$(readlink /proc/self/ns/mnt)" \
      unshare --net --mount --pid --fork --ipc --uts --mount-proc --propagation private --kill-child bash "$3/tool/inside.sh"
  ' testcopy "$CG" "$SAFE_PATH" "$ROOT" "$mode" >>"$ROOT/logs/supervisor.log" 2>&1 </dev/null &

  for i in $(seq 900); do
    [ -f "$ROOT/run/ready" ] && break
    if [ -f "$ROOT/run/failed" ] || { [ "$i" -gt 10 ] && ! running; }; then
      tail -n 30 "$ROOT/logs/supervisor.log" >&2
      stop >/dev/null || true
      die "the copy did not start (log: $ROOT/logs/supervisor.log)"
    fi
    sleep 1
  done
  [ -f "$ROOT/run/ready" ] || { stop >/dev/null || true; die "the copy was not ready after 15 minutes"; }

  # The one way in: a Unix socket the copy listens on, bridged to the loopback port.
  setsid bash -c 'echo $$ >"$1/cgroup.procs"; exec setpriv --reuid=nobody --regid=nogroup --clear-groups --no-new-privs \
    socat TCP-LISTEN:"$2",bind=127.0.0.1,fork,reuseaddr UNIX-CONNECT:"$3"' testcopy "$CG" "$PORT" "$ROOT/run/proxy.sock" \
    >>"$ROOT/logs/bridge.log" 2>&1 </dev/null &
  disown   # `stop` kills it with the cgroup; no job message for that

  for i in $(seq 60); do
    curl -fsS -m 30 -o /dev/null "http://127.0.0.1:$PORT/api/v1/health" 2>/dev/null && break
    [ "$i" = 60 ] && die "the copy runs but http://127.0.0.1:$PORT/api/v1/health does not answer"
    sleep 2
  done
  say "the test copy answers on http://localhost:$PORT"
  dev_check "$before" start
}

stop() {
  local before i
  before="$(dev_services)"
  if running; then
    inside systemctl shutdown >/dev/null 2>&1 || true
    for i in $(seq 90); do running || break; sleep 1; done
  fi
  recorder_down
  if [ -d "$CG" ]; then
    echo 1 >"$CG/cgroup.kill"   # whatever is left, all of it ours
    for i in $(seq 30); do [ -z "$(cat "$CG/cgroup.procs")" ] && break; sleep 1; done
    rmdir "$CG"
  fi
  [ -f "$MARKER" ] && rm -rf "$ROOT/run"
  say "stopped"
  dev_check "$before" stop
}

remove() {
  local before mounts
  [ -e "$ROOT" ] || { say "nothing to remove"; return 0; }
  [ -f "$MARKER" ] || die "$ROOT has no marker file; not deleting it"
  before="$(dev_services)"
  stop >/dev/null
  mounts="$(findmnt -rn -o TARGET)"
  if grep -q "^$ROOT" <<<"$mounts"; then die "something is still mounted under $ROOT; not deleting it"; fi
  if [ "${1:-}" = --keep-recordings ]; then
    find "$ROOT" -mindepth 1 -maxdepth 1 ! -name recordings ! -name .kamgre-testcopy -exec rm -rf --one-file-system {} +
    say "removed the copy; its recordings stay in $ROOT/recordings"
  else
    rm -rf --one-file-system "$ROOT"
    say "removed $ROOT (the caddy package stays installed)"
  fi
  dev_check "$before" remove
}

status() {
  if ! running; then
    if [ -f "$ROOT/disk.img" ]; then say "not running (built, in $ROOT)"
    elif [ -f "$MARKER" ]; then say "not running (only recordings, in $ROOT)"
    else say "not running (not built)"; fi
    return 0
  fi
  say "running: http://localhost:$PORT$(recording && echo ' (RECORD mode: the recorder is a way out)')"
  say "limits: cpu.max $(cat "$CG/cpu.max"), cpus $(cat "$CG/cpuset.cpus"), memory $(numfmt --to=iec "$(cat "$CG/memory.current")") of $(numfmt --to=iec "$(cat "$CG/memory.max")")"
  inside systemctl status
}

check() {
  local gateway run_id addresses failed=0
  running || die "start it first"
  recording && die "it is running in record mode, with a way out; stop it and start it first"
  # What must not be reachable is looked up outside, where it is reachable.
  gateway="$(ip route show default | awk '{print $3; exit}')"
  addresses="$( (getent ahostsv4 api.kamgre.si www.kamgre.si otp1.ojpp-gateway.derp.si || true) | awk '{print $1}' | sort -u | tr '\n' ' ')"
  run_id="$(redis-cli -p 6379 info server 2>/dev/null | tr -d '\r' | awk -F: '/^run_id/{print $2}')"
  # A real Windows program, to show that the copy cannot start one.
  cp /mnt/c/Windows/System32/whoami.exe "$ROOT/run/whoami.exe" 2>/dev/null && chmod 0755 "$ROOT/run/whoami.exe" || true
  say "==> from inside the copy: nothing real is reachable"
  inside env ROOT="$ROOT" GATEWAY="$gateway" ADDRESSES="$addresses" DEV_REDIS_RUN_ID="$run_id" \
    /opt/prestop/venv/bin/python /opt/testcopy/isolation.py || failed=1
  say "==> through http://localhost:$PORT: the server still answers"
  python3 "$ROOT/tool/exercise.py" "http://127.0.0.1:$PORT" || failed=1
  say "==> what the replay was asked"
  inside python3 /opt/testcopy/replay.py report /var/log/testcopy/replay/replay.log
  say "development services now: $(dev_services | tr '\n' ' ')"
  [ "$failed" = 0 ] && say "check passed" || die "check FAILED"
}

logs() {  # logs [name]: the last lines of each service's log, or all of one
  local show='cd /var/log/testcopy; if [ -n "$1" ]; then cat "$1".log 2>/dev/null || cat "$1"; else tail -n 8 ./*.log replay/*.log postgresql/*.log; fi'
  [ -f "$ROOT/log.img" ] || die "no test copy"
  if running; then inside bash -c "$show" logs "${1:-}"; return; fi
  # Stopped: mounted read-only in a throwaway mount namespace.
  unshare --mount --propagation private bash -c 'mount -t tmpfs tmpfs /var/log && mkdir /var/log/testcopy &&
    mount -o loop,ro,noload "$2" /var/log/testcopy && bash -c "$3" logs "$1"' logs "${1:-}" "$ROOT/log.img" "$show"
}

record() {
  running && die "stop the copy first: recording starts it with a way out through the recorder"
  if [ "${1:-}" = --fresh ] && [ -f "$MARKER" ]; then
    find "$ROOT/recordings" -mindepth 1 -delete
  fi
  trap 'stop >/dev/null || true' EXIT   # interrupted or not, the copy never stays up with a way out
  start record
  say "==> one call of each kind"
  python3 "$ROOT/tool/exercise.py" "http://127.0.0.1:$PORT" || true
  say "==> waiting for the collector and the background reads (3 minutes)"
  sleep 180
  python3 "$ROOT/tool/exercise.py" "http://127.0.0.1:$PORT" || true
  stop
  trap - EXIT
  say "recorded: $(find "$ROOT/recordings" -name '*.json' | wc -l) answers in $ROOT/recordings; \`start\` replays them"
}

case "${1:-}" in
  start) start replay ;;
  stop) stop ;;
  remove) remove "${2:-}" ;;
  status) status ;;
  check) check ;;
  record) record "${2:-}" ;;
  exec) shift; inside "$@" ;;
  logs) logs "${2:-}" ;;
  *) sed -n '2,14p' "${BASH_SOURCE[0]}" ;;
esac
