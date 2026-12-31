"""A train's calls beyond where the national feed has it, from the operator's own timetable.

The feed ends R 7983 (Nova Gorica - Venezia Mestre) and R 7985 (Nova Gorica - Treviso) at Gorizia Centrale, and in
summer 1281 and 1280 at Ilirska Bistrica (on to and from Rijeka), 1470 and 1471 at Rakitovec (Buzet - Pula). Their
calls beyond are Trenitalia's (data/trains_onward.json, scripts/build-trains-onward.py) and HZPP's
(data/trains_hzpp.json, scripts/build-trains-hzpp.py), both named in /legal and Credits. Nothing else is taken from
those files, and none of it is live. Whole trains the feed lacks are not here (data/gtfs/IJPP, supplement.py).

A run of the files is its calls in running order with one of them the joint, the station the feed has it too: the
first call (the run goes on from there), or with `before` the last (the run comes to there). It joins the feed's train
where it can be seen to be the same run: the number, a date the operator lists, the feed's end station, and the feed's
time there. Where the operator has a time at the joint too, the two are within MEETS; where it has none (HZPP has no
station in Slovenia), the next call is under abroad.MAX_GAP from the feed's time, and no call is made up at the joint:
no board says when the train leaves there towards the stations beyond. A feed that says otherwise, or that some day
lists the whole run itself, is left as it is. The calls go in as one more leg of the train (`legs`), as the feed itself
cuts an international train at a border, so the board, the trip page, the map and the train's ends come from abroad.py
as for any other. What the feed is also asked for without a timetable (the line's stops, the stop list, the line map)
gets the same calls here.
"""
import json
import logging
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Optional
from zoneinfo import ZoneInfo

from . import abroad, geometry, mapping, railtrack
from .sz import station_key

logger = logging.getLogger(__name__)
DATA = Path(__file__).resolve().parent / 'data' / 'trains_onward.json'
HZPP = DATA.with_name('trains_hzpp.json')
LOCAL = ZoneInfo('Europe/Ljubljana')  # Italy's time is the same
MEETS = 300  # s: the furthest the feed's time at the joint is from the operator's (R 7974's two are 14 min apart)
PATTERN = 'onward:'  # a pattern code of ours: onward:<number>:<run>


@lru_cache(maxsize=1)
def data() -> dict:
    """The files' stations and runs together, each run with its own file's `validTo`. A file that cannot be read is
    left out: its trains then end where the feed ends them."""
    out: dict = {'stations': {}, 'trains': {}}
    for path, needed in ((DATA, True), (HZPP, False)):
        if not needed and not path.exists():
            continue  # HZPP's file may be left out: its trains then end where the feed ends them
        try:
            found = _checked(json.loads(path.read_text(encoding='utf-8')))
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            logger.warning('Calls beyond the feed not read from %s: %r', path.name, e)
            continue
        out['stations'].update(found['stations'])
        for number, runs in found['trains'].items():
            out['trains'].setdefault(number, []).extend({**run, 'validTo': found['validTo']} for run in runs)
    return out


def _checked(found: dict) -> dict:
    """`found`, once everything read from it here has been read: a file that lacks a part raises now, not in the
    middle of a board or the timetable's load."""
    found['validTo'].replace('-', '')
    for name, lat, lon in found['stations'].values():
        station_key(name), float(lat), float(lon)
    for runs in found['trains'].values():
        for run in runs:
            set(run['dates'])
            if len(run['calls']) < 2:
                raise ValueError('a run with no call beyond the joint')
            found['stations'][_joint(run)[0]]
            _, arrives, leaves = _joint(run)
            if (arrives is None) != (leaves is None) or (run.get('before') and arrives is not None):
                raise ValueError('a time at the joint only as arrival and departure, of a run that goes on from it')
            if arrives is not None:
                _seconds(arrives), _seconds(leaves)
            for stop_id, arrives, leaves in _beyond(run):
                found['stations'][stop_id], _seconds(arrives), _seconds(leaves)
    return found


def _joint(run: dict) -> list:
    """The call of a run where the feed has the train too: [stop id, arrives or None, leaves or None]."""
    return run['calls'][-1 if run.get('before') else 0]


def _beyond(run: dict) -> list:
    return run['calls'][:-1] if run.get('before') else run['calls'][1:]


def _station(stop_id: str) -> dict:
    name, lat, lon = data()['stations'][stop_id]
    return {'gtfsId': stop_id, 'name': name, 'lat': lat, 'lon': lon}


