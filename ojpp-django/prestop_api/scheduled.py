"""Trains on the map without a GPS feed.

Every running train is placed on its route by interpolating between its stop times: the
predicted ones when OTP has realtime for the trip, else the scheduled ones (quality
"scheduled", never presented as a GPS position). When SŽ's live feed (sz.py) reports
the train, its live delay moves it instead, kept between its last and next station
(quality "inferred"); reported coordinates are used as they are (quality "observed").
A train with a GTFS-RT position is shown from that feed instead.

SŽ's replacement buses (nadomestni prevoz, "BUS 61706") are placed the same way, as buses
on the roads between their stops (never the railway shape the feed gives them), and so are the
synthetic ones for closures the feed has no buses for (closures.py). While one runs, the train
it stands in for is not drawn on the replaced stretch and ignores live reports (see replacement.py).
"""
import logging
import threading
import time
from datetime import date, datetime, timedelta
from typing import Optional

from . import abroad, closures, geometry, mapping, onward, raillayout, railtrack, roads, supplement, sz, sztimetables, tracks, trainholds, trainlive, usual_sets, zamudil
from . import replacement as replaced_by
from .trips import TRACK_TTL, forget_mended, mended, rail_shape, service_day
from .upstream import Cached, otp

logger = logging.getLogger(__name__)

_PATTERN_SHAPES = 'patterns { code patternGeometry { points } stops { gtfsId name lat lon } }'
_PATTERN_TIMES = '''gtfsId shortName longName mode agency { gtfsId }
  patterns { code tripsForDate(serviceDate: $date) { gtfsId tripHeadsign
    stoptimesForDate(serviceDate: $date) { scheduledArrival scheduledDeparture realtimeArrival realtimeDeparture realtime
      realtimeState serviceDay stop { gtfsId name lat lon } } } }'''
SHAPES_Q = '{ routes(transportModes: [RAIL]) { %s } }' % _PATTERN_SHAPES
TIMES_Q = 'query($date: String!) { routes(transportModes: [RAIL]) { %s } }' % _PATTERN_TIMES
# OTP cannot filter routes by agency: list the bus routes once, keep SŽ's, then ask for those by id.
BUS_ROUTES_Q = '{ routes(transportModes: [BUS, COACH]) { gtfsId agency { gtfsId } } }'
BUS_SHAPES_Q = 'query($ids: [String]) { routes(ids: $ids) { %s } }' % _PATTERN_SHAPES
BUS_TIMES_Q = 'query($date: String!, $ids: [String]) { routes(ids: $ids) { %s } }' % _PATTERN_TIMES
BOARDING = 120  # s a train is shown at its first station before departure
ARRIVED = 60    # s it stays at its last station


def _load_replacement_ids() -> list[str]:
    routes = otp().query(BUS_ROUTES_Q, timeout=(5, 90))['routes']
    return [r['gtfsId'] for r in routes if (r.get('agency') or {}).get('gtfsId') in mapping.REPLACEMENT_AGENCIES]


replacement_ids = Cached(_load_replacement_ids, ttl=6 * 3600, max_stale=48 * 3600, revalidate=6 * 3600)


def _rail_entry(raw: str | list, stops: list[dict], wanted: Optional[dict] = None) -> Optional[dict]:
    """A train's shape as its trip and line draw it (trips.rail_shape): on the track, once the shapes pass has been
    there (`matched`), else the feed's without its stray parts. Nothing is worked out here: every worker reads this
    for every pattern. `raw`: the feed's shape, encoded or as points (kept as it came, to make it again)."""
    points = mapping.decode_polyline(raw) if isinstance(raw, str) else raw
    coords, matched = rail_shape(points, stops, wanted)
    if not coords:
        coords = mended(points, stops)
        coords = geometry.simplify(coords if len(coords) >= 2 else [[s['lon'], s['lat']] for s in stops], geometry.SHAPE_POINTS)
    if len(coords) < 2:
        return None
    coords, cum = railtrack.shared(coords)
    return {'coords': coords, 'cum': cum, 'distances': geometry.stop_distances(coords, stops), 'stops': stops,
            'raw': raw, 'matched': matched, 'built': time.time()}


def _load_shapes() -> dict[str, dict]:
    """pattern code -> shape, its cumulative lengths, the stop distances and the stops."""
    out, complete = {}, railtrack.passed()
    routes = otp().query(SHAPES_Q, timeout=(5, 90))['routes']
    rail = len(routes)
    ids = replacement_ids.get().value
    if ids:
        routes += otp().query(BUS_SHAPES_Q, {'ids': ids}, timeout=(5, 90))['routes']
    for n, route in enumerate(routes):
        for p in route.get('patterns') or []:
            stops = p.get('stops') or []
            coords = mapping.decode_polyline((p.get('patternGeometry') or {}).get('points') or '')
            if n < rail:
                if len(stops) >= 2 and (entry := _rail_entry((p.get('patternGeometry') or {}).get('points') or '', stops)):
                    out[p['code']] = entry
                continue
            if len(coords) < 2:
                coords = [[s['lon'], s['lat']] for s in stops]
            if len(coords) < 2:
                continue
            coords = geometry.simplify(coords)
            out[p['code']] = {'coords': coords, 'cum': geometry.cumulative(coords), 'distances': geometry.stop_distances(coords, stops), 'stops': stops}
    # The calls beyond the feed's end (onward.py), and whole trains the feed lacks.
    others = {**onward.shapes(), **{p['code']: onward.along_rails(p['stops']) for line in supplement.rail_lines() for p in line['patterns']}}
    out.update({code: _rail_entry(s['coords'], s['stops']) or s for code, s in others.items()})
    forget_mended()
    railtrack.pace(shapes, 6 * 3600, complete)
    return out


_road_shapes: dict[str, dict] = {}


def _road_shape(stops: list[dict]) -> Optional[dict]:
    """A replacement bus's shape: the roads between its stops (see roads.py), never the railway the
    feed gives it. Never waits: missing legs are routed in the background and drawn straight until
    then; the shape is kept once complete."""
    stops = [s for s in stops if s.get('lat') is not None]
    if len(stops) < 2:
        return None
    key = ';'.join(f'{s["lat"]:.5f},{s["lon"]:.5f}' for s in stops)
    if key in _road_shapes:
        return _road_shapes[key]
    coords, complete = roads.repair([], stops, road_only=True)
    coords = geometry.simplify(coords) if len(coords) > 1 else [[s['lon'], s['lat']] for s in stops]
    fixed = {'coords': coords, 'cum': geometry.cumulative(coords), 'distances': geometry.stop_distances(coords, stops), 'stops': stops,
             'complete': complete}
    if complete:
        if len(_road_shapes) > 2000:
            _road_shapes.clear()
        _road_shapes[key] = fixed
    return fixed


