#!/usr/bin/env bash
# Applies a deploy on the server after push.sh has copied the code. Needs root.
# First run bootstraps the machine; later runs install only what changed.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "update.sh needs root (sudo)" >&2; exit 1; }

DEPLOY=/opt/prestop/deploy
APP=/opt/prestop/app
VENV=/opt/prestop/venv
STATE=/var/lib/prestop
step() { printf '\n==> %s\n' "$*"; }

# Values sent by push.sh (domain, tunnel token) for the first deploy; never echoed.
if [ -f /etc/prestop/deploy.vars ]; then
  set -a; . /etc/prestop/deploy.vars; set +a
  rm -f /etc/prestop/deploy.vars
fi

chmod 0755 "$DEPLOY"/server/*.sh
if [ ! -f /etc/prestop/.bootstrapped ]; then
  bash "$DEPLOY/server/bootstrap.sh"
fi

# Tunnel token for systemd/cloudflared.service: root-only file, refreshed on every deploy.
if [ -n "${CLOUDFLARE_TUNNEL_TOKEN:-}" ]; then
  install -d -m 0700 /etc/cloudflared
  (umask 077; printf '%s
' "$CLOUDFLARE_TUNNEL_TOKEN" > /etc/cloudflared/token)
fi
unset CLOUDFLARE_TUNNEL_TOKEN

# Servers bootstrapped before the egress guard existed.
command -v vnstat >/dev/null || DEBIAN_FRONTEND=noninteractive apt-get install -yq vnstat
# OCR for SŽ timetable PDFs with a screenshot pasted over the table (prestop-szpdf.timer); free software on this VM.
command -v tesseract >/dev/null || DEBIAN_FRONTEND=noninteractive apt-get install -yq tesseract-ocr
install -d -o prestop -g prestop -m 0750 "$STATE/sz-timetables"

step "Config files"
# The utilization floor kept a free-only account from being reclaimed as idle. The account is Pay As You Go
# since 2026-10-15, where idle reclamation does not apply, so it is gone (it cost about 0.2 of a core).
if [ -f /etc/systemd/system/prestop-floor.service ]; then
  systemctl disable -q --now prestop-floor || true
  rm -f /etc/systemd/system/prestop-floor.service
fi
install -m 0644 "$DEPLOY"/systemd/*.service "$DEPLOY"/systemd/*.timer /etc/systemd/system/
# The server's Caddy (Ubuntu's, older than the newest) is asked first: a file it refuses would leave it unable to start.
if caddy validate --adapter caddyfile --config "$DEPLOY/caddy/Caddyfile" >/dev/null 2>&1; then
  install -m 0644 "$DEPLOY/caddy/Caddyfile" /etc/caddy/Caddyfile
else
  echo "THE NEW CADDYFILE IS REFUSED by Caddy $(caddy version): the old one stays. See: caddy validate --adapter caddyfile --config $DEPLOY/caddy/Caddyfile" >&2
fi
# Caddy and the tunnel stay off while the egress guard has tripped this month, even after a reboot.
for unit in caddy cloudflared; do
  install -D -m 0644 "$DEPLOY/systemd/egress-hold.conf" "/etc/systemd/system/$unit.service.d/prestop-egress-hold.conf"
done
# A proxy that crashes comes back by itself (the package's unit does not say so).
install -D -m 0644 "$DEPLOY/systemd/caddy-restart.conf" /etc/systemd/system/caddy.service.d/prestop-restart.conf
if ! cmp -s "$DEPLOY/postgres/prestop.conf" /etc/postgresql/18/main/conf.d/prestop.conf; then
  install -m 0644 "$DEPLOY/postgres/prestop.conf" /etc/postgresql/18/main/conf.d/prestop.conf
  systemctl restart postgresql
fi
ln -sf "$DEPLOY/server/manage.sh" /usr/local/bin/prestop-manage
ln -sf "$DEPLOY/server/status.sh" /usr/local/bin/prestop-status
ln -sf "$DEPLOY/server/top.sh" /usr/local/bin/prestop-top
ln -sf "$DEPLOY/server/restore.sh" /usr/local/bin/prestop-restore
systemctl daemon-reload

step "Python dependencies"
lock_hash="$(sha256sum "$APP/Pipfile.lock" | cut -d' ' -f1)"
if [ "$(cat "$STATE/.pipfile-lock" 2>/dev/null)" != "$lock_hash" ]; then
  (cd "$APP" && PIPENV_VERBOSITY=-1 "$VENV/bin/pipenv" requirements > "$STATE/requirements.txt")
  "$VENV/bin/pip" install -q -r "$STATE/requirements.txt"
  echo "$lock_hash" > "$STATE/.pipfile-lock"
else
  echo "Pipfile.lock unchanged"
fi
# Prestop's own additions (Web Push), with the upstream lock as constraints so nothing upstream moves.
extra_hash="$(cat "$APP/requirements-prestop.txt" "$STATE/requirements.txt" | sha256sum | cut -d' ' -f1)"
if [ "$(cat "$STATE/.requirements-prestop" 2>/dev/null)" != "$extra_hash" ]; then
  # pip rejects options (-i ...) and extras (zeep[async]) in constraint files: keep only name==version.
  sed -E '/^-/d; s/^([A-Za-z0-9._-]+)\[[^]]*\]/\1/' "$STATE/requirements.txt" > "$STATE/constraints.txt"
  "$VENV/bin/pip" install -q -r "$APP/requirements-prestop.txt" -c "$STATE/constraints.txt"
  echo "$extra_hash" > "$STATE/.requirements-prestop"
fi

step "Push notification keys"
# Generated on the server the first time; the private key never leaves /etc/prestop/prestop.env.
if ! grep -q '^PRESTOP_VAPID_PRIVATE_KEY=.' /etc/prestop/prestop.env; then
  sed -i '/^PRESTOP_VAPID_\(PUBLIC\|PRIVATE\)_KEY=/d' /etc/prestop/prestop.env
  prestop-manage vapid_keys >> /etc/prestop/prestop.env
  echo "Generated a VAPID key pair in /etc/prestop/prestop.env"
else
  echo "VAPID keys present"
fi

step "Settings"
# Insane mode is on in production since 2026-10-12. Turned on once here; switch it off again with
# PRESTOP_INSANE_MODE=false in /etc/prestop/prestop.env (later deploys leave it as it is).
if [ ! -f "$STATE/.insane-mode-on" ]; then
  if grep -q '^PRESTOP_INSANE_MODE=' /etc/prestop/prestop.env; then
    sed -i 's/^PRESTOP_INSANE_MODE=.*/PRESTOP_INSANE_MODE=true/' /etc/prestop/prestop.env
  else
    echo 'PRESTOP_INSANE_MODE=true' >> /etc/prestop/prestop.env
  fi
  touch "$STATE/.insane-mode-on"
  echo "Insane mode on"