def _runs(route: Optional[dict]) -> list[dict]:
    """The data's runs of a train route ({'calls', 'dates'}); none for a bus or another number."""
    if not route or (route.get('mode') or 'RAIL').upper() != 'RAIL':
        return []
    return data()['trains'].get(abroad._number(mapping.route_name(route)) or '') or []


def _seconds(clock: str) -> int:
    h, m = clock.split(':')
    return int(h) * 3600 + int(m) * 60


def _at_joint(run: dict, stop_name: Optional[str]) -> bool:
    return station_key(stop_name or '') == station_key(_station(_joint(run)[0])['name'])


def _joins(route: Optional[dict], end_stop: Optional[str], at: float, service_day: int, before: bool = False) -> Optional[tuple[int, dict]]:
    """(index, run) of the data's run that goes on from a train of this route ending at the station `end_stop` at `at`
    (`before`: that comes to a train starting there, leaving at `at`), on the service day stamped `service_day`; None
    when the files have none for it."""
    day = f'{datetime.fromtimestamp(service_day + 12 * 3600, LOCAL):%Y%m%d}'
    for i, run in enumerate(_runs(route)):
        if bool(run.get('before')) != before or day not in run['dates'] or not _at_joint(run, end_stop):
            continue
        _, there, leaves = _joint(run)
        if there is not None:
            meets = abs(at - service_day - _seconds(there)) <= MEETS and service_day + _seconds(leaves) >= at
        else:
            gap = at - service_day - _seconds(_beyond(run)[-1][2]) if before else service_day + _seconds(_beyond(run)[0][1]) - at
            meets = 0 < gap <= abroad.MAX_GAP
        if meets:
            return i, run
    return None


# ---------------------------------------------------------------- the timetable

def is_leg(run: dict) -> bool:
    """A timetable run that is one of `legs`: wholly abroad and filed under the feed's own trip id, so whoever looks a
    train up by its id or number for what happens in Slovenia passes it by."""
    return (run.get('pattern') or '').startswith(PATTERN)


def _listed_beyond(trips: list[dict], number: str, day: int, run: dict) -> bool:
    beyond = {station_key(_station(sid)['name']) for sid, _, _ in _beyond(run)}
    return any(t['serviceDay'] == day and t['route'].get('mode') == 'RAIL' and abroad._number(mapping.route_name(t['route'])) == number
               and any(station_key(s.get('name') or '') in beyond for s in t['stops']) for t in trips)


def legs(trips: Iterable[dict]) -> list[dict]:
    """The legs to add to a timetable (scheduled._one_each), one for each train the feed has short, and for each side
    it lacks. Each is filed under the feed's own trip id, marked 'cut' as a piece of a copy is (abroad.own_runs): it is
    never the run a trip page asks for, and a followed vehicle stays the same one beyond the joint. 'joint': the index
    of the joint among its stops; 'timed': the operator has a time there too. 'origin' (of a leg that goes on) or 'end'
    (of one that comes in): the train's other end and its time there, for the boards beyond. 'standsFrom': on the map
    the train stands at the joint from then on."""
    trips = list(trips)
    out, seen = [], set()
    for trip in trips:
        stops = trip.get('stops') or []
        if len(stops) < 2:
            continue
        day = trip['serviceDay']
        for before, at in ((False, trip['scheduledArrivals'][-1]), (True, trip['scheduledDepartures'][0])):
            joint = stops[0 if before else -1]
            if not (found := _joins(trip.get('route'), joint.get('name'), at, day, before)):
                continue
            i, run = found
            number = abroad._number(mapping.route_name(trip['route']))
            # Once, though the feed lists a train on two routes now and then; not at all when it has calls beyond the joint.
            if (number, day, before) in seen or _listed_beyond(trips, number, day, run):
                continue
            seen.add((number, day, before))
            beyond, timed = _beyond(run), _joint(run)[1] is not None
            stations = [_station(sid) for sid, _, _ in beyond]
            arrivals = [day + _seconds(a) for _, a, _ in beyond]
            departures = [day + _seconds(d) for _, _, d in beyond]
            if before:  # in at the joint at the feed's own time
                stations, arrivals, departures = [*stations, joint], [*arrivals, at], [*departures, at]
                ends = {'end': (stops[-1], trip['scheduledArrivals'][-1]), 'joint': len(beyond)}
            else:  # from the joint on: in at the feed's own time, out at the operator's where it has one
                leaves = day + _seconds(_joint(run)[2]) if timed else at
                stations, arrivals, departures = [joint, *stations], [at, *arrivals], [leaves, *departures]
                ends = {'origin': (stops[0], trip['scheduledDepartures'][0]), 'standsFrom': at + 60, 'joint': 0}
            out.append({
                'id': trip['id'], 'route': trip['route'], 'pattern': f'{PATTERN}{number}:{i}', 'headsign': trip.get('headsign'),
                'stops': stations, 'arrivals': arrivals, 'departures': departures, 'delays': [None] * len(stations),
                'scheduledArrivals': list(arrivals), 'scheduledDepartures': list(departures),
                'serviceDay': day, 'canceled': False, 'cut': True, 'timed': timed, **ends,
            })
    return out


