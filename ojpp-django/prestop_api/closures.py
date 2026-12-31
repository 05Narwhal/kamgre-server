"""Replacement buses that SŽ announces but its feed does not carry.

SŽ publishes a notice for every closure ("Vozni red nadomestnega prevoza: Ljubljana - Jesenice -
Beljak (A) in obratno (26. 9. - 11. 10.)"). OTP has it as an alert whose routes are the trains it
concerns (SŽ has one route per train). For long closures the feed also has the buses ("BUS 18969",
see replacement.py); for short ones it keeps the trains on the closed track and has no bus at all.

For such a notice, each listed train that crosses the closed section while the notice is in effect
gets a synthetic replacement bus: it calls at the replacement stops of the section's stations at
the train's times, is drawn on the roads between them (scheduled.py), carries the notice, and is
always "scheduled", never a GPS position. The train is hidden on the section like for a real bus.

A notice counts as known to the feed (and gets no synthetic buses) when the feed has an SŽ bus
pattern inside the notice's section running on any day the notice is in effect: the feed's
buses then say which trains are replaced on which days, which the notice's route list cannot.

Where a replacement bus stops at a station, in order of trust: `stop_overrides.csv` replacement
rows (hand-checked), SŽ's own list of replacement stops (szstops.py), positions linked from the
notice itself (Google Maps links), SŽ's list where it is only roughly placed, the nearest bus
stop within 500 m named like the station, the station itself. The last three are `unverified`.
"""
import base64
import functools
import html
import json
import logging
import os
import re
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Iterable, Optional, Sequence
from zoneinfo import ZoneInfo

from django.conf import settings

from . import geometry, leg_alerts, maplinks, mapping, operator_notices, platforms, stopfix, sz, sz_list, szstops, sztimetables, zamudil
from .upstream import Cached, Mirrors, Snapshot, UpstreamError, otp

logger = logging.getLogger(__name__)
LOCAL = ZoneInfo('Europe/Ljubljana')
PREFIX = 'sub-'           # synthetic trip ids: "IJPP:sub-20261010-453228-0"; their lines: "IJPP:sub-r-<train route>"
LINE_PREFIX = PREFIX + 'r-'
NOTICE_WALK = 1500        # m: a linked or hand-checked replacement stop further than this is another station's
NEAR_STOP = 500           # m: a bus stop this close and named like the station is where the bus stops
CLOSURE = re.compile(r'nad(?:omest(?:n\w*|\.)|\.)\s+prevoz|avtobusn\w*\s+(?:\w+\s+)?prevoz\s+na\s+relaciji')
LINK = re.compile(r'href="(https?://(?:maps\.app\.goo\.gl|goo\.gl/maps|(?:www\.)?google\.[a-z.]+/maps)[^"]*)"')
NOTICE_ID = re.compile(r'SZ-OVIRA-(\d+)')


def is_synthetic(trip_id: Optional[str]) -> bool:
    """A synthetic replacement bus's trip id (or its line's id, see is_synthetic_line)."""
    return bool(trip_id) and trip_id.split(':', 1)[-1].startswith(PREFIX)


def is_synthetic_line(route_id: Optional[str]) -> bool:
    return bool(route_id) and route_id.split(':', 1)[-1].startswith(LINE_PREFIX)


def synthetic_line_id(train_route_id: str) -> str:
    """The line of the buses that replace one train (SŽ has a route per train): "IJPP:sub-r-<route>"."""
    feed, local = train_route_id.split(':', 1)
    return f'{feed}:{LINE_PREFIX}{local}'


def synthetic_day(trip_id: Optional[str]):
    """The service day in a synthetic trip id ("IJPP:sub-20261012-…" → 2026-10-12), or None."""
    local = (trip_id or '').split(':', 1)[-1]
    if not local.startswith(PREFIX) or local.startswith(LINE_PREFIX):
        return None
    try:
        return datetime.strptime(local[len(PREFIX):len(PREFIX) + 8], '%Y%m%d').date()
    except ValueError:
        return None


# ---------------------------------------------------------------- notices

def is_closure(alert: dict) -> bool:
    """A notice of buses that run *instead of* trains ("Vozni red nadomestnega prevoza"), not extra
    buses ("DODATNO: Avtobusni prevoz za vezo") or trains that end early."""
    title = mapping.fold(alert.get('title') or '')
    return alert.get('kind') == 'replacement' and bool(CLOSURE.search(title)) and not title.startswith('dodatno')


def is_connecting(alert: dict) -> bool:
    """A notice of extra buses joining two lines past a closure ("DODATNO: Avtobusni prevoz za vezo (NG - LJ): Lesce Bled -
    Bled Jezero"): its timetable's buses run beside the trains and replace none (timetable_buses)."""
    return not is_closure(alert) and bool(zamudil.CONNECTING_TITLE.search(mapping.fold(alert.get('title') or '')))


def connecting_trains(label: str) -> tuple[set[str], set[str]]:
    """The trains a connecting bus joins, read from its timetable column: (the trains it takes riders off, the trains it
    brings them to). "4290": the same train on both sides; "318/4211": off 318 onto 4211; "*2424/**2494 / 4219": off 2424
    (workdays) or 2494 (weekends) onto 4219; "600 / *2409/**2499": off 600 onto 2409 or 2499."""
    groups = re.split(r'\s+/\s+', label.strip())
    if len(groups) == 1:
        groups = groups[0].split('/')
    numbers = [set(re.findall(r'\d+', g)) for g in groups]
    return numbers[0], numbers[-1]


def sides(alert: dict) -> list[list[str]]:
    """The station names on each side of the notice's section, e.g. "Ljubljana / Lesce Bled - Jesenice"
    → [['ljubljana', 'lesce bled'], ['jesenice']]."""
    return [sorted(side) for side in leg_alerts.title_sections(alert.get('title') or '')]


@functools.lru_cache(maxsize=32768)
def _tokens(name: str) -> tuple[str, ...]:
    # Station and notice names repeat: every alert list and day plan matches the same few thousand.
    return tuple(re.findall(r'[a-z0-9]+', mapping.fold((name or '').split('(')[0])))


def names_match(notice_name: str, station: str) -> bool:
    """'Ljubljana' ~ 'Ljubljana' (not 'Ljubljana Šiška'), 'B. Bistrica' ~ 'Bohinjska Bistrica', 'Lesce Bled' ~ 'Lesce-Bled'."""
    a, b = _tokens(notice_name), _tokens(station)
    return bool(a) and len(a) == len(b) and all(y.startswith(x) for x, y in zip(a, b))


def notice_id(alert: dict) -> Optional[str]:
    """SŽ's own notice number ("11049") from the OTP alert id ("alert:" + base64 "Alert:IJPP:SZ-OVIRA-11049")."""
    for alias in alert.get('_aliases') or [alert.get('id') or '']:
        raw = alias.split(':', 1)[-1]
        try:
            text = base64.b64decode(raw + '=' * (-len(raw) % 4)).decode('utf-8', 'replace')
        except ValueError:
            text = raw
        m = NOTICE_ID.search(text)
        if m:
            return m.group(1)
    return None


def _days(alert: dict) -> set[str]:
    """Service days (YYYYMMDD) the notice is in effect on, at most a year ahead: its own dates when it lists them
    (`_dates`: "26. - 30. 10. in 3. - 6. 11." is not in effect from 31. 10. to 2. 11.)."""
    if alert.get('_dates') is not None:
        return set(alert['_dates'])
    start = datetime.fromtimestamp(alert['_from'], LOCAL).date()
    end = datetime.fromtimestamp(alert['_to'], LOCAL).date() if alert.get('_to') else start + timedelta(days=366)
    end = min(end, start + timedelta(days=400))
    return {(start + timedelta(days=i)).strftime('%Y%m%d') for i in range((end - start).days + 1)}


def trains_of(alert: dict, day: str) -> Optional[frozenset]:
    """The train numbers a notice replaces on service day `day` (YYYYMMDD): the ones zamudil.si lists with it that
    date, or on any date when that date's list was not read. None: the notice names none (every train crossing its
    section), or a short closure whose lists were read only on other kinds of day and so say nothing of this day's
    trains: zamudil lists a date's notices only on that date, so a notice read at the weekend has not named its weekday
    trains (Jesenice - Vintgar: 4201 and others run on weekdays, and its timetable has their buses). A notice running
    for months keeps its names until then: it replaces only some trains (Ljubljana - Celje's timetable lists every bus
    of the line, its notice IC 36 alone), and a week of lists reads every kind of day."""
    if alert.get('_trains') is None:
        return None
    read = alert.get('_trains_on') or {}
    if day in read:
        return read[day]
    short = alert.get('_to') is not None and alert['_to'] - alert['_from'] <= SHORT_NOTICE
    if read and short and _day_kind(day) not in {_day_kind(d) for d in read}:
        return None
    return alert['_trains']