def _trips_for(day) -> list[dict]:
    date = day.strftime('%Y%m%d')
    routes = otp().query(TIMES_Q, {'date': date}, timeout=(5, 60))['routes']
    ids = replacement_ids.get().value
    if ids:
        routes += otp().query(BUS_TIMES_Q, {'date': date, 'ids': ids}, timeout=(5, 60))['routes']
    out = []
    for route in routes:
        for p in route.get('patterns') or []:
            for t in p.get('tripsForDate') or []:
                st = t.get('stoptimesForDate') or []
                if len(st) < 2:
                    continue
                live = [bool(s.get('realtime')) for s in st]
                out.append({
                    'id': t['gtfsId'], 'route': route, 'pattern': p['code'], 'headsign': t.get('tripHeadsign'),
                    'stops': [s['stop'] for s in st],
                    'arrivals': [s['serviceDay'] + (s['realtimeArrival'] if r else s['scheduledArrival']) for s, r in zip(st, live)],
                    'departures': [s['serviceDay'] + (s['realtimeDeparture'] if r else s['scheduledDeparture']) for s, r in zip(st, live)],
                    'delays': [(s['realtimeDeparture'] - s['scheduledDeparture']) if r else None for s, r in zip(st, live)],
                    'scheduledArrivals': [s['serviceDay'] + s['scheduledArrival'] for s in st],
                    'scheduledDepartures': [s['serviceDay'] + s['scheduledDeparture'] for s in st],
                    'serviceDay': st[0]['serviceDay'],
                    'canceled': all(s.get('realtimeState') == 'CANCELED' for s in st),
                })
    # Whole trains the feed lacks (data/gtfs/IJPP), unless that day lists the number itself.
    listed = {abroad._number(mapping.route_name(t['route'])) for t in out if t['route'].get('mode') == 'RAIL'}
    out += [t for t in supplement.rail_runs(day) if abroad._number(mapping.route_name(t['route'])) not in listed]
    return _one_each(out)


def _one_each(trips: list[dict]) -> list[dict]:
    """The trips that run, each train once (abroad.own_runs, before cancelled ones go, or a cancelled SŽ train would
    live on as its foreign copy), with the calls of the trains the feed ends short (onward.legs)."""
    out = [t for t in abroad.own_runs(trips) if not t.get('canceled')]
    out += onward.legs(out)
    abroad.learn(out, _around(out))
    return out


def _around(trips: list[dict]) -> list[dict]:
    """The timetables in memory of the days beside those of `trips`, never waiting: a night train's legs are filed on
    two days (abroad.learn)."""
    days = {_service_date(t) for t in trips}
    return [t for day in {d + timedelta(days=side) for d in days for side in (-1, 1)} - days for t in loaded_trips(day)]


def loaded_trips(day: date) -> list[dict]:
    """The trips in memory that hold service day `day`, never waiting or loading; none yet: []."""
    cache = None if day == service_day() else _day_tables.get(day.isoformat())
    snap = (cache or timetable).peek()
    return snap.value if snap else []


def onward_legs(start: float, until: float) -> list[dict]:
    """The legs beyond the feed's end (onward.py) in the timetables of the service days `start` to `until` touches;
    another day's than today's is waited for briefly, today's never."""
    days = {datetime.fromtimestamp(t, closures.LOCAL).date() for t in (start, until)}
    found = {}
    for day in sorted(days):
        if day not in (service_day(), service_day() - timedelta(days=1)):
            day_timetable(day).wait(6)
        found.update({(t['id'], t['serviceDay']): t for t in loaded_trips(day) if onward.is_leg(t)})
    return list(found.values())


def _service_date(trip: dict) -> date:
    """The service day a timetable trip runs on."""
    return datetime.fromtimestamp((trip.get('serviceDay') or trip['departures'][0] - 12 * 3600) + 12 * 3600, closures.LOCAL).date()


def _load_timetable() -> list[dict]:
    """Today's trains and yesterday's (for those still running after midnight)."""
    today = service_day()
    trips = _trips_for(today) + _trips_for(today - timedelta(days=1))
    abroad.learn(trips, _around(trips))  # a night train is only whole across the two days
    closures.warm()
    return trips


shapes = Cached(_load_shapes, ttl=6 * 3600, max_stale=48 * 3600, revalidate=6 * 3600)
timetable = Cached(_load_timetable, ttl=120, max_stale=6 * 3600, revalidate=600)
_derived: dict = {'key': None, 'sections': {}, 'synthetic': [], 'by_id': {}, 'suppressed': {}, 'decided': {}}
# Other service days (a board or a journey for another date): their trains, and what replaces them that day.
DAY_PLANS = 8  # tomorrow and the day after (kept warm, warm.py) and six dates people asked for, some 11 MB each
_day_tables: dict[str, Cached] = {}
_day_derived: dict[str, dict] = {}


def _derive_into(slot: dict, trips: list[dict], defer_timetables: bool = False) -> dict:
    """Replaced sections and synthetic replacement buses for a timetable, the notices and SŽ's replacement
    timetables, recomputed only when one of them changes (see replacement.py, closures.py). With
    `defer_timetables` (a request for today or tomorrow) a newer version of the replacement timetables alone does
    not rebuild the plan: the warmer does that in the background (warm.plans). Their first read after a restart
    does: a plan guessed from the notices alone would show EC 38 (19 Oct) by train until the warmer came round."""
    loaded = closures.inputs()
    # OTP's notices by content, the rest by identity (a reload is a new object; SŽ's notices stay one object while
    # they stay the same, closures._load_points).
    key = (trips, closures.notices_fingerprint(loaded[0]), *loaded[1:], closures._notices['raw'], sztimetables.current()) if loaded else (trips,)
    old = slot['key']
    same = lambda a, b: a == b if isinstance(a, int) else a is b  # noqa: E731
    if old is not None and len(old) == len(key):
        rest = len(key) - 1 if loaded else len(key)  # everything but the replacement timetables
        deferred = defer_timetables and (old[-1] is not None or key[-1] is None)
        if all(same(a, b) for a, b in zip(old[:rest], key[:rest])) and (not loaded or deferred or same(old[-1], key[-1])):
            return slot
    # A leg beyond the feed's end has no replacements of its own, and shares its train's id: the plan is the feed's runs.
    own = [t for t in trips if not onward.is_leg(t)]
    real = replaced_by.sections(own)
    built = {'buses': [], 'suppressed': {}, 'decided': {}}
    if loaded:
        try:
            built = closures.build(own, real, loaded, key[-1])
        except Exception as e:  # a notice we cannot read must not take the trains off the map
            logger.warning('Synthetic replacement buses failed: %r', e)
    synthetic, suppressed = built['buses'], built['suppressed']
    # The feed's buses a replacement timetable runs instead of no longer replace their trains.
    merged = {k: v for k, v in ((k, [s for s in v if s['busTripId'] not in suppressed]) for k, v in real.items()) if v}
    for train, extra in closures.sections(synthetic).items():
        merged.setdefault(train, []).extend(extra)
    by_trip: dict[str, list[dict]] = {}
    for t in own:
        by_trip.setdefault(t['id'], []).append(t)
    slot.update(key=key, sections=merged, synthetic=synthetic, by_id={b['id']: b for b in synthetic}, trips=by_trip,
                suppressed=suppressed, decided=built['decided'])
    return slot


