#!/usr/bin/env python3
"""Outside sources of the test copy.

serve   inside the copy: answers the server's outside requests from recordings. Times in the answers are moved to
        now, so a recorded board still has departures. Nothing recorded: 504, and it is logged.
record  outside the copy, only while `testcopy.sh record` runs: fetches what the copy asks for and has no recording
        of, from the listed hosts only, one request a second, at most a few of each kind.
report  counts the serve log: exact, fallback (a recording of the same kind of request), missing, refused.
"""
import argparse
import gzip
import hashlib
import http.client
import json
import re
import socket
import socketserver
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urljoin, urlsplit
from zoneinfo import ZoneInfo

HEADER = 'X-Testcopy-Url'
LOCAL = ZoneInfo('Europe/Ljubljana')

# Never asked, not even while recording: our own production, and SŽ's site, which blocks our reader.
REFUSED = ('kamgre.si', 'potniski.sz.si', 'potnik.sz.si')
# The sources the server's code names (settings_prestop.py, prestop_api). Anything else is refused and logged.
ALLOWED = frozenset((
    'otp.ojpp-gateway.derp.si', 'otp1.ojpp-gateway.derp.si', 'otp2.ojpp-gateway.derp.si', 'rt.gtfs.ijpp.prometko.si',
    'sz-platform-scraper.coolify.pve.si', 'l10wspc3n0hqslvh6xuyd8la.141.255.217.12.sslip.io',
    'jckcw4scco8wgo80c804gg0k.141.255.217.12.sslip.io', 'api.modra.ninja', 'api.zamudil.si', 'gtfs.derp.si',
    'pelias.ojpp.derp.si', 'photon.komoot.io', 'valhalla1.openstreetmap.de', 'lpp.ojpp.derp.si', 'mestnipromet.cyou',
    'www.lpp.si', 'kranj-avl-prod.ridango.cloud', 'arriva.si', 'www.ap-ljubljana.si', 'www.nomago.si', 'nomago.si',
    'www.marprom.si', 'vozniredi.marprom.si', 'marprom.si', 'moc.celje.si', 'goriva.si', 'gbfs.nextbike.net',
    'api.cyclocity.fr', 'podatki.gov.si', 'maps.app.goo.gl', 'www.google.com', 'www.google.si', 'maps.google.com',
))
# Live feeds: their clock times move by the whole time since the recording; the others by whole days.
LIVE = frozenset((
    'rt.gtfs.ijpp.prometko.si', 'sz-platform-scraper.coolify.pve.si', 'l10wspc3n0hqslvh6xuyd8la.141.255.217.12.sslip.io',
    'jckcw4scco8wgo80c804gg0k.141.255.217.12.sslip.io', 'api.modra.ninja', 'lpp.ojpp.derp.si', 'gbfs.nextbike.net',
    'api.cyclocity.fr',
))
PER_KIND = 12                 # recordings of one kind of request (one endpoint, one query shape)
MAX_BODY = 200 * 1024 * 1024
HOP_BY_HOP = ('connection', 'keep-alive', 'transfer-encoding', 'content-length', 'content-encoding', 'date', 'server', 'set-cookie')
TIME_KEY = re.compile(r'time|date|day|start|end|stamp|updated|created|arriv|depart|expir|valid|since|until', re.I)
ISO_DATETIME = re.compile(r'20\d\d-\d\d-\d\d[T ]\d\d:\d\d(:\d\d(\.\d+)?)?(Z|[+-]\d\d:?\d\d)?')
ISO_DATE = re.compile(r'20\d\d-\d\d-\d\d')
TRIP_ASKED = re.compile(r'\b(t\d+): trip\(id: ("(?:[^"\\]|\\.)*")\)')  # one trip of the server's many-trips query


def host_refused(host: str) -> bool:
    return any(host == d or host.endswith('.' + d) for d in REFUSED)


def may_fetch(method: str, url: str) -> bool:
    """What the recorder may ask: a listed host; reads only, except the two services that are queried with POST."""
    parts = urlsplit(url)
    host = parts.hostname or ''
    if parts.scheme not in ('http', 'https') or host_refused(host) or host not in ALLOWED or parts.username:
        return False
    if method in ('GET', 'HEAD'):
        return True
    return method == 'POST' and (parts.path.endswith('/otp/gtfs/v1') or host == 'valhalla1.openstreetmap.de')


