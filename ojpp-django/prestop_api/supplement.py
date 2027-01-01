"""Timetables OTP has wrong, read from the operator's own GTFS.

OTP's Kranj city buses (feed MOKranj) come from a broken rebuild of the operator's GTFS: 5 of its
26 routes and ~65 of ~450 trips. The realtime feed follows the operator's full timetable, so its
buses ran trips OTP did not know: no line drawn, no stops, a line guessed from stops (wrong) and
positions that looked off their route. The operator publishes the full file (Ridango, the same one
gtfs-generators/kranj/fix_gtfs.py rebuilds), so trips, lines and stop boards of these feeds are
built here from it, in the shapes OTP returns, and fed through the same code (trips.py, sources.py).
OTP cannot take these feeds, so city_journeys.py adds their runs to its journeys.

Timetables nobody publishes as GTFS any more are kept by hand in `data/gtfs/<feedId>/` (GTFS text files,
ids as in OTP's feed so stops and lines keep theirs) and read the same way: Sevnica's file expired on
2026-06-24, so its city bus vanished, while the municipality's page lists the timetable valid from
1. 9. 2026 (see data/gtfs/README.md).

A folder with a `replaces.txt` (route_id,mode) is a correction of OTP's feed of the same id, not a replacement:
OTP keeps the feed's stops, lines and runs, and only the runs in the folder are read here. Mode `replace`: on a
day the folder runs that line, OTP's runs of the line are dropped (Koper's line 9 on working days goes another way
than OTP has it); `add`: the folder's runs come on top of OTP's (two of Koper's line 2 runs OTP lacks); `all`: OTP's
runs of the line are dropped on every day of the folder's dates, whether the folder runs it that day or not (Postojna's
school runs, which OTP also runs through the school holidays).

The correction of the national feed (`data/gtfs/IJPP`, mode `add`; scripts/build-trains-hzpp.py) holds whole trains it
lacks: its stops may be new to OTP (national_stops), its runs are trains, drawn and found by number like the feed's
(rail_runs, scheduled.py), and it yields to the feed (feed_lists).

A folder with a `fills.txt` (route_id) is not a feed of its own: its runs of those lines join the operator's file of the
same id (Kranj's), on the days that file runs none of the line. Ridango's Kranj file has no Sunday service, while Arriva's
timetable runs line 15 on Sundays and holidays (NEP, 10 runs) and OTP's older copy has them (Nov 2026).

Lines that are no bus and no train (the coast boat, the castle funicular, the Pohorje cable car) are folders too, told by
their `route_type` (VEHICLE_TYPES; spec KG5). They follow only their own shapes and nothing live is ever expected of
them (mapping.OWN_WAY). One that runs on demand (`frequencies.txt`) has opening hours, never departures: its trips are
kept apart (`frequent`), so no board row, run or journey is made from them. `season.txt` (route_id, start_date,
end_date) says when a line that does not run all year runs.
"""
import csv
import io
import logging
import time
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable, Optional
from zoneinfo import ZoneInfo

import requests
from django.conf import settings

from .upstream import USER_AGENT, Cached, UpstreamError

logger = logging.getLogger(__name__)
LOCAL = ZoneInfo('Europe/Ljubljana')
LIMIT = 16 * 1024 * 1024
LOCAL_GTFS = Path(__file__).resolve().parent / 'data' / 'gtfs'
NATIONAL = 'IJPP'  # the correction of the national feed: whole trains it lacks

# Line colours the operator's file lacks (gtfs-generators/kranj/fix_gtfs.py).
KRANJ_COLORS = {'1': '00AEEF', '2': 'FFF200', '3': 'A54786', '4': 'EC008C', '5': '231F20', '6': '00A650',
                '7': 'F5821F', '11': '806B64', '14': '81D4F7'}


# GTFS route_type -> the mode OTP would give it, and what it really is (contract `vehicle`; `mode` keeps its values).
VEHICLE_TYPES = {'4': ('BUS', 'ferry'), '6': ('CABLE_CAR', 'cableCar'), '7': ('FUNICULAR', 'funicular')}

FOLDER_CHECK = 10  # s between looks into LOCAL_GTFS: owns() asks for every vehicle and trip (900 per vehicle update)
_folder: dict = {'at': float('-inf'), 'value': ({}, {})}


def feeds() -> dict[str, str]:
    """feedId -> GTFS zip URL, or the directory of a hand-kept feed ('' turns a feed off)."""
    out = {}
    url = getattr(settings, 'PRESTOP_KRANJ_GTFS_URL', '')
    if url:
        out['MOKranj'] = url
    if getattr(settings, 'PRESTOP_LOCAL_GTFS', True):
        out.update(_hand_kept())
    return out


def _folders() -> tuple[dict[str, str], dict[str, str]]:
    """(hand-kept feeds, fills of an operator's file): feedId -> directory."""
    if time.monotonic() - _folder['at'] >= FOLDER_CHECK:
        found = [d for d in sorted(LOCAL_GTFS.iterdir()) if (d / 'trips.txt').is_file()] if LOCAL_GTFS.is_dir() else []
        _folder.update(at=time.monotonic(), value=({d.name: str(d) for d in found if not (d / 'fills.txt').is_file()},
                                                   {d.name: str(d) for d in found if (d / 'fills.txt').is_file()}))
    return _folder['value']


def _hand_kept() -> dict[str, str]:
    return _folders()[0]


def _fills() -> dict[str, str]:
    """Folders whose runs join the operator's file of the same feed (fills.txt), when local feeds are on."""
    return _folders()[1] if getattr(settings, 'PRESTOP_LOCAL_GTFS', True) else {}


