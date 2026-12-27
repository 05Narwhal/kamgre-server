#!/usr/bin/env python3
"""Do the server's safety systems hold? Each case is run on the test copy and prints what happened (ok / FAIL).

    wsl -d kali-linux -u root -- bash backend/local/testcopy.sh exec python3 /opt/testcopy/safety.py <case> [...]

Cases: traffic (--wait: also the 15 minutes until the crowd is forgotten), overload, abuse, kill, dbstop, disk,
backup, restore, egress, gateway. They damage the copy on purpose; it runs nowhere else (load.py's guard)."""
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path

import load

DEPLOY = Path('/opt/prestop/deploy/server')
BACKUPS = Path('/var/backups/prestop')
STATE = Path('/var/lib/prestop')
TRAFFIC = STATE / 'traffic'
SERVICES = ('prestop-web', 'prestop-collector', 'prestop-push', 'prestop-ingest')
FAILED = []


def check(ok, what: str, detail=''):
    print(f'  {"ok  " if ok else "FAIL"} {what}{f": {detail}" if detail != "" else ""}', flush=True)
    if not ok:
        FAILED.append(what)
    return ok


def note(*parts):
    print('       ', *parts, flush=True)


def sh(*command, input: str = None, env: dict = None, timeout: float = 1800) -> tuple:
    done = subprocess.run([str(c) for c in command], input=input, capture_output=True, text=True, cwd='/', timeout=timeout,
                          env={**os.environ, **(env or {})})
    return done.returncode, (done.stdout + done.stderr).strip()


def systemctl(*args) -> tuple:
    return sh('systemctl', *args)


def active(unit: str) -> bool:
    return systemctl('is-active', '-q', unit)[0] == 0


def pg(sql: str, db: str = 'prestop', port: int = 5432, check_status: bool = True) -> str:
    code, out = sh('runuser', '-u', 'postgres', '--', 'psql', '-X', '-qtA', '-v', 'ON_ERROR_STOP=1', '-p', port, '-d', db, '-c', sql,
                   env={'PGOPTIONS': '-c timezone=UTC'})
    if code and check_status:
        raise RuntimeError(f'psql: {out}')
    return out if not code else ''


def databases() -> list:
    return pg("SELECT datname FROM pg_database WHERE datname LIKE 'prestop%' ORDER BY 1", 'postgres').split()


def delays() -> int:
    return int(pg('SELECT count(*) FROM prestop_statistics_tripdelay'))


def get(path: str = '/api/v1/health', ip: str = '', timeout: float = 30, **visitor) -> tuple:
    """One request as the server itself (no CF-Connecting-IP), or as a visitor."""
    client = load.Visitor(ip, **visitor)
    try:
        return client.request('GET', path, timeout=timeout)
    finally:
        client.close()


def wait_for(test, seconds: float, step: float = 1.0) -> float:
    """Seconds until `test()` is true, or -1."""
    started = time.monotonic()
    while time.monotonic() - started < seconds:
        try:
            if test():
                return time.monotonic() - started
        except (RuntimeError, OSError):
            pass
        time.sleep(step)
    return -1


def healthy() -> bool:
    return get(timeout=15)[0] == 200


def error_of(data: bytes) -> dict:
    try:
        return json.loads(data)['error']
    except (ValueError, KeyError, TypeError):
        return {}


def redis(*args) -> str:
    return sh('redis-cli', '-n', '1', *args)[1]


def forget_visitors():
    for key in redis('--scan', '--pattern', 'traffic:*').split():
        redis('del', key)


def clean_state():
    forget_visitors()
    for name in ('busy', 'stopped'):
        (TRAFFIC / name).unlink(missing_ok=True)
    time.sleep(6)  # a worker reuses its busy decision for 5 s


# ---------------------------------------------------------------- the traffic guard