fi
# 2026.1.8-b: 300 requests a minute per visitor was too tight for a household or school behind one IP address.
# Only the old default is replaced; a value set by hand stays.
sed -i 's/^PRESTOP_TRAFFIC_PER_MINUTE=300$/PRESTOP_TRAFFIC_PER_MINUTE=1200/' /etc/prestop/prestop.env

step "SŽ website reader"
# Off unless PRESTOP_SZSITE=on in prestop.env; runs before "Services" so the API restarts with its URLs (README: SŽ reader).
bash "$DEPLOY/server/szsite.sh" || echo "SŽ reader step failed; the API keeps derp-si and zamudil.si (journalctl -u prestop-szsite)"

step "Statistics copy"
# Reliability and typical travel times are months of observed delays: a copy before anything touches
# the database, and a check after (missing rows are put back and the deploy stops). keep-stats.sh
bash "$DEPLOY/server/keep-stats.sh" save

step "Database migrations and static files"
prestop-manage migrate --noinput
prestop-manage collectstatic --noinput -v 0

if [ ! -f "$STATE/.gtfs-imported" ]; then
  step "First GTFS import (a few minutes)"
  prestop-manage import_gtfs
  touch "$STATE/.gtfs-imported"
fi

step "Statistics check"
bash "$DEPLOY/server/keep-stats.sh" check