def _local_zip(folder: str) -> bytes:
    """A hand-kept feed's text files as a GTFS zip."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        for f in sorted(Path(folder).glob('*.txt')):
            z.write(f, f.name)
    return buf.getvalue()


# ---------------------------------------------------------------- names (as fix_gtfs.py makes them)

def short_name(short: str, long: str) -> str:
    """'PROGA 1: …' -> '1'; a four-digit code is its middle two digits ('4153' -> '15', '4010' -> '1')."""
    if long.startswith('PROGA '):
        return long.split(':')[0].replace('PROGA ', '').strip()
    if len(short) == 4 and short[1:3].isdigit():
        return str(int(short[1:3]))
    return short


def long_name(long: str) -> str:
    """'PROGA 1: Kranj kolodvor-Qlandia' -> 'Kranj kolodvor - Qlandia'."""
    if ':' in long:
        long = long.split(':', 1)[1].strip()
    return ' - '.join(p.strip() for p in long.split('-') if p.strip()) if '-' in long else long.strip()


def seconds(hms: str) -> Optional[int]:
    """GTFS time ('25:10:00' past midnight) -> seconds after the service day's start."""
    try:
        h, m, s = (int(x) for x in hms.strip().split(':'))
    except ValueError:
        return None
    return h * 3600 + m * 60 + s


def day_start(day: date) -> int:
    """Unix time a service day's times count from, OTP's `serviceDay`: local noon less 12 h, as GTFS has it (midnight,
    but on the two mornings the clock changes an hour off it)."""
    return int(datetime(day.year, day.month, day.day, 12, tzinfo=LOCAL).timestamp()) - 12 * 3600


# ---------------------------------------------------------------- loading

def _rows(z: zipfile.ZipFile, name: str) -> list[dict]:
    if name not in z.namelist():
        return []
    return list(csv.DictReader(io.TextIOWrapper(z.open(name), 'utf-8-sig')))