def case_traffic(wait: bool = False):
    clean_state()
    origin = {'access-control-allow-origin': 'https://kamgre.test', 'access-control-allow-credentials': 'true'}

    def refused(answer, status, code, retry):
        got, headers, data, _ = answer
        cors = all(headers.get(k) == v for k, v in origin.items())
        return check(got == status and error_of(data).get('code') == code and headers.get('retry-after') == retry and cors
                     and headers.get('cache-control') == 'no-store',
                     f'refusal is {status} {code}, Retry-After {retry}, readable by the app (CORS), not cached',
                     f'got {got} {error_of(data).get("code")} Retry-After {headers.get("retry-after")} CORS {cors}')

    def hammer(visitor, path, count, method='GET', body=None):
        for number in range(count):
            answer = visitor.request(method, path, body)
            if answer[0] == 429:
                return number, answer
        return count, answer

    print('== one visitor, far too many requests')
    wait_for(lambda: time.time() % 60 < 3, 65, 0.5)  # the limit is per minute of the clock: start with one
    statuses, refusals, counting = [], [], threading.Lock()

    def flood():
        client = load.Visitor('10.2.0.1')
        while len(statuses) < 2000 and not refusals:
            # An address nothing answers: the guard counts it like any other, and it costs the server next to nothing,
            # so 1200 of them fit into one minute also on a slow copy.
            answer = client.request('GET', '/api/v1/nothing')
            with counting:
                statuses.append(answer[0])
                if answer[0] == 429:
                    refusals.append(answer)
        client.close()

    started = time.monotonic()
    workers = [threading.Thread(target=flood) for _ in range(32)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    served = len(statuses) - statuses.count(429)
    note(f'{len(statuses)} requests in {time.monotonic() - started:.0f} s')
    check(refusals and 1150 <= served <= 1200, 'refused after 1200 requests in a minute', f'{served} served')
    if refusals:
        refused(refusals[0], 429, 'RATE_LIMITED', '60')
    check(get('/api/v1/capabilities', '10.2.0.2')[0] == 200, 'another visitor is not affected')
    sl = load.Visitor('10.2.0.1', language='sl-SI')
    message = error_of(sl.request('GET', '/api/v1/capabilities')[2]).get('message', '')
    check(message.startswith('Preveč'), 'the refusal is in the visitor\'s language', message)
    fast = sl
    for path, limit, method in (('/api/v1/places?q=Celje', 240, 'GET'), ('/api/v1/journeys', 60, 'POST')):
        forget_visitors()
        sent, answer = hammer(load.Visitor('10.2.1.1'), path, limit + 100, method, {} if method == 'POST' else None)
        check(limit <= sent <= limit + 10 or (sent < limit + 100 and sent >= limit), f'{path}: {limit} a minute', f'refused after {sent}')

    print('== more visitors than the server takes (3000 in 15 minutes)')
    forget_visitors()
    regular = load.Visitor('10.3.0.1')
    status = regular.request('GET', '/api/v1/capabilities')[0]
    check(status == 200 and regular.cookie, 'a visitor from before gets the kg_admit cookie', status)

    def crowd(ips):
        client = load.Visitor('')
        for ip in ips:
            client.ip, client.cookie = ip, ''
            client.request('GET', '/api/v1/capabilities')
        client.close()

    def send_crowd(ips, threads=8):
        workers = [threading.Thread(target=crowd, args=(ips[i::threads],)) for i in range(threads)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()

    started = time.monotonic()
    send_crowd([load.address(100_000 + i) for i in range(3300)])
    note(f'3300 addresses in {time.monotonic() - started:.0f} s;', load.usage())
    time.sleep(6)
    refused(get('/api/v1/capabilities', '10.3.9.9'), 503, 'BUSY', '900')
    check(regular.request('GET', '/api/v1/capabilities')[0] == 200, 'the visitor from before still gets an answer')
    check(healthy(), 'the server\'s own health check is not refused')

    print('== one machine with many addresses of one IPv6 network')
    clean_state()
    send_crowd([f'2001:db8:1:2::{i:x}' for i in range(1, 3301)])
    time.sleep(6)
    status = get('/api/v1/capabilities', '10.3.9.9')[0]
    check(status == 200, 'does not lock everybody else out', f'a new visitor gets {status}')

    print('== too much sent in an hour, and the egress guard\'s two flags')
    clean_state()
    hour = int(time.time() // 3600)
    redis('set', f'traffic:bytes:{hour}', str(31_000_000_000))
    time.sleep(6)
    refused(get('/api/v1/capabilities', '10.4.0.1'), 503, 'BUSY', '900')
    redis('del', f'traffic:bytes:{hour}')
    time.sleep(6)
    check(get('/api/v1/capabilities', '10.4.0.1')[0] == 200, 'normal again by itself')
    TRAFFIC.mkdir(exist_ok=True)
    (TRAFFIC / 'busy').touch()
    time.sleep(6)
    refused(get('/api/v1/capabilities', '10.4.0.2'), 503, 'BUSY', '900')
    (TRAFFIC / 'stopped').touch()
    refused(regular.request('GET', '/api/v1/capabilities'), 503, 'PAUSED', '3600')
    clean_state()
    check(get('/api/v1/capabilities', '10.4.0.3')[0] == 200, 'normal again by itself once the flags are gone')

    if wait:
        print('== the crowd is forgotten after 15 minutes, with nobody doing anything')
        send_crowd([load.address(200_000 + i) for i in range(3300)])
        time.sleep(6)
        check(get('/api/v1/capabilities', '10.5.0.1')[0] == 503, 'busy')
        waited = wait_for(lambda: get('/api/v1/capabilities', '10.5.0.1')[0] == 200, 20 * 60, 30)
        check(waited >= 0, 'normal again by itself', f'after {waited / 60:.0f} min')
    regular.close()
    fast.close()


def case_overload():
    clean_state()
    found = load.discover()
    before = [get('/api/v1/capabilities', '10.6.0.1')[3] for _ in range(5)]
    note('before:', load.usage())
    result = load.Result()
    probes, stop = [], threading.Event()

    def probe():  # the watchdog's question, asked while the load runs: it gives up after 45 s
        while not stop.wait(3):
            status, _, _, seconds = get(timeout=60)
            probes.append((status, seconds))

    watching = threading.Thread(target=probe)
    watching.start()
    print('== 400 requests at once from 2000 visitors for 90 s')
    load.run(found, 2000, 400, 90, result=result)
    stop.set()
    watching.join()
    note(result.text().replace('\n', '\n        '))
    note('at the end of it:', load.usage())
    check(result.statuses[500] == 0, 'no request fails inside the server', result.statuses[500])
    check(all(status == 200 for status, _ in probes), 'the health check is answered all the time', sorted({s for s, _ in probes}))
    worst = max((seconds for _, seconds in probes), default=0)
    worst_few = sorted(seconds for _, seconds in probes)[-3:]
    check(worst < 45, 'within the watchdog\'s 45 s (else it restarts the API under load)', f'slowest {worst:.1f} s of {len(probes)}')
    note('the three slowest:', [f'{s:.1f}' for s in worst_few])
    late = result.statuses[0]
    total = sum(result.statuses.values())
    check(late <= total * 0.05, 'the server does not work on answers nobody waits for (no answer in 30 s)', f'{late} of {total}')
    time.sleep(30)
    after = [get('/api/v1/capabilities', '10.6.0.2')[3] for _ in range(5)]
    check(max(after) < max(before) * 5 + 1, 'quick again by itself 30 s later', f'{max(before):.2f} s before, {max(after):.2f} s after')
    note('30 s later:', load.usage())
    check(all(active(unit) for unit in (*SERVICES, 'caddy', 'postgresql', 'redis-server')), 'every service still runs')
    note(systemctl('status')[1].replace('\n', '\n        '))


# ---------------------------------------------------------------- one bad client

def raw(payload: bytes, timeout: float = 30) -> int:
    """Sends bytes to the proxy and returns the answer's status (0: closed or no answer)."""
    with socket.create_connection((load.HOST, load.PORT), 5) as conn:
        conn.settimeout(timeout)
        try:
            conn.sendall(payload)
        except OSError:
            pass  # refused while still being sent: the answer is there to read
        try:
            head = conn.recv(200)
        except OSError:
            return 0
    return int(head.split()[1]) if head.startswith(b'HTTP/') else 0


def post(body: bytes, extra: str = '', path: str = '/api/v1/journeys', ip: str = '10.7.0.1', length: int = None) -> bytes:
    return (f'POST {path} HTTP/1.1\r\nHost: {load.NAME}\r\nCF-Connecting-IP: {ip}\r\nContent-Type: application/json\r\n'
            f'{extra}Content-Length: {len(body) if length is None else length}\r\nConnection: close\r\n\r\n').encode() + body


def still_answers(what: str):
    status, _, _, seconds = get('/api/v1/capabilities', '10.7.9.9', timeout=40)
    # A worker that has not loaded the rental list for some minutes waits some 6 s for its source. One whose threads are
    # all held would wait for Caddy's read timeouts (20 s) or for ever.
    check(status == 200 and seconds < 12, f'others are served while {what}', f'{status} after {seconds:.1f} s')


def held(payload, count: int) -> list:
    sockets = []
    for number in range(count):
        conn = socket.create_connection((load.HOST, load.PORT), 5)
        try:
            conn.sendall(payload(number))
        except OSError:
            pass
        sockets.append(conn)
    return sockets


def open_now(sockets: list) -> int:
    """How many of the connections the server still holds open."""
    count = 0
    for conn in sockets:
        conn.settimeout(0)
        try:
            while conn.recv(65536):  # an answer may be waiting; the end of the connection is what counts
                pass
        except BlockingIOError:
            count += 1
        except OSError:
            pass
    return count


def planned() -> int:
    """How many journey requests have reached the API."""
    path = Path('/var/log/testcopy/prestop-web.log')
    return path.read_text(errors='replace').count('"POST /api/v1/journeys')


def case_abuse():
    clean_state()
    # Both workers warm before anything is held: a cold one takes 10 s and more for its first answer, whoever else is
    # there. All at once, as one after the other can all be taken by the same worker.
    warm = [threading.Thread(target=get, args=('/api/v1/capabilities', '10.7.9.9', 60)) for _ in range(16)]
    for worker in warm:
        worker.start()
    for worker in warm:
        worker.join()
    print('== 60 request bodies that never finish (the API has 8 threads)')
    still_answers('nothing else is going on')
    reached = planned()
    slow = held(lambda n: post(b'{', ip=f'10.7.1.{n}', length=5000), 60)
    time.sleep(3)
    still_answers('60 bodies trickle in')
    time.sleep(10)
    still_answers('they have been doing so for 15 s')
    time.sleep(60)
    check(open_now(slow) == 0, 'the server gives up on them within 75 s', f'{open_now(slow)} still open')
    check(planned() == reached, 'none of the half-sent requests reached the API', planned() - reached)
    for conn in slow:
        conn.close()

    print('== 300 requests whose headers never finish')
    slow = held(lambda n: b'GET /api/v1/health HTTP/1.1\r\nHost: x\r\nX-Slow: ', 300)
    time.sleep(3)
    still_answers('300 headers trickle in')
    time.sleep(30)
    check(open_now(slow) == 0, 'the server gives up on them', f'{open_now(slow)} still open after 33 s')
    for conn in slow:
        conn.close()

    print('== 40 readers that never read a large answer')
    path = '/api/v1/stops?bbox=13.3,45.4,16.6,46.9&limit=5000'
    note('the answer is', len(get(path, timeout=60)[2]), 'bytes')

    def slow_reader(number):
        conn = socket.socket()
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        conn.connect((load.HOST, load.PORT))
        conn.sendall(f'GET {path} HTTP/1.1\r\nHost: {load.NAME}\r\nCF-Connecting-IP: 10.7.2.{number}\r\n\r\n'.encode())
        return conn

    slow = [slow_reader(n) for n in range(40)]
    time.sleep(5)
    still_answers('40 readers stall')
    note(load.usage())
    for conn in slow:
        conn.close()

    print('== 3000 connections that say nothing')
    idle = held(lambda n: b'', 3000)
    still_answers('3000 connections are open')
    note(load.usage())
    for conn in idle:
        conn.close()

    print('== huge and broken requests')
    deep = b'[' * 90_000  # as deep as a body the proxy lets through can be
    cases = [
        ('a body of 90 000 opening brackets', post(deep), (400, 422)),
        ('a body that is not JSON', post(b'{"origin": '), (400, 422)),
        ('a body that is not UTF-8', post(b'\xff\xfe\x00{'), (400, 422)),
        ('a JSON number as the body', post(b'12'), (400, 422)),
        ('numbers no place has', post(json.dumps({'origin': {'latitude': 1e400, 'longitude': -1e400}, 'destination': 1}).encode()), (400, 422)),
        ('wrong types everywhere', post(b'{"origin":[],"destination":"x","dateTime":5,"modes":"walk"}'), (400, 422)),
        ('a body with no length that lies', post(b'{}', length=10, ip='10.7.3.1'), (0, 200, 400, 408, 422, 502)),  # Caddy drops it itself, after read_body
        ('two lengths', post(b'{}', extra='Content-Length: 5\r\n'), (400,)),
        ('a 200 kB address', f'GET /api/v1/places?q={"a" * 200_000} HTTP/1.1\r\nHost: {load.NAME}\r\n\r\n'.encode(), (400, 414, 422, 431, 502)),
        ('2000 ids at once', f'GET /api/v1/trips?ids={",".join(["x"] * 2000)} HTTP/1.1\r\nHost: {load.NAME}\r\n\r\n'.encode(), (200, 400, 414, 422)),
        ('a 2 MB header', f'GET /api/v1/health HTTP/1.1\r\nHost: {load.NAME}\r\nX-Big: {"a" * 2_000_000}\r\n\r\n'.encode(), (0, 431)),
        ('a map box of nonsense', f'GET /api/v1/stops?bbox=nan,inf,-inf,1e999 HTTP/1.1\r\nHost: {load.NAME}\r\n\r\n'.encode(), (400, 422)),
        ('a date of nonsense', f'GET /api/v1/trips/x?date=99999999999 HTTP/1.1\r\nHost: {load.NAME}\r\n\r\n'.encode(), (400, 404, 422)),
        ('a NUL in a name', f'GET /api/v1/stops/%00/board HTTP/1.1\r\nHost: {load.NAME}\r\n\r\n'.encode(), (200, 400, 404, 422)),
        ('not HTTP at all', b'\x00\x01\x02\x03 garbage\r\n\r\n', (0, 400)),
        ('an unknown method', f'BREW /api/v1/health HTTP/1.1\r\nHost: {load.NAME}\r\n\r\n'.encode(), (400, 403, 404, 405, 501)),
        ('the admin page', f'GET /admin/ HTTP/1.1\r\nHost: {load.NAME}\r\n\r\n'.encode(), (404,)),
        ('a path that climbs out', f'GET /static/../../etc/passwd HTTP/1.1\r\nHost: {load.NAME}\r\n\r\n'.encode(), (400, 403, 404)),
    ]
    forget_visitors()
    reached = planned()
    status = raw(post(b'x' * 10_000_000), 45)
    check(status == 413, 'a 10 MB body', f'{status}')
    time.sleep(1)  # the API writes its log line a moment after the answer
    check(planned() == reached, 'and it never reaches the API', planned() - reached)
    raw(post(b'{}'), 45)
    check(wait_for(lambda: planned() == reached + 1, 5, 0.2) >= 0, 'a small one does, and is counted (else the check above proves nothing)')
    # No length to refuse it by: max_size stops it, after its start has been passed on.
    pieces = b''.join(b'%x\r\n%s\r\n' % (10_000, b'x' * 10_000) for _ in range(30)) + b'0\r\n\r\n'
    chunked = (f'POST /api/v1/journeys HTTP/1.1\r\nHost: {load.NAME}\r\nCF-Connecting-IP: 10.7.0.2\r\nContent-Type: application/json\r\n'
               'Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n').encode() + pieces
    status = raw(chunked, 45)
    check(400 <= status < 500 or status == 502, 'a 300 kB body that declares no length', f'{status}')
    still_answers('that one has been refused')
    for what, payload, expected in cases:
        try:
            status = raw(payload, 45)
        except OSError:
            status = 0
        check(status in expected, what, f'{status}')
    still_answers('after all of it')


# ---------------------------------------------------------------- services that die

def main_pid(pattern: str) -> int:
    code, out = sh('pgrep', '-o', '-f', pattern)
    return int(out.split()[0]) if not code else 0


def case_kill():
    clean_state()
    print('== each service killed (SIGKILL), one after the other')
    for unit in (*SERVICES, 'redis-server', 'caddy'):
        systemctl('kill', '-s', 'KILL', '--kill-whom=main', unit)
        if unit == 'redis-server':
            status = get('/api/v1/capabilities', '10.8.0.1')[0]
            check(status == 200, 'the API answers without its cache (the guard lets through)', status)
        time.sleep(1)
        back = wait_for(lambda: active(unit) and healthy(), 75)
        check(back >= 0, f'{unit} is back by itself', f'after {back + 1:.0f} s' if back >= 0 else 'still down after 75 s')
        if back < 0:
            systemctl('start', unit)
    print('== one worker of the web server killed')
    code, out = sh('pgrep', '-f', 'gunicorn ojpp_core.wsgi')
    workers = sorted(int(p) for p in out.split())[1:]
    os.kill(workers[0], signal.SIGKILL)
    check(wait_for(healthy, 30) >= 0, 'the API keeps answering')
    check(wait_for(lambda: len(sh('pgrep', '-f', 'gunicorn ojpp_core.wsgi')[1].split()) == len(workers) + 1, 30) >= 0,
          'the worker is replaced')
    print('== the database server killed (SIGKILL), as when it crashes')
    before = delays()
    os.kill(int(Path('/var/lib/postgresql/18/main/postmaster.pid').read_text().split()[0]), signal.SIGKILL)
    time.sleep(1)
    status = get(timeout=30)[0]
    check(status in (200, 503), 'health says so instead of hanging', status)
    systemctl('start', 'prestop-watchdog')  # what its timer runs every 2 minutes
    back = wait_for(lambda: active('postgresql') and healthy(), 60)
    check(back >= 0, 'the watchdog\'s next run brings the database back', f'after {back + 1:.0f} s' if back >= 0 else 'still down')
    if back < 0:
        systemctl('start', 'postgresql')
        wait_for(healthy, 60)
    check(delays() >= before, 'no recorded delay is lost', f'{before} before, {delays()} after')
    note(systemctl('status')[1].replace('\n', '\n        '))


def case_dbstop():
    clean_state()
    print('== the database stopped for 3 minutes while the collector writes')
    check(wait_for(lambda: 'collected' in collector_log(), 120) >= 0, 'the collector is recording')
    before = delays()
    pid = main_pid('manage.py collect_delays')
    mark = len(collector_log())
    systemctl('stop', 'postgresql')
    time.sleep(10)
    status, _, data, seconds = get(timeout=30)
    check(status == 503 and b'"database": "unavailable"' in data, 'health says the database is gone', f'{status} after {seconds:.1f} s')
    status, _, data, seconds = get('/api/v1/capabilities', '10.9.0.1', timeout=40)
    check(status in (200, 503), 'a visitor meanwhile gets an answer or a "try again", not a server error', f'{status} after {seconds:.1f} s')
    time.sleep(170)
    systemctl('start', 'postgresql')
    back = wait_for(healthy, 90)
    check(back >= 0, 'the API is back by itself once the database is', f'after {back:.0f} s')
    recorded = wait_for(lambda: 'collected' in collector_log()[mark:], 150, 5)
    check(recorded >= 0, 'the collector records again by itself', f'after {recorded:.0f} s')
    same = main_pid('manage.py collect_delays') == pid
    check(same, 'the same collector process, so what it held in memory is not lost', '' if same else 'it died and was started again')
    check(delays() >= before, 'nothing recorded before is lost', f'{before} before, {delays()} after')
    twice = pg('SELECT count(*) FROM (SELECT 1 FROM prestop_statistics_tripdelay GROUP BY service_date, trip_id HAVING count(*) > 1) t')
    check(twice == '0', 'nothing is recorded twice', twice)


def collector_log() -> str:
    path = Path('/var/log/testcopy/prestop-collector.log')
    return path.read_text(errors='replace') if path.exists() else ''


# ---------------------------------------------------------------- a full disk

def fill_disk(leave: int = 0) -> Path:
    filler = STATE / 'filler'
    free = shutil.disk_usage(STATE).free
    code, out = sh('fallocate', '-l', max(free - leave, 1), filler)
    while code == 0:  # the database keeps allocating: take what appears
        free = shutil.disk_usage(STATE).free
        if free <= leave + 1_000_000:
            break
        code, out = sh('fallocate', '-o', filler.stat().st_size, '-l', free - leave, filler)
    return filler


def case_disk():
    clean_state()
    print('== the disk of the database, the state and the backups filled')
    before = delays()
    dumps = sorted(p.name for p in BACKUPS.glob('prestop-*.dump'))
    filler = fill_disk()
    try:
        note(f'{shutil.disk_usage(STATE).free} bytes free')
        check(get('/api/v1/capabilities', '10.10.0.1')[0] == 200, 'the API still answers reads')
        code, out = systemctl('start', 'prestop-backup')
        check(code != 0, 'a backup on the full disk fails and says so', code)
        check(not list(BACKUPS.glob('*.part')), 'and leaves no half-written file', [p.name for p in BACKUPS.glob('*.part')])
        check(dumps == sorted(p.name for p in BACKUPS.glob('prestop-*.dump')), 'the earlier backups are still there')
        dump = dumps and BACKUPS / dumps[-1]
        if dump:
            code, out = sh('bash', DEPLOY / 'restore.sh', dump, input='restore\n')
            check(code != 0 and 'Not enough disk' in out, 'a restore refuses before touching anything', out.splitlines()[0][:90])
        # Writes that need new space, until the database's own log has to grow.
        out = pg('CREATE TABLE fill_wal AS SELECT g, repeat(md5(g::text), 30) AS t FROM generate_series(1, 600000) g', check_status=False)
        time.sleep(90)
        note('database:', 'up' if active('postgresql') else 'DOWN', '| health', get(timeout=30)[0])
    finally:
        filler.unlink()
    print('== space freed, nothing else done')
    back = wait_for(lambda: active('postgresql') and healthy() and pg('SELECT 1') == '1', 180, 5)
    check(back >= 0, 'database and API are back by themselves', f'after {back:.0f} s' if back >= 0 else 'still down after 3 min')
    if back < 0:
        systemctl('start', 'postgresql')
        wait_for(healthy, 90)
    pg('DROP TABLE IF EXISTS fill_wal')
    check(delays() >= before, 'no recorded delay is lost', f'{before} before, {delays()} after')
    time.sleep(90)
    check(all(active(unit) for unit in SERVICES), 'every service runs', [u for u in SERVICES if not active(u)])


# ---------------------------------------------------------------- backup and restore

def backup() -> tuple:
    code, out = systemctl('start', 'prestop-backup')
    return code, (Path('/var/log/testcopy/prestop-backup.log').read_text(errors='replace').splitlines() or [''])[-6:]


def newest_dump() -> Path:
    return max(BACKUPS.glob('prestop-*.dump'), key=lambda p: p.stat().st_mtime)


def tables(db: str, port: int = 5432) -> dict:
    """{table: (rows, a sum over every row's text)} and the sequences, of the public schema."""
    names = pg("SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r' ORDER BY 1", db, port).split()
    found = {n: pg(f'SELECT count(*), coalesce(sum(hashtextextended(t::text, 0) % 1000000000), 0) FROM public."{n}" t', db, port)
             for n in names}
    found['(sequences)'] = pg("SELECT string_agg(sequencename || '=' || coalesce(last_value::text, '-'), ',' ORDER BY sequencename) "
                              "FROM pg_sequences WHERE schemaname = 'public'", db, port)
    for what, sql in (('(indexes)', "SELECT string_agg(indexdef, ';' ORDER BY indexname) FROM pg_indexes WHERE schemaname = 'public'"),
                      ('(constraints)', "SELECT string_agg(conname || pg_get_constraintdef(oid), ';' ORDER BY conname) "
                                        "FROM pg_constraint WHERE connamespace = 'public'::regnamespace"),
                      ('(extensions)', "SELECT string_agg(extname || extversion, ',' ORDER BY extname) FROM pg_extension"),
                      ('(owners)', "SELECT string_agg(DISTINCT tableowner, ',') FROM pg_tables WHERE schemaname = 'public'"),
                      ('(database settings)', "SELECT coalesce(string_agg(setconfig::text, ';'), '') FROM pg_db_role_setting")):
        found[what] = pg(sql, db, port)
    return found


def case_backup():
    print('== a backup as the server makes it, into an empty database server, compared table by table')
    systemctl('stop', *SERVICES)  # nothing writes while the two are compared
    try:
        code, out = backup()
        check(code == 0, 'the backup unit succeeds', out[-3:])
        dump = newest_dump()
        sh('pg_dropcluster', '--stop', '18', 'check')
        sh('pg_createcluster', '18', 'check', '--port', '5440')
        sh('pg_ctlcluster', '18', 'check', 'start')
        sh('runuser', '-u', 'postgres', '--', 'createuser', '-p', '5440', 'prestop')
        sh('runuser', '-u', 'postgres', '--', 'createdb', '-p', '5440', '-O', 'prestop', 'prestop')
        pg('CREATE EXTENSION postgis; CREATE EXTENSION hstore; CREATE EXTENSION pg_prewarm;', port=5440)
        listing = sh('bash', '-c', 'runuser -u postgres -- pg_restore -l < "$1"', 'x', dump)[1]
        Path('/tmp/list').write_text('\n'.join(l for l in listing.splitlines() if ' TABLE DATA public spatial_ref_sys ' not in l) + '\n')
        os.chmod('/tmp/list', 0o644)
        code, out = sh('bash', '-c', 'runuser -u postgres -- pg_restore -p 5440 -d prestop -L /tmp/list --no-owner --no-comments '
                                     '--role=prestop --exit-on-error < "$1"', 'x', dump)
        check(code == 0, 'it restores into an empty server', out[-300:])
        live, restored = tables('prestop'), tables('prestop', 5440)
        different = sorted(k for k in set(live) | set(restored) if live.get(k) != restored.get(k))
        check(not different, f'{sum(not k.startswith("(") for k in live)} tables, sequences, indexes, constraints and extensions alike',
              {k: (live.get(k, 'missing')[:60], restored.get(k, 'missing')[:60]) for k in different} if different else '')
        note('database settings and roles the dump does not carry:', live['(database settings)'] or 'none',
             '|', pg("SELECT string_agg(rolname, ',') FROM pg_roles WHERE rolname NOT LIKE 'pg\\_%'", 'postgres'))
    finally:
        sh('pg_dropcluster', '--stop', '18', 'check')
        systemctl('start', *SERVICES)

    print('== what else the backup holds')
    stamp = dump.name.removeprefix('prestop-').removesuffix('.dump')
    archive, env = BACKUPS / f'prestop-state-{stamp}.tar.gz', BACKUPS / f'prestop-env-{stamp}'
    check(env.exists() and env.read_bytes() == Path('/etc/prestop/prestop.env').read_bytes() and env.stat().st_mode & 0o777 == 0o600,
          'the settings with the secret key and the push keys, readable by its owner only')
    if check(archive.exists(), 'the state files'):
        with tarfile.open(archive) as tar:
            held_files = {m.name.removeprefix('./') for m in tar.getmembers() if m.isfile()}
        on_disk = {str(p.relative_to(STATE)) for p in STATE.rglob('*') if p.is_file()}
        left = sorted({p.split('/')[0] for p in on_disk - held_files})
        allowed = {'static', 'tmp', 'szsite', 'warp', 'traffic', 'egress-counter', 'egress-tripped', 'maintenance.json', '.pipfile-lock',
                   '.requirements-prestop', 'requirements.txt', 'constraints.txt', '.gtfs-imported', 'filler'}
        check(all(n in allowed or n.startswith('.deploy-sum-') for n in left), 'nothing else of /var/lib/prestop is missing', left)
        check(not any(n.startswith(('egress', 'traffic')) for n in held_files), 'no egress counter or flag that could be brought back')
        note(f'{len(held_files)} files, {archive.stat().st_size / 1e6:.0f} MB; dump {dump.stat().st_size / 1e6:.0f} MB')

    print('== a second backup on the same day, old ones, a shrunken database, a killed backup')
    first = (dump.stat().st_size, dump.stat().st_mtime)
    code, out = backup()
    check(code == 0 and (dump.stat().st_size, dump.stat().st_mtime) == first, 'the second does not write over the first')
    second = newest_dump()
    check(second != dump, 'it has its own name', second.name)
    second.unlink()

    old = BACKUPS / 'prestop-2000-01-01.dump'
    old.write_bytes(b'old')
    shutil.chown(old, 'prestop', 'prestop')
    os.utime(old, (time.time() - 10 * 86400,) * 2)
    half = BACKUPS / 'prestop-2000-01-02.dump.part'
    half.write_bytes(b'x')
    shutil.chown(half, 'prestop', 'prestop')
    code, out = backup()
    check(code == 0 and not old.exists(), 'a backup 10 days old goes')
    check(not half.exists(), 'a half-written file left by a killed backup goes')

    with old.open('wb') as large:
        large.truncate(dump.stat().st_size * 3)  # sparse: stands for the night before the rows went
    shutil.chown(old, 'prestop', 'prestop')
    os.utime(old, (time.time() - 10 * 86400,) * 2)
    code, out = backup()
    check(code != 0 and old.exists(), 'a dump far smaller than before deletes nothing old and fails', out[-2:])
    old.unlink()

    print('== the off-server copy, with an invented rclone')
    fake = Path('/tmp/fake-rclone')
    fake.mkdir(exist_ok=True)
    fake.chmod(0o777)
    (fake / 'rclone').write_text(f'#!/bin/sh\necho "$@" >> {fake}/log\ncase "$*" in *" size "*) cat {fake}/size;; esac\n')
    (fake / 'rclone').chmod(0o755)

    def off_server(holds, *settings) -> tuple:
        (fake / 'log').unlink(missing_ok=True)
        (fake / 'size').unlink(missing_ok=True)
        if holds is not None:
            (fake / 'size').write_text(json.dumps({'bytes': holds}))
        code, out = sh('runuser', '-u', 'prestop', '--', 'env', f'PATH={fake}:/usr/sbin:/usr/bin:/sbin:/bin',
                       'BACKUP_RCLONE_REMOTE=fake:backups', *settings, 'bash', DEPLOY / 'backup.sh')
        asked = (fake / 'log').read_text() if (fake / 'log').exists() else ''
        return code, out, ' copy ' in asked, ' delete ' in asked

    code, out, copied, deleted = off_server(0)
    check(code == 0 and copied and deleted, 'copied while it fits, then the old ones deleted there', out[-2:] if code else '')
    sized = [line for line in (fake / 'log').read_text().splitlines() if ' size ' in line]
    check(bool(sized) and not any('--max-age' in line for line in sized), 'old copies still there count against the limit', sized)
    code, out, copied, deleted = off_server(9_000_000_000)
    check(code != 0 and not copied and deleted, 'nothing is copied past 9 GB, and the run fails', (code, copied, deleted))
    code, out, copied, deleted = off_server(None)
    check(code != 0 and not copied and not deleted, 'nor when the size there cannot be read, and nothing is deleted', (code, copied, deleted))
    code, out, copied, deleted = off_server(0, 'BACKUP_REMOTE_MAX_GB=0')
    check(code != 0 and not copied and not deleted, 'a night too big to ever fit deletes nothing there', (code, copied, deleted))
    shutil.rmtree(fake)
    for extra in BACKUPS.glob('prestop*-????-??-??-??????*'):
        extra.unlink()


def restore(dump, answer: str = 'restore\n') -> tuple:
    return sh('bash', DEPLOY / 'restore.sh', dump, input=answer)


def case_restore():
    for db in databases():
        if db != 'prestop':
            pg(f'DROP DATABASE {db}', 'postgres')
    systemctl('stop', 'prestop-collector')  # the counts below must hold still
    code, out = backup()
    dump = newest_dump()
    total = delays()
    pg('DELETE FROM prestop_statistics_tripdelay WHERE id IN (SELECT id FROM prestop_statistics_tripdelay ORDER BY id DESC LIMIT 1000)')
    damaged = delays()
    print(f'== {total} recorded delays in the backup, {damaged} after the damage')
    try:
        def untouched_without_collector(what):
            check(delays() == damaged and databases() == ['prestop'], f'{what}: the live database is as it was',
                  (delays(), databases()))
            check(healthy() and active('prestop-web') and active('prestop-push'), f'{what}: the API still runs')

        code, out = restore(dump, 'no\n')
        check(code != 0 and 'cancelled' in out, 'answering anything else than restore cancels', out.splitlines()[-1][:80])
        check('tripdelay' in out, 'the rows that differ are shown first', [l.strip() for l in out.splitlines() if 'tripdelay' in l])
        untouched_without_collector('cancelled')

        short = Path('/tmp/short.dump')
        with dump.open('rb') as source, short.open('wb') as target:
            target.write(source.read(dump.stat().st_size // 2))
        code, out = restore(short)
        check(code != 0, 'a cut-off dump is refused', out.splitlines()[-1][:120])
        untouched_without_collector('cut-off dump')
        short.write_bytes(b'not a dump')
        code, out = restore(short)
        check(code != 0 and 'not a database dump' in out, 'a file that is no dump is refused')
        short.unlink()
        untouched_without_collector('no dump')

        process = subprocess.Popen(['bash', str(DEPLOY / 'restore.sh'), str(dump)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True, cwd='/', start_new_session=True)
        time.sleep(20)
        running = process.poll() is None
        os.killpg(process.pid, signal.SIGINT)
        process.communicate(timeout=300)
        check(running and process.returncode != 0, 'stopped half way with Ctrl+C', process.returncode)
        untouched_without_collector('interrupted')

        code, out = restore(dump)
        check(code == 0, 'restore', out[-400:])
        check(healthy() and all(active(u) for u in SERVICES if u != 'prestop-collector'), 'the API runs afterwards')
        check(active('prestop-watchdog.timer') and active('prestop-backup.timer'), 'the watchdog and the nightly backup are on again')
        systemctl('stop', 'prestop-collector')
        check(delays() >= total, 'every recorded delay of the backup is back', delays())
        kept = [d for d in databases() if d.startswith('prestop_before_')]
        check(len(kept) == 1 and int(pg('SELECT count(*) FROM prestop_statistics_tripdelay', kept[0])) == damaged,
              'the database that was live is kept, as it was', kept)

        print('== with no live database at all')
        systemctl('stop', *SERVICES)
        pg('DROP DATABASE prestop', 'postgres')
        code, out = restore(dump)
        check(code == 0 and delays() >= total, 'restored', out[-300:])
        check(wait_for(healthy, 60) >= 0 and all(active(u) for u in SERVICES), 'and everything runs')
        check([d for d in databases() if d.startswith('prestop_before_')] == kept, 'the kept database is still there')
    finally:
        for db in databases():
            if db.startswith('prestop_before_') or db == 'prestop_restore':
                pg(f'DROP DATABASE {db}', 'postgres')
        systemctl('start', *SERVICES)


# ---------------------------------------------------------------- the egress guard

def case_egress():
    """The server's egress-guard.sh, unchanged. The copy has no interface to count, so in a mount namespace of its
    own it sees an invented one: a fake `ip`, a counter file where the kernel's would be, and a fake vnstat."""
    work = Path('/run/egress-test')
    (work / 'bin').mkdir(parents=True, exist_ok=True)
    (work / 'bin/ip').write_text('#!/bin/sh\necho "default via 192.0.2.1 dev fake0"\n')
    (work / 'bin/vnstat').write_text(f'#!/bin/sh\ncat {work}/vnstat.json\n')
    (work / 'bin/systemctl').write_text(f'#!/bin/sh\necho "$@" >> {work}/systemctl.log\nexec /run/testcopy/bin/systemctl "$@"\n')
    for program in (work / 'bin').iterdir():
        program.chmod(0o755)
    month = time.strftime('%Y-%m', time.gmtime())
    boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()

    def guard(counter_gb: float, vnstat_gb: float = 0, boot_id: str = boot, clear: bool = False) -> str:
        if clear:
            for name in ('egress-counter', 'egress-tripped'):
                (STATE / name).unlink(missing_ok=True)
            shutil.rmtree(TRAFFIC, ignore_errors=True)
            systemctl('start', 'caddy')
        (work / 'systemctl.log').write_text('')
        stats = {'interfaces': [{'traffic': {'month': [{'date': {'year': int(month[:4]), 'month': int(month[5:])},
                                                        'tx': int(vnstat_gb * 1e9)}]}}]}
        (work / 'vnstat.json').write_text(json.dumps(stats))
        script = ('mount -t tmpfs tmpfs /sys/class/net && mkdir -p /sys/class/net/fake0/statistics && '
                  f'echo {int(counter_gb * 1e9)} > /sys/class/net/fake0/statistics/tx_bytes && '
                  f'echo {boot_id} > {work}/boot_id && mount --bind {work}/boot_id /proc/sys/kernel/random/boot_id && '
                  f'PATH={work}/bin:$PATH bash {DEPLOY}/egress-guard.sh')
        code, out = sh('unshare', '--mount', '--propagation', 'private', 'bash', '-c', script)
        note(out.splitlines()[-1][:110] if out else f'status {code}')
        return out

    def flags():
        return sorted(p.name for p in TRAFFIC.glob('*')) if TRAFFIC.exists() else []

    def asked():
        return (work / 'systemctl.log').read_text().strip()

    def public():
        return get('/api/v1/capabilities', '10.11.0.1')[0]

    forget_visitors()
    print('== little sent')
    guard(1, clear=True)
    check(flags() == [] and asked() == '' and public() == 200, 'normal', flags())
    print('== more than EGRESS_BUSY_GB (6000)')
    guard(6100, clear=True)
    time.sleep(6)
    check(flags() == ['busy'] and public() == 503, 'new visitors are refused', (flags(), public()))
    check(get()[0] == 200, 'the server itself is not')
    print('== vnstat counted more than the kernel\'s counter')
    guard(1, vnstat_gb=6100, clear=True)
    check(flags() == ['busy'], 'the larger of the two counts', flags())
    print('== the limit (8000)')
    guard(8100, clear=True)
    check(flags() == ['busy', 'stopped'] and (STATE / 'egress-tripped').read_text().strip() == month, 'tripped', flags())
    check('stop cloudflared caddy' in asked() and not active('caddy'), 'the tunnel and the proxy are told to stop', asked())
    systemctl('start', 'caddy')
    check(not active('caddy'), 'and the proxy cannot be started while it has tripped')
    guard(8100)
    check(flags() == ['busy', 'stopped'], 'stays tripped at the next run')
    guard(1, boot_id='after-a-reboot')
    check(flags() == ['busy', 'stopped'] and not active('caddy'), 'stays tripped after a reboot (the counter starts again)', flags())
    print('== the next month')
    (STATE / 'egress-tripped').write_text('2000-01\n')
    (STATE / 'egress-counter').write_text(f'2000-01 {boot} 0 8100000000000\n')
    guard(1)
    check(flags() == [] and 'start caddy cloudflared' in asked() and active('caddy'), 'public traffic is back by itself', asked())
    print('== the limit reached while the disk is full, then a reboot')
    guard(7000, clear=True)
    filler = fill_disk()
    try:
        guard(8100)
        check('stopped' in flags() and not active('caddy'), 'tripped on a full disk too', flags())
        guard(1, boot_id='after-a-reboot')
        check('stopped' in flags() and not active('caddy'), 'stays tripped after a reboot with the disk still full', flags())
    finally:
        filler.unlink()
    guard(1, boot_id='after-a-reboot')
    check('stopped' in flags() and not active('caddy'), 'and once the disk has room again', flags())
    for name in ('egress-counter', 'egress-tripped'):
        (STATE / name).unlink(missing_ok=True)
    shutil.rmtree(TRAFFIC, ignore_errors=True)
    systemctl('start', 'caddy')
    check(wait_for(lambda: public() == 200, 20) >= 0, 'the copy is normal again')


# ---------------------------------------------------------------- the timetable gateway gone

def timetables_status() -> str:
    sources = json.loads(get(timeout=30)[2])['sources']
    return next(s['status'] for s in sources if s['id'] == 'otp:timetables')


def case_gateway():
    clean_state()
    print('== a running server whose outside sources stop answering')
    stations = load.discover()['stops']
    check(timetables_status() == 'live', 'timetables are live', timetables_status())
    systemctl('stop', 'replay')  # stands for the gateway: every outside address refuses
    try:
        statuses, seen = [], set()
        started = time.monotonic()
        number = 0
        while time.monotonic() - started < 150:
            station = stations[number % len(stations)]
            statuses.append(get(f'/api/v1/stops/{station.replace(":", "%3A")}/board', f'10.12.0.{number % 200}', timeout=40)[0])
            number += 1
            time.sleep(3)
            if time.monotonic() - started > 100:
                seen.update(timetables_status() for _ in range(4))
        note('boards answered:', sorted(set(statuses)))
        check(seen == {'unavailable'}, 'health says timetables are unavailable, on both workers', sorted(seen))
        check(get(timeout=30)[0] == 200, 'health itself still answers 200 (the watchdog must not restart the API)')
    finally:
        systemctl('start', 'replay')
    back = wait_for(lambda: (get(f'/api/v1/stops/{stations[0].replace(":", "%3A")}/board', '10.12.1.1', timeout=40),
                             timetables_status() == 'live')[1], 360, 10)
    check(back >= 0, 'live again by itself once the source answers', f'after {back:.0f} s')


def main():
    load.guard()
    args = [a for a in sys.argv[1:] if not a.startswith('--')]
    for name in args:
        case = globals().get(f'case_{name}')
        if case is None:
            sys.exit(__doc__)
        print(f'###### {name}', flush=True)
        case(wait=True) if name == 'traffic' and '--wait' in sys.argv else case()
    if not args:
        sys.exit(__doc__)
    print(f'{len(FAILED)} FAIL' if FAILED else 'all ok', *FAILED, sep='\n  ')
    sys.exit(1 if FAILED else 0)


if __name__ == '__main__':
    main()