def _derive(trips: Optional[list[dict]] = None) -> dict:
    """Today's (and yesterday's late) replacements. `trips`: a timetable the caller already holds."""
    return _derive_into(_derived, timetable.get().value if trips is None else trips, defer_timetables=True)


_day_lock = threading.Lock()  # a table is out of the dict while it moves to the end: nobody may ask for it then


def day_timetable(day: date) -> Cached:
    key = day.isoformat()
    warm = {(service_day() + timedelta(days=i)).isoformat() for i in (1, 2)}
    with _day_lock:
        cache = _day_tables.pop(key, None)
        if cache is None:
            cache = Cached(lambda d=day: _trips_for(d), ttl=1800, max_stale=6 * 3600, revalidate=3600)
        _day_tables[key] = cache  # last asked for, last to go
        while len(_day_tables) > DAY_PLANS:
            oldest = next(k for k in _day_tables if k not in warm)
            _day_tables.pop(oldest, None)
            _day_derived.pop(oldest, None)
    return cache


def day_plan(day: date, wait: float = 0, refresh: bool = False) -> Optional[dict]:
    """What replaces trains on service day `day`: {'sections' (train trip id -> replaced sections), 'synthetic',
    'by_id' (synthetic buses), 'trips' (trip id -> that day's timetable trips, trains and buses), 'suppressed'
    (feed buses a replacement timetable runs instead, see closures.plan), 'decided'}. Each day has its own
    trains and only the notices in effect that day, so a closure that ends on the 11th leaves the 12th's
    trains alone; a date up to 13 days ahead first reads that date's notices from zamudil.si when its copy is over
    6 h old (a request that may wait, or the warmer). None while the day's timetable is not loaded (after waiting up to `wait` s); today's never
    waits unless asked to. New replacement timetables rebuild today's and tomorrow's plans only with
    `refresh` (the warmer's call), so no request waits on that. Right after a restart a request that may wait
    also waits (within `wait`) for the notices and reads the replacement timetables, so its plan is not one
    without any replacement buses."""
    deadline = time.time() + wait
    if closures.inputs() is None:
        closures.warm()
        while wait and closures.inputs() is None and time.time() < deadline:
            time.sleep(0.05)
    if wait and sztimetables.current() is None:
        sztimetables.load()  # reads the files at most once a minute; nothing when there are none
    today = service_day()
    if day != today and (wait or refresh) and zamudil.ensure(zamudil.NOTICES, day):
        closures.refresh_notices()  # that date's notices (zamudil.si lists them per date), older than 6 h or none yet
    wait = max(0.0, deadline - time.time()) if wait else 0
    if day == today:
        snap = timetable.wait(wait) if wait else timetable.get_nowait()
        slot = _derived
    else:
        snap = day_timetable(day).wait(wait)
        slot = _day_derived.setdefault(day.isoformat(), {'key': None, 'sections': {}, 'synthetic': [], 'by_id': {}, 'suppressed': {}, 'decided': {}})
    return _derive_into(slot, snap.value, defer_timetables=not refresh and day in (today, today + timedelta(days=1))) if snap else None


def plan_at(when: float, wait: float = 0, cold: bool = False) -> Optional[dict]:
    """The plan holding the trains running at `when`: today's also has yesterday's trains (after midnight). Today's
    never waits (it is loaded and kept warm, warm.py; a board must not wait), unless `cold`: a journey plan right
    after a restart waits up to `wait` rather than ride trains that buses replace."""
    day = datetime.fromtimestamp(when, closures.LOCAL).date()
    today = service_day()
    if day in (today, today - timedelta(days=1)):
        return day_plan(today, wait if cold else 0)
    return day_plan(day, wait)


def synthetic_bus(trip_id: str, wait: float = 8) -> tuple[Optional[dict], Optional[dict]]:
    """A synthetic replacement bus by id, for its own service day, and that day's plan."""
    served = closures.synthetic_day(trip_id)
    today = service_day()
    if served is None or served in (today, today - timedelta(days=1)):
        snap = timetable.wait(wait)  # today's plan, which also holds yesterday's late trains
        plan = _derive(snap.value) if snap else None
        bus = plan['by_id'].get(trip_id) if plan else None
        if bus or served is None:
            return bus, plan
    plan = day_plan(served, wait)
    return (plan['by_id'].get(trip_id) if plan else None), plan


def synthetic_entry(trip_id: str) -> Optional[dict]:
    """A synthetic replacement bus in the form trips.load_trips returns ({static, times, serviceDate}), or None."""
    bus, plan = synthetic_bus(trip_id)
    if not bus:
        return None
    bus = trainlive.live_bus(plan, bus)  # its live times, as on the map and boards
    shape = _road_shape(bus['stops'])
    coords = shape['coords'] if shape else [[s['lon'], s['lat']] for s in bus['stops']]
    distances = shape['distances'] if shape else [0.0] * len(bus['stops'])
    route = bus['route']
    day = bus.get('serviceDay') or 0
    static = {
        'id': bus['id'], 'routeId': route['gtfsId'], 'routeName': route['shortName'], 'operatorId': route['agency']['gtfsId'],
        'mode': 'bus', 'color': None, 'destination': bus['headsign'] or '', 'directionId': '0', 'patternId': bus['pattern'],
        **({'comesFrom': bus['comesFrom']} if bus.get('comesFrom') else {}),
        'length': round(shape['cum'][-1], 1) if shape else 0.0, 'geometry': coords,
        'stops': [{'stopId': s['gtfsId'], 'name': s.get('name') or s['gtfsId'], 'latitude': round(s['lat'], 6), 'longitude': round(s['lon'], 6),
                   'distance': d, 'position': i,
                   # SŽ's note on the stop ("the shuttle from the station leaves 5 minutes before the published time")
                   **({'note': s['note']} if s.get('note') else {})} for i, (s, d) in enumerate(zip(bus['stops'], distances))],
        'complete': bool(shape and shape['complete']),
        'replacement': True, 'synthetic': True,
    }
    times = [{'stopPosition': i, 'serviceDay': day, 'realtime': bus['delays'][i] is not None, 'realtimeState': 'SCHEDULED',
              'scheduledArrival': bus['scheduledArrivals'][i] - day, 'realtimeArrival': bus['arrivals'][i] - day,
              'scheduledDeparture': bus['scheduledDepartures'][i] - day, 'realtimeDeparture': bus['departures'][i] - day}
             for i in range(len(bus['stops']))]
    served = bus['serviceDate']
    return {'static': static, 'times': times, 'serviceDate': date(int(served[:4]), int(served[4:6]), int(served[6:]))}