def parse(feed: str, data: bytes) -> dict:
    """A GTFS zip -> routes, trips, stops, shapes and services, ids prefixed with the feed."""
    z = zipfile.ZipFile(io.BytesIO(data))
    q = lambda raw: f'{feed}:{raw}'  # noqa: E731
    agencies = {a['agency_id']: a for a in _rows(z, 'agency.txt')}
    stops = {}
    for s in _rows(z, 'stops.txt'):
        try:
            stops[q(s['stop_id'])] = {'gtfsId': q(s['stop_id']), 'name': s['stop_name'].strip(), 'lat': float(s['stop_lat']), 'lon': float(s['stop_lon']),
                                      **({'approximate': True} if s.get('approximate') == '1' else {})}
        except (KeyError, ValueError):
            continue
    seasons = {q(r['route_id']): {'from': _iso(r['start_date']), 'to': _iso(r['end_date'])} for r in _rows(z, 'season.txt') if r.get('route_id')}
    # Columns and files GTFS lacks: what a stop was called before (the search still finds it), and the days whose times
    # are the line's regular hours, carried on while the operator has published no calendar for them.
    former = {q(s['stop_id']): s['former_name'].strip() for s in _rows(z, 'stops.txt') if (s.get('former_name') or '').strip()}
    regular = {q(r['route_id']): {'from': _iso(r['start_date']), 'to': _iso(r['end_date']), 'remindAfter': _iso(r['remind_after'])}
               for r in _rows(z, 'regular.txt') if r.get('route_id')}
    routes = {}
    for r in _rows(z, 'routes.txt'):
        name = short_name(r.get('route_short_name') or '', r.get('route_long_name') or '')
        color = (KRANJ_COLORS.get(name) if feed == 'MOKranj' else None) or r.get('route_color') or None
        agency = agencies.get(r.get('agency_id') or '') or next(iter(agencies.values()), {})
        mode, vehicle = VEHICLE_TYPES.get(r.get('route_type') or '', ('RAIL' if r.get('route_type') == '2' else 'BUS', None))
        routes[q(r['route_id'])] = {
            'gtfsId': q(r['route_id']), 'shortName': name, 'longName': long_name(r.get('route_long_name') or ''),
            'mode': mode, **({'vehicle': vehicle} if vehicle else {}),
            **({'season': seasons[q(r['route_id'])]} if q(r['route_id']) in seasons else {}),
            'color': color,
            'agency': {'gtfsId': q(agency.get('agency_id') or 'unknown'), 'name': agency.get('agency_name') or '', 'url': agency.get('agency_url') or ''},
        }
    shapes: dict[str, list] = {}
    for p in _rows(z, 'shapes.txt'):
        try:
            shapes.setdefault(p['shape_id'], []).append((int(p['shape_pt_sequence']), float(p['shape_pt_lon']), float(p['shape_pt_lat'])))
        except (KeyError, ValueError):
            continue
    shapes = {k: [[round(lon, 6), round(lat, 6)] for _, lon, lat in sorted(v)] for k, v in shapes.items()}
    times: dict[str, list] = {}
    for st in _rows(z, 'stop_times.txt'):
        arr, dep = seconds(st.get('arrival_time') or ''), seconds(st.get('departure_time') or '')
        if arr is None and dep is None:
            continue
        times.setdefault(q(st['trip_id']), []).append({
            'stopId': q(st['stop_id']), 'sequence': int(st['stop_sequence']), 'arrival': arr if arr is not None else dep,
            'departure': dep if dep is not None else arr, 'pickup': st.get('pickup_type') == '1', 'dropoff': st.get('drop_off_type') == '1',
            # Where the run goes from this call on (a boat calling at Izola three times).
            **({'headsign': st['stop_headsign'].strip()} if st.get('stop_headsign') else {})})
    # Opening hours of a line that runs on demand: trip id -> [(from, to, headway, condition), ...] in s of the service
    # day. Headway 0: non-stop, no interval published (the cable car). `only_if` ('ski_closed'): it runs so only then.
    windows: dict[str, list] = {}
    for f in _rows(z, 'frequencies.txt'):
        start, end = seconds(f.get('start_time') or ''), seconds(f.get('end_time') or '')
        if start is None or end is None or end <= start or not (f.get('headway_secs') or '').isdigit():
            continue
        windows.setdefault(q(f['trip_id']), []).append((start, end, int(f['headway_secs']), f.get('only_if') or ''))
    trips, frequent = {}, {}
    for t in _rows(z, 'trips.txt'):
        tid, rid = q(t['trip_id']), q(t['route_id'])
        stoptimes = sorted((s for s in times.get(tid, []) if s['stopId'] in stops), key=lambda s: s['sequence'])
        if rid not in routes or len(stoptimes) < 2:
            continue
        direction = int(t['direction_id']) if (t.get('direction_id') or '') in ('0', '1') else None
        trip = {'id': tid, 'routeId': rid, 'serviceId': t['service_id'], 'headsign': long_name(t.get('trip_headsign') or ''),
                'directionId': direction, 'shapeId': t.get('shape_id') or '', 'stops': stoptimes}
        if tid in windows:
            frequent[tid] = {**trip, 'windows': sorted(windows[tid])}
        else:
            trips[tid] = trip
    calendar = {}
    for c in _rows(z, 'calendar.txt'):
        days = [c.get(d) == '1' for d in ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')]
        calendar[c['service_id']] = (c['start_date'], c['end_date'], days)
    exceptions: dict[tuple[str, str], bool] = {}
    for d in _rows(z, 'calendar_dates.txt'):
        exceptions[(d['service_id'], d['date'])] = d.get('exception_type') == '1'
    replaces = {q(r['route_id']): (r.get('mode') or 'replace').strip() for r in _rows(z, 'replaces.txt') if r.get('route_id')}
    fills = {q(r['route_id']) for r in _rows(z, 'fills.txt') if r.get('route_id')}
    return {'feed': feed, 'routes': routes, 'trips': trips, 'frequent': frequent, 'stops': stops, 'shapes': shapes, 'calendar': calendar,
            'exceptions': exceptions, 'formerNames': former, 'regular': regular, **_index(trips, frequent), 'replaces': replaces, 'fills': fills}


def _iso(day: str) -> str:
    return datetime.strptime(day, '%Y%m%d').date().isoformat()


def _index(trips: dict, frequent: Optional[dict] = None) -> dict:
    by_stop: dict[str, list[tuple[str, int]]] = {}
    stop_routes: dict[str, set] = {}
    for tid, t in trips.items():
        for i, s in enumerate(t['stops']):
            by_stop.setdefault(s['stopId'], []).append((tid, i))
            stop_routes.setdefault(s['stopId'], set()).add(t['routeId'])
    for t in (frequent or {}).values():
        for s in t['stops']:
            stop_routes.setdefault(s['stopId'], set()).add(t['routeId'])
    return {'byStop': by_stop, 'stopRoutes': stop_routes}


def _all(feed: dict) -> list[dict]:
    """A feed's runs and its templates of a line run on demand: what says which lines go where."""
    return [*feed['trips'].values(), *(feed.get('frequent') or {}).values()]


def fill(base: dict, extra: dict) -> dict:
    """The operator's file with a fills folder's runs of the lines in its fills.txt, on each day the file runs none of
    that line: should the operator publish such runs again, theirs win day by day (services renamed `fill-<id>`)."""
    ns = lambda sid: f'fill-{sid}'  # noqa: E731
    calendar = {**base['calendar'], **{ns(sid): cal for sid, cal in extra['calendar'].items()}}
    exceptions = {**base['exceptions'], **{(ns(sid), d): v for (sid, d), v in extra['exceptions'].items()}}
    last = max([c[1] for c in base['calendar'].values()] + [d for (_, d), v in base['exceptions'].items() if v], default='')
    trips = dict(base['trips'])
    for route in extra['fills']:
        own = {t['serviceId'] for t in base['trips'].values() if t['routeId'] == route}
        for sid in {t['serviceId'] for t in extra['trips'].values() if t['routeId'] == route}:
            cal = extra['calendar'].get(sid)
            start = min(([cal[0]] if cal else []) + [d for (s, d) in extra['exceptions'] if s == sid], default='')
            day = datetime.strptime(start, '%Y%m%d').date() if start else None
            while day is not None and day.strftime('%Y%m%d') <= last:
                if runs(extra, sid, day) and any(runs(base, b, day) for b in own):
                    exceptions[(ns(sid), day.strftime('%Y%m%d'))] = False
                day += timedelta(days=1)
        for tid, t in extra['trips'].items():
            if t['routeId'] == route and tid not in trips:
                trips[tid] = {**t, 'serviceId': ns(t['serviceId']), 'shapeId': ns(t['shapeId']) if t['shapeId'] else ''}
    routes = {**{rid: r for rid, r in extra['routes'].items() if rid in extra['fills']}, **base['routes']}
    stops = {**extra['stops'], **base['stops']}
    shapes = {**base['shapes'], **{ns(k): v for k, v in extra['shapes'].items()}}
    return {**base, 'routes': routes, 'trips': trips, 'stops': stops, 'shapes': shapes, 'calendar': calendar,
            'exceptions': exceptions, **_index(trips, base.get('frequent'))}


def _load() -> dict[str, dict]:
    out = {}
    for feed, url in feeds().items():
        try:
            if not url.startswith(('http://', 'https://')):
                out[feed] = parse(feed, _local_zip(url))
                continue
            with requests.get(url, timeout=(5, 60), stream=True, headers={'User-Agent': USER_AGENT}) as resp:
                if resp.status_code != 200:
                    raise UpstreamError(f'{url} returned HTTP {resp.status_code}')
                data = resp.raw.read(LIMIT + 1, decode_content=True)
            if len(data) > LIMIT:
                raise UpstreamError(f'{url} exceeds {LIMIT} bytes')
            out[feed] = parse(feed, data)
            if feed in _fills():
                try:
                    out[feed] = fill(out[feed], parse(feed, _local_zip(_fills()[feed])))
                except (zipfile.BadZipFile, KeyError, ValueError, OSError) as e:
                    logger.warning('Fills for %s failed: %r', feed, e)
        except (requests.RequestException, zipfile.BadZipFile, KeyError, ValueError, OSError, UpstreamError) as e:
            logger.warning('Supplementary GTFS %s failed: %r', feed, e)
    if feeds() and not out:
        raise UpstreamError('no supplementary GTFS loaded')
    return out


gtfs = Cached(_load, ttl=6 * 3600, max_stale=7 * 24 * 3600, revalidate=6 * 3600)


def _feeds() -> dict[str, dict]:
    """Loaded feeds; empty while none is configured or loadable (callers fall back to OTP)."""
    if not feeds():
        return {}
    try:
        return _yielding(gtfs.get().value)
    except UpstreamError:
        return {}


_listed: frozenset = frozenset()  # train numbers the national feed lists itself (feed_lists)
_yield: dict = {'of': None, 'listed': None, 'value': None}


def feed_lists(numbers: Iterable[str]) -> None:
    """The train numbers the national feed lists (sources._load_patterns): the national correction's train of one of
    them is dropped everywhere, or it would stand twice."""
    global _listed
    _listed = frozenset(numbers)


def _yielding(feeds: dict) -> dict:
    """`feeds` without the national correction's trains the feed lists. The same object while neither changes: callers
    key what they work out by it (city_journeys._feeds)."""
    if NATIONAL not in feeds or not _listed:
        return feeds
    if _yield['of'] is not feeds or _yield['listed'] != _listed:
        from . import sz
        feed = feeds[NATIONAL]
        gone = {rid for rid, r in feed['routes'].items() if sz.train_parts(r['shortName'])[1] in _listed}
        trips = {tid: t for tid, t in feed['trips'].items() if t['routeId'] not in gone}
        # `replaces` stays whole: a correction without it would read as a replacement of the whole national feed.
        kept = {**feed, 'routes': {rid: r for rid, r in feed['routes'].items() if rid not in gone}, 'trips': trips,
                **_index(trips, feed.get('frequent'))}
        _yield.update(of=feeds, listed=_listed, value={**feeds, NATIONAL: kept} if gone else feeds)
    return _yield['value']


def has_line(route_id: str) -> bool:
    """Whether a feed read here (a correction too) has the line."""
    return any(route_id in feed['routes'] for feed in _feeds().values())


def _feed_of(gtfs_id: str) -> Optional[dict]:
    """The feed read here that answers for an id: a correction (replaces.txt) only for its own runs."""
    feed = _feeds().get(gtfs_id.split(':', 1)[0]) if ':' in gtfs_id else None
    if feed is not None and feed.get('replaces') and _trip(feed, gtfs_id) is None:
        return None
    return feed


def whole(feeds: dict) -> dict:
    """The feeds that replace OTP's of the same id (not corrections)."""
    return {name: f for name, f in feeds.items() if not f.get('replaces')}


def _correction(gtfs_id: str) -> Optional[dict]:
    feed = _feeds().get(gtfs_id.split(':', 1)[0]) if ':' in (gtfs_id or '') else None
    return feed if feed is not None and feed.get('replaces') else None


def replaced(route_id: Optional[str], day: date) -> bool:
    """Whether OTP's runs of a line on a service day are swapped for a correction's own (mode `replace`, on a day the
    correction runs that line; mode `all`, on any day of the correction's dates)."""
    feed = _correction(route_id or '')
    mode = feed['replaces'].get(route_id) if feed is not None else None
    if mode == 'all':
        key = day.strftime('%Y%m%d')
        return any(cal[0] <= key <= cal[1] for cal in feed['calendar'].values())
    if mode != 'replace':
        return False
    return any(t['routeId'] == route_id and runs(feed, t['serviceId'], day) for t in feed['trips'].values())


def superseded(trip_id: str, route_id: Optional[str], day: date, known: bool = True) -> bool:
    """A live bus's run that a correction leaves with no board row and no trip page (N3, 6 Nov): OTP's run of a line
    the correction replaces on that service day (corrected_board drops its calls), or a run OTP does not know (`known`
    False) on a line the correction answers for. The correction's own runs are never superseded."""
    feed = _correction(route_id or '')
    if feed is None or not trip_id or _trip(feed, trip_id) is not None:
        return False
    if route_id not in feed['routes'] and route_id not in feed['replaces']:
        return False
    return not known or replaced(route_id, day)


def leg_replaced(leg: dict) -> bool:
    """A journey leg (OTP's) riding a run a correction replaces (supplement.replaced), by the day it starts."""
    at = (leg.get('start') or {}).get('scheduledTime') or ''
    try:
        day = datetime.fromisoformat(at).astimezone(LOCAL).date()
    except ValueError:
        return False
    return replaced((leg.get('route') or {}).get('gtfsId'), day)


def owns(gtfs_id: str) -> bool:
    """Whether a trip, route or stop id belongs to a feed read here (when it loaded)."""
    return _feed_of(gtfs_id) is not None


def off_road(stop_id: str) -> bool:
    """A boat pier or a lift station: only a timetable read here has it, so the gateway is given its position and not
    its id (it answers LOCATION_NOT_FOUND to an id it does not know)."""
    feed = _feed_of(stop_id)
    return bool(feed) and any(feed['routes'][rid].get('vehicle') for rid in feed['stopRoutes'].get(stop_id, ()))


def stale(trip_id: str) -> bool:
    """A trip OTP names under a feed read here that the feed does not have: OTP's older table of that feed (Ptuj,
    Nov 2026), with times the operator no longer runs and no trip page."""
    feed = _feed_of(trip_id or '')
    return feed is not None and _trip(feed, trip_id) is None


# OTP's copy of a feed can merge versions of the operator's file and prefix a trip id two of them share with the
# version ('MOKranj:3_xfpW3oZOcB_155115', Kranj line 1, 19-20 Oct 2026); the realtime feed then names the run so, and
# the file read here has it by its plain id, same stops and times.
def _trip(feed: dict, trip_id: str) -> Optional[dict]:
    t = feed['trips'].get(trip_id)
    if t is None:
        prefix, _, raw = trip_id.partition(':')
        version, sep, rest = raw.partition('_')
        t = feed['trips'].get(f'{prefix}:{rest}') if sep and version.isdigit() else None
    return t


def with_own_ids(index: dict) -> dict:
    """Trip updates (trip id -> update) with each one named by OTP's prefixed id filed under the file's id too
    ('oldId': the feed's), unless the feed names that run by the file's id as well."""
    for trip_id, update in list(index.items()):
        feed = _feed_of(trip_id)
        t = feed and trip_id not in feed['trips'] and _trip(feed, trip_id)
        if t and t['id'] not in index:
            index[t['id']] = {**update, 'trip': {**update['trip'], 'tripId': t['id']}, 'oldId': trip_id}
    return index


def runs(feed: dict, service_id: str, day: date) -> bool:
    key = day.strftime('%Y%m%d')
    if (service_id, key) in feed['exceptions']:
        return feed['exceptions'][(service_id, key)]
    cal = feed['calendar'].get(service_id)
    return bool(cal) and cal[0] <= key <= cal[1] and cal[2][day.weekday()]


# ---------------------------------------------------------------- what GTFS cannot say

def other_names(stop_id: str) -> list[str]:
    """What else a boat's, funicular's or cable car's station is found by: its former name and its lines' names, for
    "Spodnja postaja" says neither which lift it is. Empty for every other stop."""
    for feed in _feeds().values():
        rids = feed['stopRoutes'].get(stop_id)
        if rids and any(feed['routes'][r].get('vehicle') for r in rids):
            former = feed['formerNames'].get(stop_id)
            return ([former] if former else []) + [feed['routes'][r]['longName'] for r in sorted(rids)]
    return []


def regular_hours(route_ids: Iterable[str], day: date) -> Optional[int]:
    """The year of `day` when one of these lines only has its regular hours for it (no calendar published), else None."""
    wanted, key = set(route_ids), day.isoformat()
    for feed in _feeds().values():
        for rid, span in feed['regular'].items():
            if rid in wanted and span['from'] <= key <= span['to']:
                return day.year
    return None


def regular_stop(stop_ids: Iterable[str], day: date) -> Optional[int]:
    """regular_hours of the lines at these stops."""
    ids = set(stop_ids)
    return regular_hours({r for feed in _feeds().values() for s, rids in feed['stopRoutes'].items() if s in ids for r in rids}, day)


# ---------------------------------------------------------------- OTP-shaped records

def _stop(feed: dict, stop_id: str) -> dict:
    return dict(feed['stops'][stop_id])


def routes() -> dict[str, dict]:
    """Routes of every loaded feed, as sources._load_routes keeps OTP's."""
    out = {}
    for feed in whole(_feeds()).values():
        for rid, r in feed['routes'].items():
            agency = r['agency']
            heads = sorted({(t['directionId'], t['headsign']) for t in _all(feed) if t['routeId'] == rid}, key=lambda x: (x[0] is None, x[0] or 0, x[1]))
            out[rid] = {**r, 'agencyId': agency['gtfsId'], 'agencyName': agency['name'], 'agencyUrl': agency['url'],
                        'patterns': [{'directionId': d, 'headsign': h} for d, h in heads]}
    return out


def corrected() -> dict[str, dict]:
    """OTP's lines that a correction changes, by id: the correction's own record of each (its runs are `corrected_route`'s)."""
    return {rid: r for feed in _feeds().values() if feed.get('replaces') for rid, r in feed['routes'].items()}


def stops() -> list[dict]:
    """Stops with the routes serving them, in the shape of sources.STOPS_Q's."""
    out = []
    for feed in whole(_feeds()).values():
        for sid, rids in feed['stopRoutes'].items():
            out.append({**_stop(feed, sid), 'vehicleMode': 'BUS', 'platformCode': None, 'parentStation': None,
                        'routes': [{'gtfsId': rid, 'mode': feed['routes'][rid]['mode'], 'agency': {'gtfsId': feed['routes'][rid]['agency']['gtfsId']},
                                    **({'vehicle': feed['routes'][rid]['vehicle']} if feed['routes'][rid].get('vehicle') else {})} for rid in sorted(rids)]})
    return out


def added_lines() -> dict[str, list[dict]]:
    """Stop id -> the lines a correction's runs add there (in sources.STOPS_Q's `routes` shape): OTP's stop keeps its
    own and gains these (Koper's PH Sonce gets line 9)."""
    out: dict[str, list[dict]] = {}
    for feed in _feeds().values():
        if feed.get('replaces'):
            for sid, rids in feed['stopRoutes'].items():
                out[sid] = [{'gtfsId': rid, 'mode': feed['routes'][rid]['mode'], 'agency': {'gtfsId': feed['routes'][rid]['agency']['gtfsId']}}
                            for rid in sorted(rids)]
    return out


def national_stops() -> list[dict]:
    """The national correction's stops in the shape of sources.STOPS_Q's, each with its lines: those OTP lacks are
    added to its stops (Varaždin), and abroad.reached reads them all."""
    feed = _feeds().get(NATIONAL)
    if not feed:
        return []
    lines = added_lines()
    return [{**_stop(feed, sid), 'vehicleMode': 'RAIL', 'platformCode': None, 'parentStation': None, 'routes': lines.get(sid, [])}
            for sid in sorted(feed['stopRoutes'])]


def rail_runs(day: date) -> list[dict]:
    """The national correction's trains of service day `day`, as scheduled.py's timetable trips."""
    feed = _feeds().get(NATIONAL)
    if not feed:
        return []
    base = day_start(day)
    out = []
    for t in feed['trips'].values():
        if not runs(feed, t['serviceId'], day):
            continue
        arrivals, departures = [base + s['arrival'] for s in t['stops']], [base + s['departure'] for s in t['stops']]
        out.append({'id': t['id'], 'route': feed['routes'][t['routeId']], 'pattern': _pattern_code(t), 'headsign': t['headsign'],
                    'stops': [_stop(feed, s['stopId']) for s in t['stops']], 'arrivals': arrivals, 'departures': departures,
                    'delays': [None] * len(arrivals), 'scheduledArrivals': list(arrivals), 'scheduledDepartures': list(departures),
                    'serviceDay': base, 'canceled': False})
    return out


def rail_lines() -> list[dict]:
    """The national correction's lines in the shape of raillines._query's answer, one pattern per run of stops with the
    days it runs."""
    feed = _feeds().get(NATIONAL)
    if not feed:
        return []
    out = []
    for rid, route in feed['routes'].items():
        patterns: dict[str, dict] = {}
        for t in feed['trips'].values():
            if t['routeId'] != rid:
                continue
            p = patterns.setdefault(_pattern_code(t), {'code': _pattern_code(t), 'stops': [_stop(feed, s['stopId']) for s in t['stops']],
                                                       'trips': [{'activeDates': []}]})
            p['trips'][0]['activeDates'] += sorted(d for (sid, d), runs_then in feed['exceptions'].items() if sid == t['serviceId'] and runs_then)
        out.append({'gtfsId': rid, 'shortName': route['shortName'], 'mode': route['mode'], 'agency': {'gtfsId': route['agency']['gtfsId']},
                    'patterns': list(patterns.values())})
    return out


def running_stops(days: Iterable[date]) -> set[str]:
    """Stops a trip of a loaded feed serves on any of `days` (stop_audit's empty stops)."""
    days = list(days)
    out = set()
    for feed in _feeds().values():
        live = {t['id'] for t in feed['trips'].values() if any(runs(feed, t['serviceId'], d) for d in days)}
        out |= {sid for sid, at in feed['byStop'].items() if any(tid in live for tid, _ in at)}
        out |= {s['stopId'] for t in (feed.get('frequent') or {}).values() if any(runs(feed, t['serviceId'], d) for d in days) for s in t['stops']}
    return out


def patterns() -> list[dict]:
    """Each distinct run of the loaded feeds as a pattern ({'routeId', 'stops'}), as abroad.reached reads OTP's: a hand-kept
    feed that crosses the border (the Koper - Trst bus) reaches its stops abroad like any service that calls in Slovenia."""
    seen = {(t['routeId'], tuple(s['stopId'] for s in t['stops'])) for feed in _feeds().values() for t in _all(feed)}
    return [{'routeId': route, 'stops': list(ids)} for route, ids in sorted(seen)]


def sequences() -> list[list[str]]:
    """Each distinct run of stops the trips serve, in order (stop directions, stopgroups.directions)."""
    return [list(run) for feed in whole(_feeds()).values() for run in {tuple(s['stopId'] for s in t['stops']) for t in _all(feed)}]


def trip_info(trip_id: str) -> dict:
    """Route, direction and destination of a trip (sources.TripInfo's record); {} when unknown."""
    feed = _feed_of(trip_id)
    t = feed and _trip(feed, trip_id)
    if not t:
        return {}
    return {'routeId': t['routeId'], 'directionId': t['directionId'], 'headsign': t['headsign'],
            'destination': feed['stops'][t['stops'][-1]['stopId']]['name']}


def _pattern_code(t: dict) -> str:
    return f'{t["routeId"]}:{t["directionId"] if t["directionId"] is not None else 0}:{t["shapeId"] or len(t["stops"])}'


def _live_times(t: dict, day: date, update: Optional[dict]) -> list[dict]:
    """The trip's times on `day` in OTP's stoptimesForDate shape, with the realtime feed's delays:
    a stop's own update, else the last one before it carried forward (none before the first)."""
    start = day_start(day)
    by_seq = {}
    if update and (update.get('trip') or {}).get('startDate') in (None, '', day.strftime('%Y%m%d')):
        for u in update.get('updates') or []:
            if u.get('stopSequence') is not None:
                by_seq[int(u['stopSequence'])] = u
            elif u.get('stopId'):
                by_seq.setdefault(u['stopId'], u)
    out, delay = [], None
    for s in t['stops']:
        u = by_seq.get(s['sequence']) or by_seq.get(s['stopId'])
        state = 'SCHEDULED'
        if u:
            if u.get('scheduleRelationship') == 'SKIPPED':
                state = 'CANCELED'
            arr, dep = u.get('arrival') or {}, u.get('departure') or {}
            if arr.get('delay') is not None or dep.get('delay') is not None:
                delay_arr = int(arr['delay']) if arr.get('delay') is not None else int(dep['delay'])
                delay = int(dep['delay']) if dep.get('delay') is not None else delay_arr
            else:
                delay_arr = delay
        else:
            delay_arr = delay
        live = delay is not None or delay_arr is not None
        out.append({'stopPosition': s['sequence'], 'serviceDay': start,
                    'scheduledArrival': s['arrival'], 'scheduledDeparture': s['departure'],
                    'realtimeArrival': s['arrival'] + (delay_arr or 0), 'realtimeDeparture': s['departure'] + (delay or delay_arr or 0),
                    'realtime': live, 'realtimeState': 'UPDATED' if live and state != 'CANCELED' else state})
    if update and (update.get('trip') or {}).get('scheduleRelationship') == 'CANCELED':
        for o in out:
            o['realtimeState'] = 'CANCELED'
    return out


def otp_trip(trip_id: str, day: date, update: Optional[dict] = None) -> Optional[dict]:
    """A trip in the shape of trips.STATIC_FIELDS + TIMES_FIELDS (None when it does not run on `day`)."""
    feed = _feed_of(trip_id)
    t = feed and _trip(feed, trip_id)
    if not t or not runs(feed, t['serviceId'], day):
        return None
    return {
        'gtfsId': trip_id, 'directionId': t['directionId'], 'tripHeadsign': t['headsign'],
        'route': feed['routes'][t['routeId']], 'pattern': {'code': _pattern_code(t)},
        'shapeCoordinates': feed['shapes'].get(t['shapeId']) or [],
        'stoptimes': [{'stopPosition': s['sequence'], 'stop': _stop(feed, s['stopId'])} for s in t['stops']],
        'stoptimesForDate': _live_times(t, day, update),
    }


def otp_route(route_id: str, day: date) -> Optional[dict]:
    """A route in the shape of trips.LINE_Q: one pattern per distinct run of stops, with the day's trips."""
    feed = _feed_of(route_id)
    route = feed and feed['routes'].get(route_id)
    if not route:
        return None
    return {**route, 'patterns': _patterns(feed, route_id, day)}


def corrected_route(route: dict, day: date) -> dict:
    """OTP's route (trips.LINE_Q's shape) with a correction applied: its replaced runs out of the day's trips, the
    correction's own patterns added."""
    rid = route.get('gtfsId') or ''
    feed = _correction(rid)
    if feed is None or rid not in feed['routes']:
        return route
    patterns = route.get('patterns') or []
    if replaced(rid, day):
        patterns = [{**p, 'tripsForDate': []} for p in patterns]
    # A variant of the correction with no run that day whose stops OTP's own already draws would list it twice (LPP's
    # BRT, whose Saturdays alone are the correction's: on a Sunday every direction stood there twice).
    drawn = {tuple(s.get('gtfsId') for s in p.get('stops') or []) for p in patterns}
    own = [p for p in _patterns(feed, rid, day) if p['tripsForDate'] or tuple(s['gtfsId'] for s in p['stops']) not in drawn]
    return {**route, 'patterns': patterns + own}


def added_route(route_id: str, day: date) -> Optional[dict]:
    """A line only a correction has, in trips.LINE_Q's shape: OTP has no such route (Celje's 1A, 2B, 4, 5, 8, 9, 11,
    the new network of 1 Sep 2026), and the line page found nothing."""
    feed = _correction(route_id)
    route = feed and feed['routes'].get(route_id)
    return {**route, 'patterns': _patterns(feed, route_id, day)} if route else None


def _patterns(feed: dict, route_id: str, day: date) -> list[dict]:
    start = day_start(day)
    patterns: dict[tuple, dict] = {}
    for t in _all(feed):
        if t['routeId'] != route_id:
            continue
        key = (t['directionId'], tuple(s['stopId'] for s in t['stops']))
        p = patterns.get(key)
        if not p:
            p = patterns[key] = {'code': _pattern_code(t), 'directionId': t['directionId'], 'headsign': t['headsign'],
                                 'stops': [_stop(feed, s['stopId']) for s in t['stops']],
                                 'shapeCoordinates': feed['shapes'].get(t['shapeId']) or [], 'tripsForDate': []}
        if 'windows' in t:
            p.setdefault('frequent', [])
            if runs(feed, t['serviceId'], day):
                p['frequent'] += [_window(w) for w in t['windows']]
        elif runs(feed, t['serviceId'], day):
            p['tripsForDate'].append({'gtfsId': t['id'], 'departureStoptime': {'scheduledDeparture': t['stops'][0]['departure'], 'serviceDay': start}})
    # Two variants of one run (different shape ids) share a code: keep codes unique.
    seen: dict[str, int] = {}
    for p in patterns.values():
        n = seen[p['code']] = seen.get(p['code'], 0) + 1
        if n > 1:
            p['code'] = f'{p["code"]}:{n}'
    return list(patterns.values())


def _window(window: tuple) -> dict:
    """Opening hours of a line run on demand, as the app says them: clock times of the service day."""
    start, end, headway, only_if = window
    return {'from': f'{start // 3600 % 24:02d}:{start % 3600 // 60:02d}', 'to': f'{end // 3600 % 24:02d}:{end % 3600 // 60:02d}', 'everySeconds': headway,
            **({'onlyIfSkiClosed': True} if only_if == 'ski_closed' else {})}


def frequent(stop_ids: Iterable[str], day: date) -> list[dict]:
    """What leaves `stop_ids` on demand on `day` (the board shows the hours, never made-up departures): per line and
    direction {'routeId', 'routeName', 'operatorId', 'mode' (OTP's), 'vehicle', 'color', 'destination', 'from', 'to',
    'everySeconds' (0: non-stop), 'onlyIfSkiClosed' on such a window}."""
    wanted, out = set(stop_ids), {}
    for feed in _feeds().values():
        for t in (feed.get('frequent') or {}).values():
            if not wanted & {s['stopId'] for s in t['stops'][:-1]} or not runs(feed, t['serviceId'], day):
                continue
            route = feed['routes'][t['routeId']]
            for window in t['windows']:
                out[(t['routeId'], t['headsign'], window)] = {
                    'routeId': t['routeId'], 'routeName': route['shortName'], 'operatorId': route['agency']['gtfsId'],
                    'mode': route['mode'], 'vehicle': route.get('vehicle'), 'color': f"#{route['color']}" if route.get('color') else None,
                    'destination': t['headsign'], **_window(window)}
    return [out[k] for k in sorted(out)]


def stoptimes(stop_id: str, start: int, span: int, limit: int, updates: dict) -> Optional[list[dict]]:
    """Calls at a stop from `start` for `span` s, in the shape of sources.BOARD_Q's stoptimesWithoutPatterns
    (None when the stop is not in a loaded feed)."""
    feed = _feed_of(stop_id)
    if not feed or stop_id not in feed['stops']:
        return None
    return _stoptimes(feed, stop_id, start, span, limit, updates)


def corrected_board(stop_id: str, calls: list[dict], start: int, span: int, updates: dict) -> list[dict]:
    """OTP's calls at a stop (BOARD_Q's stoptimesWithoutPatterns) with a correction applied: calls of runs it replaces
    dropped, its own runs' calls from `start` for `span` s added, in time order."""
    feed = _correction(stop_id)
    if feed is None:
        return calls
    kept = [c for c in calls if not replaced(((c.get('trip') or {}).get('route') or {}).get('gtfsId'),
                                             datetime.fromtimestamp((c.get('serviceDay') or 0) + 12 * 3600, LOCAL).date())]
    own = _stoptimes(feed, stop_id, start, span, 10_000, updates) if stop_id in feed['byStop'] else []
    if not own and len(kept) == len(calls):
        return calls
    return sorted(kept + own, key=lambda st: st['serviceDay'] + st['scheduledDeparture'])


def _stoptimes(feed: dict, stop_id: str, start: int, span: int, limit: int, updates: dict) -> list[dict]:
    out = []
    first = datetime.fromtimestamp(start, LOCAL).date()
    for day in (first - timedelta(days=1), first, first + timedelta(days=1)):
        base = day_start(day)
        if base > start + span:
            continue
        for tid, i in feed['byStop'].get(stop_id, []):
            t = feed['trips'][tid]
            s = t['stops'][i]
            if not (start - 3600 <= base + s['departure'] <= start + span) or not runs(feed, t['serviceId'], day):
                continue
            live = _live_times(t, day, updates.get(tid))[i]
            # A bus waits at its first stop for its time (mapping.EARLY_START).
            if base + (max(live['realtimeDeparture'], live['scheduledDeparture']) if i == 0 else live['realtimeDeparture']) < start:
                continue
            route = feed['routes'][t['routeId']]
            out.append({**live, 'headsign': s.get('headsign') or t['headsign'], 'stopPosition': s['sequence'],
                        'previous': _stop(feed, t['stops'][i - 1]['stopId'])['name'] if i else None,
                        'pickupType': 'NONE' if s['pickup'] else 'SCHEDULED', 'dropoffType': 'NONE' if s['dropoff'] else 'SCHEDULED',
                        'stop': {'platformCode': None},
                        'trip': {'gtfsId': tid, 'tripHeadsign': t['headsign'], 'route': route,
                                 'departureStoptime': {'stop': _stop(feed, t['stops'][0]['stopId']), 'scheduledDeparture': t['stops'][0]['departure'],
                                                       'stopPosition': t['stops'][0]['sequence']},
                                 'arrivalStoptime': {'stop': _stop(feed, t['stops'][-1]['stopId']), 'stopPosition': t['stops'][-1]['sequence']}}})
    out.sort(key=lambda st: st['serviceDay'] + st['scheduledDeparture'])
    return out[:limit]


def timetable_runs(now: float, before: int, after: int) -> list[dict]:
    """Runs of the hand-kept feeds (data/gtfs: no live positions) from `before` s ahead of their first departure to
    `after` s past their last arrival, for scheduled.city_buses: {'id', 'route', 'headsign', 'stops', 'arrivals',
    'departures', 'shapeKey', 'shape'} (epoch times, the shape as [lon, lat], [] when the feed has none)."""
    out = []
    today = datetime.fromtimestamp(now, LOCAL).date()
    kept = _hand_kept()
    for name, feed in whole(_feeds()).items():
        if name not in kept:
            continue
        for day in (today - timedelta(days=1), today):
            base = day_start(day)
            for t in feed['trips'].values():
                if feed['routes'][t['routeId']].get('vehicle'):
                    continue  # no bus marker on the sea or on a cable
                if base + t['stops'][0]['departure'] - before <= now <= base + t['stops'][-1]['arrival'] + after and runs(feed, t['serviceId'], day):
                    out.append({'id': t['id'], 'route': feed['routes'][t['routeId']], 'headsign': t['headsign'],
                                'stops': [_stop(feed, s['stopId']) for s in t['stops']],
                                'arrivals': [base + s['arrival'] for s in t['stops']], 'departures': [base + s['departure'] for s in t['stops']],
                                'shapeKey': _pattern_code(t), 'shape': feed['shapes'].get(t['shapeId']) or []})
    return out


def running(now: float, margin: int = 1800) -> list[dict]:
    """Runs of these timetables on the road around `now` (from `margin` s before their first departure to as long after
    their last arrival), as mapping.match_run takes them: {'id', 'routeId', 'date' (YYYYMMDD), 'stops': [(lat, lon,
    scheduled epoch)], 'stopIds', 'sequences'}."""
    out = []
    today = datetime.fromtimestamp(now, LOCAL).date()
    for feed in _feeds().values():
        for day in (today - timedelta(days=1), today):
            base = day_start(day)
            for t in feed['trips'].values():
                route = feed['routes'][t['routeId']]
                if route['mode'] == 'RAIL' or route.get('vehicle'):
                    continue  # a live position with no trip is a bus's, never put on a train, a boat or a cable
                if base + t['stops'][0]['departure'] - margin <= now <= base + t['stops'][-1]['arrival'] + margin and runs(feed, t['serviceId'], day):
                    out.append({'id': t['id'], 'routeId': t['routeId'], 'date': day.strftime('%Y%m%d'),
                                'stops': [(feed['stops'][s['stopId']]['lat'], feed['stops'][s['stopId']]['lon'], base + s['departure'])
                                          for s in t['stops']], 'stopIds': [s['stopId'] for s in t['stops']],
                                'sequences': [s['sequence'] for s in t['stops']]})
    return out
