"""The castle funicular and the Pohorje cable car in journeys (KG5 M3).

OTP knows neither, and neither is a detour on a way elsewhere: one is offered only when the journey starts or ends at
its top (`at_top`). Near its lower station the way is walk, ride, walk; from further off OTP is asked once more, to
(from) that station, and the ride is added to its connections. OTP's own connections stay beside them (on foot up the
hill).

The funicular runs on demand, so its leg has no departure of its own: it carries `frequent` (opening hours, the longest
wait) and is timed for a rider who waits that long. The cable car has its timetable's rides on the full hour and, on the
calendar's non-stop hours, such legs too, with no wait (no interval is published). The lower station is where
`direction_id` 0 starts (data/gtfs/README.md).
"""
import logging
from datetime import datetime
from typing import Iterator, Optional

from . import city_journeys, geometry, mapping, supplement
from . import journeys as planner
from . import operators as companies

logger = logging.getLogger(__name__)
LOCAL = planner.LOCAL

# m from the upper station that are still "at the top": the castle and its yard, not the old town under it; Pohorje's
# hotels around the station.
TOP_WALK = {'funicular': 150, 'cableCar': 1000}


def lines() -> list[dict]:
    """Every loaded lift: {'feed', 'route', 'base', 'top'} (its lower and upper stop)."""
    out = []
    for feed in supplement._feeds().values():
        templates = [*feed['trips'].values(), *(feed.get('frequent') or {}).values()]
        for rid, route in feed['routes'].items():
            if route.get('vehicle') not in mapping.LIFTS:
                continue
            up = next((t for t in templates if t['routeId'] == rid and t['directionId'] == 0), None)
            if up:
                out.append({'feed': feed, 'route': route, 'base': feed['stops'][up['stops'][0]['stopId']],
                            'top': feed['stops'][up['stops'][-1]['stopId']]})
    return out


def _meters(place: dict, stop: dict) -> float:
    return geometry.distance([place['longitude'], place['latitude']], [stop['lon'], stop['lat']])


def at_top(line: dict, place: dict) -> bool:
    top = _meters(place, line['top'])
    return top <= TOP_WALK[line['route']['vehicle']] and top < _meters(place, line['base'])


# ---------------------------------------------------------------- rides

def _templates(line: dict, up: bool) -> Iterator[dict]:
    start = line['base' if up else 'top']['gtfsId']
    for kind in ('trips', 'frequent'):
        for t in (line['feed'].get(kind) or {}).values():
            if t['routeId'] == line['route']['gtfsId'] and t['stops'][0]['stopId'] == start:
                yield t


def _run(line: dict, trip: dict, day, offset: int = 0, window: Optional[tuple] = None) -> dict:
    """A ride as city_journeys has them (`_ride`). A run on demand: its template moved `offset` s, with the `window` it
    runs in; `wait` is how long before leaving its rider has to be there."""
    base = supplement.day_start(day)
    stops = [{**s, 'arrival': s['arrival'] + offset, 'departure': s['departure'] + offset} for s in trip['stops']]
    return {'feed': line['feed'], 'trip': {**trip, 'stops': stops}, 'day': day, 'stops': [s['stopId'] for s in stops],
            'arr': [base + s['arrival'] for s in stops], 'dep': [base + s['departure'] for s in stops],
            'window': window, 'wait': window[2] if window else 0}


def ride_after(line: dict, up: bool, ready: float) -> Optional[dict]:
    """The first ride for a rider at the station from `ready`, of that day (a cable car's night hours are the day
    before's). On demand: the one that leaves them waiting the longest they might."""
    when = datetime.fromtimestamp(ready, LOCAL)
    found = []
    for day in {planner.service_day(when), when.date()}:
        base = supplement.day_start(day)
        for t in _templates(line, up):
            if not supplement.runs(line['feed'], t['serviceId'], day):
                continue
            first = t['stops'][0]['departure']
            if 'windows' not in t:
                if base + first >= ready:
                    found.append(_run(line, t, day))
                continue
            for window in t['windows']:
                if window[3]:  # runs only if something we cannot know holds: not planned with
                    continue
                leaves = max(ready, base + window[0]) + window[2]
                if leaves <= base + window[1]:
                    found.append(_run(line, t, day, round(leaves - base - first), window))
    return min(found, key=lambda r: r['dep'][0], default=None)