SHORT_NOTICE = 28 * 86400  # s: a closure up to this long replaces every train its timetable lists (trains_of)


def _day_kind(day: str) -> int:
    """Monday to Friday, Saturday or Sunday (SŽ's timetable days) of YYYYMMDD."""
    return max(date(int(day[:4]), int(day[4:6]), int(day[6:8])).weekday(), 4)


def in_effect(alert: dict, start: float, end: float) -> bool:
    return alert['_from'] <= end and (alert.get('_to') is None or alert['_to'] >= start) and leg_alerts.on_listed_day(alert, start, end)


# ---------------------------------------------------------------- sections

def _hits(stops: list[dict], notice_sides: list[list[str]]) -> list[tuple[int, int]]:
    """(stop index, side index) of each stop named on a side of the section."""
    return [(i, k) for i, s in enumerate(stops) for k, side in enumerate(notice_sides)
            if any(names_match(n, s.get('name') or '') for n in side)]


def corridor(notice_sides: list[list[str]], trains: Iterable[dict]) -> set[str]:
    """Station keys on the closed section: every station a train passes between two of its sides."""
    out: set[str] = set()
    for t in trains:
        hits = _hits(t['stops'], notice_sides)
        if len({k for _, k in hits}) >= 2:
            lo, hi = min(i for i, _ in hits), max(i for i, _ in hits)
            out |= {sz.station_key(s.get('name') or '') for s in t['stops'][lo:hi + 1]}
    return out


def stretch(train: dict, keys: set[str]) -> Optional[tuple[int, int]]:
    """The train's longest run of consecutive stops on the section (at least two), as stop indices."""
    best, start = None, None
    names = [sz.station_key(s.get('name') or '') for s in train['stops']] + [None]
    for i, key in enumerate(names):
        if key in keys:
            start = i if start is None else start
            continue
        if start is not None and i - 1 > start and (best is None or i - 1 - start > best[1] - best[0]):
            best = (start, i - 1)
        start = None
    return best


COVER_SHARE = 0.8  # of a feed bus's service days inside a notice's days: the notice's own buses


def covered(keys: set[str], alert: dict, bus_patterns: list[tuple[str, str, frozenset]]) -> bool:
    """Whether the feed has this notice's own buses inside its section: buses that run on the notice's days and
    mostly only then. Buses running all year belong to another notice: Divača – Koper has year-round buses for
    some trains, and on 19–20 October a closure replaces every train there, which they don't cover."""
    days = _days(alert)
    first_day = datetime.fromtimestamp(alert['_from'], LOCAL).date()
    listed = leg_alerts.title_days(alert.get('title') or '', first_day.year)
    if listed:
        days &= {d.strftime('%Y%m%d') for d in listed}
    return any(first in keys and last in keys and running & days and len(running & days) >= COVER_SHARE * len(running)
               for first, last, running in bus_patterns)


# ---------------------------------------------------------------- replacement stops

def notice_points(raw_notices: list) -> dict[str, list[tuple[float, float]]]:
    """Notice number -> positions its map links point at (short links are expanded, see maplinks.py)."""
    out: dict[str, list[tuple[float, float]]] = {}
    for item in raw_notices if isinstance(raw_notices, list) else []:
        if not isinstance(item, dict):
            continue
        ids, texts = item.get('ID_ovire') or [], item.get('Opis') or []
        for i, number in enumerate(ids):
            text = html.unescape(texts[i]) if i < len(texts) and isinstance(texts[i], str) else ''
            for url in dict.fromkeys(LINK.findall(text)):
                coords = _link_coords(url)
                if coords:
                    out.setdefault(str(number), []).append(coords)
    return out


_expanded: dict[str, Optional[tuple[float, float]]] = {}


def _link_coords(url: str) -> Optional[tuple[float, float]]:
    if url not in _expanded:
        full = url if '/maps' in url and 'goo.gl' not in url else maplinks.expand(url)
        parsed = maplinks.parse_link(full) if full else None
        _expanded[url] = parsed['coords'] if parsed and parsed.get('coords') else None
    return _expanded[url]


def replacement_point(stop: dict, points: Sequence[tuple[float, float]], bus_stops: Sequence[dict], fallback: bool = True,
                      context: Sequence[str] = (), following: Sequence[str] = ()) -> Optional[dict]:
    """Where a replacement bus stops for station `stop`: {'lat', 'lon', 'unverified'} (and 'label' when
    SŽ describes the spot); None (without `fallback`) when only an unverified guess is known.
    `context`: the other stations the bus calls at (to pick the line in SŽ's list).
    `following`: the station ids (stop_group) the bus calls at after this one. On a divided road a hand-checked row
    names the station it is `toward`, and serves the buses heading there; the one pin SŽ's list gives is on one side
    only, and a bus coming the other way had to loop round a junction to reach it (Dolgi most, 2026-12-04)."""
    from .sources import stop_group
    here = [stop['lon'], stop['lat']]
    rows = [r for r in stopfix.replacement_stops(stop_group(stop['gtfsId'])) if geometry.distance(here, [r['lon'], r['lat']]) <= NOTICE_WALK]
    for r in rows:
        if not r.get('toward') or r['toward'] in following:
            return {'lat': r['lat'], 'lon': r['lon'], 'unverified': False, 'label': r.get('label') or ''}
    listed = szstops.lookup(stop, context)
    if listed and not listed['unverified']:
        return listed
    near = sorted((geometry.distance(here, [lon, lat]), lat, lon) for lat, lon in points)
    if near and near[0][0] <= NOTICE_WALK:
        return {'lat': near[0][1], 'lon': near[0][2], 'unverified': False}
    if listed:  # SŽ's list, but only roughly placed: still better than a guess
        return listed
    if not fallback:
        return None
    base = ' '.join(_tokens(stop.get('name') or ''))
    named = sorted((geometry.distance(here, [s['longitude'], s['latitude']]), s) for s in bus_stops
                   if abs(s['latitude'] - stop['lat']) < 0.006 and abs(s['longitude'] - stop['lon']) < 0.009
                   and base and base in ' '.join(_tokens(s['name'])))
    if named and named[0][0] <= NEAR_STOP:
        s = named[0][1]
        return {'lat': s['latitude'], 'lon': s['longitude'], 'unverified': True}
    return {'lat': stop['lat'], 'lon': stop['lon'], 'unverified': True}


def relocate(stops: list[dict], points: Sequence[tuple[float, float]] = (), bus_stops: Sequence[dict] = (), fallback: bool = False,
             memo: Optional[dict] = None) -> list[dict]:
    """Station stops moved to where the replacement bus stops (copies; `unverified` on guesses,
    `replacementLabel` where SŽ describes the spot). `memo`: shared by the calls of one build, where the
    same stations come up again and again (a dozen trains a day on one closed line)."""
    from .sources import stop_group
    names = [s.get('name') or '' for s in stops]
    out = []
    for s in stops:
        if s.get('lat') is None or s.get('gtfsId') is None:
            out.append(s)
            continue
        key = (s['gtfsId'], s['lat'], s['lon'], tuple(points), fallback, tuple(names), len(out))
        if memo is not None and key in memo:
            at = memo[key]
        else:
            after = [i for t in stops[len(out) + 1:] if t.get('gtfsId') for i in stop_group(t['gtfsId'])]
            at = replacement_point(s, points, bus_stops, fallback, context=names, following=after)
            if memo is not None:
                memo[key] = at
        if not at:
            out.append(s)
            continue
        moved = {**s, 'lat': at['lat'], 'lon': at['lon'], 'unverified': at['unverified']}
        if at.get('label'):
            moved['replacementLabel'] = at['label']
        out.append(moved)
    return out


# ---------------------------------------------------------------- synthesis

def service_date(trip: dict) -> str:
    day = trip.get('serviceDay')
    stamp = day + 12 * 3600 if day else trip['departures'][0]
    return datetime.fromtimestamp(stamp, LOCAL).strftime('%Y%m%d')