def synthetic_line(route_id: str, day: date) -> Optional[dict]:
    """The line screen of the buses that replace one train on `day` (closures.synthetic_line_id): a variant
    per replaced stretch, with the replacement stops and the roads between them, and that day's runs."""
    plan = day_plan(day, wait=8)
    stamp = day.strftime('%Y%m%d')
    buses = [b for b in (plan or {}).get('synthetic', []) if b['route']['gtfsId'] == route_id and b['serviceDate'] == stamp]
    if not buses:
        # Not running that day (a closure that starts next week): the nearest day already worked out, which is
        # the one a board or journey just showed it on.
        known = [b for slot in (_derived, *_day_derived.values()) for b in slot.get('synthetic', []) if b['route']['gtfsId'] == route_id]
        if not known:
            return None
        nearest = min({b['serviceDate'] for b in known}, key=lambda d: abs((date(int(d[:4]), int(d[4:6]), int(d[6:])) - day).days))
        day, buses = date(int(nearest[:4]), int(nearest[4:6]), int(nearest[6:])), [b for b in known if b['serviceDate'] == nearest]
    variants: dict[tuple, list[dict]] = {}
    for b in buses:
        variants.setdefault(tuple(s['gtfsId'] for s in b['stops']), []).append(b)
    patterns, complete = [], True
    for runs in variants.values():
        first = runs[0]
        shape = _road_shape(first['stops'])
        complete = complete and bool(shape and shape['complete'])
        coords = shape['coords'] if shape else [[s['lon'], s['lat']] for s in first['stops']]
        distances = shape['distances'] if shape else geometry.stop_distances(coords, first['stops'])
        patterns.append({
            'id': first['pattern'], 'directionId': '0', 'headsign': first['headsign'] or '', 'tripCount': len(runs),
            'departures': [{'tripId': b['id'], 'departure': mapping.iso(b['scheduledDepartures'][0])} for b in sorted(runs, key=lambda b: b['departures'][0])],
            'length': round(geometry.cumulative(coords)[-1], 1) if len(coords) > 1 else 0.0, 'geometry': coords,
            'stops': [{'stopId': s['gtfsId'], 'name': s.get('name') or s['gtfsId'], 'latitude': round(s['lat'], 6),
                       'longitude': round(s['lon'], 6), 'distance': d} for s, d in zip(first['stops'], distances)],
        })
    patterns.sort(key=lambda p: -p['tripCount'])
    route = buses[0]['route']
    origin, destination = patterns[0]['stops'][0]['name'], patterns[0]['stops'][-1]['name']
    return {
        # A replacement timetable's buses are named each ("BUS 318/2"); their line is the train's ("BUS 318").
        'id': route_id, 'name': buses[0].get('lineName') or route['shortName'], 'longName': f'{origin} – {destination}',
        'operatorId': route['agency']['gtfsId'], 'operatorName': '', 'mode': 'bus', 'color': None,
        'origin': origin, 'destination': destination, 'serviceDate': day.isoformat(), 'patterns': patterns,
        'provisional': not complete, 'replacement': True, 'replacesTrain': buses[0].get('trainName') or None,
    }


def road_shape_of(stops: list[dict]) -> Optional[dict]:
    """The roads between replacement stops, never waiting (see _road_shape)."""
    return _road_shape(stops)


def locate(trip: dict, shape: Optional[dict], now: float) -> Optional[dict]:
    """Where `trip` is at `now` by its stop times: distance along the shape, index of the
    stop it is at or heading to, whether it stands there, and its speed; None if not running."""
    arr, dep = trip['arrivals'], trip['departures']
    # A bus with one stop in Slovenia (Sežana -> Opčine): it waits there until it leaves the country.
    # A leg beyond the feed's end (onward.py) stands at the joint from the feed's arrival, however long that is.
    if not min(dep[0] - BOARDING, trip.get('standsFrom', dep[0])) <= now <= (dep[0] if len(arr) == 1 else arr[-1] + ARRIVED):
        return None
    distances = shape['distances'] if shape and len(shape['distances']) == len(arr) else None
    for i in range(len(arr)):
        if now <= (dep[i] if i < len(arr) - 1 else arr[i] + ARRIVED):
            if i == 0 or now >= arr[i]:
                return {'distance': distances[i] if distances else None, 'stop': i, 'stopped': True, 'speed': 0.0}
            span = max(1, arr[i] - dep[i - 1])
            f = min(1.0, max(0.0, (now - dep[i - 1]) / span))
            if not distances:
                return {'distance': None, 'stop': i, 'stopped': False, 'speed': None, 'fraction': f}
            meters = max(0.0, distances[i] - distances[i - 1])
            return {'distance': distances[i - 1] + f * meters, 'stop': i, 'stopped': False, 'speed': meters / span}
    return None


def live_locate(trip: dict, shape: Optional[dict], report: dict, now: float) -> Optional[dict]:
    """Where a train is by its live delay: its timetable shifted by the delay, kept between
    the station before the one it reports heading to and that station."""
    if report.get('delay') is None:
        return None
    shifted = {'arrivals': [t + report['delay'] for t in trip.get('scheduledArrivals') or trip['arrivals']],
               'departures': [t + report['delay'] for t in trip.get('scheduledDepartures') or trip['departures']]}
    return _held(trip, shape, report, locate(shifted, shape, now))


def _held(trip: dict, shape: Optional[dict], report: dict, at: Optional[dict]) -> Optional[dict]:
    """`at` kept between the station before the one SŽ reports the train heading to and that station."""
    key = sz.station_key(report.get('next') or '')
    nxt = next((i for i, s in enumerate(trip['stops']) if key and sz.station_key(s.get('name') or '') == key), None)
    if at is None:
        if nxt is None:
            return None
        at = {'distance': None, 'stop': nxt, 'stopped': True, 'speed': None}
    distances = shape['distances'] if shape and len(shape['distances']) == len(trip['stops']) else None
    if nxt is not None and distances and at['distance'] is not None:
        low = distances[nxt - 1] if nxt > 0 else distances[0]
        if at['distance'] > distances[nxt]:
            at = {**at, 'distance': distances[nxt], 'stop': nxt, 'stopped': False, 'speed': 0.0}
        elif at['distance'] < low:
            at = {**at, 'distance': low, 'stop': nxt, 'stopped': False}
    return at


_city_shapes: dict[str, dict] = {}


