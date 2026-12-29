"""A train's calls beyond where the national feed ends it, from the operator's own timetable.

The feed ends R 7983 (Nova Gorica - Venezia Mestre) and R 7985 (Nova Gorica - Treviso) at Gorizia Centrale. Their
calls beyond are Trenitalia's (data/trains_onward.json, scripts/build-trains-onward.py; named in /legal and Credits).
Nothing else is taken from that file, and none of it is live.

The calls join the feed's train where it can be seen to be the same run: the number, a date the operator lists, the
feed's last station, and the feed's time there within MEETS of the operator's. A feed that says otherwise, or that
some day lists the whole run itself, is left as it is. They go in as one more leg of the train (`legs`), as the feed
itself cuts an international train at a border, so the board, the trip page, the map and the train's ends come from
abroad.py as for any other. What the feed is also asked for without a timetable (the line's stops, the stop list,
the line map) gets the same calls here.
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
LOCAL = ZoneInfo('Europe/Ljubljana')  # Italy's time is the same
JOINT = 'Gorizia Centrale'
MEETS = 300  # s: the furthest the feed's time at the joint is from the operator's (R 7974's two are 14 min apart)
PATTERN = 'onward:'  # a pattern code of ours: onward:<number>:<run>


@lru_cache(maxsize=1)
def data() -> dict:
    try:
        return _checked(json.loads(DATA.read_text(encoding='utf-8')))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:  # the trains then end where the feed ends them
        logger.warning('Calls beyond the feed not read: %r', e)
        return {'stations': {}, 'trains': {}, 'validTo': ''}


def _checked(found: dict) -> dict:
    """`found`, once everything read from it here has been read: a file that lacks a part raises now, not in the
    middle of a board or the timetable's load."""
    found['validTo'].replace('-', '')
    for name, lat, lon in found['stations'].values():
        station_key(name), float(lat), float(lon)
    for runs in found['trains'].values():
        for run in runs:
            set(run['dates'])
            first, *beyond = run['calls']
            for stop_id, arrives, leaves in (first, *beyond):
                found['stations'][stop_id], _seconds(arrives), _seconds(leaves)
            if not beyond:
                raise ValueError('a run with no call beyond the joint')
    return found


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


def _joins(route: Optional[dict], last_stop: Optional[str], arrives: float, service_day: int) -> Optional[tuple[int, dict]]:
    """(index, run) of the data's run that goes on from a train of this route ending at the station `last_stop` at
    `arrives`, on the service day stamped `service_day`; None when the file has none for it."""
    if station_key(last_stop or '') != station_key(JOINT):
        return None
    day = f'{datetime.fromtimestamp(service_day + 12 * 3600, LOCAL):%Y%m%d}'
    for i, run in enumerate(_runs(route)):
        _, there, leaves = run['calls'][0]
        if day in run['dates'] and abs(arrives - service_day - _seconds(there)) <= MEETS and service_day + _seconds(leaves) >= arrives:
            return i, run
    return None


# ---------------------------------------------------------------- the timetable

def is_leg(run: dict) -> bool:
    """A timetable run that is one of `legs`: wholly abroad and filed under the feed's own trip id, so whoever looks a
    train up by its id or number for what happens in Slovenia passes it by."""
    return (run.get('pattern') or '').startswith(PATTERN)


def _listed_beyond(trips: list[dict], number: str, day: int, run: dict) -> bool:
    beyond = {station_key(_station(sid)['name']) for sid, _, _ in run['calls'][1:]}
    return any(t['serviceDay'] == day and t['route'].get('mode') == 'RAIL' and abroad._number(mapping.route_name(t['route'])) == number
               and any(station_key(s.get('name') or '') in beyond for s in t['stops']) for t in trips)