def normalise(text: str) -> str:
    """The text without what changes from one day or minute to the next."""
    text = ISO_DATETIME.sub('<datetime>', text)
    text = ISO_DATE.sub('<date>', text)
    text = re.sub(r'(?<![\d.])20[2-4]\d[01]\d[0-3]\d(?![\d.])', '<date>', text)
    text = re.sub(r'(?<![\d.])1[6-9]\d{8}(\d{3})?(?![\d.])', '<epoch>', text)
    return re.sub(r'(?<![\d.])[0-2]\d:[0-5]\d(:[0-5]\d)?(?![\d.])', '<time>', text)


def digest(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8', 'replace')).hexdigest()[:20]


def keys(method: str, url: str, body: bytes) -> tuple:
    """(kind, exact): the endpoint and query shape; and that with its parameters, dates left out."""
    parts = urlsplit(url)
    kind = f'{method} {parts.scheme}://{parts.netloc}{parts.path}'
    text = body.decode('utf-8', 'replace')
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, dict) and isinstance(data.get('query'), str):
        shape = re.sub(r'\d+', 'N', re.sub(r'"[^"]*"', '"S"', ' '.join(data['query'].split())))
        kind += ' gql ' + digest(shape)
        text = json.dumps(data, sort_keys=True)
    params = sorted((k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in ('_', 't'))
    return digest(kind), digest(kind + normalise(json.dumps(params)) + normalise(text))


def asked_date(url: str, body: bytes):
    """The day a request asks about, if it says one."""
    text = url + ' ' + body.decode('utf-8', 'replace')
    found = ISO_DATE.search(text)
    try:
        if found:
            return date.fromisoformat(found.group())
        found = re.search(r'(?<![\d.])(20[2-4]\d[01]\d[0-3]\d)(?![\d.])', text)
        if found:
            return datetime.strptime(found.group(1), '%Y%m%d').date()
    except ValueError:
        return None
    found = re.search(r'(?<![\d.])(1[6-9]\d{8})(?![\d.])', text)
    return datetime.fromtimestamp(int(found.group(1)), LOCAL).date() if found else None


def shift(value, days: int, seconds: int, key: str = ''):
    """A copy of a JSON value with dates moved by `days` and clock times by `seconds`."""
    if isinstance(value, dict):
        return {k: shift(v, days, seconds, k) for k, v in value.items()}
    if isinstance(value, list):
        return [shift(v, days, seconds, key) for v in value]
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, str):
        if ISO_DATETIME.fullmatch(value):
            try:
                moved = datetime.fromisoformat(value.replace('Z', '+00:00')) + timedelta(seconds=seconds)
            except (ValueError, OverflowError):
                return value
            text = moved.isoformat(sep=value[10], timespec='milliseconds' if '.' in value else 'seconds')
            return text.replace('+00:00', 'Z') if value.endswith('Z') else text
        if ISO_DATE.fullmatch(value):
            try:
                return (date.fromisoformat(value) + timedelta(days=days)).isoformat()
            except ValueError:
                return value
        if TIME_KEY.search(key) and value.isdigit():
            if len(value) == 8 and value.startswith('20'):
                try:
                    return (datetime.strptime(value, '%Y%m%d') + timedelta(days=days)).strftime('%Y%m%d')
                except ValueError:
                    return value
            moved = shift(int(value), days, seconds, key)
            return str(moved)
        return value
    if isinstance(value, (int, float)) and TIME_KEY.search(key):
        if 1.5e9 < value < 2.5e9:
            return value + seconds
        if 1.5e12 < value < 2.5e12:
            return value + seconds * 1000
    return value


def moved_body(body: bytes, meta: dict, request_day, now: float) -> bytes:
    """A recorded JSON body with its times brought to the day asked about (a live feed: to this moment)."""
    if body[:1] not in (b'{', b'['):
        return body
    recorded = datetime.fromtimestamp(meta['recorded_at'], LOCAL).date()
    then = date.fromisoformat(meta['asked']) if meta.get('asked') else None
    today = datetime.fromtimestamp(now, LOCAL).date()
    days = (request_day - then).days if request_day and then else (today - recorded).days
    live = urlsplit(meta['url']).hostname in LIVE
    seconds = int(now - meta['recorded_at']) if live else days * 86400
    if not days and not seconds:
        return body
    try:
        return json.dumps(shift(json.loads(body), days, seconds), separators=(',', ':'), ensure_ascii=False).encode()
    except ValueError:
        return body


