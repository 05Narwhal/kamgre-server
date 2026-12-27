#!/usr/bin/env python3
"""A load like real use, against the test copy only:

    wsl -d kali-linux -u root -- bash backend/local/testcopy.sh exec python3 /opt/testcopy/load.py --visitors 200 --seconds 60

It takes no address: it runs only inside the copy (loopback is all that exists there) and asks its proxy on
127.0.0.1:80, past nothing the server does not have. What is asked for comes from the copy's own answers, which come
from the recordings (replay.py); the shares of each kind are an assumption, not measured on production."""
import argparse
import http.client
import json
import random
import socket
import sys
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

HOST, PORT = '127.0.0.1', 80
NAME = 'api.kamgre.test'
CGROUP = Path('/sys/fs/cgroup/kamgre-testcopy')
MODE = Path('/srv/kamgre-testcopy/run/mode')
# Vehicles are polled every few seconds by every open map, boards by every open station page; the rest is taps.
MIX = {'vehicles': 40, 'board': 20, 'places': 10, 'stops': 8, 'trip': 8, 'line': 4, 'alerts': 4, 'journey': 4, 'capabilities': 2}


def outside_reason(hostname: str, devices: str, mode: str) -> str:
    """Why this is not a place to load, or '' inside the copy. `devices`: the text of /proc/net/dev."""
    if hostname != 'kamgre-testcopy':
        return f'this is {hostname}, not the test copy'
    cards = [line.split(':', 1)[0].strip() for line in devices.splitlines()[2:]]
    if any(card != 'lo' for card in cards):
        return f'there is a way out here ({", ".join(cards)})'
    if mode == 'record':
        return 'the copy is in record mode: its recorder asks the real sources'
    return ''


def guard():
    reason = outside_reason(socket.gethostname(), Path('/proc/net/dev').read_text(),
                            MODE.read_text().strip() if MODE.exists() else '')
    if reason:
        sys.exit(f'refusing to load: {reason}. Run it with `testcopy.sh exec`.')


class Visitor:
    """One browser: its address, its admission cookie, its own connection."""

    def __init__(self, ip: str, origin: str = 'https://kamgre.test', language: str = 'en'):
        self.ip, self.origin, self.language, self.cookie = ip, origin, language, ''
        self.connection = None

    def request(self, method: str, path: str, body=None, timeout: float = 30) -> tuple:
        """(status, headers, bytes, seconds); status 0: no answer."""
        headers = {'Host': NAME, 'Accept': 'application/json', 'Accept-Language': self.language}
        if self.ip:
            headers['CF-Connecting-IP'] = self.ip
        if self.origin:
            headers['Origin'] = self.origin
        if self.cookie:
            headers['Cookie'] = self.cookie
        if body is not None:
            body = body if isinstance(body, bytes) else json.dumps(body).encode()
            headers['Content-Type'] = 'application/json'
        started = time.monotonic()
        for attempt in (1, 2):  # a kept-open connection the server has closed since is opened again, once
            try:
                if self.connection is None:
                    self.connection = http.client.HTTPConnection(HOST, PORT, timeout=timeout)
                self.connection.request(method, path, body, headers)
                response = self.connection.getresponse()
                data = response.read()
                break
            except (OSError, http.client.HTTPException) as error:
                self.close()
                if attempt == 2 or isinstance(error, TimeoutError):
                    return 0, {}, str(error).encode(), time.monotonic() - started
        answer = {k.lower(): v for k, v in response.getheaders()}
        if answer.get('set-cookie', '').startswith('kg_admit='):
            self.cookie = answer['set-cookie'].split(';', 1)[0]
        return response.status, answer, data, time.monotonic() - started

    def close(self):
        if self.connection is not None:
            self.connection.close()
            self.connection = None


def address(number: int) -> str:
    return f'10.{(number >> 16) % 200 + 20}.{(number >> 8) % 256}.{number % 256}'


def discover() -> dict:
    """What there is to ask for: stations, their boards' trips and lines, towns to plan between."""
    visitor = Visitor('10.1.1.1')

    def data(method, path, body=None):
        status, _, raw, _ = visitor.request(method, path, body, timeout=90)
        return json.loads(raw).get('data') if status == 200 else None

    found = {'stops': [], 'trips': [], 'lines': [], 'words': ['Celje', 'Ljubljana', 'Maribor', 'Slovenska cesta', 'Kranj']}
    for name in ('Ljubljana', 'Zidani%20Most', 'Maribor', 'Celje'):
        for place in (data('GET', f'/api/v1/places?q={name}&scope=stations') or [])[:2]:
            found['stops'] += [s for s in (place.get('stopIds') or [place.get('stopId') or place.get('id')]) if s][:2]
    for stop in found['stops']:
        board = data('GET', f'/api/v1/stops/{quote(stop, safe=":")}/board') or {}
        for row in (board.get('items') or [])[:4]:
            found['trips'] += [row['tripId']] if row.get('tripId') else []
            found['lines'] += [row['routeId']] if row.get('routeId') else []
    visitor.close()
    if not (found['stops'] and found['trips'] and found['lines']):
        sys.exit(f'the copy answers too little to build a load from: {({k: len(v) for k, v in found.items()})}')
    return found


