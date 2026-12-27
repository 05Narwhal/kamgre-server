#!/usr/bin/env python3
"""One call of each kind of API request, against the test copy only: `exercise.py http://127.0.0.1:8180`.

Prints one line per call and fails when the server itself fails (no answer, or a 500)."""
import json
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

SLOVENIA = 'bbox=13.3,45.4,16.6,46.9'
LJUBLJANA = {'name': 'Ljubljana', 'latitude': 46.0581, 'longitude': 14.5106}
TOWNS = ({'name': 'Maribor', 'latitude': 46.5621, 'longitude': 15.6577}, {'name': 'Kranj', 'latitude': 46.2397, 'longitude': 14.3556})


class Copy:
    def __init__(self, base: str):
        parts = urlsplit(base)
        if parts.hostname not in ('127.0.0.1', 'localhost'):
            sys.exit(f'refusing {base}: only the test copy on this machine is exercised')
        self.base, self.calls, self.failed = base.rstrip('/') + '/api/v1/', 0, 0
        # No proxy from the environment may carry these anywhere else.
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def call(self, path: str, body: dict = None):
        self.calls += 1
        headers = {'CF-Connecting-IP': f'10.77.{self.calls % 250}.1', 'Content-Type': 'application/json'}
        request = urllib.request.Request(self.base + path, json.dumps(body).encode() if body is not None else None, headers)
        try:
            with self.opener.open(request, timeout=90) as response:
                status, data = response.status, response.read()
        except urllib.error.HTTPError as error:
            status, data = error.code, error.read()
        except OSError as error:
            status, data = 0, str(error).encode()
        bad = status == 0 or status == 500
        self.failed += bad
        print(f'  {status:3} {len(data):9} B  {"POST" if body is not None else "GET "} {path[:90]}{"   <-- FAILED" if bad else ""}')
        try:
            return json.loads(data).get('data') if status == 200 else None
        except (ValueError, AttributeError):
            return None


def main(base: str) -> int:
    copy = Copy(base)
    for path in ('health', 'capabilities', 'locale', f'stops?{SLOVENIA}', f'vehicles?{SLOVENIA}', f'rentals?{SLOVENIA}', 'alerts',
                 'rail/works', 'rail/lines', 'pricing/catalog', 'statistics/overview', 'statistics/routes', 'statistics/trains',
                 'places?q=Celje', 'places?q=Slovenska%20cesta'):
        copy.call(path)
    stops = []
    for name in ('Ljubljana', 'Zidani%20Most'):  # the second is a railway station, for a train's board
        found = copy.call(f'places?q={name}&scope=stations') or []
        stops += [stop for place in found for stop in (place.get('stopIds') or [place.get('stopId') or place.get('id')]) if stop][:2]
    for stop in stops:
        board = copy.call(f'stops/{quote(stop, safe=":")}/board') or {}
        for row in (board.get('items') or [])[:2]:
            if row.get('tripId'):
                copy.call(f'trips/{quote(row["tripId"], safe=":")}')
            if row.get('routeId'):
                copy.call(f'lines/{quote(row["routeId"], safe=":")}')
            if str(row.get('trainNumber') or '').isdigit():
                copy.call(f'trains/{row["trainNumber"]}')
    when = (datetime.now(ZoneInfo('Europe/Ljubljana')) + timedelta(hours=1)).replace(microsecond=0).isoformat()
    for town in TOWNS:
        copy.call('journeys', {'origin': LJUBLJANA, 'destination': town, 'dateTime': when, 'timeMode': 'departAt', 'modes': ['walk', 'bus', 'rail']})
    print(f'  {copy.calls} calls, {copy.failed} failed')
    return 1 if copy.failed else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else 'http://127.0.0.1:8180'))