def city_buses(now: Optional[float] = None, skip_trips: frozenset = frozenset(), drops: Optional[list] = None) -> list[dict]:
    """City buses of the hand-kept timetables (supplement.py's data/gtfs: Sevnica, Jesenice), which publish no live
    positions, where their timetable puts them (quality "scheduled"), on the feed's shape or else on the roads
    between their stops. A run a live vehicle is drawn on (`skip_trips`: one the feed reports without a trip, matched
    by mapping.LooseVehicles) is left to it."""
    from . import coverage, gps_habit
    now = now or time.time()
    out = []
    for trip in supplement.timetable_runs(now, BOARDING, ARRIVED):
        if trip['id'] in skip_trips:
            coverage.note(drops, 'has a live vehicle', trip)
            continue
        # An operator or line that normally sends live data and sent none: probably not running (gps_habit.py, B1).
        operator = (trip['route'].get('agency') or {}).get('gtfsId')
        if gps_habit.ghost_mode() != 'off' and gps_habit.no_live_data(operator, trip['route'].get('gtfsId'), trip['departures'][0], False, now):
            coverage.note(drops, 'no live data from a live operator', trip)
            continue
        stops = trip['stops']
        key = ';'.join([trip['shapeKey'], *(s['gtfsId'] for s in stops)])
        shape = _city_shapes.get(key)
        if shape is None and len(trip['shape']) > 1:
            coords = geometry.simplify(trip['shape'])
            shape = {'coords': coords, 'cum': geometry.cumulative(coords), 'distances': geometry.stop_distances(coords, stops)}
            if len(_city_shapes) > 500:
                _city_shapes.clear()
            _city_shapes[key] = shape
        shape = shape or _road_shape(stops)
        at = locate(trip, shape, now)
        if not at:
            coverage.note(drops, 'not on its way by its times', trip)
            continue
        i = at['stop']
        if at['distance'] is not None:
            lon, lat = geometry.point_at(shape['coords'], shape['cum'], at['distance'])
            bearing = geometry.bearing_at(shape['coords'], shape['cum'], at['distance'])
        elif at['stopped']:
            lon, lat, bearing = stops[i]['lon'], stops[i]['lat'], None
        else:
            a, b, f = stops[i - 1], stops[i], at['fraction']
            lon, lat, bearing = a['lon'] + (b['lon'] - a['lon']) * f, a['lat'] + (b['lat'] - a['lat']) * f, None
        route = trip['route']
        feed, local = trip['id'].split(':', 1)
        out.append({
            'id': f'{feed}:scheduled-{local}', 'name': mapping.route_name(route) or trip['id'],
            'latitude': round(lat, 6), 'longitude': round(lon, 6), 'mode': 'bus',
            'operatorId': (route.get('agency') or {}).get('gtfsId') or f'{feed}:unknown',
            'routeId': route['gtfsId'], 'routeName': mapping.route_name(route) or '?', **mapping.city_of(route),
            'destination': stops[-1].get('name') or trip.get('headsign') or '',
            'nextStop': stops[i].get('name'), 'nextStopId': stops[i]['gtfsId'],
            'bearing': round(bearing, 1) if bearing is not None else None,
            'updatedAt': mapping.iso(now), 'delaySeconds': None, 'quality': 'scheduled', 'tripId': trip['id'],
            'trainCategory': None, 'trainNumber': None,
            'speed': round(at['speed'], 2) if at['speed'] is not None and at['speed'] < 70 else None,
            'stopped': at['stopped'],
        })
    return out


def _end_name(stop: dict) -> Optional[str]:
    """A run's end as its destination text: a station abroad as riders read the place ('Dunaj / Wien')."""
    name = stop.get('name')
    return abroad.place(name) if abroad.is_abroad_stop(name, stop.get('gtfsId')) else name


def off_replaced(fed: list[dict], now: Optional[float] = None, drops: Optional[list] = None) -> list[dict]:
    """The feed's own train positions (GTFS-RT) without those on a stretch the day's plan runs by bus: the bus is
    drawn there (replacement.py), never the train beside it on the rails. Before the bus takes over and after it the
    train stays. The train's next stop is matched by id, else by station name."""
    from . import coverage
    now = now or time.time()
    replaced = _derive()['sections']
    if not any(v.get('mode') == 'rail' and v.get('tripId') in replaced for v in fed):
        return fed
    trips = {t['id']: t for t in timetable.get().value if t['id'] in replaced and not onward.is_leg(t)}
    out = []
    for v in fed:
        sections = replaced_by.active(replaced.get(v.get('tripId')), now, BOARDING) if v.get('mode') == 'rail' else []
        trip = trips.get(v.get('tripId')) if sections else None
        stop = None
        if trip:
            ids = [s.get('gtfsId') for s in trip['stops']]
            keys = [sz.station_key(s.get('name') or '') for s in trip['stops']]
            name = sz.station_key(v.get('nextStop') or '')
            stop = ids.index(v['nextStopId']) if v.get('nextStopId') in ids else keys.index(name) if name and name in keys else None
        if stop is not None and any(replaced_by.inside(s, stop) for s in sections):
            coverage.note(drops, 'a bus runs this stretch', v)
            continue
        out.append(v)
    return out


# ---------------------------------------------------------------- one train at a time on single track (KG4 T3, trainholds.py)

HOLD_AHEAD = 3600       # s: a train starting this soon may hold one already on its way
HOLD_BEHIND = 3 * 3600  # s: one that ended this long ago may still have held the ones after it
SHOW_HOLD = 300         # s before a hold the app is told of it, so that it does not run the train past the place
SEND_HOLD = 5  # s: a stand this long is told to the app, which would otherwise run past and be drawn back
SAY_HOLD = 60           # s: a shorter one is drawn and not said
_entered: dict = {}     # (trip id, service day) -> {block it was drawn into (never held there after all): when it left, if held}
_uses: dict = {}        # (trip id, service day, first departure, last arrival) -> (raillayout.occupancy of its timetable, its path)


_train_shapes: dict = {}  # (pattern code, its platforms) -> the shape of a train taking those


def _by_its_platforms(code: str, base: dict, trip: dict) -> dict:
    """The pattern's shape `base` as this train runs it: through its usual platforms (tracks.py). One not yet on the
    track is looked for again after TRACK_TTL."""
    wanted = tracks.tracks.usual_along(mapping.route_name(trip['route']), base['stops'])
    if not wanted and base['matched']:
        return base
    key = (code, tuple(sorted(wanted.items())))
    held = _train_shapes.get(key)
    if held is None or held['base'] is not base or not held['matched'] and time.time() - held['built'] > TRACK_TTL:
        if len(_train_shapes) > 2000:
            _train_shapes.clear()
        held = _train_shapes[key] = {**(_rail_entry(base['raw'], base['stops'], wanted) or base), 'base': base}
    return held