def synthesize(trips: list[dict], real: dict[str, list[dict]], alerts: list[dict],
               bus_patterns: list[tuple[str, str, frozenset]], points: dict[str, list], bus_stops: list[dict],
               decided: Optional[Callable[[dict, dict], bool]] = None) -> list[dict]:
    """Synthetic replacement-bus trips (timetable trips, see scheduled.py) for SŽ closures the feed has no buses for.

    `real` are the stretches real buses already replace (replacement.sections); a closed stretch that overlaps one gets no
    second bus, a closed stretch elsewhere on the train still gets one. `decided(alert, train)`:
    the notice's replacement timetable says whether and how that train is replaced that day (see `plan`)."""
    trains = [t for t in trips if not mapping.is_replacement(t['route'])
              and (t['route'].get('agency') or {}).get('gtfsId') in mapping.REPLACEMENT_AGENCIES]
    by_route: dict[str, list[dict]] = {}
    for t in trains:
        by_route.setdefault(t['route']['gtfsId'], []).append(t)
    runs: dict[tuple[str, str], dict] = {}
    for alert in alerts:
        notice_sides = sides(alert)
        if not is_closure(alert) or len(notice_sides) < 2:
            continue
        listed = [t for r in alert['routeIds'] for t in by_route.get(r, [])] if alert['routeIds'] else trains
        if alert.get('_trains') is not None:  # the notice names its trains: only those, each on the dates it names them
            listed = [t for t in trains if sz.train_parts(mapping.route_name(t['route']))[1] in (trains_of(alert, service_date(t)) or ())]
        # Where every train the notice lists starts or ends inside the section, the day's other trains say which stations
        # lie on it.
        keys = corridor(notice_sides, listed) or corridor(notice_sides, trains)
        if not keys or covered(keys, alert, bus_patterns):
            continue
        for t in listed:
            if decided and decided(alert, t):
                continue
            span = stretch(t, keys)
            if not span or _replaced_already(span, real.get(t['id']), len(t['stops'])) or not in_effect(alert, t['departures'][span[0]], t['arrivals'][span[1]]):
                continue
            run = runs.setdefault((t['id'], service_date(t)), {'train': t, 'spans': [], 'alerts': [], 'notices': []})
            run['spans'].append(span)
            run['alerts'].append(alert['id'])
            run['notices'].append(notice_id(alert))
    out, memo = [], {}
    for (_, day), run in runs.items():
        spans = _merged(run['spans'])
        for k, (ia, ib) in enumerate(spans, 1):
            stop_points = [p for n in run['notices'] if n for p in points.get(n, [])]
            # Several buses for one train are numbered like a timetable's ("BUS 214/1", "BUS 214/2"), in order.
            out.append(_bus(run['train'], day, ia, ib, list(dict.fromkeys(run['alerts'])), stop_points, bus_stops, memo,
                            nth=k if len(spans) > 1 else None))
    return out


def _replaced_already(span: tuple[int, int], sections: Optional[list[dict]], stops: int) -> bool:
    """Whether a leg of `span` is already under a bus. An end the train does not call at is its first or last stop."""
    return any(span[0] < (stops - 1 if s['toIndex'] is None else s['toIndex']) and
               (0 if s['fromIndex'] is None else s['fromIndex']) < span[1] for s in sections or ())


