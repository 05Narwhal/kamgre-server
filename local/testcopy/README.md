# A test copy of the server, in WSL

The server's services, run from the server's own files, cut off from everything real. For anything that could lose
server data, and for load, overload, attack and restore tests (`.claude/CLAUDE.md`).

```sh
wsl -d kali-linux -u root -- bash backend/local/testcopy.sh start    # build if needed, start: http://localhost:8180
wsl -d kali-linux -u root -- bash backend/local/testcopy.sh stop     # stop; the data stays
wsl -d kali-linux -u root -- bash backend/local/testcopy.sh remove   # stop and delete /srv/kamgre-testcopy (--keep-recordings)
wsl -d kali-linux -u root -- bash backend/local/testcopy.sh check    # prove the isolation, call every kind of endpoint
wsl -d kali-linux -u root -- bash backend/local/testcopy.sh record   # record the outside answers (needs the network; --fresh)
wsl -d kali-linux -u root -- bash backend/local/testcopy.sh status
wsl -d kali-linux -u root -- bash backend/local/testcopy.sh exec systemctl restart prestop-web
wsl -d kali-linux -u root -- bash backend/local/testcopy.sh logs prestop-web   # without a name: the end of each log
```

Needs: the development database (`ojpp.sh up`) for the first build only, the venv of `ojpp.sh`, and Caddy
(`apt-get install caddy`, for its user; the copy
runs the server's own version, which the first start downloads). The first start takes a few minutes. Every start copies this checkout's code again.
`start` refuses when filling the copy's images could leave less than 20 GB free on WSL's disk or on the Windows drive
under it. The database, `/var/lib/prestop` and the backups share one image (`TESTCOPY_DISK_GB`, 24 by default, used
when the image is made: for a small one, `remove --keep-recordings`, then start with it set); the logs have their own.

## What runs

| On the server | In the copy |
| --- | --- |
| `prestop-web`, `-collector`, `-push`, `-ingest` | the same unit files: `ExecStart`, user, environment file, `Restart`, `RestartSec` |
| `prestop-watchdog.timer` | the same script, every 2 min from the fifth minute |
| the other timers (backup, szpdf, night, shapes, city check) | only when asked: `exec systemctl start prestop-backup`. Stopping and starting a `.timer` is remembered, nothing fires it |
| PostgreSQL 18 with `postgres/prestop.conf` | its own cluster 18/main on :5432, made and tuned as `bootstrap.sh` does |
| Redis | its own, with `bootstrap.sh`'s lines |
| What restarts by itself | the units' `Restart=`; Caddy by the drop-ins `update.sh` installs (restart, egress hold); Redis as its package's unit does; PostgreSQL not (the watchdog starts it) |
| Caddy with `caddy/Caddyfile`, on :80 | the same file, unchanged; reached at `localhost:8180` |
| 2 OCPU, 12 GB, 2 GB swap | a cgroup: 2 CPUs (the last two cores), 12 GB, 2 GB swap |

`systemctl` inside the copy is answered by `supervisor.py`, so `server/*.sh` can use it.

## Cut off

- Its own network with loopback only: no interface, route or name server leads out. WSL's own network, firewall and
  routes are not touched.
- Its own mounts: `/mnt` (Windows drives), `/home`, `/root`, `/run` (the development database's socket, Windows
  interop), `/var/lib`, `/var/log`, `/etc/postgresql` are empty or its own. The development cluster's files are not there.
  The rest of WSL's filesystem is read-only from inside, also to root. Windows drives and interop sockets are unmounted
  in the copy; folders of WSL's own disk (`/home`, `/var/lib`) are covered, which root in the copy could undo, to read.
- Its own processes, and users that no lane uses (`prestop` is uid 6199). Services have no capabilities.
- The one way in is a Unix socket, bridged to `127.0.0.1:8180`. Port 8181 is deliberately not offered: it would go past
  Caddy's limits.
- Not covered: the kernel is WSL's (shared), and network namespaces do not cover `AF_VSOCK`, which nothing here uses.

`check` shows each of these from inside, and that the development Postgres and Redis kept their pid and start time
(`start`, `stop` and `remove` print that too).

## Outside sources

The copy's settings (`prestop_testcopy.py`: production's, plus one hook) send every request that would leave the
machine to `replay.py`, with the address it was meant for. It answers from `recordings/`:

- **exact**: the same request (dates left out of the comparison); **fallback**: the same endpoint and query shape with
  other parameters, so a board may show another stop's departures (a trip asked for by id answers under that id);
  **missing**: 504, logged; **refused**: 403.
- Times in an answer move to the day asked about, live feeds to this moment.
- An answer takes as long as the source took when it was recorded, so slow sources hold the server's threads.
- `record` is the only time anything is fetched: a separate process outside the copy asks the listed hosts, one request
  a second, at most 12 per address path and query shape (addresses with ids in their path each count apart), GET only
  (POST for the OTP search and Valhalla). `kamgre.si` and SŽ's site are never asked. It adds what is missing; `--fresh`
  starts over. Recordings stay in the copy and are not committed; `remove` deletes them.

## What differs from the server

| What | Server | Copy |
| --- | --- | --- |
| Processor | ARM (Ampere A1), 2 OCPU | x86-64, 2 cores of the PC |
| Ubuntu / Python | 24.04, 3.12.3 | Kali, 3.12.7 |
| Redis | Ubuntu 24.04's (7.0) | 8.0 |
| Caddy | Ubuntu 24.04's (2.6.2, arm64) | the same package, amd64 |
| PostgreSQL, Python packages | 18, `Pipfile.lock` | 18.6, the same versions |
| systemd | per unit `Nice`, `IOSchedulingClass`, `CPUQuota`, `MemoryMax`, `ProtectSystem`, `PrivateTmp` | none of these; only the whole copy is limited |
| Settings module | `prestop_production` | `prestop_testcopy` (the same, plus the replay hook) |
| `prestop.env` | real | from the same template: new secret key, its own Web Push keys, domain `kamgre.test` |
| Data | live | a copy of the development database without accounts, sessions, push subscriptions and votes; 25 invented push rows at `push.invalid` |
| Not there | cloudflared, fail2ban, SŽ reader (Docker), unattended upgrades; the egress guard's timer (no interface to count: `safety.py egress` runs the script against an invented one) | |

Nothing learned or recorded by the copy may be copied back: replayed vehicles make false history.

## For load and overload tests

The traffic guard counts a visitor by `CF-Connecting-IP`; a request without it is never limited (as on the server,
where only the tunnel reaches Caddy). Send varied values. Run flood and slow-client tests inside the copy against
`127.0.0.1:80` (`exec`), because the bridge buffers.

`load.py` sends a mix like real use (the weights in it are an assumption), each visitor with its own address, and
prints statuses, times and what the services hold. It has no address option and refuses to run anywhere but in a copy
with no way out:

```sh
wsl -d kali-linux -u root -- bash backend/local/testcopy.sh exec python3 /opt/testcopy/load.py --visitors 200 --threads 20 --seconds 60
```

The load is made inside the copy, on the same two cores as the server, so times are worse than the server's would be.

## Safety cases

`safety.py <case>` damages the copy on purpose and prints ok or FAIL:

```sh
wsl -d kali-linux -u root -- bash backend/local/testcopy.sh exec python3 /opt/testcopy/safety.py backup restore
```

| Case | Does |
| --- | --- |
| `traffic` (`--wait`: 15 min more) | the guard's limits, the busy answer, the egress flags, return to normal |
| `overload` | 400 requests at once for 90 s; health, memory, connections |
| `abuse` | slow and half-sent requests, idle connections, huge and broken bodies |
| `kill` | each service, a web worker and PostgreSQL killed |
| `dbstop` | PostgreSQL stopped for 3 minutes under the collector |
| `disk` | the data disk filled, then freed |
| `backup` | `backup.sh`, restored into an empty cluster and compared table by table |
| `restore` | `restore.sh`: cancelled, broken dump, Ctrl+C, success, no database at all |
| `egress` | `egress-guard.sh` with invented counters: busy, stop, reboot, next month, full disk |
| `gateway` | every outside source gone under a running server |