def track_slice(trip_id: str, stops: list[dict]) -> Optional[list]:
    """A train's line from the first to the last of `stops` ({'lat', 'lon'}), cut from its trip's shape on the track;
    None when that is not read or not there. Never waits."""
    snap = shapes.peek()
    if not snap or len(stops) < 2:
        return None
    today = service_day()
    for day in (today, today + timedelta(days=1)):
        trip = next((t for t in loaded_trips(day) if t['id'] == trip_id), None)
        if trip:
            break
    else:
        return None
    shape = _shape_of(snap.value, trip)
    if not shape or not shape.get('matched'):
        return None
    at = geometry.stop_distances(shape['coords'], stops)
    part = geometry.slice_between(shape['coords'], shape['cum'], at[0], at[-1])
    return part if len(part) >= 2 else None


def _shape_of(shape_index: dict, trip: dict) -> Optional[dict]:
    shape = shape_index.get(trip['pattern'])
    if shape and 'raw' in shape:
        shape = _by_its_platforms(trip['pattern'], shape, trip)
    if trip.get('cut') and shape:  # a foreign copy cut to its part abroad: its own stops along the same line
        shape = {**shape, 'distances': geometry.stop_distances(shape['coords'], trip['stops'])}
    return shape


def _track_uses(layout, trip: dict) -> tuple[list[dict], trainholds.Path]:
    """The single-track blocks of a train's timetable, and its way by it (never changed: holds move the drawn one)."""
    t_arr, t_dep = trainlive.timetable_of(trip)
    key = (trip['id'], trip.get('serviceDay'), t_dep[0], t_arr[-1])
    got = _uses.get(key)
    if got is None:
        if len(_uses) > 3000:
            _uses.clear()
        got = _uses[key] = (layout.occupancy([(s['gtfsId'], a, d) for s, a, d in zip(trip['stops'], t_arr, t_dep)], _service_date(trip)),
                            trainholds.Path(list(zip(t_arr, t_dep))))
    return got


def _x_of(distances: list, d: float) -> float:
    """Where `d` metres along the shape is among its stops: the index of one, plus the share of the leg after it."""
    for i, (a, b) in enumerate(zip(distances, distances[1:])):
        if d <= b:
            return i + (max(d, a) - a) / (b - a) if b > a else float(i)
    return float(len(distances) - 1)


def _point_of(x: float, stops: list[dict], shape: Optional[dict]) -> tuple[float, float]:
    """(lon, lat) of `x` (see `_x_of`)."""
    i = min(int(x), len(stops) - 1)
    f, j = x - i, min(i + 1, len(stops) - 1)
    if shape and len(shape['distances']) == len(stops):
        d = shape['distances']
        return tuple(geometry.point_at(shape['coords'], shape['cum'], d[i] + f * (d[j] - d[i])))
    a, b = stops[i], stops[j]
    return a['lon'] + (b['lon'] - a['lon']) * f, a['lat'] + (b['lat'] - a['lat']) * f


def _on_path(path, trip: dict, shape: Optional[dict], now: float) -> Optional[dict]:
    """`locate` for a train held on its way (trainholds.Path), which may stand between two stops."""
    if not path.start - BOARDING <= now <= path.end + ARRIVED:
        return None
    x, standing, rate = path.at(now)
    n = len(trip['stops'])
    distances = shape['distances'] if shape and len(shape['distances']) == n else None
    i = min(int(x), n - 1)
    f = x - i
    if f < 1e-6 or i == n - 1:
        return {'distance': distances[i] if distances else None, 'stop': i, 'stopped': True, 'speed': 0.0}
    if not distances:
        return {'distance': None, 'stop': i + 1, 'stopped': False, 'speed': None, 'fraction': f}
    meters = max(0.0, distances[i + 1] - distances[i])
    return {'distance': distances[i] + f * meters, 'stop': i + 1, 'stopped': standing, 'speed': 0.0 if standing else rate * meters}


def _single_track(trips: list[dict], derived: dict, updates: dict, live: dict, now: float, shape_index: dict, obstacles: dict,
                  owns: dict, remember: bool) -> dict:
    """(trip id, service day) -> (its trainholds.Train, the names of those it waits for) of the trains held so that two
    are never drawn through each other on a single track. `obstacles`: trip id -> (lat, lon) of a train the feed places
    itself. `owns` collects each train's live delays, for the caller. `remember`: what is drawn now is kept, so that no
    train is later put back to before a block it was seen in (each worker process keeps its own)."""
    layout = raillayout.layout()
    if not layout:
        return {}
    trains, names, seen = [], {}, set()
    for trip in trips:
        if mapping.is_replacement(trip['route']):
            continue
        t_arr, t_dep = trainlive.timetable_of(trip)
        run_key = (mapping.route_name(trip['route']), t_dep[0])  # listed on two routes, one train (LP 4208)
        if not t_dep[0] - HOLD_AHEAD <= now <= t_arr[-1] + HOLD_BEHIND or run_key in seen or trip['id'] in (derived.get('suppressed') or {}):
            continue
        seen.add(run_key)
        uses, planned = _track_uses(layout, trip)
        gone = replaced_by.crossed(derived, trip)  # buses run these: no train is on them, the rest of it still is
        uses = [u for u in uses if not any(u['x'] < b and u['exit_x'] > a for a, b, _ in gone)]
        if not uses:
            continue
        own = owns[id(trip)] = trainlive.of(derived, trip, updates, live)
        timed = trainlive.applied(trip, own)
        path = trainholds.Path(list(zip(timed['arrivals'], timed['departures'])))
        shape = _shape_of(shape_index, trip)
        measured = shape if shape and len(shape['distances']) == len(trip['stops']) else None
        # Where it is known to have been, it is not put back: a delay (never a recorded 0, which may be no report) at a
        # station it had reached when that was reported, or the station before the one SŽ names as its next.
        found, _, told, _ = trainlive.station_delays(trip, updates, live)
        told = min(now, told) if told else now
        past = max((j for j, d in enumerate(found) if d and d > 0 and t_arr[j] + d <= told), default=0)
        position, x = obstacles.get(trip['id']), None
        report = live.get(trainlive.number_of(trip) or '') if own and own['source'] == 'sz' else None
        if report and own['reported'] is not None:
            key = sz.station_key(report.get('next') or '')
            ahead = next((k for k, s in enumerate(trip['stops']) if key and sz.station_key(s.get('name') or '') == key), 0)
            # it is at or past the stop before that one; after a departure from there, not before it either
            past = max(past, ahead - 1 + (1e-6 if report.get('event') == 'departure' else 0))
            at = locate(timed, shape, now)
            kept = _held({'stops': trip.get('stations') or trip['stops']}, shape, report, at)
            if measured and kept and kept != at and kept['distance'] is not None:
                x = _x_of(measured['distances'], kept['distance'])
            if report.get('coords'):
                position = report['coords']
        if position and measured:
            x = _x_of(measured['distances'], geometry.project_stops(measured['coords'], [{'lat': position[0], 'lon': position[1]}])[0][0])
        if x is not None:
            path.move(x, now)
        key = (trip['id'], trip.get('serviceDay'))
        drawn = dict(_entered.get(key) or ())  # a copy: the thread drawing the live list writes the memory
        # Its own later report says it has not left yet: it is not in that block, whatever was drawn.
        entered = {u['id']: drawn[u['id']] for u in uses if u['id'] in drawn and path.leave(u['x']) < now}
        names[key] = mapping.route_name(trip['route']) or trip['id']
        trains.append(trainholds.Train(key, planned, path, uses, past=past, fixed=bool(position),
                                       entered=entered))
    trainholds.hold(trains)
    if remember:
        if len(_entered) > 4000:
            for key in [k for k in _entered if (k[1] or 0) < now - 2 * 86400]:
                del _entered[key]
        for t in trains:
            if t.path.start <= now:
                held, drawn = {h['block']: h['until'] for h in t.holds}, _entered.setdefault(t.key, {})
                for use in t.uses:
                    if t.path.leave(use['x']) >= now:
                        drawn.pop(use['id'], None)
                    elif use['id'] not in drawn:
                        drawn[use['id']] = held.get(use['id'])
    return {t.key: (t, names) for t in trains if t.holds}