def ask(kind: str, found: dict) -> tuple:
    """(method, path, body) of one request of this kind."""
    if kind == 'vehicles':
        west, south = random.uniform(13.4, 16.0), random.uniform(45.5, 46.6)
        return 'GET', f'/api/v1/vehicles?bbox={west:.2f},{south:.2f},{west + 0.6:.2f},{south + 0.3:.2f}', None
    if kind == 'stops':
        west, south = random.uniform(13.4, 16.4), random.uniform(45.5, 46.7)
        return 'GET', f'/api/v1/stops?bbox={west:.2f},{south:.2f},{west + 0.1:.2f},{south + 0.06:.2f}', None
    if kind == 'board':
        return 'GET', f'/api/v1/stops/{quote(random.choice(found["stops"]), safe=":")}/board', None
    if kind == 'trip':
        return 'GET', f'/api/v1/trips/{quote(random.choice(found["trips"]), safe=":")}', None
    if kind == 'line':
        return 'GET', f'/api/v1/lines/{quote(random.choice(found["lines"]), safe=":")}', None
    if kind == 'places':
        return 'GET', f'/api/v1/places?q={quote(random.choice(found["words"]))}', None
    if kind == 'journey':
        when = (datetime.now(ZoneInfo('Europe/Ljubljana')) + timedelta(minutes=random.randint(5, 240))).replace(microsecond=0)
        ends = [{'name': 'Ljubljana', 'latitude': 46.0581, 'longitude': 14.5106},
                random.choice([{'name': 'Maribor', 'latitude': 46.5621, 'longitude': 15.6577},
                               {'name': 'Kranj', 'latitude': 46.2397, 'longitude': 14.3556}])]
        return 'POST', '/api/v1/journeys', {'origin': ends[0], 'destination': ends[1], 'dateTime': when.isoformat(),
                                           'timeMode': 'departAt', 'modes': ['walk', 'bus', 'rail']}
    return 'GET', f'/api/v1/{kind}', None


def percentile(values: list, share: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * share))] if ordered else 0.0


class Result:
    def __init__(self):
        self.statuses, self.codes, self.times, self.lock = Counter(), Counter(), defaultdict(list), threading.Lock()

    def add(self, kind, status, data, seconds):
        code = ''
        if status >= 400:
            try:
                code = json.loads(data)['error']['code']
            except (ValueError, KeyError, TypeError):
                code = data[:60].decode(errors='replace')
        with self.lock:
            self.statuses[status] += 1
            if code:
                self.codes[f'{status} {code}'] += 1
            self.times[kind].append(seconds)

    def text(self) -> str:
        total = sum(self.statuses.values())
        every = [t for times in self.times.values() for t in times]
        lines = [f'{total} requests; statuses {dict(sorted(self.statuses.items()))}',
                 f'seconds: median {percentile(every, .5):.2f}, 95th {percentile(every, .95):.2f}, longest {max(every, default=0):.2f}']
        if self.codes:
            lines.append(f'errors: {dict(self.codes.most_common(8))}')
        return '\n'.join(lines)


def run(found: dict, visitors: int, threads: int, seconds: float, think: float = 0.0, result: Result = None) -> Result:
    """`threads` requests at once, spread over `visitors` addresses, for `seconds`."""
    result = result or Result()
    crowd = [Visitor(address(i)) for i in range(visitors)]
    until = time.monotonic() + seconds
    kinds, weights = list(MIX), list(MIX.values())

    def work(mine):
        while time.monotonic() < until:
            visitor = random.choice(mine)
            kind = random.choices(kinds, weights)[0]
            status, _, data, taken = visitor.request(*ask(kind, found))
            result.add(kind, status, data, taken)
            if think:
                time.sleep(random.uniform(0, 2 * think))

    share = [crowd[i::threads] or crowd[:1] for i in range(threads)]
    workers = [threading.Thread(target=work, args=(part,), daemon=True) for part in share]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    for visitor in crowd:
        visitor.close()
    return result


def usage() -> str:
    """The copy's memory, its database connections and its Redis, now."""
    import subprocess

    def out(*command):
        return subprocess.run(command, capture_output=True, text=True, cwd='/').stdout.strip()

    memory = int((CGROUP / 'memory.current').read_text())
    anon = next(int(line.split()[1]) for line in (CGROUP / 'memory.stat').read_text().splitlines() if line.startswith('anon '))
    connections = out('runuser', '-u', 'postgres', '--', 'psql', '-qtA', '-c', "select count(*) from pg_stat_activity where datname='prestop'")
    redis = dict(line.split(':', 1) for line in out('redis-cli', 'info', 'memory').splitlines() if ':' in line)
    return (f'memory {memory / 1e9:.2f} GB ({anon / 1e9:.2f} GB of it the processes), database connections {connections or "?"}, '
            f'redis {redis.get("used_memory_human", "?")} in {out("redis-cli", "-n", "1", "dbsize")} keys, '
            f'processes {(CGROUP / "pids.current").read_text().strip()}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--visitors', type=int, default=200)
    parser.add_argument('--threads', type=int, default=50, help='requests at once')
    parser.add_argument('--seconds', type=float, default=60)
    parser.add_argument('--think', type=float, default=0.0, help='mean pause of a thread between requests, s')
    args = parser.parse_args()
    guard()
    found = discover()
    print('before:', usage(), flush=True)
    result = run(found, args.visitors, args.threads, args.seconds, args.think)
    print(result.text())
    print('after:', usage())


if __name__ == '__main__':
    main()
