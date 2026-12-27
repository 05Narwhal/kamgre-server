#!/usr/bin/env bash
# Read-only checks on the Oracle server, by name: the lanes' runner job `ssh-check` (scripts/lanes/jobs.psd1) runs
# these instead of Julian typing them into `yarn server:ssh`. Nothing here changes the server; lasting changes still
# go through the deploy bundle (server/, systemd/, push.ps1). Arguments are checked against fixed lists, never passed
# through as shell text.
#
#   bash backend/deploy/oracle/ssh-check.sh status              # prestop-status
#   bash backend/deploy/oracle/ssh-check.sh sz                  # the SŽ reader's /status (and its solver's)
#   bash backend/deploy/oracle/ssh-check.sh health              # the API's /health from the server itself
#   bash backend/deploy/oracle/ssh-check.sh journal <unit> [n]  # last n (<=300, default 60) journal lines of a prestop unit
#   bash backend/deploy/oracle/ssh-check.sh services            # CPU time, memory, start time per service
#   bash backend/deploy/oracle/ssh-check.sh tables              # the 15 biggest tables
#   bash backend/deploy/oracle/ssh-check.sh disk                # disk use
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG="$HERE/config.local"
[ -f "$CONFIG" ] || { echo "Copy config.local.example to config.local and fill it in." >&2; exit 1; }
# shellcheck source=/dev/null
. <(tr -d '\r' < "$CONFIG")
: "${SSH_TARGET:?set SSH_TARGET in config.local}"

UNITS="prestop-web prestop-collector prestop-push prestop-ingest prestop-szsite prestop-szsite-solver prestop-nightly prestop-shapes prestop-szpdf prestop-citytt-check prestop-search prestop-egress prestop-backup postgresql caddy cloudflared redis-server"
check="${1:-}"; shift || true
case "$check" in
  status)   remote='sudo prestop-status' ;;
  sz)       remote='curl -s -m 20 127.0.0.1:8095/status; echo; curl -s -m 10 -o /dev/null -w "solver http %{http_code}\n" 127.0.0.1:8191/ || true' ;;
  health)   remote='curl -s -m 20 127.0.0.1:8066/api/v1/health; echo' ;;
  journal)
    unit="${1:-}"; n="${2:-60}"
    [[ " $UNITS " == *" $unit "* ]] || { echo "journal: unit must be one of: $UNITS" >&2; exit 2; }
    [[ "$n" =~ ^[0-9]{1,3}$ ]] && [ "$n" -le 300 ] || { echo "journal: line count must be 1-300" >&2; exit 2; }
    remote="sudo journalctl -u $unit -n $n --no-pager" ;;
  services)
    remote="for u in $UNITS; do printf '%-26s %s\n' \"\$u\" \"\$(systemctl show \"\$u\" -p ActiveState -p CPUUsageNSec -p MemoryCurrent -p ActiveEnterTimestamp --value 2>/dev/null | tr '\n' ' ')\"; done" ;;
  tables)
    remote="sudo -u postgres psql -d prestop -At -c \"SELECT relname, pg_size_pretty(pg_total_relation_size(relid)), n_live_tup FROM pg_stat_user_tables ORDER BY pg_total_relation_size(relid) DESC LIMIT 15\"" ;;
  disk)     remote='df -h / ; sudo du -sh /var/lib/postgresql /var/log/journal 2>/dev/null || true' ;;
  *) echo "usage: ssh-check.sh status|sz|health|journal <unit> [n]|services|tables|disk" >&2; exit 2 ;;
esac

ssh_opts=(-o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=20)
if [ -n "${SSH_KEY:-}" ]; then
  key="${SSH_KEY/#\~/$HOME}"
  [ -f "$key" ] || { echo "SSH key not found: $SSH_KEY" >&2; exit 1; }
  ssh_opts+=(-i "$key")
fi
exec ssh "${ssh_opts[@]}" "$SSH_TARGET" "$remote"