def _held_for(held: Optional[tuple], own: Optional[dict], timed: dict, shape: Optional[dict], now: float) -> Optional[dict]:
    """Where a train drawn waiting on single track stands, for whom and until when ({'train', 'station', 'until',
    'latitude', 'longitude'}), from SHOW_HOLD before it gets there: by the position rule, or by a proven wait."""
    found, brief = None, False
    if held:
        train, names = held
        hold = next((h for h in train.holds if h['for'] is not None and h['until'] > now and h['late'] >= SEND_HOLD), None)
        if hold and hold['from'] - now <= SHOW_HOLD:
            found = (names[hold['for']], raillayout.layout().points[hold['point']]['name'], hold['until'], hold['x'])
            brief = hold['late'] < SAY_HOLD
    wait = own and own.get('wait')
    if not found and wait and wait['leaves'] is not None:
        call = wait['call']
        if timed['departures'][call] > now and timed['arrivals'][call] - now <= SHOW_HOLD:
            found = (wait['waitsFor']['train'], wait['waitsFor']['station'], timed['departures'][call], float(call))
    if not found:
        return None
    train_name, station, until, x = found
    lon, lat = _point_of(x, timed['stops'], shape)
    return {'train': train_name, 'station': station, 'until': mapping.iso(until), 'latitude': round(lat, 6), 'longitude': round(lon, 6),
            **({'brief': True} if brief else {})}