def _merged(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Overlapping or touching stretches of one train (two notices meeting at a station) as one bus."""
    out: list[list[int]] = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def _bus(train: dict, day: str, ia: int, ib: int, alert_ids: list[str], points: list, bus_stops: list[dict], memo: Optional[dict] = None,
         nth: Optional[int] = None) -> dict:
    feed, local = train['id'].split(':', 1)
    number = sz.train_parts(mapping.route_name(train['route']))[1] or local
    stops = relocate(train['stops'][ia:ib + 1], points, bus_stops, fallback=True, memo=memo)
    # At a bus station the replacement bus leaves from its bay ("peroni 37, 38 in 39").
    stops, _ = platforms.place(stops, train['departures'][ia], stops[-1].get('name') or '')
    part = slice(ia, ib + 1)
    return {
        'id': f'{feed}:{PREFIX}{day}-{local}-{ia}', 'synthetic': True, 'trainTripId': train['id'], 'fromIndex': ia, 'toIndex': ib,
        # Its own line ("BUS 214"), so the line screen shows the bus on the roads, not the train's railway.
        'route': {'gtfsId': synthetic_line_id(train['route']['gtfsId']), 'shortName': f'BUS {number}/{nth}' if nth else f'BUS {number}',
                  'longName': '', 'mode': 'BUS', 'agency': train['route'].get('agency') or {'gtfsId': mapping.REPLACEMENT_AGENCIES[0]}},
        'lineName': f'BUS {number}',
        'trainRouteId': train['route']['gtfsId'], 'trainName': mapping.route_name(train['route']),
        'pattern': f'{PREFIX}{train.get("pattern")}-{ia}-{ib}', 'headsign': stops[-1].get('name'),
        'stops': stops, 'serviceDay': train.get('serviceDay'), 'serviceDate': day,
        'arrivals': train['arrivals'][part], 'departures': train['departures'][part], 'delays': train['delays'][part],
        'scheduledArrivals': (train.get('scheduledArrivals') or train['arrivals'])[part],
        'scheduledDepartures': (train.get('scheduledDepartures') or train['departures'])[part],
        'alertIds': alert_ids,
    }


def sections(buses: list[dict]) -> dict[str, list[dict]]:
    """Train trip id -> the sections synthetic buses replace (same form as replacement.sections). A timetable's bus
    lists the runs it replaces (`replaces`: the feed can have a train twice); an extra bus replaces none."""
    out: dict[str, list[dict]] = {}
    for b in buses:
        if 'replaces' in b:
            for r in b['replaces']:
                out.setdefault(r['trainTripId'], []).append({'start': r['start'], 'end': r['end'], 'fromIndex': r['fromIndex'],
                                                             'toIndex': r['toIndex'], 'busTripId': b['id']})
        elif b.get('trainTripId'):
            out.setdefault(b['trainTripId'], []).append({'start': b['departures'][0], 'end': b['arrivals'][-1],
                                                         'fromIndex': b['fromIndex'], 'toIndex': b['toIndex'], 'busTripId': b['id']})
    return out


# ---------------------------------------------------------------- SŽ's replacement timetables

def plan(trips: list[dict], real: dict[str, list[dict]], alerts: list[dict], bus_patterns: list[tuple[str, str, frozenset]],
         points: dict[str, list], stop_index: dict, tables: Optional[sztimetables.Timetables]) -> dict:
    """What replaces the trains of `trips` (a service day's, or today's and yesterday's):

    - 'buses': synthetic buses: those of SŽ's replacement timetables (source 'timetable'), and for the trains a
      timetable does not decide, the ones guessed from the notices (synthesize);
    - 'suppressed': feed bus trip id -> the timetable's bus that runs instead (a timetable SŽ publishes wins over
      the feed's own "BUS nnnnn" for the same train and day);
    - 'decided': (alert id, YYYYMMDD) -> which trains that notice's timetable decides that day (see `decides`).

    A notice with an "ok" timetable decides every train: those in no column run as trains. An "unsure" one decides
    only the trains of its good columns. A train with a column that cannot be used (a problem, a stop not found),
    a "failed" timetable or none at all: guessed from the notice as before."""
    bus_stops = [s for s in stop_index['list'] if 'bus' in s['modes'] and not s.get('vehicle')]
    timed = timetable_buses(trips, alerts, tables, stop_index, points, bus_stops) if tables else {'buses': [], 'suppressed': {}, 'decided': {}}
    kept = {k: v for k, v in ((k, [s for s in v if s['busTripId'] not in timed['suppressed']]) for k, v in real.items()) if v}
    # A train a timetable's buses replace gets no guessed bus from another notice: SŽ's timetable says where it still
    # runs by rail, so all of it counts as settled. A feed bus settles only the closed stretches it overlaps.
    kept.update({train: [{'fromIndex': None, 'toIndex': None}] for train in sections(timed['buses'])})

    def decided(alert: dict, train: dict) -> bool:
        return decides(timed['decided'].get((alert['id'], service_date(train))), sz.train_parts(mapping.route_name(train['route']))[1])
    guesses = synthesize(trips, kept, alerts, bus_patterns, points, bus_stops, decided)
    return {'buses': guesses + timed['buses'], 'suppressed': timed['suppressed'], 'decided': timed['decided']}


def decides(decision: Optional[dict], number: Optional[str]) -> bool:
    """Whether a timetable decision ({'all', 'yes', 'no'}) covers train `number`: whether it is replaced, by what."""
    return bool(decision) and number not in decision['no'] and (decision['all'] or number in decision['yes'])


_warned: set = set()
_told: set = set()
_prepared: dict = {'stations': None, 'files': {}}
_stations: dict = {'index': None, 'value': None}


def _warn_once(key: tuple, message: str, *args):
    if key not in _warned:
        if len(_warned) > 5000:
            _warned.clear()
        _warned.add(key)
        logger.warning(message, *args)


def _tell_once(key: tuple, message: str, *args):
    if key not in _told:
        if len(_told) > 5000:
            _told.clear()
        _told.add(key)
        logger.info(message, *args)


def stations_of(stop_index: dict) -> sztimetables.Stations:
    if _stations['index'] is not stop_index:
        _stations.update(index=stop_index, value=sztimetables.Stations(stop_index['all']))
    return _stations['value']


def _columns(data: dict, stations: sztimetables.Stations) -> list[tuple[int, int, dict, Optional[list], Optional[str]]]:
    """(table, column, column, calls with feed stops, why it cannot be used) of a timetable, worked out once per file."""
    if _prepared['stations'] is not stations:
        _prepared.update(stations=stations, files={})
    key = (data.get('sha256'), data.get('parser'), id(data))
    if key not in _prepared['files']:
        out = []
        for ti, table in enumerate(data.get('tables') or []):
            columns = table.get('columns') or []
            # Two vehicles for one train (Višnja Gora – Grosuplje: a bus straight through and an "8+1" van calling at
            # Žalna and Mlačevo) are numbered like the other split buses ("BUS 3232/1", "BUS 3232/2"), not twins.
            def twin(c):  # same number, leaving the same station at the same minute
                first = (c.get('calls') or [{}])[0]
                return (str(c.get('label') or ''), first.get('station'), first.get('dep'), json.dumps(c.get('footnotes'), sort_keys=True))
            twins = [twin(c) for c in columns]
            seen: dict[tuple, int] = {}
            for ci, col in enumerate(columns):
                key = twins[ci]
                if key[0] and '/' not in key[0] and not col.get('part') and twins.count(key) > 1:
                    seen[key] = seen.get(key, 0) + 1
                    col = {**col, 'label': f'{key[0]}/{seen[key]}'}
                why = sztimetables.unusable(data, col)
                calls = None
                if not why:
                    calls, why = stations.resolve(data, col)
                out.append((ti, ci, col, calls, why))
        _prepared['files'][key] = out
    return _prepared['files'][key]


def _numbers_on(col: dict, day: str, trains: dict) -> list[str]:
    """A column's train numbers that day: the printed one, and for a printed bus number the train it is made from."""
    found = sztimetables.numbers(col)
    if len(found) <= 1:
        return found
    made = next((n for n in found[1:] if (day, n) in trains), found[1])
    return [found[0], made]


def _day_start(day: str) -> float:
    """GTFS service-day origin (noon minus 12 h, local) of YYYYMMDD."""
    noon = datetime(int(day[:4]), int(day[4:6]), int(day[6:]), 12, tzinfo=LOCAL)
    return noon.timestamp() - 12 * 3600


def _seconds(hhmm: str) -> int:
    hours, minutes = hhmm.split(':')
    return int(hours) * 3600 + int(minutes) * 60


def timetable_files(tables: sztimetables.Timetables, alert: dict) -> list[dict]:
    """The timetables of an alert's notice: those of its number, else those of the notice with its title. OTP has a
    notice under SŽ's number, while its PDF may have come with zamudil's record of it, which has a number of its own
    (11270 Ptuj - Ormož on 5 Nov 2026: indexed as 6000151599, so its 29 trains were guessed away, not the PDF's 4)."""
    found = tables.files_for(notice_id(alert))
    key = title_key(alert.get('title') or '')
    if found or not key:
        return found
    return [tables.files[sha] for sha in sorted(tables.files) if title_key(tables.files[sha].get('title') or '') == key]


def timetable_buses(trips: list[dict], alerts: list[dict], tables: sztimetables.Timetables, stop_index: dict, points: dict[str, list],
                    bus_stops: list[dict]) -> dict:
    """The buses SŽ's replacement timetables run on the service days of `trips` (see `plan`)."""
    trains: dict[tuple[str, str], list[dict]] = {}
    feed_buses: dict[str, list[dict]] = {}
    for t in trips:
        if (t['route'].get('agency') or {}).get('gtfsId') not in mapping.REPLACEMENT_AGENCIES:
            continue
        day = service_date(t)
        if mapping.is_replacement(t['route']):
            feed_buses.setdefault(day, []).append(t)
            continue
        number = sz.train_parts(mapping.route_name(t['route']))[1]
        if number:
            trains.setdefault((day, number), []).append(t)
    stations = stations_of(stop_index)
    out: dict = {'buses': [], 'suppressed': {}, 'decided': {}}
    taken: set[str] = set()
    memo: dict = {}
    for day in sorted({service_date(t) for t in trips}):
        when = date(int(day[:4]), int(day[4:6]), int(day[6:]))
        used: dict[str, tuple[dict, list[dict]]] = {}
        same: dict[tuple, dict] = {}  # (label, train, stations, times) -> the day's bus
        for a in alerts:
            connecting = is_connecting(a)
            if not (connecting or is_closure(a)) or day not in _days(a):
                continue
            number = notice_id(a)
            files = timetable_files(tables, a)
            data = next((f for f in files if sztimetables.valid_on(f, when)), None)
            if not data and any(f.get('status') in ('ok', 'unsure') for f in files):
                # Its timetable runs no bus that day (it lists other days): every train runs.
                if not connecting:
                    out['decided'][(a['id'], day)] = {'all': True, 'yes': frozenset(), 'no': frozenset()}
                continue
            if not data or data.get('status') not in ('ok', 'unsure'):
                if not connecting:  # extra buses are never guessed
                    _warn_once(('notice', number, (data or {}).get('sha256')), 'SŽ notice %s: no usable replacement timetable (%s); its buses are '
                               'guessed from the notice', number, (data or {}).get('status') or 'none read')
                continue
            used.setdefault(data.get('sha256') or str(id(data)), (data, []))[1].append(a)
        for sha in sorted(used):
            data, linked = used[sha]
            notices = sorted({notice_id(a) or '' for a in linked})
            # Notices that name their trains (zamudil.si): the timetable's buses of those trains only (the Ljubljana -
            # Celje timetable lists every bus of the line, the notice IC 36 alone).
            named = [trains_of(a, day) for a in linked]
            only = None if any(n is None for n in named) else frozenset().union(*named)
            columns = _columns(data, stations)
            if all(is_connecting(a) for a in linked):
                # A connecting timetable: every bus is an extra one, whatever its column looks like, and decides no train.
                columns = [(ti, ci, {**col, 'additional': True}, calls, why) for ti, ci, col, calls, why in columns]
                linked_decides = False
            else:
                linked_decides = True
            usable, unusable = set(), set()
            for _, _, col, calls, why in columns:
                if col.get('additional'):
                    continue
                (unusable if why else usable).update(_numbers_on(col, day, trains))
                if why:
                    _warn_once(('column', sha, col.get('label')), 'SŽ notice %s: column %s of its timetable not used (%s); train %s keeps '
                               'the buses guessed from the notice', ','.join(notices), col.get('label'), why, col.get('train'))
            decision = {'all': data.get('status') == 'ok', 'yes': frozenset(usable - unusable), 'no': frozenset(unusable)}
            for a in linked if linked_decides else ():
                out['decided'][(a['id'], day)] = decision
            missing = []
            for ti, ci, col, calls, why in columns:
                numbers = _numbers_on(col, day, trains)
                if why or not sztimetables.runs_on(data, col, when) or (not col.get('additional') and unusable & set(numbers)):
                    continue
                if only is not None and not col.get('additional') and not only & set(numbers):
                    continue
                calls = sztimetables.calls_on(data, data['tables'][ti], col, calls, when)
                if not calls:
                    continue
                bus = _timetable_bus(data, ti, ci, col, calls, day, numbers, trains, linked, points, bus_stops, memo, taken)
                key = (bus['label'], bus['additional'], bus['trainTripId'], tuple(sz.station_key(s.get('name') or '') for s in bus['stops']),
                       tuple(bus['departures']), tuple(bus['arrivals']))
                twin = same.get(key)
                if twin:  # another file of the same timetable (11268 and SŽ's RSS post): one bus, with both notices
                    twin['alertIds'] = list(dict.fromkeys(twin['alertIds'] + bus['alertIds']))
                    twin['notices'] = sorted(set(twin['notices']) | set(bus['notices']))
                    taken.discard(bus['id'])
                    continue
                same[key] = bus
                out['buses'].append(bus)
                if not bus['trainTripId'] and not bus['additional'] and not col.get('footnotes'):
                    missing.append(bus['label'])
            if missing:  # the timetable is the truth: the bus runs
                _tell_once(('missing', sha, day), 'SŽ timetable of notice %s: trains %s are not in the feed on %s; their buses run anyway',
                           ','.join(notices), ', '.join(missing), day)
    out['suppressed'] = _suppress(out['buses'], feed_buses)
    return out


def _timetable_bus(data: dict, ti: int, ci: int, col: dict, calls: list[dict], day: str, numbers: list[str],
                   trains: dict, linked: list[dict], points: dict, bus_stops: list[dict], memo: dict, taken: set) -> dict:
    """One column's bus on service day `day`, in the form of `_bus`."""
    extra = bool(col.get('additional'))
    keys = {sz.station_key(c['stop']['name']) for c in calls}
    runs: list[dict] = []
    for n in [] if extra else numbers:
        runs = [t for t in trains.get((day, n), []) if keys & {sz.station_key(s.get('name') or '') for s in t['stops']}]
        if runs:
            break
    runs.sort(key=lambda t: (t['departures'][0], t['id']))
    train = runs[0] if runs else None
    number = numbers[-1] if numbers else re.sub(r'\D', '', str(col.get('label') or ''))
    notices = sorted({notice_id(a) or '' for a in linked})
    by_key = {sz.station_key(s.get('name') or ''): s for s in (train or {}).get('stops') or []}
    stations = [dict(by_key.get(sz.station_key(c['stop']['name']), c['stop'])) for c in calls]
    base = train['serviceDay'] if train and train.get('serviceDay') else _day_start(day)
    arrivals = [base + _seconds(c.get('arr') or c['dep']) for c in calls]
    departures = [base + _seconds(c.get('dep') or c['arr']) for c in calls]
    linked_points = [p for n in notices if n for p in points.get(n, [])]
    moved = relocate(stations, linked_points, bus_stops, fallback=True, memo=memo)
    texts = {sztimetables.words(s.get('station')): s.get('text') or '' for s in data.get('stops') or []}
    notes = {sztimetables.words(n.get('station')): n for n in data.get('stationNotes') or []}
    stops = []
    for c, station, at in zip(calls, stations, moved):
        stop = dict(c['stop']) if 'replacementLabel' in c['stop'] else at  # a stop that is no station is already where the bus stops
        printed = sztimetables.words(c.get('station'))
        if not stop.get('replacementLabel') and texts.get(printed):
            stop['replacementLabel'] = texts[printed]  # SŽ's words for the spot ("na AP Lesce ŽP")
        if printed in notes:
            stop['note'] = notes[printed].get('text') or ''
            if notes[printed].get('minutesEarlier') is not None:
                stop['minutesEarlier'] = notes[printed]['minutesEarlier']
        stops.append(stop)
    stops, _ = platforms.place(stops, departures[0], stops[-1].get('name') or '')
    replaces = []
    for run in runs:
        run_keys = [sz.station_key(s.get('name') or '') for s in run['stops']]
        found = [run_keys.index(k) for k in (sz.station_key(s.get('name') or '') for s in stations) if k in run_keys]
        if len(set(found)) < 2:
            continue
        a, b = min(found), max(found)
        replaces.append({'trainTripId': run['id'], 'fromIndex': a, 'toIndex': b,
                         'start': min(departures[0], run['departures'][a]), 'end': max(arrivals[-1], run['arrivals'][b])})
    feed = (train or {}).get('id', 'IJPP:').split(':', 1)[0] or 'IJPP'
    local = train['id'].split(':', 1)[1] if train else f'{"a" if extra else "n"}{number}'
    base_id = f'{feed}:{PREFIX}{day}-{local}-p{col.get("part") or 0}'
    bus_id, n = base_id, 2
    while bus_id in taken:
        bus_id, n = f'{base_id}-{n}', n + 1
    taken.add(bus_id)
    line = synthetic_line_id(train['route']['gtfsId']) if train else f'{feed}:{LINE_PREFIX}{"a" if extra else "n"}{number}'
    label = str(col.get('label') or number)
    first = next(iter(replaces), {})
    return {
        'id': bus_id, 'synthetic': True, 'source': 'timetable', 'additional': extra, 'label': label, 'numbers': numbers,
        # A connecting bus (is_connecting) is a change between two trains, never a ride on its own (an SŽ ticket is not
        # valid for it alone): only journeys ride it (journey_legs.connecting_ride); boards and the map leave it out.
        **({'connecting': True} if linked and all(is_connecting(a) for a in linked) else {}),
        'notices': notices, 'trainTripId': train['id'] if train else None,
        'fromIndex': first.get('fromIndex'), 'toIndex': first.get('toIndex'), 'replaces': replaces,
        # Its own trip name ("BUS 318/2": train 318's second bus) on the line of the train's buses ("BUS 318").
        'route': {'gtfsId': line, 'shortName': f'BUS {label}', 'longName': '', 'mode': 'BUS', 'agency': {'gtfsId': mapping.REPLACEMENT_AGENCIES[0]}},
        'lineName': f'BUS {number}',
        'trainRouteId': train['route']['gtfsId'] if train else None, 'trainName': mapping.route_name(train['route']) if train else None,
        # A bus that runs abroad: the place there is where it goes (or comes from), as text (abroad.py).
        'pattern': f'{PREFIX}tt-{(data.get("sha256") or "")[:12]}-{ti}-{ci}', 'headsign': calls[-1].get('goesTo') or stops[-1].get('name'),
        **{k: c[k] for k, c in (('comesFrom', calls[0]), ('goesTo', calls[-1])) if c.get(k)},
        'stops': stops, 'stations': stations, 'serviceDay': base, 'serviceDate': day,
        'arrivals': arrivals, 'departures': departures, 'delays': [None] * len(stops),
        'scheduledArrivals': list(arrivals), 'scheduledDepartures': list(departures),
        'alertIds': [a['id'] for a in linked if in_effect(a, departures[0], arrivals[-1])],
    }


def _hhmm(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, LOCAL).strftime('%H:%M')


def report(built: dict, alerts: list[dict], day: str) -> list[dict]:
    """Per closure notice in effect on `day` (YYYYMMDD): where its buses come from (the timetable SŽ links, the
    feed, guessed from the notice) and the trains they replace (manage.py closures_report)."""
    out = []
    for a in sorted((a for a in alerts if is_closure(a) and day in _days(a)), key=lambda a: notice_id(a) or ''):
        decision = (built.get('decided') or {}).get((a['id'], day))
        mine = sorted((b for b in built['buses'] if a['id'] in b.get('alertIds') or []), key=lambda b: (b.get('trainName') or '', b['departures'][0]))
        if decision:
            source = f'timetable ({"ok" if decision["all"] else "unsure"})'
        elif mine:
            source = 'guessed'
        else:
            source = 'feed or none'
        timed = {b['id'] for b in mine if b.get('source') == 'timetable'}
        out.append({
            'notice': notice_id(a) or a['id'], 'title': a.get('title') or '', 'source': source,
            'feedBusesReplaced': sum(1 for bus in (built.get('suppressed') or {}).values() if bus in timed),
            'buses': [{'train': b.get('trainName') or 'extra', 'bus': mapping.route_name(b['route']), 'from': b['stops'][0].get('name'),
                       'to': b['stops'][-1].get('name'), 'departs': _hhmm(b['departures'][0]), 'arrives': _hhmm(b['arrivals'][-1]),
                       **{k: b[k] for k in ('comesFrom', 'goesTo') if b.get(k)},
                       'source': b.get('source') or 'guessed'} for b in mine],
        })
    return out


def format_report(rows: list[dict]) -> str:
    lines = []
    for r in rows:
        lines.append(f'{r["notice"]}  {r["source"]}  {len(r["buses"])} buses, {r["feedBusesReplaced"]} feed buses replaced  {r["title"]}')
        for b in r['buses']:
            ends = (f' (from {b["comesFrom"]})' if b.get('comesFrom') else '') + (f' (to {b["goesTo"]})' if b.get('goesTo') else '')
            lines.append(f'    {b["train"]:<10} {b["bus"]:<12} {b["from"]} {b["departs"]} → {b["to"]} {b["arrives"]}{ends}')
    return '\n'.join(lines)


SAME_RUN = 2 * 3600  # s: a feed bus and a timetable bus of one train leave at most this far apart


def _suppress(buses: list[dict], feed_buses: dict[str, list[dict]]) -> dict[str, str]:
    """Feed bus trip id -> the timetable bus that runs instead: same day, same number (or the number of the train it
    carries), a station in common, leaving within SAME_RUN (the Vižmarje timetable's evening BUS 310 is not the
    feed's morning Celje - Ljubljana BUS 31006). Where they differ, the difference is logged once per notice and day."""
    from .replacement import train_numbers
    out: dict[str, str] = {}
    told: dict[tuple[str, str], list[str]] = {}
    for day, theirs in feed_buses.items():
        mine = [b for b in buses if b['serviceDate'] == day and not b['additional']]
        for fb in theirs:
            name = mapping.route_name(fb['route'])
            keys = [sz.station_key(s.get('name') or '') for s in fb['stops']]
            near = [b for b in mine if set(keys) & {sz.station_key(s.get('name') or '') for s in b['stations']}
                    and abs(b['departures'][0] - fb['departures'][0]) <= SAME_RUN]
            cands = [b for b in near if re.sub(r'\D', '', b['label']) == re.sub(r'\D', '', name)]
            for n in [] if cands else train_numbers(name):
                cands = [b for b in near if n in b['numbers']]
                if cands:
                    break
            if not cands:
                continue
            best = min(cands, key=lambda b: abs(b['departures'][0] - fb['departures'][0]))
            out[fb['id']] = best['id']
            mine_at = [f'{s.get("name")} {_hhmm(t)}' for s, t in zip(best['stations'], [best['departures'][0]] + best['arrivals'][1:])]
            feed_at = [f'{s.get("name")} {_hhmm(t)}' for s, t in zip(fb['stops'], [fb['departures'][0]] + fb['arrivals'][1:])]
            if feed_at != mine_at:
                told.setdefault((','.join(best['notices']), day), []).append(
                    f'train {best["numbers"][-1]}: feed {name} {" – ".join(feed_at)}; timetable BUS {best["label"]} {" – ".join(mine_at)}')
    for (notices, day), lines in told.items():
        _tell_once(('differs', notices, day, tuple(lines)), 'SŽ timetable of notice %s on %s wins over the feed\'s buses: %s', notices, day, '; '.join(lines))
    return out


# ---------------------------------------------------------------- inputs (loaded in the background)

BUS_DAYS_Q = 'query($ids: [String]) { routes(ids: $ids) { patterns { stops { name } trips { activeDates } } } }'


def _load_bus_patterns() -> list[tuple[str, str, frozenset]]:
    """(first station key, last station key, service days) of every SŽ bus pattern in the feed."""
    from .scheduled import replacement_ids
    ids = replacement_ids.get().value
    if not ids:
        return []
    out = []
    for route in otp().query(BUS_DAYS_Q, {'ids': ids}, timeout=(5, 90))['routes']:
        for p in route.get('patterns') or []:
            stops = p.get('stops') or []
            if len(stops) >= 2:
                days = frozenset(d for t in p.get('trips') or [] for d in t.get('activeDates') or [])
                out.append((sz.station_key(stops[0]['name']), sz.station_key(stops[-1]['name']), days))
    return out


# SŽ's notices feed as last read with the points (sz_notice_alerts); `since`: when notices last reached us at all;
# `saved`: when the notices in use were saved to disk (they were read back after every notices URL failed);
# `source`: 'zamudil' or 'feed'; `version`: zamudil's copies the notices were made from (zamudil.version)
_notices: dict = {'raw': None, 'since': None, 'saved': None, 'source': None, 'version': None}
notice_urls = Mirrors('PRESTOP_SZ_NOTICES_URL')
_points_of: dict = {'raw': None, 'value': None}


READER_FRESH = 3600  # s: our reader saves SŽ's list every 30 minutes; an older list no longer leads


def reader_leads(now: Optional[float] = None) -> bool:
    """SŽ's own list leads the notices (PRESTOP_SZSITE_NOTICES, on with our reader) while it is fresh."""
    upload = sz_list.loaded() if getattr(settings, 'PRESTOP_SZSITE_NOTICES', False) else None
    return bool(upload) and (time.time() if now is None else now) - upload['at'] < READER_FRESH


def read_notices() -> tuple[Optional[list], str]:
    """SŽ's notices as records of its old notices feed, from the first source that has them: SŽ's own list while our
    reader keeps it fresh (`_list_first`), else zamudil.si's copies of today on (zamudil.notice_records; a list
    without closures is an answer too), else PRESTOP_SZ_NOTICES_URL. With them the timetables SŽ's own posts link for
    days ahead, which zamudil.si lists only on their day. (None, '') when no source is set up; UpstreamError when the
    notices URLs fail and zamudil has no copy."""
    if reader_leads():
        return _with_posted_timetables(_list_first(zamudil.notice_records() or [])), 'szsite'
    found = zamudil.notice_records()
    if found is not None:
        return _with_posted_timetables(found), 'zamudil'
    if notice_urls.urls:
        return _with_posted_timetables(notice_urls.get_json(limit=8 * 1024 * 1024, timeout=(4, 20))), 'feed'
    posted = _with_posted_timetables([])
    return (posted, 'posts') if posted else (None, '')


def _hrefs(record: dict) -> set[str]:
    return {html.unescape(href) for text in (record.get('Opis') or []) if isinstance(text, str) for href in re.findall(r'href="([^"]+)"', text)}


def _list_first(theirs: list) -> list:
    """SŽ's list leads: each of its timetables is the record (SŽ's own number, title and days), with the trains
    zamudil's record of the same PDF names (of the same title when two notices share one PDF); zamudil's other
    records follow, for what the list lacks."""
    ours = sz_list.records(datetime.now(LOCAL).date())
    by_pdf: dict[str, list] = {}
    for record in theirs:
        if isinstance(record, dict):
            for href in _hrefs(record):
                by_pdf.setdefault(href, []).append(record)
    taken: set[int] = set()
    for record in ours:
        same = [r for r in by_pdf.get(record['Povezava'][0], []) if id(r) not in taken]
        if not same:
            continue
        key = title_key(record['Naslov'][0])
        match = next((r for r in same if title_key((r.get('Naslov') or [''])[0] or '') == key), same[0])
        taken.add(id(match))
        for field in ('Vlaki', 'VlakiPoDnevih'):
            if isinstance(match.get(field), list) and match[field]:
                record[field] = [match[field][0]]
    return [*ours, *(r for r in theirs if id(r) not in taken)]


def _with_posted_timetables(raw):
    """`raw` and the timetables SŽ's list (uploaded, sz_list.py) and its posts link that no record of `raw` has: a notice
    with its trains named is the better record of the same PDF, and the list's the better one of a post's."""
    if not isinstance(raw, list):
        return raw
    today = datetime.now(LOCAL).date()
    have = {html.unescape(href) for item in raw if isinstance(item, dict)
            for text in (item.get('Opis') or []) if isinstance(text, str) for href in re.findall(r'href="([^"]+)"', text)}
    listed = [r for r in sz_list.records(today) if r['Povezava'][0] not in have]
    have |= {r['Povezava'][0] for r in listed}
    snap = operator_notices.sz_news.peek()
    posted = [r for r in operator_notices.sz_timetable_records(snap.value, today) if r['Povezava'][0] not in have] if snap else []
    extra = listed + posted
    return [*raw, *extra] if extra else raw


def _load_points() -> dict[str, list]:
    try:
        raw, source = read_notices()
    except UpstreamError:
        _from_disk()
        raise
    if not source:
        return {}
    if source == 'feed' and not (isinstance(raw, list) and raw):
        _from_disk()
        if _notices['raw']:
            # An empty or broken answer is not "no notices": keep the last ones (the cache keeps the last points).
            logger.warning('SŽ notices feed returned %s; keeping the last %d notices', 'nothing' if not raw else type(raw).__name__, len(_notices['raw']))
            raise UpstreamError('SŽ notices: empty answer')
    if raw != _notices['raw']:
        _notices['raw'] = raw  # one object while the notices stay the same: the day plans are keyed on it
        save_notices(raw)
    _notices.update(saved=None, source=source)
    if _points_of['raw'] is not _notices['raw']:
        _points_of.update(raw=_notices['raw'], value=notice_points(_notices['raw']))
    return _points_of['value']


def _notices_version() -> tuple:
    """Changes when a source of the notices does: zamudil's copies, SŽ's posts (one object until the feed changes), or an
    upload of its list."""
    posts, listed = operator_notices.sz_news.peek(), sz_list.loaded()
    return zamudil.version(), id(posts.value) if posts else None, listed['stamp'] if listed else None


def notices_changed():
    """A source changed since the notices were read (a poll every 10 minutes): read them again in the background, so
    boards and plans follow within a minute without a request waiting."""
    if not zamudil.enabled() and not getattr(settings, 'PRESTOP_SZSITE_NOTICES', False):
        return
    stamp = _notices_version()
    if stamp != _notices['version']:
        _notices['version'] = stamp
        points._refresh_in_background()


def refresh_notices():
    """Reads the notices again now (a date's copy just came on demand, zamudil.ensure)."""
    _notices['version'] = _notices_version()
    try:
        points._refresh(force=True)
    except UpstreamError:
        pass


def notice_end(item: dict, i: int) -> Optional[date]:
    """The last day notice `i` of a feed record names in its time span (`Cas`, "26.10.2026-30.10.2026"), if any."""
    dates = DATE.findall(_cell(item, 'Cas', i))
    if not dates:
        return None
    d, m, y = dates[-1]
    try:
        return date(int(y), int(m), int(d))
    except ValueError:
        return None


def current_notices(raw: list, today: date) -> list:
    """`raw` without the notices whose last day has passed. A record can group several notices (ID_ovire[i] with
    Naslov[i], Opis[i], Cas[i] ...): those are cut per notice, a record left with none is dropped."""
    out = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        ids = item.get('ID_ovire') or []
        keep = [i for i in range(len(ids)) if (notice_end(item, i) or today) >= today]
        if not keep:
            continue
        out.append({k: [v[i] for i in keep if i < len(v)] if isinstance(v, list) and len(v) == len(ids) else v for k, v in item.items()})
    return out


def save_notices(raw: list, now: Optional[float] = None) -> None:
    """The last good notices to PRESTOP_SZ_NOTICES_FILE (written to a temporary file, then moved over the old one, so
    a crash never leaves half a file)."""
    path = getattr(settings, 'PRESTOP_SZ_NOTICES_FILE', '')
    if not path:
        return
    try:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + '.tmp')
        tmp.write_text(json.dumps({'savedAt': now or time.time(), 'notices': raw}, ensure_ascii=False), encoding='utf-8')
        os.replace(tmp, target)
    except OSError as e:
        logger.warning('SŽ notices not saved to %s: %r', path, e)


def saved_notices(today: Optional[date] = None) -> tuple[list, Optional[float]]:
    """(the notices saved last that still run today or later, when they were saved); ([], None) without a file."""
    path = getattr(settings, 'PRESTOP_SZ_NOTICES_FILE', '')
    try:
        body = json.loads(Path(path).read_text(encoding='utf-8')) if path else None
        notices, at = body['notices'], float(body['savedAt'])
    except (OSError, ValueError, KeyError, TypeError):
        return [], None
    return current_notices(notices, today or datetime.now(LOCAL).date()), at


def _from_disk() -> None:
    """Every notices URL failed and none was read since this server started: the last good notices from disk, so a
    restart during an outage keeps today's closures and their buses. The points cache then holds them as a failed
    read (retried every minute; /health says stale)."""
    if _notices['raw'] is not None:
        return
    saved, at = saved_notices()
    if not saved:
        return
    _notices.update(raw=saved, saved=at, since=_notices['since'] or at)
    points._snap = Snapshot(notice_points(saved), min(at, time.time() - points.ttl), error='every notices URL failed: notices saved on disk')
    logger.warning('Every SŽ notices URL failed: using the %d notices saved %s', len(saved), mapping.iso(at))


SZ_NOTICES_PAGE = 'https://potniski.sz.si/ovire-in-izredne-spremembe/'
DATE = re.compile(r'(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})')
TAGS = re.compile(r'<[^>]+>')


def _cell(item: dict, key: str, i: int) -> str:
    value = item.get(key)
    if isinstance(value, list):
        value = value[i] if i < len(value) else (value[0] if len(value) == 1 else '')
    return value.strip() if isinstance(value, str) else ''


def notice_alert_id(number: str) -> str:
    """The id OTP gives SŽ notice `number` ("alert:" + base64 "Alert:IJPP:SZ-OVIRA-<n>"), so a notice read from SŽ
    and the same notice once OTP has it are one alert."""
    return 'alert:' + base64.b64encode(f'Alert:IJPP:SZ-OVIRA-{number}'.encode()).decode().rstrip('=')


def sz_notice_alerts(raw_notices, known: list[dict], tables: Optional[sztimetables.Timetables],
                     line_routes: Callable[[dict], list[str]] = lambda alert: []) -> list[dict]:
    """Replacement notices read from SŽ's own notices feed, for those whose replacement timetable we have (a usable
    file) but OTP has no alert for yet (11198 on 2026-10-14): its buses run all the same, under an alert that names
    the line (`Relacija`) and, through `line_routes`, the SŽ routes on it."""
    if not isinstance(raw_notices, list):
        return []
    have = {notice_id(a) for a in known}
    # The same notice OTP has under SŽ's own number (zamudil's records have numbers of their own, zamudil.notice_number)
    titles = {title_key(a.get('title') or '') for a in known if a.get('source') == 'sz'}
    out = []
    for item in raw_notices:
        if not isinstance(item, dict):
            continue
        for i, number in enumerate(item.get('ID_ovire') or []):
            number = str(number)
            files = tables.files_for(number) if tables else []
            trains = _trains_cell(item, i)
            # zamudil's notices name their trains, so they replace them even without a readable timetable (guessed
            # from the notice, `synthesize`); the old feed's only where we have the timetable
            if number in have or (trains is None and not any(f.get('status') in ('ok', 'unsure') for f in files)):
                continue
            title, line = _cell(item, 'Naslov', i), _cell(item, 'Relacija', i)
            spans = notice_spans(item, i, files)
            if not title or not spans or title_key(title) in titles:
                continue
            first, last = spans[0][0], spans[-1][1]
            start = datetime(first.year, first.month, first.day, tzinfo=LOCAL).timestamp()
            end = datetime(last.year, last.month, last.day, 23, 59, tzinfo=LOCAL).timestamp()
            text = re.sub(r'\n{3,}', '\n\n', TAGS.sub('', html.unescape(_cell(item, 'Opis', i)))).strip()
            alert_id = notice_alert_id(number)
            alert = {'id': alert_id, 'title': title[:300], 'message': '\n\n'.join(p for p in (f'Proga: {line}' if line else '', text) if p),
                     'operatorId': 'IJPP:1161', 'stopIds': [], 'routeIds': [], 'validFrom': mapping.iso(start), 'validTo': mapping.iso(end),
                     'sourceUrl': _cell(item, 'Povezava', i) or SZ_NOTICES_PAGE, 'kind': mapping.alert_kind(f'{title} {text}'), 'source': 'sz',
                     'from': mapping.iso(start), 'to': mapping.iso(end),
                     '_from': start, '_to': end, '_aliases': [alert_id], '_line': line}
            if len(spans) > 1 or _cell(item, 'CasVir', i) == 'listed':
                alert['_dates'] = frozenset((a + timedelta(days=k)).strftime('%Y%m%d') for a, b in spans for k in range((b - a).days + 1))
            if trains is not None:
                alert.update(_trains=trains, _trains_on=_trains_by_day(item, i))
                alert['routeIds'] = train_routes(trains)
            else:
                alert['routeIds'] = sorted(line_routes(alert))
            have.add(number)
            titles.add(title_key(title))
            out.append(alert)
    return out


def title_key(title: str) -> str:
    return ' '.join(re.findall(r'[a-z0-9]+', mapping.fold(title)))


def _trains_cell(item: dict, i: int) -> Optional[frozenset]:
    """The trains of notice `i` of a record (`Vlaki`, zamudil's records), as numbers in text; None without."""
    value = item.get('Vlaki')
    value = value[i] if isinstance(value, list) and i < len(value) and isinstance(value[i], list) else None
    return frozenset(str(n) for n in value) if value is not None else None


def _trains_by_day(item: dict, i: int) -> dict[str, frozenset]:
    value = item.get('VlakiPoDnevih')
    value = value[i] if isinstance(value, list) and i < len(value) and isinstance(value[i], dict) else {}
    return {d.replace('-', ''): frozenset(str(n) for n in numbers) for d, numbers in value.items() if isinstance(numbers, list)}


def notice_spans(item: dict, i: int, files: Sequence[dict] = ()) -> list[tuple[date, date]]:
    """The spans of days notice `i` is in effect (`Cas`: "26.10.2026-30.10.2026, 03.11.2026-06.11.2026"). A notice
    whose title gave no readable dates (`CasVir` 'listed': the dates zamudil listed it on) takes its timetable's
    validity when there is one."""
    found = DATE.findall(_cell(item, 'Cas', i))
    days = []
    for d, m, y in found:
        try:
            days.append(date(int(y), int(m), int(d)))
        except ValueError:
            return []
    spans = [(days[k], days[k + 1] if k + 1 < len(days) else days[k]) for k in range(0, len(days), 2)]
    if _cell(item, 'CasVir', i) == 'listed':
        valid = [(f.get('valid') or {}) for f in files if f.get('status') in ('ok', 'unsure')]
        dates = sorted({date.fromisoformat(d) for v in valid for d in v.get('dates') or []}
                       | {date.fromisoformat(v['from']) + timedelta(days=k) for v in valid if v.get('from') and v.get('to') and not v.get('dates')
                          for k in range((date.fromisoformat(v['to']) - date.fromisoformat(v['from'])).days + 1)})
        if dates:
            spans = zamudil._merged_days(dates)
    return spans


def train_routes(numbers: Iterable[str]) -> list[str]:
    """SŽ's train routes (one per train) of these train numbers."""
    from . import sources
    routes = sources.routes.peek()
    wanted = set(numbers)
    return sorted(rid for rid, r in (routes.value if routes else {}).items()
                  if r.get('agencyId') in mapping.REPLACEMENT_AGENCIES and r.get('mode') == 'RAIL'
                  and sz.train_parts(mapping.route_name(r))[1] in wanted)


def rail_routes_on(alert: dict) -> list[str]:
    """SŽ train routes calling at stations on both sides of the notice's section (the line it closes)."""
    from . import sources
    pats, routes = sources.patterns.peek(), sources.routes.peek()
    if not pats or not routes:
        return []
    names = sources.stop_names()
    notice = sides(alert)
    if len(notice) < 2:
        return []
    out = set()
    for p in pats.value['patterns']:
        route = routes.value.get(p['routeId']) or {}
        if route.get('agencyId') not in mapping.REPLACEMENT_AGENCIES or route.get('mode') != 'RAIL':
            continue
        stations = [names.get(s, '') for s in p['stops']]
        if all(any(names_match(n, st) for n in side for st in stations) for side in notice[:2]):
            out.add(p['routeId'])
    return sorted(out)


def notice_alerts(alerts: list[dict], tables: Optional[sztimetables.Timetables] = None) -> list[dict]:
    """`alerts` and SŽ's notices OTP doesn't have yet (sz_notice_alerts), with SŽ's feed as last read. SŽ's notices
    OTP ties to no route (a line that runs abroad) get the SŽ routes on their line."""
    for a in alerts:
        if a.get('source') == 'sz' and not a['routeIds']:
            a['routeIds'] = rail_routes_on(a)
    made = sz_notice_alerts(_notices['raw'], alerts, tables or sztimetables.current(), rail_routes_on)
    otp_titles = {title_key(a.get('title') or '') for a in alerts if a.get('source') == 'sz'}
    return alerts + made + [dict(a) for a in train_alerts() if a['_key'] not in otp_titles]


ZAMUDIL_PREFIX = 'sz-zamudil:'
_train_alerts: dict = {'stamp': None, 'value': []}


def train_alerts() -> list[dict]:
    """zamudil.si's other notices (G4: trains joined at Zidani Most, stops skipped abroad, car-train loading, delays
    from works) as alerts on the trains they name, for the days they are listed on: the train page, its board rows,
    journey legs (`_leg_notice`: a leg's short line whatever its kind) and the train on the map carry them. Markdown
    links become their words, the first link the alert's source; ÖBB's are titled so. Worked out again only when a
    copy or the routes changed."""
    from . import sources
    if not zamudil.enabled():
        return []
    lists = zamudil.copies(zamudil.NOTICES)
    routes = sources.routes.peek()
    stamp = (tuple((d, id(data)) for d, data in lists), id(routes))
    if _train_alerts['stamp'] == stamp:
        return _train_alerts['value']
    out = []
    for n in zamudil.train_notices(lists):
        first, last = min(n['days']), max(n['days'])
        start = datetime(first.year, first.month, first.day, tzinfo=LOCAL).timestamp()
        # its trains' whole service day (a train after midnight still runs that day)
        end = datetime(last.year, last.month, last.day, 4, tzinfo=LOCAL).timestamp() + 86400
        title = f'ÖBB: {n["title"]}' if n['source'] == 'oebb' else n['title']
        alert_id = ZAMUDIL_PREFIX + n['number']
        out.append({'id': alert_id, 'title': title[:300], 'message': n['text'][:2000], 'operatorId': 'IJPP:1161', 'stopIds': [],
                    'routeIds': train_routes(n['trains']) if n['trains'] else [],
                    'validFrom': mapping.iso(start), 'validTo': mapping.iso(end), 'from': mapping.iso(start), 'to': mapping.iso(end),
                    'sourceUrl': n['url'] or SZ_NOTICES_PAGE, 'kind': mapping.alert_kind(f'{n["title"]} {n["text"][:400]}'), 'source': 'sz',
                    '_from': start, '_to': end, '_aliases': [alert_id], '_trains': frozenset(n['trains']), '_leg_notice': True,
                    '_key': title_key(n['title'])})
    _train_alerts.update(stamp=stamp, value=out)
    return out


def train_alert_ids(route_id: str, at: float) -> list[str]:
    """Ids of zamudil's train notices on this train's route in effect at `at` (the train on the map, G4)."""
    return [a['id'] for a in train_alerts() if route_id in a['routeIds'] and mapping.alert_active(a, at)]


bus_patterns = Cached(_load_bus_patterns, ttl=6 * 3600, max_stale=48 * 3600, revalidate=6 * 3600)
points = Cached(_load_points, ttl=6 * 3600, max_stale=7 * 86400, revalidate=6 * 3600)


def notices_source() -> dict:
    """Whether SŽ's closure notices reach us at all (OTP's `SZ-OVIRA` alerts or SŽ's notices feed): without them
    there are no replacement buses beyond the feed's own (2026-10-26: OTP had none and the feed answered 500), and
    /health says so instead of the disruptions list just showing delays."""
    from . import sources
    alerts, feed = sources.alerts_raw.peek(), points.peek()
    in_otp = bool(alerts and any(notice_id(a) for a in alerts.value))
    # zamudil's notices without a closure today are an answer too
    feed_ok = bool(feed and not feed.error and (_notices['raw'] or _notices['source'] in ('zamudil', 'szsite')))
    if in_otp or feed_ok:
        status = 'live'
    elif _notices['raw'] or not alerts or not (feed or points._last_error):
        # The feed fails but its last notices still stand, or (just after a restart) a source wasn't read yet:
        # not an outage to tell people about.
        status = 'stale'
    else:
        status = 'unavailable'
    stamps = [s.fetched_at for s in (alerts if in_otp else None, feed if _notices['raw'] else None) if s]
    ok = [s.fetched_at for s in (alerts if in_otp else None, feed if feed_ok else None) if s]
    if ok:
        _notices['since'] = max(ok + [_notices['since'] or 0])
    since = mapping.iso(_notices['since']) if _notices['since'] else None
    return {'id': 'sz:notices', 'name': 'SŽ closures and replacement buses (notices)', 'status': status,
            'updatedAt': mapping.iso(max(stamps)) if stamps else None, 'capabilities': ['alerts'], 'since': since}
_warming = threading.Lock()


def warm():
    """Load the inputs in the background (called when the timetable reloads); requests never wait on them."""
    def run():
        from . import sources
        try:
            for cache in (sources.alerts_raw, bus_patterns, points, sources.stops):
                try:
                    cache.get()
                except UpstreamError as e:
                    logger.info('Closure input unavailable: %r', e)
            sztimetables.load()
        finally:
            _warming.release()
    if _warming.acquire(blocking=False):
        threading.Thread(target=run, daemon=True, name='prestop-closures').start()


_fingerprint: dict = {'ref': None, 'value': None}


def notices_fingerprint(alerts_raw) -> int:
    """The notices' content: each refresh (every minute) hands back an equal list as a new object, which
    must not rebuild every synthetic bus."""
    if _fingerprint['ref'] is not alerts_raw:
        _fingerprint.update(ref=alerts_raw, value=hash(json.dumps(alerts_raw, sort_keys=True, default=str)))
    return _fingerprint['value']


def inputs():
    """(alerts, bus patterns, notice points, bus stops) when all are loaded, else None (no synthetic buses yet).
    The tuple's members are the cached values themselves, so callers can tell when one changed."""
    from . import sources
    notices_changed()
    snaps = [sources.alerts_raw.peek(), bus_patterns.peek(), points.peek(), sources.stops.peek()]
    if any(s is None for s in snaps[:2]) or snaps[3] is None:
        return None
    return snaps[0].value, snaps[1].value, snaps[2].value if snaps[2] else _NO_POINTS, snaps[3].value


_NO_POINTS: dict = {}  # notice points not loaded (yet): always this one object, or each call rebuilds the plan


def build(trips: list[dict], real: dict[str, list[dict]], loaded, tables: Optional[sztimetables.Timetables] = None) -> dict:
    """`plan` with the loaded inputs (see `inputs`)."""
    alerts_raw, patterns, linked, stop_index = loaded
    return plan(trips, real, notice_alerts(mapping.build_alerts(alerts_raw, 'sl'), tables), patterns, linked, stop_index, tables)


def unverified(buses: list[dict]) -> list[tuple[str, str]]:
    """(station id, name) of stops placed by a guess, for a person to check."""
    return sorted({(s['gtfsId'], s.get('name') or '') for b in buses for s in b['stops'] if s.get('unverified')})
