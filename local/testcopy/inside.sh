#!/usr/bin/env bash
# The first process of the test copy, started by ../testcopy.sh in new network, mount, pid, ipc and uts namespaces.
# Hides everything real, puts the copy's folders where the server has them, then runs the supervisor.
set -euo pipefail

# Refuse to mount anything outside a copy's own namespaces: these mounts would cover WSL's folders.
[ -f "${ROOT:?}/.kamgre-testcopy" ] || { echo "no test copy at $ROOT" >&2; exit 1; }
[ "$(readlink /proc/self/ns/net)" != "${HOST_NET:?}" ] || { echo "refusing: still in WSL's network" >&2; exit 1; }
[ "$(readlink /proc/self/ns/mnt)" != "${HOST_MNT:?}" ] || { echo "refusing: still in WSL's mounts" >&2; exit 1; }
trap 'touch "$ROOT/run/failed"' ERR
cd /   # not on a Windows drive: it is about to go

# What is mounted under /mnt and /run is taken out, not only covered: the Windows drives, and the sockets through which
# a Windows program (with the whole network) is started. Only in this mount namespace, which must be private.
[ "$(findmnt -n -o PROPAGATION /)" = private ] || { echo "refusing: mounts are shared with WSL" >&2; exit 1; }
for dir in /mnt /run; do
  while mounted="$(findmnt -rn -o TARGET | awk -v d="$dir" '$1 == d || index($1, d "/") == 1 { t = $1 } END { print t }')" &&
    [ -n "$mounted" ]; do
    umount -l "$mounted"
  done
done

# Only loopback exists here; nothing leaves this network.
ip link set lo up
sysctl -qw net.ipv4.ip_unprivileged_port_start=0   # Caddy listens on :80 as on the server (this network only)
hostname kamgre-testcopy

# Sockets, data and drives of the real WSL: the development database and its socket, Windows drives, Windows
# interop, home folders, other services' state.
for dir in /run /tmp /var/tmp /dev/shm /mnt /home /root /opt /media /var/lib /var/log /var/backups /var/spool; do
  [ -d "$dir" ] && mount -t tmpfs tmpfs "$dir"
done
chmod 1777 /tmp /var/tmp /dev/shm

# /etc: a private writable layer, so users and configs of the copy exist only here.
mkdir -p /run/testcopy/etc-upper /run/testcopy/etc-work /run/testcopy/bin /run/testcopy/disk
mount -t overlay overlay -o lowerdir=/etc,upperdir=/run/testcopy/etc-upper,workdir=/run/testcopy/etc-work /etc
# The rest of WSL's own filesystem (/usr, /srv, ...) is read-only from here: even root in the copy changes nothing of
# WSL. `bind` limits the remount to this mount namespace; only the copy's own folder stays writable.
mount --bind "$ROOT" "$ROOT"
mount -o remount,bind,ro /

groupadd -g 6199 prestop
useradd -u 6199 -g 6199 -M -d /var/lib/prestop -s /usr/sbin/nologin prestop

# The recorder's socket is there only while recording.
[ "$MODE" = record ] || mount -t tmpfs tmpfs "$ROOT/record"

# Database, state and backups on one image of fixed size (a full disk stays inside it).
mount -o loop,noatime "$ROOT/disk.img" /run/testcopy/disk
disk=/run/testcopy/disk
mkdir -p /var/log/testcopy
mount -o loop,noatime "$ROOT/log.img" /var/log/testcopy
mkdir -p /var/log/testcopy/postgresql /var/log/testcopy/replay
mkdir -p $disk/postgresql $disk/prestop $disk/backups \
  /var/lib/postgresql /var/lib/prestop /var/backups/prestop /var/lib/redis /var/lib/caddy /var/log/postgresql \
  /run/postgresql /opt/prestop/app /opt/prestop/deploy /opt/prestop/venv /opt/testcopy
mount --bind $disk/postgresql /var/lib/postgresql
mount --bind $disk/prestop /var/lib/prestop
mount --bind $disk/backups /var/backups/prestop
for pair in app:/opt/prestop/app deploy:/opt/prestop/deploy tool:/opt/testcopy; do
  mount --bind "$ROOT/${pair%%:*}" "${pair#*:}"
  mount -o remount,bind,ro "${pair#*:}"   # as on the server, the code is not writable
done
mount --bind "$ROOT/venv" /opt/prestop/venv
mkdir -p /etc/prestop /etc/postgresql
mount --bind "$ROOT/etc/prestop" /etc/prestop
mount --bind "$ROOT/etc/postgresql" /etc/postgresql
mount --bind /var/log/testcopy/postgresql /var/log/postgresql

install -d -o postgres -g postgres -m 0755 /var/lib/postgresql /var/log/postgresql
install -d -o postgres -g postgres -m 2775 /run/postgresql
install -d -o redis -g redis -m 0750 /var/lib/redis
install -d -o caddy -g caddy -m 0750 /var/lib/caddy
install -d -o prestop -g prestop -m 0755 /var/log/testcopy/replay
install -m 0755 /opt/testcopy/systemctl /run/testcopy/bin/systemctl

trap - ERR
# bash stays pid 1 and reaps whatever gets orphaned; the copy ends when the supervisor does.
env -i PATH="/run/testcopy/bin:$PATH" LANG=C.UTF-8 HOME=/root ROOT="$ROOT" MODE="$MODE" python3 /opt/testcopy/supervisor.py &
wait $! || { touch "$ROOT/run/failed"; exit 1; }