def stoptimes(stop_id: str, added: Iterable[dict], start: float, until: float) -> list[dict]:
    """The calls of `added` legs (`legs`) at a stop between `start` and `until`, in OTP's shape of a board's
    (sources.BOARD_Q), for the rows the feed cannot give. At the joint only the side beyond, and only where the operator
    has a time there: the feed's own row has the rest."""
    out = []
    for leg in added:
        day, stops = leg['serviceDay'], leg['stops']
        origin, began = leg.get('origin') or (stops[0], leg['departures'][0])
        end, ended = leg.get('end') or (stops[-1], leg['arrivals'][-1])
        last = len(stops) - 1
        for i, stop in enumerate(stops):
            if (i == leg['joint'] and not leg['timed']) or stop['gtfsId'] != stop_id or not start <= leg['scheduledDepartures'][i] < until:
                continue
            out.append({
                'serviceDay': day, 'stopPosition': 1000 + i, 'realtime': False, 'realtimeState': 'SCHEDULED', 'headsign': None,
                'scheduledArrival': leg['scheduledArrivals'][i] - day, 'realtimeArrival': leg['scheduledArrivals'][i] - day,
                'scheduledDeparture': leg['scheduledDepartures'][i] - day, 'realtimeDeparture': leg['scheduledDepartures'][i] - day,
                'stop': {'platformCode': None}, 'pickupType': None, 'dropoffType': 'NONE' if i == 0 else None,
                'trip': {'gtfsId': leg['id'], 'directionId': None, 'tripHeadsign': leg.get('headsign'), 'route': leg['route'],
                         'departureStoptime': {'scheduledDeparture': began - day, 'stop': origin},
                         'arrivalStoptime': {'stopPosition': 1000 + last, 'scheduledArrival': ended - day, 'stop': end}},
            })
    return out


def end_beyond(route: dict, last_stop: dict, arrives: Optional[int], service_day: int) -> Optional[str]:
    """For a board row whose train the feed ends at `last_stop`, arriving `arrives` s after the service day began: the
    place it really goes to (abroad.place), where the file joins it."""
    if arrives is None or not (found := _joins(route, last_stop.get('name'), service_day + arrives, service_day)):
        return None
    return abroad.place(_station(_beyond(found[1])[-1][0])['name'])


# ---------------------------------------------------------------- what the feed is asked for without a day's times

def _current(run: dict, today: date) -> bool:
    return f'{today:%Y%m%d}' <= run['validTo'].replace('-', '')


def _extension(route: Optional[dict], stops: list[dict], today: Optional[date] = None, before: bool = False) -> Optional[tuple[str, dict]]:
    """(pattern code, run) that a pattern of `route` ending at a run's joint goes on as (`before`: that one starting
    there comes from), while the run's file is valid."""
    runs = _runs(route)
    if not runs or not stops:
        return None
    day = today or datetime.now(LOCAL).date()
    end = stops[0 if before else -1].get('name')
    fits = [n for n, run in enumerate(runs) if bool(run.get('before')) == before and _at_joint(run, end) and _current(run, day)]
    if not fits:
        return None
    listed = f'{day:%Y%m%d}'
    i = max(fits, key=lambda n: (listed in runs[n]['dates'], len(runs[n]['dates'])))
    return f'{PATTERN}{abroad._number(mapping.route_name(route))}:{i}', runs[i]


def _onwards(run: dict) -> list[dict]:
    """The stations beyond the joint, in running order."""
    return [_station(sid) for sid, _, _ in _beyond(run)]


def extended_route(route: dict, day: date) -> dict:
    """OTP's route as trips.LINE_Q reads it, its patterns going on beyond the joint ('onwardTo') and coming from
    beyond it ('onwardFrom')."""
    patterns, ends = [], {}
    for p in route.get('patterns') or []:
        stops = p.get('stops') or []
        head = _extension(route, stops, day, before=True)
        tail = _extension(route, stops, day)
        if not head and not tail:
            patterns.append(p)
            continue
        line = _drawing(p)
        if head:
            line = [*shape(head[0])['coords'][:-1], *line]
        if tail:
            line = [*line, *shape(tail[0])['coords'][1:]]
        stops = [*(_onwards(head[1]) if head else []), *stops, *(_onwards(tail[1]) if tail else [])]
        patterns.append({**p, 'stops': stops, 'patternGeometry': None, 'shapeCoordinates': line})
        if head:
            ends['onwardFrom'] = abroad.place(stops[0]['name'])
        if tail:
            ends['onwardTo'] = abroad.place(stops[-1]['name'])
    return {**route, 'patterns': patterns, **ends}