def under_asked_ids(body: bytes, request: bytes) -> bytes:
    """A recording of the same kind of request holds other trips. A timetable answers `trip(id:)` only with the trip
    asked for, and the server relies on it: each one gets the id that was asked."""
    try:
        query = json.loads(request)['query']
        answer = json.loads(body)
        for alias, asked in TRIP_ASKED.findall(query):
            trip = answer['data'].get(alias)
            if trip and 'gtfsId' in trip:
                trip['gtfsId'] = json.loads(asked)
    except (ValueError, KeyError, TypeError, AttributeError):
        return body  # not that kind of request, or not that kind of answer
    return json.dumps(answer, separators=(',', ':'), ensure_ascii=False).encode()


class Store:
    def __init__(self, folder: Path):
        self.folder = folder

    def count(self, kind: str) -> int:
        return len(list((self.folder / kind).glob('*.json')))

    def find(self, kind: str, exact: str):
        """(meta, body, 'exact' | 'fallback'), or None."""
        folder = self.folder / kind
        path, how = folder / f'{exact}.json', 'exact'
        if not path.exists():
            others = sorted(folder.glob('*.json'), key=lambda p: (json.loads(p.read_text())['status'] >= 400, p.name))
            if not others:
                return None
            path, how = others[0], 'fallback'
        return json.loads(path.read_text()), path.with_suffix('.body').read_bytes(), how

    def save(self, kind: str, exact: str, meta: dict, body: bytes):
        folder = self.folder / kind
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f'{exact}.body').write_bytes(body)
        (folder / f'{exact}.json.part').write_text(json.dumps(meta))
        (folder / f'{exact}.json.part').replace(folder / f'{exact}.json')


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # the caller follows it, and that hop is checked like any request


class Recorder:
    def __init__(self, store: Store, gap: float = 1.0):
        self.store, self.gap = store, gap
        self.lock, self.last = threading.Lock(), 0.0
        self.opener = urllib.request.build_opener(NoRedirect)

    def record(self, method: str, url: str, body: bytes, headers: dict) -> str:
        if not may_fetch(method, url):
            return 'refused'
        kind, exact = keys(method, url, body)
        with self.lock:
            if (self.store.folder / kind / f'{exact}.json').exists():
                return 'have'
            if self.store.count(kind) >= PER_KIND:
                return 'enough'
            time.sleep(max(0.0, self.last + self.gap - time.monotonic()))
            began = time.monotonic()
            status, answer_headers, answer = self.fetch(method, url, body, headers)
            self.last = time.monotonic()
            asked = asked_date(url, body)
            self.store.save(kind, exact, {'method': method, 'url': url, 'status': status, 'headers': answer_headers,
                                          'recorded_at': time.time(), 'asked': asked.isoformat() if asked else None,
                                          'elapsed': round(self.last - began, 3)}, answer)
        return f'recorded {status}'

    def fetch(self, method, url, body, headers):
        send = {k: v for k, v in headers.items() if k.lower() in ('user-agent', 'accept', 'content-type')}
        send['Accept-Encoding'] = 'identity'
        request = urllib.request.Request(url, data=body or None, headers=send, method=method)
        try:
            try:
                response = self.opener.open(request, timeout=40)
            except urllib.error.HTTPError as error:
                response = error
            with response:
                answer = response.read(MAX_BODY + 1)
                if len(answer) > MAX_BODY:
                    return 502, {}, b''
                if response.headers.get('Content-Encoding') == 'gzip':
                    answer = gzip.decompress(answer)
                kept = {k: v for k, v in response.headers.items() if k.lower() not in HOP_BY_HOP}
                if 'Location' in response.headers:
                    kept['Location'] = urljoin(url, response.headers['Location'])
                return response.status if hasattr(response, 'status') else response.code, kept, answer
        except (OSError, http.client.HTTPException, ValueError) as error:
            # A source that fails is recorded as failing, so the copy behaves as the server does then.
            return 502, {}, json.dumps({'testcopy': f'the source failed: {type(error).__name__}'}).encode()


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__('localhost', timeout=120)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def body(self) -> bytes:
        return self.rfile.read(int(self.headers.get('Content-Length') or 0))

    def answer(self, status: int, headers: dict, body: bytes, how: str):
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('X-Testcopy', how)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def handle_any(self):
        url, body = self.headers.get(HEADER, ''), self.body()
        if not url:
            return self.answer(400, {}, b'no address', 'refused')
        self.server.respond(self, url, body)

    do_GET = do_POST = do_HEAD = do_PUT = do_DELETE = do_OPTIONS = do_PATCH = handle_any