def ride_before(line: dict, up: bool, by: float) -> Optional[dict]:
    """The last ride of that service day that puts its rider off by `by`."""
    day = planner.service_day(datetime.fromtimestamp(by, LOCAL))
    base, found = supplement.day_start(day), []
    for t in _templates(line, up):
        if not supplement.runs(line['feed'], t['serviceId'], day):
            continue
        first, last = t['stops'][0]['departure'], t['stops'][-1]['arrival']
        if 'windows' not in t:
            if base + last <= by:
                found.append(_run(line, t, day))
            continue
        for window in t['windows']:
            if window[3]:
                continue
            leaves = min(by - (last - first), base + window[1])
            if leaves - window[2] >= base + window[0]:
                found.append(_run(line, t, day, round(leaves - base - first), window))
    return max(found, key=lambda r: r['dep'][0], default=None)


# ---------------------------------------------------------------- legs

def _ride(run: dict) -> dict:
    leg = city_journeys._ride(run, 0, len(run['stops']) - 1)
    if run['window']:  # no trip to open and no departure of its own: the app shows the hours
        leg.update(trip=None, frequent=supplement._window(run['window']))
    return leg


def _walk_in(start: dict, run: dict, speed: float) -> tuple[Optional[dict], float]:
    """The walk from `start` (an OTP leg end) to where `run` boards, ending when the rider has to be there, and when it
    starts; no leg when they already stand there."""
    stop = run['feed']['stops'][run['stops'][0]]
    meters = geometry.distance([start['lon'], start['lat']], [stop['lon'], stop['lat']])
    there = run['dep'][0] - run['wait']
    if meters < 1:
        return None, there
    seconds = city_journeys._seconds(meters, speed)
    return city_journeys._walk(start, city_journeys._end(stop), there - seconds, seconds, meters), there - seconds


def _walk_out(run: dict, end: dict, speed: float) -> tuple[Optional[dict], float]:
    """The walk on from where `run` arrives to `end`, and when it ends."""
    stop = run['feed']['stops'][run['stops'][-1]]
    meters = geometry.distance([stop['lon'], stop['lat']], [end['lon'], end['lat']])
    if meters < 1:
        return None, run['arr'][-1]
    seconds = city_journeys._seconds(meters, speed)
    return city_journeys._walk(city_journeys._end(stop), end, run['arr'][-1], seconds, meters), run['arr'][-1] + seconds


def _seconds_to(place: dict, stop: dict, speed: float) -> float:
    return city_journeys._seconds(_meters(place, stop), speed)


# ---------------------------------------------------------------- one lift in one journey

def _direct(line: dict, up: bool, at: dict) -> Optional[list[dict]]:
    """Walk, ride, walk: at the asked time, or the last that arrives by it."""
    speed, asked = city_journeys._speed(at), at['dateTime'].timestamp()
    board, leave_at = (line['base'], line['top']) if up else (line['top'], line['base'])
    if at['timeMode'] == 'arriveBy':
        run = ride_before(line, up, asked - _seconds_to(at['destination'], leave_at, speed))
    else:
        run = ride_after(line, up, asked + _seconds_to(at['origin'], board, speed))
    if not run:
        return None
    first, leaves = _walk_in(city_journeys._spot(at['origin']), run, speed)
    if at['timeMode'] == 'departAt' and leaves < asked - planner.TIME_SLACK:
        return None
    last, _ = _walk_out(run, city_journeys._spot(at['destination']), speed)
    return [leg for leg in (first, _ride(run), last) if leg]