step "Services"
systemctl enable -q prestop-web prestop-collector prestop-push prestop-ingest caddy redis-server postgresql
systemctl enable -q --now vnstat prestop-backup.timer prestop-watchdog.timer prestop-egress.timer prestop-szpdf.timer prestop-nightly.timer prestop-citytt-check.timer prestop-shapes.timer prestop-search.timer
# changed <name> <unit> [files]: true when the unit or the files differ from the last deploy (or the unit is down).
changed() {
  local f="$STATE/.deploy-sum-$1" s; s=$({ systemctl cat "$2"; cat "${@:3}"; } 2>/dev/null | sha256sum)
  [ "$(cat "$f" 2>/dev/null)" != "$s" ] || ! systemctl is-active -q "$2" || return 1
  echo "$s" >"$f"
}
# Public traffic keeps flowing during a deploy: gunicorn swaps its workers on HUP (new code, no dropped requests),
# Caddy reloads its config in place, and the tunnel only restarts when its token or unit changed. A restart is
# still used when the unit or prestop.env changed, since systemd hands those over only at start.
if changed web prestop-web /etc/prestop/prestop.env; then systemctl restart prestop-web
else systemctl kill -s HUP --kill-whom=main prestop-web; fi
systemctl restart prestop-collector prestop-push prestop-ingest
# Keep public traffic off while the egress guard has tripped this month.
[ -f "$STATE/egress-tripped" ] || systemctl reload-or-restart caddy
if [ -s /etc/cloudflared/token ]; then
  systemctl enable -q cloudflared
  # A tunnel problem (wrong token, deleted tunnel) must not stop the rest of the deploy.
  [ -f "$STATE/egress-tripped" ] || ! changed tunnel cloudflared /etc/cloudflared/token || systemctl restart cloudflared ||
    echo "Tunnel did not connect: journalctl -u cloudflared -n 20 (\"Tunnel not found\" = token of a deleted tunnel)"
else
  echo "No tunnel token yet: set CLOUDFLARE_TUNNEL_TOKEN in config.local and deploy again."
fi
# Refresh the traffic stage (busy/stopped) for the API and Caddy right away.
systemctl start prestop-egress.service || true
# Read the SŽ timetables now rather than at the next timer run: a new parser version re-reads every cached PDF.
systemctl start --no-block prestop-szpdf.service || true
# The city timetable check (/health cityTimetables) once now, so a new deploy shows the state right away.
systemctl start --no-block prestop-citytt-check.service || true
# Our own addresses and institutions: built here when missing, of an older form or with other institutions, in the
# background. A failure leaves the old index, or none; search then answers as without it (/health searchIndex).
systemctl start --no-block prestop-search.service || true

step "Health check"
for i in $(seq 30); do
  if body="$(curl -fsS --max-time 5 http://127.0.0.1:8066/api/v1/health 2>/dev/null)"; then
    echo "API: $body" | cut -c1-300
    curl -fsS --max-time 5 -o /dev/null http://127.0.0.1/api/v1/health && echo "Caddy: serving the API" || echo "Caddy: NOT serving the API (journalctl -u caddy)"
    systemctl is-active -q cloudflared && echo "Tunnel: running" || echo "Tunnel: not running yet (see README: Cloudflare Tunnel)"
    exit 0
  fi
  sleep 2
done
echo "API did not become healthy; recent log:" >&2
journalctl -u prestop-web -n 40 --no-pager >&2
exit 1