def _drawing(pattern: dict) -> list:
    """The feed's drawing of a pattern, through its stops where it has none."""
    own = mapping.decode_polyline((pattern.get('patternGeometry') or {}).get('points') or '')
    return own if len(own) > 1 else [[s['lon'], s['lat']] for s in pattern['stops']]


def extended_patterns(patterns: list[dict], routes: Iterable[dict]) -> tuple[list[dict], list[dict]]:
    """(sources.patterns' records, going on beyond the joint; the stops that adds, in sources.STOPS_Q's shape).
    `routes`: the routes of those records ({'gtfsId', 'shortName', 'longName', 'mode', 'agency'})."""
    by_id = {r['gtfsId']: r for r in routes if r and r.get('gtfsId')}
    out, lines = [], {}
    for p in patterns:
        route = by_id.get(p.get('routeId'))
        head = _extension(route, [{'name': p.get('first')}], before=True) if route else None
        tail = _extension(route, [{'name': p.get('last')}]) if route else None
        if not head and not tail:
            out.append(p)
            continue
        ahead, behind = _onwards(head[1]) if head else [], _onwards(tail[1]) if tail else []
        out.append({**p, 'stops': [*(s['gtfsId'] for s in ahead), *p['stops'], *(s['gtfsId'] for s in behind)],
                    **({'first': ahead[0]['name']} if ahead else {}), **({'last': behind[-1]['name']} if behind else {})})
        for s in (*ahead, *behind):
            lines.setdefault(s['gtfsId'], {})[route['gtfsId']] = {'gtfsId': route['gtfsId'], 'mode': 'RAIL', 'agency': route.get('agency')}
    stops = [{**_station(sid), 'vehicleMode': 'RAIL', 'platformCode': None, 'parentStation': None, 'routes': list(found.values())}
             for sid, found in lines.items()]
    return out, stops


def rail_routes(routes: list[dict], today: date) -> list[dict]:
    """The stretches beyond the joint as routes of their own, in the shape of raillines._query's answer: the line map
    draws them like the feed's."""
    out = []
    for route in routes:
        for p in route.get('patterns') or []:
            stops = p.get('stops') or []
            for before in (False, True):
                if not (found := _extension(route, stops, today, before)):
                    continue
                code, run = found
                calls = [*_onwards(run), stops[0]] if before else [stops[-1], *_onwards(run)]
                out.append({**{k: route.get(k) for k in ('gtfsId', 'shortName', 'mode', 'agency')},
                            'patterns': [{'code': code, 'stops': calls, 'trips': [{'activeDates': run['dates']}]}]})
    return out


def served(today: date, days: int) -> set[str]:
    """The stations beyond the joint a train of the files calls at on `today` or the `days` after."""
    first, last = f'{today:%Y%m%d}', f'{date.fromordinal(today.toordinal() + days):%Y%m%d}'
    return {sid for runs in data()['trains'].values() for run in runs if any(first <= d <= last for d in run['dates'])
            for sid, _, _ in _beyond(run)}


@lru_cache(maxsize=32)
def shape(code: str) -> dict:
    """The drawing of one run beyond the joint, along the railway where the track files have it."""
    number, i = code.removeprefix(PATTERN).split(':')
    return along_rails([_station(sid) for sid, _, _ in data()['trains'][number][int(i)]['calls']])


def along_rails(stops: list[dict]) -> dict:
    """A shape through `stops` ({'name', 'lat', 'lon'}) along the railway where the track files have it."""
    coords: list = []
    for a, b in zip(stops, stops[1:]):
        ends = [[a['lon'], a['lat']], [b['lon'], b['lat']]]
        leg = railtrack.between(*ends) or ends
        coords += leg[1:] if coords and leg[0] == coords[-1] else leg
    coords = geometry.simplify(coords, geometry.SHAPE_POINTS)
    return {'coords': coords, 'cum': geometry.cumulative(coords), 'distances': geometry.stop_distances(coords, stops), 'stops': stops}


def shapes() -> dict[str, dict]:
    """pattern code -> `shape`, for every run of the file."""
    return {f'{PATTERN}{number}:{i}': shape(f'{PATTERN}{number}:{i}') for number, runs in data()['trains'].items() for i in range(len(runs))}