def legs(trips: Iterable[dict]) -> list[dict]:
    """The legs to add to a timetable (scheduled._one_each), one for each train the feed ends short. Each is filed under
    the feed's own trip id, marked 'cut' as a piece of a copy is (abroad.own_runs): it is never the run a trip page
    asks for, and a followed vehicle stays the same one beyond the joint. 'origin': the train's first stop and its
    departure, for the boards beyond. 'standsFrom': on the map the train stands at the joint from then on."""
    trips = list(trips)
    out, seen = [], set()
    for trip in trips:
        stops = trip.get('stops') or []
        if len(stops) < 2 or not (found := _joins(trip.get('route'), stops[-1].get('name'), trip['scheduledArrivals'][-1], trip['serviceDay'])):
            continue
        i, run = found
        number, day, arrives = abroad._number(mapping.route_name(trip['route'])), trip['serviceDay'], trip['scheduledArrivals'][-1]
        # Once, though the feed lists a train on two routes now and then; not at all when it has calls beyond the joint.
        if (number, day) in seen or _listed_beyond(trips, number, day, run):
            continue
        seen.add((number, day))
        calls = run['calls']
        # From the joint on: in at the feed's own time, out at the operator's.
        arrivals = [arrives, *(day + _seconds(a) for _, a, _ in calls[1:])]
        departures = [day + _seconds(d) for _, _, d in calls]
        out.append({
            'id': trip['id'], 'route': trip['route'], 'pattern': f'{PATTERN}{number}:{i}', 'headsign': trip.get('headsign'),
            'stops': [stops[-1], *(_station(sid) for sid, _, _ in calls[1:])],
            'arrivals': arrivals, 'departures': departures, 'delays': [None] * len(calls),
            'scheduledArrivals': list(arrivals), 'scheduledDepartures': list(departures),
            'serviceDay': day, 'canceled': False, 'cut': True,
            'origin': (stops[0], trip['scheduledDepartures'][0]), 'standsFrom': arrives + 60,
        })
    return out


def stoptimes(stop_id: str, added: Iterable[dict], start: float, until: float) -> list[dict]:
    """The calls of `added` legs (`legs`) at a stop between `start` and `until`, in OTP's shape of a board's
    (sources.BOARD_Q), for the rows the feed cannot give. At the joint only the way on: the feed's own row has the
    arrival."""
    out = []
    for leg in added:
        day, stops = leg['serviceDay'], leg['stops']
        origin, began = leg['origin']
        for i, stop in enumerate(stops):
            if stop['gtfsId'] != stop_id or not start <= leg['scheduledDepartures'][i] < until:
                continue
            last = len(stops) - 1
            out.append({
                'serviceDay': day, 'stopPosition': 1000 + i, 'realtime': False, 'realtimeState': 'SCHEDULED', 'headsign': None,
                'scheduledArrival': leg['scheduledArrivals'][i] - day, 'realtimeArrival': leg['scheduledArrivals'][i] - day,
                'scheduledDeparture': leg['scheduledDepartures'][i] - day, 'realtimeDeparture': leg['scheduledDepartures'][i] - day,
                'stop': {'platformCode': None}, 'pickupType': None, 'dropoffType': 'NONE' if i == 0 else None,
                'trip': {'gtfsId': leg['id'], 'directionId': None, 'tripHeadsign': leg.get('headsign'), 'route': leg['route'],
                         'departureStoptime': {'scheduledDeparture': began - day, 'stop': origin},
                         'arrivalStoptime': {'stopPosition': 1000 + last, 'scheduledArrival': leg['scheduledArrivals'][last] - day, 'stop': stops[last]}},
            })
    return out


def end_beyond(route: dict, last_stop: dict, arrives: Optional[int], service_day: int) -> Optional[str]:
    """For a board row whose train the feed ends at `last_stop`, arriving `arrives` s after the service day began: the
    place it really goes to (abroad.place), where the file joins it."""
    if arrives is None or not (found := _joins(route, last_stop.get('name'), service_day + arrives, service_day)):
        return None
    return abroad.place(_station(found[1]['calls'][-1][0])['name'])


# ---------------------------------------------------------------- what the feed is asked for without a day's times