class Replay(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, address, store, log_path: Path, recorder: str = None):
        super().__init__(address, Handler)
        self.store, self.log_path, self.recorder = store, log_path, recorder
        self.lock, self.cache = threading.Lock(), {}

    def note(self, how: str, method: str, url: str):
        with self.lock, self.log_path.open('a', encoding='utf-8') as log:
            log.write(f'{int(time.time())}\t{how}\t{method}\t{url[:300]}\n')

    def ask_recorder(self, handler, url, body):
        connection = UnixConnection(self.recorder)
        try:
            headers = {k: v for k, v in handler.headers.items() if k.lower() not in ('host', 'content-length')}
            connection.request(handler.command, '/', body=body, headers=headers)
            connection.getresponse().read()
        except OSError as error:
            self.note('recorder-down', handler.command, f'{url} {type(error).__name__}')
        finally:
            connection.close()

    def respond(self, handler, url: str, body: bytes):
        method = handler.command
        if host_refused(urlsplit(url).hostname or ''):
            self.note('refused', method, url)
            return handler.answer(403, {}, b'{"testcopy":"refused"}', 'refused')
        kind, exact = keys(method, url, body)
        if self.recorder and not (self.store.folder / kind / f'{exact}.json').exists():
            self.ask_recorder(handler, url, body)
        found = self.store.find(kind, exact)
        if not found:
            self.note('missing', method, f"{url} {' '.join(body.decode('utf-8', 'replace').split())[:200]}")
            return handler.answer(504, {}, b'{"testcopy":"no recording"}', 'missing')
        meta, data, how = found
        # As slow as the source was, so a slow source holds the server's threads here too (not while recording: the
        # source itself was just waited for).
        if not self.recorder:
            time.sleep(min(meta.get('elapsed', 0.0), 60.0))
        now, day = time.time(), asked_date(url, body)
        # Moving the times of a large answer costs CPU the server under test should have: kept for half a minute.
        key = (kind, exact, day, int(now // 30))
        moved = self.cache.get(key)
        if moved is None:
            moved = moved_body(data, meta, day, now)
            if how == 'fallback':
                moved = under_asked_ids(moved, body)
            if len(self.cache) > 200:
                self.cache.clear()
            self.cache[key] = moved
        self.note(how, method, url)
        handler.answer(meta['status'], meta['headers'], moved, how)


class RecordServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, path, recorder: Recorder):
        super().__init__(path, Handler)
        self.recorder = recorder

    def respond(self, handler, url: str, body: bytes):
        outcome = self.recorder.record(handler.command, url, body, dict(handler.headers))
        print(time.strftime('%T'), outcome, handler.command, url[:200], flush=True)
        handler.answer(200, {}, outcome.encode(), 'record')

    def get_request(self):
        request, _ = super().get_request()
        return request, ('unix', 0)


def report(path: Path):
    counts, missing = {}, {}
    for line in path.read_text(encoding='utf-8').splitlines() if path.exists() else []:
        _, how, method, url = line.split('\t', 3)
        counts[how] = counts.get(how, 0) + 1
        if how in ('missing', 'refused'):
            parts = urlsplit(url.split(' ')[0])
            name = f'{how:8} {method} {parts.hostname}{parts.path}'
            missing[name] = missing.get(name, 0) + 1
    print('  '.join(f'{how}: {n}' for how, n in sorted(counts.items())) or 'nothing asked yet')
    for name, n in sorted(missing.items(), key=lambda item: -item[1])[:15]:
        print(f'  {n:5} {name}')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    serve = commands.add_parser('serve')
    serve.add_argument('--listen', default='127.0.0.1:8900')
    serve.add_argument('--recordings', type=Path, required=True)
    serve.add_argument('--log', type=Path, required=True)
    serve.add_argument('--recorder')
    record = commands.add_parser('record')
    record.add_argument('--socket', required=True)
    record.add_argument('--recordings', type=Path, required=True)
    commands.add_parser('report').add_argument('log', type=Path)
    args = parser.parse_args()
    if args.command == 'report':
        return report(args.log)
    if args.command == 'record':
        server = RecordServer(args.socket, Recorder(Store(args.recordings)))
    else:
        host, port = args.listen.split(':')
        server = Replay((host, int(port)), Store(args.recordings), args.log, args.recorder)
    server.serve_forever()


if __name__ == '__main__':
    sys.exit(main())