def _joined(line: dict, up: bool, at: dict, query) -> list[list[dict]]:
    """OTP's connections to (from) the lower station, each with the ride on to (from) the top."""
    speed, asked, slack = city_journeys._speed(at), at['dateTime'].timestamp(), city_journeys._slack(at)
    arriving, end = at['timeMode'] == 'arriveBy', 'destination' if up else 'origin'
    base = {'name': line['base']['name'], 'latitude': line['base']['lat'], 'longitude': line['base']['lon']}
    sub = {**at, end: base, 'via': [], 'pageCursor': None}
    moved = None
    if up and arriving:  # OTP brings the rider to the station in time for the last ride that arrives by the asked time
        run = ride_before(line, True, asked - _seconds_to(at['destination'], line['top'], speed))
        if not run:
            return []
        moved = run['dep'][0] - run['wait'] - slack
    elif not up and not arriving:  # OTP goes on from the station after the first ride down
        run = ride_after(line, False, asked + _seconds_to(at['origin'], line['top'], speed))
        if not run:
            return []
        moved = run['arr'][-1] + slack
    if moved is not None:
        sub['dateTime'] = datetime.fromtimestamp(moved, at['dateTime'].tzinfo)
    answer = city_journeys._ask(query, planner.otp_variables(sub))
    out = []
    for edge in planner._edges(answer or {}):
        legs = edge['node'].get('legs') or []
        if not legs:
            continue
        change = slack if any(l.get('transitLeg') for l in legs) else 0
        if up:
            train = city_journeys._exit(legs[-1], legs[-1]['to']) if legs[-1].get('transitLeg') else 0
            run = ride_after(line, True, planner._when(legs[-1]['end']) + change + train)
            if not run:
                continue
            first, _ = _walk_in(legs[-1]['to'], run, speed)
            last, arrives = _walk_out(run, city_journeys._spot(at['destination']), speed)
            if arriving and arrives > asked + planner.TIME_SLACK:
                continue
            out.append(legs + [leg for leg in (first, _ride(run), last) if leg])
        else:
            run = ride_before(line, False, planner._when(legs[0]['start']) - change)
            if not run:
                continue
            first, leaves = _walk_in(city_journeys._spot(at['origin']), run, speed)
            if not arriving and leaves < asked - planner.TIME_SLACK:
                continue
            last, _ = _walk_out(run, legs[0]['from'], speed)
            out.append([leg for leg in (first, _ride(run), last) if leg] + legs)
    return out


def _page(req: dict, data: dict, edges: list[dict]) -> tuple[Optional[dict], bool]:
    """The request as the page `data` answers it, and whether it is a search of its own (a first page or another day's),
    which the walk-ride-walk option belongs to. A page of OTP's own cursor is timed by its connections."""
    if not req.get('pageCursor'):
        return req, True
    if data.get('fresh') and data.get('span'):
        return planner._fresh(req, *data['span']), True
    times = city_journeys._times(edges, req)
    if not times:
        return None, False
    when = datetime.fromtimestamp(times[1 if req['timeMode'] == 'arriveBy' else 0], req['dateTime'].tzinfo)
    return {**req, 'dateTime': when}, False


def add(data: dict, req: dict, query, budget: int) -> dict:
    """`data` with the connections that ride a lift, when the journey starts or ends at its top. `query`: the request's
    counted OTP query; `budget`: OTP queries left. The switch (`boatsAndCables`) and the modes decide as for boats."""
    if req.get('via') or not req.get('boatsAndCables', True) or not set(req.get('modes') or ()) & {'bus', 'rail'}:
        return data
    edges = planner._edges(data)
    found: list[list[dict]] = []
    try:
        for line in lines():
            tops = [end for end in ('origin', 'destination') if at_top(line, req[end])]
            if len(tops) != 1:  # elsewhere, or a walk about the top
                continue
            if req.get('operators') and line['route']['agency']['gtfsId'] not in set(companies.expand(req['operators'])):
                continue
            up = tops[0] == 'destination'
            at, own = _page(req, data, edges)
            if at is None:
                continue
            if _meters(req['origin' if up else 'destination'], line['base']) <= city_journeys.CITY_WALK:
                if own and (legs := _direct(line, up, at)):
                    found.append(legs)
            elif budget > 0:
                budget -= 1
                found += _joined(line, up, at, query)
    except (KeyError, IndexError, ValueError, TypeError) as e:  # a bad row in a feed must not cost OTP's answer
        logger.warning('Lift search failed: %r', e)
        return data
    seen = {city_journeys._signature(e['node']) for e in edges}
    added = []
    for legs in found:
        edge = city_journeys._edge(legs)
        if (sig := city_journeys._signature(edge['node'])) not in seen:
            seen.add(sig)
            added.append(edge)
    if not added:
        return data
    return {**data, 'planConnection': {**(data.get('planConnection') or {}), 'edges': edges + added[:city_journeys.OPTIONS]}}