def _current(today: Optional[date] = None) -> bool:
    return f'{today or datetime.now(LOCAL).date():%Y%m%d}' <= data()['validTo'].replace('-', '')


def _extension(route: Optional[dict], stops: list[dict], today: Optional[date] = None) -> Optional[tuple[str, dict]]:
    """(pattern code, run) that a pattern of `route` ending at the joint goes on as, while the file is valid."""
    runs = _runs(route)
    if not runs or not stops or station_key(stops[-1].get('name') or '') != station_key(JOINT) or not _current(today):
        return None
    number = abroad._number(mapping.route_name(route))
    listed = f'{today or datetime.now(LOCAL).date():%Y%m%d}'
    i = max(range(len(runs)), key=lambda n: (listed in runs[n]['dates'], len(runs[n]['dates'])))
    return f'{PATTERN}{number}:{i}', runs[i]


def _onwards(run: dict) -> list[dict]:
    return [_station(sid) for sid, _, _ in run['calls'][1:]]


def extended_route(route: dict, day: date) -> dict:
    """OTP's route as trips.LINE_Q reads it, its patterns going on beyond the joint."""
    patterns, to = [], None
    for p in route.get('patterns') or []:
        found = _extension(route, p.get('stops') or [], day)
        patterns.append({**p, 'stops': [*p['stops'], *_onwards(found[1])], 'patternGeometry': None,
                         'shapeCoordinates': _join(p, shape(found[0])['coords'])} if found else p)
        if found:
            to = abroad.place(patterns[-1]['stops'][-1]['name'])
    return {**route, 'patterns': patterns, **({'onwardTo': to} if to else {})}


def _join(pattern: dict, beyond: list) -> list:
    """The feed's drawing of a pattern, then ours from the joint."""
    own = mapping.decode_polyline((pattern.get('patternGeometry') or {}).get('points') or '')
    if len(own) < 2:
        own = [[s['lon'], s['lat']] for s in pattern['stops']]
    return [*own, *beyond[1:]]


def extended_patterns(patterns: list[dict], routes: Iterable[dict]) -> tuple[list[dict], list[dict]]:
    """(sources.patterns' records, going on beyond the joint; the stops that adds, in sources.STOPS_Q's shape).
    `routes`: the routes of those records ({'gtfsId', 'shortName', 'longName', 'mode', 'agency'})."""
    by_id = {r['gtfsId']: r for r in routes if r and r.get('gtfsId')}
    out, lines = [], {}
    for p in patterns:
        route = by_id.get(p.get('routeId'))
        found = _extension(route, [{'name': p.get('last')}]) if route else None
        if not found:
            out.append(p)
            continue
        onwards = _onwards(found[1])
        out.append({**p, 'stops': [*p['stops'], *(s['gtfsId'] for s in onwards)], 'last': onwards[-1]['name']})
        for s in onwards:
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
            if not (found := _extension(route, p.get('stops') or [], today)):
                continue
            code, run = found
            out.append({**{k: route.get(k) for k in ('gtfsId', 'shortName', 'mode', 'agency')},
                        'patterns': [{'code': code, 'stops': [p['stops'][-1], *_onwards(run)], 'trips': [{'activeDates': run['dates']}]}]})
    return out


def served(today: date, days: int) -> set[str]:
    """The stations beyond the joint a train of the file calls at on `today` or the `days` after."""
    first, last = f'{today:%Y%m%d}', f'{date.fromordinal(today.toordinal() + days):%Y%m%d}'
    return {sid for runs in data()['trains'].values() for run in runs if any(first <= d <= last for d in run['dates'])
            for sid, _, _ in run['calls'][1:]}


@lru_cache(maxsize=8)
def shape(code: str) -> dict:
    """The drawing of one run beyond the joint, along the railway where the track files have it."""
    number, i = code.removeprefix(PATTERN).split(':')
    stops = [_station(sid) for sid, _, _ in data()['trains'][number][int(i)]['calls']]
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