def vehicles(now: Optional[float] = None, skip_trips: frozenset = frozenset(), live: Optional[dict] = None,
             updates: Optional[dict] = None, drops: Optional[list] = None, obstacles: Optional[dict] = None,
             remember: bool = False) -> list[dict]:
    """Trains and SŽ replacement buses by their timetable, moved by their live delay (trainlive.py): SŽ's report
    (`live`, by train number) or the GTFS-RT trip updates (`updates`, sources.trip_updates) of the train they run for.
    A train whose place is estimated waits rather than be drawn through another on a single track (`_single_track`,
    which `obstacles` and `remember` are for). `drops`: collects the runs on their way that are left out and why
    (coverage.note)."""
    from . import coverage
    now = now or time.time()
    trips = timetable.get().value
    shape_index = shapes.get().value
    live = sz.reports(now) if live is None else live
    updates = {} if updates is None else updates
    derived = _derive()
    replaced = derived['sections']
    suppressed = derived.get('suppressed') or {}  # the feed's buses a replacement timetable runs instead
    out, seen = [], {(mapping.route_name(t['route']), (t.get('scheduledDepartures') or t['departures'])[0]) for t in trips
                     if t['id'] in skip_trips and not mapping.is_replacement(t['route'])}
    stands = {}  # vehicle id -> the leg abroad it stands at the border station on (see the end)
    owns: dict = {}  # id(trip) -> its live delays, worked out once
    try:
        held_on_track = _single_track(trips, derived, updates, live, now, shape_index, obstacles or {}, owns, remember)
    except Exception as e:  # noqa: BLE001 - the rule is about drawing only: without it the trains are still drawn
        logger.warning('Single-track rule failed: %r', e)
        held_on_track = {}
    for trip in trips + [b for b in derived['synthetic'] if not b.get('connecting')]:  # a connecting bus is only a change
        times = trip.get('scheduledDepartures') or trip['departures']
        if not min(times[0] - BOARDING, trip.get('standsFrom', times[0])) <= now <= times[-1] + ARRIVED + mapping.MAX_UNCONFIRMED_DELAY:
            continue  # not on its way even when very late
        # A train number runs once: the feed can list it on two routes (LP 4208, 23 Oct 2026), one train on the map.
        train_run = None if mapping.is_replacement(trip['route']) else (mapping.route_name(trip['route']), times[0])
        if trip['id'] in skip_trips or trip['id'] in seen or train_run in seen or trip['id'] in suppressed:
            coverage.note(drops, 'has a live vehicle' if trip['id'] in skip_trips else 'run by a replacement timetable' if trip['id'] in suppressed else 'listed twice', trip)
            continue
        shape = _shape_of(shape_index, trip)
        holding = held_on_track.get((trip['id'], trip.get('serviceDay')))
        replacement = mapping.is_replacement(trip['route'])
        run = trainlive.train_of(derived, trip) if replacement else trip
        own = owns[id(trip)] if id(trip) in owns else trainlive.of(derived, trip, updates, live) if run else None
        number = sz.train_parts(mapping.route_name(run['route']))[1] if run else None
        # SŽ's report of the number, when it is what moves this vehicle; `held` when it names this vehicle's next stop
        # (the bus while it runs the train's stretch), not the stop of the vehicle before it
        report = live.get(number) if own and own['source'] == 'sz' and number else None
        held = report if report and own['reported'] is not None else None
        names = {'stops': trip.get('stations') or trip['stops']}
        timed = trainlive.applied(trip, own)
        if replacement:
            if not trip.get('synthetic'):  # the feed's bus calls at the station; it stops at the replacement stop
                timed = {**timed, 'stops': closures.relocate(trip['stops'])}
            shape = _road_shape(timed['stops'])
            category = None
        else:
            category = sz.train_parts(mapping.route_name(trip['route']))[0]
        # A leg beyond the feed's end shares the trip's id; the plan's replaced stretches count the feed's own stops.
        beyond_end = onward.is_leg(trip)
        sections = replaced_by.active(None if beyond_end else replaced.get(trip['id']), now, BOARDING)
        if holding:
            at = _on_path(holding[0].path, timed, shape, now)
        else:
            at = locate(timed, shape, now)
            if held:
                at = _held(names, shape, held, at)
        # D3: a train on a stretch the day's plan runs by bus is not drawn there (whatever the bus's own clock says); it
        # stands, marked, at the station where it goes on, shortly before it leaves.
        awaits = None if not at or replacement or beyond_end else replaced_by.waits(derived, trip, at['stop'], at['stopped'], timed['departures'][at['stop']], now)
        if not at or awaits is False or (awaits is None and any(replaced_by.inside(s, at['stop']) for s in sections)):
            coverage.note(drops, 'not on its way by its times' if not at else 'a bus runs this stretch', trip)
            continue
        if awaits:
            held = None  # it stands at the station: never at a reported position
        # Abroad (KG2, abroad.py): a train on its way to, from or between stations abroad is drawn at its timetable
        # position, "scheduled", with the last delay known in Slovenia as an estimate. A live 0 there is no measurement
        # (the feed marks stops abroad live in bulk), and the live layer leaves such vehicles out (mapping.vehicles).
        ahead = timed['stops'][at['stop']]
        behind = timed['stops'][at['stop'] - 1] if at['stop'] > 0 and not at['stopped'] else None
        beyond = any(s and abroad.is_abroad_stop(s.get('name'), s.get('gtfsId')) for s in (ahead, behind))
        if beyond:
            held = None
        seen.update({trip['id'], train_run} - {None})
        quality = 'inferred' if report and not beyond else 'scheduled'
        delay = timed['delays'][at['stop']]
        if beyond:
            home = [d for k, d in enumerate(timed['delays'][:at['stop'] + 1])
                    if not abroad.is_abroad_stop(timed['stops'][k].get('name'), timed['stops'][k].get('gtfsId'))]
            delay = home[-1] if home else None
        trip, i, stops = timed, at['stop'], timed['stops']
        # Reported coordinates are the train's own: never the bus's (SŽ's coordinates of a replaced train were not
        # checked), nor while a bus runs part of the train.
        if held and held.get('coords') and not replacement and not sections:
            # Reported coordinates win; the bearing still comes from the railway.
            lat, lon = report['coords']
            bearing = geometry.bearing_at(shape['coords'], shape['cum'], at['distance']) if shape and at['distance'] is not None else None
            quality = 'observed'
        elif at['distance'] is not None:
            lon, lat = geometry.point_at(shape['coords'], shape['cum'], at['distance'])
            bearing = geometry.bearing_at(shape['coords'], shape['cum'], at['distance'])
        elif at['stopped']:
            lon, lat, bearing = stops[i]['lon'], stops[i]['lat'], None
        else:  # no usable shape: straight between the stations
            a, b, f = stops[i - 1], stops[i], at['fraction']
            lon, lat, bearing = a['lon'] + (b['lon'] - a['lon']) * f, a['lat'] + (b['lat'] - a['lat']) * f, None
        route = trip['route']
        feed, local = trip['id'].split(':', 1)
        ends = abroad.scheduled_ends(trip)
        out.append({
            'id': f'{feed}:scheduled-{local}', 'name': mapping.route_name(route) or trip['id'],
            'latitude': round(lat, 6), 'longitude': round(lon, 6), 'mode': 'bus' if replacement else 'rail', **mapping.vehicle_field(route),
            'operatorId': (route.get('agency') or {}).get('gtfsId') or f'{feed}:unknown',
            'routeId': route['gtfsId'], 'routeName': mapping.route_name(route) or '?',
            'destination': ends[1] or trip.get('to') or _end_name(stops[-1]) or trip.get('headsign') or '',
            **({'comesFrom': ends[0]} if ends[0] else {'comesFrom': abroad.place(stops[0].get('name'))}
               if abroad.is_abroad_stop(stops[0].get('name'), stops[0].get('gtfsId')) else {}),
            'nextStop': stops[i].get('name'), 'nextStopId': stops[i]['gtfsId'],
            'bearing': round(bearing, 1) if bearing is not None else None,
            'updatedAt': mapping.iso(report['at'] if report else now),
            'delaySeconds': delay,
            'quality': quality, 'tripId': trip['id'],
            'trainCategory': (report or {}).get('category') or category, 'trainNumber': None if replacement else number,
            'speed': round(at['speed'], 2) if at['speed'] is not None and at['speed'] < 70 else None,
            'stopped': at['stopped'],
        })
        if awaits:
            out[-1]['waitsForBus'] = True  # D3: standing where it goes on, its riders come by the replacement bus
        if delay is not None:
            out[-1]['delaySource'] = own['source']
            if beyond or own.get('kind') == 'predicted':
                out[-1]['delayKind'] = 'predicted'  # SŽ's forecast, or the last delay in Slovenia carried abroad: not a measurement
        if not replacement:
            # A measured train is where it was measured: the app must not stop it at a waiting point.
            if quality != 'observed' and (held_for := _held_for(holding, own, timed, shape, now)):
                out[-1]['heldFor'] = held_for  # it stands there: drawn so, with a note, and the app does not run it past
            wait = own and own.get('wait')
            if wait and at['stop'] <= wait['call'] + 1:
                out[-1]['waitsFor'] = wait['waitsFor']  # later for a wait on single track, proven (train_waits.py)
        if replacement:
            out[-1]['replacement'] = True
            # The train it runs for ("LPV 1896"), as its line and board rows name it
            train = mapping.route_name(run['route']) if run else trip.get('trainName')
            if train:
                out[-1]['replacesTrain'] = train
        else:  # the train's track at its next station (tracks.py)
            track, usual = tracks.tracks.track(mapping.route_name(route), stops[i]['gtfsId'], (trip.get('scheduledDepartures') or trip['departures'])[i], i == len(stops) - 1)
            if track:
                out[-1].update(nextPlatform=track, nextPlatformUsual=usual)
            planned = usual_sets.class_of(number, _service_date(trip))  # SŽ's planned class, else the usual one: never the unit seen
            if planned:
                out[-1]['trainClass'] = planned
        if trip.get('alertIds'):
            out[-1]['alertIds'] = trip['alertIds']
        elif not replacement and (notices := closures.train_alert_ids(route['gtfsId'], now)):
            out[-1]['alertIds'] = notices  # zamudil.si's notices on this train today (closures.train_alerts)
        if not replacement and abroad.only_touches_slovenia(trip):
            stands[out[-1]['id']] = trip
    # One train, one vehicle: where it changes legs at the border, its leg abroad stands at the station while its leg
    # in Slovenia is still arriving or already boarding. Alone, that stand is the train.
    running = {v['trainNumber'] for v in out if v['id'] not in stands}
    for v in out:
        if v['id'] in stands and v['trainNumber'] in running:
            coverage.note(drops, 'listed twice', stands[v['id']])
    return [v for v in out if v['id'] not in stands or v['trainNumber'] not in running]
