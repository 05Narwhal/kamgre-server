"""Trips and lines for the vehicle and line screens.

A trip carries its shape (the road it drives, from the feed's GTFS shapes), every stop
with its distance along that shape, scheduled and live times, and the typical running
time to the next stop learned by the delay collector. The map uses this to predict where
a vehicle is between position reports. Static parts (shape, stops) are cached for hours,
live times for a few seconds.
"""
import json
import logging
import threading
import time
from datetime import date, datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

from . import abroad, closures, mapping, onward, platforms, railtrack, roads, stopfix, stopgroups, supplement, tracks
from .geometry import MAX_POINTS, SHAPE_POINTS, bus_line, cumulative, mend, simplify, slice_between, stop_distances, trim_spurs  # noqa: F401
from .upstream import UpstreamError, otp

logger = logging.getLogger(__name__)
LJUBLJANA = ZoneInfo('Europe/Ljubljana')
STATIC_TTL = 6 * 3600
TIMES_TTL = 15
LINE_TTL = 15 * 60
PARTIAL_TTL = 30
# A trip from a bus station whose bay the board has not announced yet is rebuilt this often (s), so it
# moves to its own bay once the board shows it (platforms.learn polls every 3 min, ~50 min ahead).
BAY_PENDING_TTL = 180
TRACK_TTL = 600  # s: a train drawn before the shapes pass put it on the track is looked at again
BAY_HORIZON = 60 * 60
# How long a request waits for a shape the public router is still matching (s). Past it the trip is served
# provisional with the feed's shape: the vehicle page refetches every 20 s and the map refetches provisional
# trips, and the match goes on and is kept (roads.py). Waiting longer put the vehicle page over a second.
ROAD_WAIT = 1.0
COPY_WAIT = 3.0  # s: for the timetable that says which SŽ run a foreign copy's trip is
# The line screen waits less: it shows the feed's shape at once and refetches a provisional line
# every 15 s, so its first view isn't held up by a shape the public router is still matching.
LINE_ROAD_WAIT = 0.6
CHUNK = 40
# Within this long after midnight a trip's run of the previous day is looked up too (load_trips) ...
OVERNIGHT = 6 * 3600
# ... and wins over today's while its last arrival is at most this long ago.
OVERNIGHT_GRACE = 15 * 60

STATIC_FIELDS = ('gtfsId directionId tripHeadsign route { gtfsId shortName longName mode color agency { gtfsId } } '
                 'pattern { code } tripGeometry { points } stoptimes { stopPosition stop { gtfsId name lat lon } }')
TIMES_FIELDS = ('stoptimesForDate(serviceDate: %s) { stopPosition scheduledArrival realtimeArrival scheduledDeparture '
                'realtimeDeparture realtime realtimeState serviceDay }')
LINE_Q = '''query($id: String!, $date: String!) { route(id: $id) { gtfsId shortName longName mode color agency { gtfsId name }
  patterns { code directionId headsign stops { gtfsId name lat lon } patternGeometry { points } tripsForDate(serviceDate: $date) { gtfsId
    departureStoptime(serviceDate: $date) { scheduledDeparture serviceDay } } } } }'''


# ---------------------------------------------------------------- service days

def service_day(day: Optional[str] = None) -> date:
    if day:
        return date.fromisoformat(day)
    return datetime.now(LJUBLJANA).date()


def _yyyymmdd(day: date) -> str:
    return day.strftime('%Y%m%d')


# ---------------------------------------------------------------- caches

class _Store:
    def __init__(self, ttl: float, size: int = 20_000):
        self.ttl, self.size = ttl, size
        self._data: dict = {}
        self._lock = threading.Lock()

    def get(self, key):
        hit = self._data.get(key)
        return hit[1] if hit and time.time() < hit[0] else None

    def put(self, key, value, ttl: Optional[float] = None):
        with self._lock:
            if len(self._data) > self.size:
                now = time.time()
                self._data = {k: v for k, v in self._data.items() if now < v[0]}
            self._data[key] = (time.time() + (self.ttl if ttl is None else ttl), value)


_static = _Store(STATIC_TTL)
_times = _Store(TIMES_TTL)
_lines = _Store(LINE_TTL, 500)


# The same raw shape runs under many patterns, trips and screens: what is made from one is made once.
MENDED_MAX = 300  # at the feed's full detail, and requests add to it too: small
_mended: dict = {}  # (raw shape, stops) -> the shape without spurs and stray legs
_on_track: dict = {}  # (raw shape, stops, platforms) -> the stored way on the track


def _shape_key(raw: list, stops: list[dict]) -> tuple:
    return (len(raw), hash(tuple(map(tuple, raw))), tuple((s.get('gtfsId'), s.get('lon'), s.get('lat')) for s in stops))


def mended(raw: list, stops: list[dict]) -> list:
    """A train's feed shape without the sideways steps onto a station's point and without legs that go elsewhere."""
    key = _shape_key(raw, stops)
    found = _mended.get(key)
    if found is None:
        if len(_mended) > MENDED_MAX:
            _mended.clear()
        found = _mended[key] = mend(trim_spurs(raw), stops, railtrack.between)
    return found


def forget_mended() -> None:
    """The cleaned shapes are at the feed's full detail: kept only while every pattern is being read."""
    _mended.clear()


def rail_guide(raw: list, stops: list[dict], shapes: Optional[dict] = None) -> list:
    """A train's shape before it is put on the track: the feed's, `mended`; for a pattern with no shape, or only its
    stops joined, other trains' shapes (`shapes`: raillines' while it is still loading them) or the way along the
    track from stop to stop."""
    from . import raillines
    raw = mended(raw, stops)
    if len(raw) <= raillines.SPARSE * len(stops):
        raw = raillines.shape_from_others(stops, railtrack.between, shapes) or raw
    return raw if len(raw) >= 2 else [[s['lon'], s['lat']] for s in stops]


def rail_shape(raw: list, stops: list[dict], wanted: Optional[dict] = None, shapes: Optional[dict] = None) -> tuple[Optional[list], bool]:
    """(a train's way on the track through `stops`, by the platform numbers `wanted` (stop index -> number), as the
    shapes pass stored it (railtrack.matched), else None; whether it is the one asked for). Without the platforms' own,
    the pattern's way."""
    key = (*_shape_key(raw, stops), tuple(sorted((wanted or {}).items())))
    found = _on_track.get(key)
    if found is not None:
        return found, True
    guide = rail_guide(raw, stops, shapes)
    if len(guide) < 2:
        return None, False
    found = railtrack.matched(guide, stops, wanted)
    if found is None:
        return (railtrack.matched(guide, stops), False) if wanted else (None, False)
    if len(_on_track) > 8000:
        _on_track.clear()
    found = _on_track[key] = railtrack.shared(found)[0]
    return found, True


def road_shape(raw: list, stops: list[dict], mode: str, deadline: Optional[float], replacement: bool = False, from_bay: bool = False,
               own_way: bool = False, wanted: Optional[dict] = None) -> tuple[list, bool]:
    """The shape to draw and move vehicles on: bus shapes are repaired where the feed's is
    missing or wrong (see roads.py); an SŽ replacement bus's is routed on the roads between its
    stops, because the feed gives it the railway's; a bus leaving from a bay (platforms.py) drives
    out of it to its second stop, and one ending in a bay (`parked`) drives into it from the last but one; the line
    always reaches the bay itself, also where the router stops at the road beside it; a train's is its way on the railway's
    track (rail_shape, `wanted` its platform numbers), also when the feed gives it no shape at all, stop to stop, and
    until that is worked out the feed's shape along the railway, not complete; (geometry, complete). `own_way`: a boat or a cable (mapping.OWN_WAY) is drawn as its
    timetable has it, never matched to a road or a railway."""
    complete = True
    if own_way:
        return simplify(raw if len(raw) >= 2 else [[s['lon'], s['lat']] for s in stops], SHAPE_POINTS), True
    if mode == 'bus':
        raw, complete = roads.repair_in_bays(raw, stops, deadline, road_only=replacement, from_bay=from_bay)
    elif mode == 'rail':
        found, exact = rail_shape(raw, stops, wanted)
        if found:
            return found, exact
        raw, complete = railtrack.along(rail_guide(raw, stops)), False
    if len(raw) < 2:
        raw = [[s['lon'], s['lat']] for s in stops]
    return (bus_line(raw) if mode == 'bus' else simplify(raw, SHAPE_POINTS)), complete


def _build_static(t: dict, deadline: Optional[float] = None) -> Optional[dict]:
    route = t.get('route') or {}
    stoptimes = sorted(t.get('stoptimes') or [], key=lambda s: s['stopPosition'])
    if not stoptimes:
        return None
    # A trip that calls in Slovenia is shown whole, to its real ends (abroad.py); one that never does is not shown.
    if not abroad.touches_slovenia(stoptimes, lambda s: s['stop'].get('name'), lambda s: s['stop'].get('gtfsId')):
        return None
    comes, goes = (abroad.end_text(s['stop'].get('name'), s['stop'].get('gtfsId')) for s in (stoptimes[0], stoptimes[-1]))
    if mapping.mode_of(route.get('mode')) == 'rail' and not (comes or goes):
        comes, goes = abroad.train_ends(mapping.route_name(route), stoptimes[0]['stop'].get('name'), stoptimes[-1]['stop'].get('name'))
    replacement = mapping.is_replacement(route)
    stops = _corrected([s['stop'] for s in stoptimes], replacement)
    mode = mapping.mode_of(route.get('mode'))
    vehicle = mapping.vehicle_of(route)
    bay = None
    departure = _first_departure(t)
    if mode == 'bus':  # leaving a big bus station: from its bay (platforms.py)
        stops, bay = platforms.place(stops, departure, stops[-1].get('name') or t.get('tripHeadsign') or '')
    origin = platforms.origin_area(bay['station'] if bay else stops[0].get('gtfsId') or '') if mode == 'bus' else None
    destination = platforms.origin_area(stops[-1].get('gtfsId') or '') if mode == 'bus' else None
    parks = platforms.destination_bays(stops[-1].get('gtfsId') or '', towards=stops[0].get('name') or '') if destination else []
    raw = t.get('shapeCoordinates') or mapping.decode_polyline((t.get('tripGeometry') or {}).get('points') or '')
    wanted = tracks.tracks.usual_along(mapping.route_name(route), stops) if mode == 'rail' else None
    geometry, complete = road_shape(raw, stops, mode, deadline, replacement, from_bay=bool(bay), own_way=vehicle in mapping.OWN_WAY,
                                    wanted=wanted)
    # A train's way on the track comes from the shapes pass, not from anything a client could wait for.
    awaits_track = mode == 'rail' and not complete
    complete = complete or awaits_track
    distances = stop_distances(geometry, stops)
    length = cumulative(geometry)[-1] if len(geometry) > 1 else 0.0
    return {
        'id': t['gtfsId'], 'routeId': route.get('gtfsId'), 'routeName': mapping.route_name(route) or '?', **mapping.city_of(route),
        'operatorId': (route.get('agency') or {}).get('gtfsId') or f'{t["gtfsId"].split(":")[0]}:unknown',
        'mode': mapping.mode_of(route.get('mode')), 'color': f'#{route["color"]}' if route.get('color') else None,
        **({'vehicle': vehicle} if vehicle else {}),
        'destination': goes or stopfix.renamed(stops[-1].get('gtfsId'), stops[-1].get('name')) or t.get('tripHeadsign') or '', 'directionId': mapping.direction_key(t.get('directionId')),
        **({'comesFrom': comes} if comes else {}),
        'patternId': (t.get('pattern') or {}).get('code') or t['gtfsId'],
        'length': round(length, 1), 'geometry': geometry,
        'stops': [{'stopId': s['gtfsId'], 'name': stopfix.renamed(s['gtfsId'], s.get('name') or s['gtfsId']), 'latitude': round(s['lat'], 6), 'longitude': round(s['lon'], 6),
                   'distance': d, 'position': st['stopPosition'], **({'platform': s['bay'], 'platformUsual': s['bayUsual']} if s.get('bay') else {}),
                   **({'approximate': True} if s.get('approximate') else {})}
                  for s, d, st in zip(stops, distances, stoptimes)],
        'complete': complete, 'replacement': replacement, **({'awaitsTrack': True} if awaits_track else {}),
        # Where a bus waits before it leaves and parks after it arrives (a bus station's ground), and
        # whether its bay is still to be announced.
        **({'originArea': origin} if origin else {}),
        **({'destinationArea': destination} if destination else {}),
        # Free bays to park in there (no numbers: nothing says where buses arrive).
        **({'destinationBays': [{'latitude': round(b['lat'], 7), 'longitude': round(b['lon'], 7),
                                 **({'heading': round(b['heading'], 1)} if b.get('heading') is not None else {})}
                                for b in parks]} if parks else {}),
        # The other bays its departure may use (a range on the board): taken by another bus, it stands in one of these.
        **({'originBays': [{'platform': b['ref'], 'latitude': round(b['lat'], 7), 'longitude': round(b['lon'], 7),
                            **({'heading': round(b['heading'], 1)} if b.get('heading') is not None else {})}
                           for b in bay['alternates']]} if bay and bay.get('alternates') else {}),
        'bayPending': bool(origin) and (not bay or bay['usual']) and departure is not None and platforms.announces(bay['station'] if bay else stops[0].get('gtfsId') or ''),
        'departure': departure,
    }


def _static_ttl(static: dict) -> Optional[float]:
    """How long a built trip is kept: shorter while its shape is still being routed or its bay not announced."""
    ttl = None if static['complete'] else PARTIAL_TTL
    if static.get('awaitsTrack'):
        ttl = TRACK_TTL
    if _awaits_bay(static):
        ttl = min(ttl or BAY_PENDING_TTL, BAY_PENDING_TTL)
    return ttl


def _awaits_bay(static: dict, now: Optional[float] = None) -> bool:
    """A trip from a bus station whose bay the board will announce soon (it is due within BAY_HORIZON)."""
    departure = static.get('departure')
    return bool(static.get('bayPending')) and departure is not None and 0 < departure - (now or time.time()) < BAY_HORIZON



def _first_departure(t: dict) -> Optional[float]:
    """Scheduled departure (unix time) from the first stop, from the trip's times for the day."""
    times = sorted(t.get('stoptimesForDate') or [], key=lambda s: s['stopPosition'])
    if not times or times[0].get('serviceDay') is None or times[0].get('scheduledDeparture') is None:
        return None
    return times[0]['serviceDay'] + times[0]['scheduledDeparture']


def _corrected(stops: list[dict], replacement: bool = False) -> list[dict]:
    """Stops at their corrected positions (override table, road snap; see stopfix.py); a replacement
    bus's at the replacement stops beside the stations (closures.py)."""
    overrides, snaps = stopfix.tables()
    stops = stopfix.correct(stops, overrides, snaps)
    return closures.relocate(stops) if replacement else stops


def _query_trips(ids: list[str], day: date, with_static: set[str]) -> dict[str, dict]:
    """One aliased OTP query for many trips: live times for `day`, static parts where needed."""
    times = TIMES_FIELDS % json.dumps(_yyyymmdd(day))
    parts = []
    for i, trip_id in enumerate(ids):
        fields = f'{times} {STATIC_FIELDS}' if trip_id in with_static else f'gtfsId {times}'
        parts.append(f't{i}: trip(id: {json.dumps(trip_id)}) {{ {fields} }}')
    data = otp().query('{ ' + ' '.join(parts) + ' }', timeout=(5, 30))
    return {trip_id: data.get(f't{i}') for i, trip_id in enumerate(ids) if data.get(f't{i}')}


def _still_running(times: list[dict], now: float) -> bool:
    """A run (OTP's stoptimesForDate) whose last arrival, live when known, is at most OVERNIGHT_GRACE ago."""
    ends = [s['serviceDay'] + (s['realtimeArrival'] if s.get('realtime') and s.get('realtimeArrival') is not None else s['scheduledArrival'])
            for s in times if s.get('serviceDay') is not None and s.get('scheduledArrival') is not None]
    return bool(ends) and max(ends) + OVERNIGHT_GRACE >= now


def _after_midnight(day: date, now: float) -> bool:
    """`day` is today and it began less than OVERNIGHT ago."""
    local = datetime.fromtimestamp(now, LJUBLJANA)
    return local.date() == day and now - supplement.day_start(day) < OVERNIGHT


def load_trips(ids: list[str], day: Optional[date] = None) -> dict[str, dict]:
    """tripId -> {static, times, serviceDate}. Trips not running on `day` (today by default)
    are looked up on the previous day too, for runs that continue past midnight. Just after
    midnight a trip that runs every day has two runs, last night's (still on the road) and
    tonight's: last night's wins until it has arrived, so its times and delays are not a day off."""
    now = time.time()
    day = day or datetime.fromtimestamp(now, LJUBLJANA).date()
    overnight = _after_midnight(day, now)
    deadline = time.monotonic() + ROAD_WAIT
    out: dict[str, dict] = {}
    synthetic = [t for t in ids if closures.is_synthetic(t)]
    if synthetic:  # replacement buses made from SŽ notices exist only here, not in OTP
        from . import scheduled
        out.update({t: e for t in synthetic if (e := scheduled.synthetic_entry(t))})
        ids = [t for t in ids if t not in synthetic]
        if not ids:
            return out
    own = [t for t in ids if supplement.owns(t)]
    if own:  # feeds OTP has wrong, from the operator's timetable (supplement.py)
        out.update(_load_own(own, day, deadline, now))
        ids = [t for t in ids if t not in own]
        if not ids:
            return out
    from . import trainlive
    updates = trainlive.trip_updates()
    for candidate in (day, day - timedelta(days=1)):
        # The previous day is asked for trips that do not run today and, just after midnight, for all of them.
        earlier = candidate != day
        wanted = [t for t in ids if t not in out or (earlier and overnight)]
        runs: dict[str, dict] = {}
        cached = {t: (_static.get(t), _times.get((t, candidate))) for t in wanted}
        for t, (static, times) in cached.items():
            if static and times:
                runs[t] = {'static': static, 'times': times, 'serviceDate': candidate}
        missing = [t for t in wanted if t not in runs]
        for i in range(0, len(missing), CHUNK):
            chunk = missing[i:i + CHUNK]
            try:
                found = _query_trips(chunk, candidate, {t for t in chunk if not _static.get(t)})
            except UpstreamError as e:
                logger.warning('Trip query failed: %r', e)
                if not out and not runs:
                    raise
                continue
            for trip_id, t in found.items():
                static = _static.get(trip_id)
                if not static and t.get('stoptimes') is not None:
                    static = _build_static(t, deadline)
                    if static:
                        # Shapes still being routed are rebuilt soon with the roads.
                        _static.put(trip_id, static, _static_ttl(static))
                times = t.get('stoptimesForDate') or []
                if static and times:
                    _times.put((trip_id, candidate), times)
                    runs[trip_id] = {'static': static, 'times': times, 'serviceDate': candidate}
        for trip_id, run in runs.items():
            run = _placed(run, updates.get(trip_id))
            if trip_id not in out or _still_running(run['times'], now):
                out[trip_id] = run
        if not overnight and (all(t in out for t in ids) or day != datetime.fromtimestamp(now, LJUBLJANA).date()):
            break
    _replacement_live(out)
    _carried_live(out)
    return out


def _carried_live(out: dict[str, dict]) -> None:
    """A train with no live time of its own, or only a smaller forecast, whose set comes from a late train (a `sure`
    stay, trainlive.expected): its stops get that delay as a prediction ('predictedDelay', spec 2026-11-01 I12/I13),
    as the map, the board and journeys show it, in place of the forecast's times. Measured times always win. The same
    for the stops past a wait on single track, where it is larger (trainlive.waiting)."""
    from . import trainlive
    waits_shown = trainlive.waits_open()
    for trip_id, run in out.items():
        static, times = run['static'], run['times']
        if static.get('mode') != 'rail' or static.get('replacement') or static.get('vehicle') in mapping.OWN_WAY or not times:
            continue
        start = times[0]['serviceDay'] + times[0]['scheduledDeparture']
        came = trainlive.carried_for_trip(trip_id, start) if trainlive.may_carry(static.get('routeName')) else None
        if came and came['delay'] >= 60 and (came.get('over') or not any(t.get('realtime') for t in times)):
            run['times'] = [{**t, 'realtime': False, 'predictedDelay': came['delay']} if t.get('realtimeState') != 'CANCELED' else t for t in times]
        plan_run, found = trainlive.expected_for_trip(trip_id, start) if waits_shown else (None, None)
        if found and found.get('wait'):
            times = [_waited(t, plan_run, found['wait']) for t in run['times']]
            if any(a is not b for a, b in zip(times, run['times'])):
                run['times'], run['waitsFor'] = times, trainlive.waits_for(found['wait'])


def _waited(time_: dict, plan_run: dict, wait: dict) -> dict:
    """A stop's times with its wait on single track, where nothing says later still. At the stop it waits at it
    arrives as it would and only leaves later ('predictedLeaves')."""
    from . import trainlive
    j = trainlive.stop_index(plan_run, time_['serviceDay'] + time_['scheduledDeparture'])
    here = j == wait['call']
    delay = wait.get('leaves') if here else wait['delays'].get(j)
    said = arrives = time_.get('predictedDelay') or 0
    if time_.get('realtime'):
        said = time_['realtimeDeparture'] - time_['scheduledDeparture']
        arrives = time_['realtimeArrival'] - time_['scheduledArrival']
    if delay is None or delay <= said or time_.get('realtimeState') == 'CANCELED':
        return time_
    if here:
        return {**time_, 'realtime': False, **({'predictedDelay': arrives} if arrives else {}), 'predictedLeaves': delay}
    return {**time_, 'realtime': False, 'predictedDelay': delay}


def _placed(run: dict, update: Optional[dict]) -> dict:
    """`run` with the live times of the trip update about it (mapping.update_run): OTP puts one that names no start
    date on the trip's run of its own day, so just after midnight last night's late train, still on its way, had
    none and tonight's run had its delays (IC 350, 20 Oct 2026, 01:10)."""
    times = run['times']
    begin = times[0]['serviceDay'] + times[0]['scheduledDeparture']
    about = mapping.update_day(update, begin, times[-1]['serviceDay'] + times[-1]['scheduledArrival'], times[0]['serviceDay'])
    if about == -1:
        return {**run, 'times': [{**t, 'realtime': False, 'realtimeArrival': t['scheduledArrival'], 'realtimeDeparture': t['scheduledDeparture']}
                                 for t in times]}
    if about != 0 or any(t.get('realtime') for t in times):
        return run
    from . import trainlive
    at_stop = {u.get('stopId'): mapping.update_delay(u) for u in update.get('updates') or []}
    stop_of = {s['position']: s['stopId'] for s in run['static']['stops']}
    delays = trainlive.carried([mapping.believable(at_stop.get(stop_of.get(t['stopPosition'])), False) for t in times])
    return {**run, 'times': [{**t, 'realtime': True, 'realtimeArrival': t['scheduledArrival'] + d, 'realtimeDeparture': t['scheduledDeparture'] + d}
                             if d is not None else t for t, d in zip(times, delays)]}


def _replacement_live(out: dict[str, dict]) -> None:
    """The feed's SŽ replacement buses with the live delay of the train they run for (trainlive.py), as on the map
    and the boards: OTP has none for them."""
    from . import replacement, scheduled, trainlive
    for trip_id, run in out.items():
        times = run['times']
        if not run['static'].get('replacement') or run['static'].get('synthetic') or not times:
            continue
        start = times[0]['serviceDay'] + times[0]['scheduledDeparture']
        plan = scheduled.plan_at(start)
        bus = replacement.run_near(plan, trip_id, start) if plan else None
        live = trainlive.of(plan, bus) if bus and len(bus['stops']) == len(times) else None
        if live:
            run['times'] = [{**t, 'realtime': True, 'realtimeArrival': t['scheduledArrival'] + d, 'realtimeDeparture': t['scheduledDeparture'] + d}
                            if d is not None else t for t, d in zip(times, trainlive.carried(live['delays']))]


def _load_own(ids: list[str], day: date, deadline: float, now: float) -> dict[str, dict]:
    """load_trips for trips of a supplementary feed, with the realtime feed's delays."""
    from . import sources
    updates = sources.trip_updates.get().value if sources._safe(sources.trip_updates) else {}
    # Not OVERNIGHT, as for the feed's trips: a night train here is on the road well into the morning, and
    # _still_running says when it no longer is.
    today = datetime.fromtimestamp(now, LJUBLJANA).date() == day
    out = {}
    for trip_id in ids:
        runs = [(c, t) for c in (day, day - timedelta(days=1)) if (t := supplement.otp_trip(trip_id, c, updates.get(trip_id)))]
        if not runs:
            continue
        # Last night's run wins while still on the road (see load_trips).
        last = runs[-1]
        candidate, t = last if today and last[0] != day and _still_running(last[1]['stoptimesForDate'], now) else runs[0]
        static = _static.get(trip_id)
        if not static:
            static = _build_static(t, deadline)
            if not static:
                continue
            _static.put(trip_id, static, _static_ttl(static))
        out[trip_id] = {'static': static, 'times': t['stoptimesForDate'], 'serviceDate': candidate}
    return out


def build_trip(entry: dict, typical: dict[str, float], geometry: bool = True, dwells: Optional[dict] = None) -> dict:
    """The API trip. `typical`: learned running times {"from>to": s}; `dwells`: learned dwells {stopId: [median, share,
    samples]} (prestop_statistics.learned), each stop's `dwellSeconds` (0: usually driven through)."""
    from prestop_statistics.learned import dwell_seconds
    static, times = entry['static'], {s['stopPosition']: s for s in entry['times']}
    stops = []
    realtime = False
    for i, stop in enumerate(static['stops']):
        st = times.get(stop['position'])
        if not st:
            continue
        day = st['serviceDay']
        live = bool(st.get('realtime'))
        # A live 0 abroad is no measurement (the feed marks stops there live in bulk): the timetable's time stands.
        country = None
        if abroad.is_abroad_stop(stop['name'], stop['stopId']):
            country = abroad.country_of(stop['name'], stop['stopId']) or ''
            live = live and (st['realtimeArrival'] != st['scheduledArrival'] or st['realtimeDeparture'] != st['scheduledDeparture'])
        canceled = st.get('realtimeState') == 'CANCELED'
        realtime = realtime or live
        nxt = static['stops'][i + 1]['stopId'] if i + 1 < len(static['stops']) else None
        # The delay of the train whose set this is (_carried_live): expected times, never called live.
        ahead = st.get('predictedDelay') if not live and not canceled else None
        leaves = (st.get('predictedLeaves') if not live and not canceled else None) or ahead  # later out of a waiting stop
        stops.append({
            'stopId': stop['stopId'], 'name': stop['name'], 'latitude': stop['latitude'], 'longitude': stop['longitude'],
            'distance': stop['distance'],
            'scheduledArrival': mapping.iso(day + st['scheduledArrival']), 'scheduledDeparture': mapping.iso(day + st['scheduledDeparture']),
            'effectiveArrival': mapping.iso(day + st['realtimeArrival']) if live and not canceled else mapping.iso(day + st['scheduledArrival'] + ahead) if ahead else None,
            'effectiveDeparture': mapping.iso(day + st['realtimeDeparture']) if live and not canceled else mapping.iso(day + st['scheduledDeparture'] + leaves) if leaves else None,
            **({'predicted': True} if leaves else {}),
            'canceled': canceled,
            **({} if country is None else {'abroad': True, **({'country': country} if country else {})}),
            'typicalSeconds': typical.get(f'{stop["stopId"]}>{nxt}') if nxt else None,
            'dwellSeconds': dwell_seconds((dwells or {}).get(stop['stopId'])),
            **({'platform': stop['platform'], 'platformUsual': stop['platformUsual']} if stop.get('platform') else {}),
        })
        if static['mode'] == 'rail' and 'platform' not in stops[-1]:
            # The train's track at each station (tracks.py).
            last = i == len(static['stops']) - 1  # no departure of its own: the track of the train its set goes on as
            track, usual = tracks.tracks.track(static['routeName'], stop['stopId'], day + st['scheduledDeparture'], last)
            if track:
                stops[-1].update(platform=track, platformUsual=usual)
            elif lane := tracks.tracks.lane(static['routeName'], stop['stopId'], day + st['scheduledDeparture'], last):
                stops[-1]['lanePlatform'] = lane  # drawn on this track in 3D, never said (spec 2026-11-03 L2)
    return {
        **{k: static[k] for k in ('id', 'routeId', 'routeName', 'operatorId', 'mode', 'color', 'destination', 'directionId', 'patternId', 'length')},
        **({'city': static['city']} if static.get('city') else {}),
        **({'vehicle': static['vehicle']} if static.get('vehicle') else {}),
        'serviceDate': entry['serviceDate'].isoformat(), 'realtime': realtime,
        # The shape is still being routed (see roads.py), or the bay it leaves from is about to be
        # announced (platforms.py): fetch the trip again shortly.
        'provisional': not static.get('complete', True) or _awaits_bay(static),
        'geometry': static['geometry'] if geometry else [], 'stops': stops,
        **{k: static[k] for k in ('originArea', 'destinationArea', 'destinationBays', 'originBays', 'comesFrom') if static.get(k)},
        **({'replacement': True} if static.get('replacement') else {}),
        **({'waitsFor': entry['waitsFor']} if entry.get('waitsFor') else {}),  # a train waiting on single track
        **(_outside_slovenia(static, stops, entry['serviceDate']) if static['mode'] == 'rail' else {}),
    }


def leg_ids(ids: list[str], day: date) -> dict[str, str]:
    """{asked id: the trip to load}: a foreign feed's copy of an SŽ run is SŽ's run, with its times (abroad.sz_trip);
    any other id is itself."""
    if any('INTL' in t for t in ids):
        from . import scheduled
        recent = 0 <= (scheduled.service_day() - day).days <= 1
        (scheduled.timetable if recent else scheduled.day_timetable(day)).wait(COPY_WAIT)
    return {t: abroad.sz_trip(t, day) or t for t in ids}


def whole_trip(trip: dict, route_name: Optional[str] = None, deadline: Optional[float] = None, line: Optional[list] = None) -> dict:
    """An international train's trip (build_trip) as its whole run: the other legs' stops, abroad ones too, are stops
    of the trip and the route is drawn along all of them (abroad.segments). `route_name`: the number the legs are
    looked up by, when not the trip's own (through coaches). Its sections and observed delays are worked out on the
    trip's own leg before this, which moves the sections along. A trip with no other leg comes back as it is.
    `line`: the own leg's geometry, of a trip built without it, so its stops' distances are the drawn line's."""
    before, after = trip.pop('stopsBefore', []), trip.pop('stopsAfter', [])
    if not before and not after:
        return trip
    day = date.fromisoformat(trip['serviceDate'])
    legs, run = _run_of(route_name or trip['routeName'], trip['id'], day)
    head, tail = abroad.segments(run, legs) if run else ([], [])
    ahead = [(t, i) for t, a, b in head for i in range(a, b - 1)]
    behind = [(t, i) for t, a, b in tail for i in range(a + 1, b)]
    if len(ahead) != len(before) or len(behind) != len(after):  # the timetable was read again in between
        return {**trip, **({'stopsBefore': before} if before else {}), **({'stopsAfter': after} if after else {})}
    drawn = deadline or time.monotonic() + ROAD_WAIT
    head_line, head_at = _drawn(head, drawn)
    tail_line, tail_at = _drawn(tail, drawn)
    start = head_at[-1] if head_at else 0.0
    own = [{**s, 'distance': round(s['distance'] + start, 1)} for s in trip['stops']]
    end = start + trip['length']
    stops = ([_beyond(row, t['stops'][i], at) for row, (t, i), at in zip(before, ahead, head_at)]
             + own + [_beyond(row, t['stops'][i], round(end + at, 1)) for row, (t, i), at in zip(after, behind, tail_at[1:])])
    for k, side, t, i in ((len(before), 'Arrival', head[-1][0] if head else None, -1), (len(before) + len(own) - 1, 'Departure', tail[0][0] if tail else None, 0)):
        if t is not None:  # the border station: in by the leg before, out by the leg after
            at = head[-1][2] - 1 if side == 'Arrival' else tail[0][1]
            row = abroad._row(t, at)
            left = row.get(f'effective{side}')
            came = stops[k].get('effectiveArrival')
            # No live time for the leg out, and the leg in arrives after it should have gone: not gone before it came.
            if side == 'Departure' and not left and came and datetime.fromisoformat(came) > datetime.fromisoformat(row['scheduledDeparture']):
                left = came
            stops[k] = {**stops[k], f'scheduled{side}': row[f'scheduled{side}'], f'effective{side}': left}
    live = any(row.get('effectiveDeparture') or row.get('effectiveArrival') for row in (*before, *after))
    changes = abroad.number_changes(run, legs)
    stops = [{**s, 'numberChange': changes[s['stopId']]} if s['stopId'] in changes else s for s in stops]
    out = {**trip, 'stops': stops, 'length': round(end + (tail_at[-1] if tail_at else 0.0), 1), **({'realtime': True} if live else {})}
    if own_line := trip['geometry'] or line:
        out['geometry'] = _chain([head_line, own_line, tail_line])
        once = _one_run([*head, (run, 0, len(run['stops'])), *tail]) if head or tail else None
        if once:
            placed = [{'lat': s['latitude'], 'lon': s['longitude']} for s in stops]
            out.update(geometry=once, length=round(cumulative(once)[-1], 1),
                       stops=[{**s, 'distance': d} for s, d in zip(stops, stop_distances(once, placed))])
        if not trip['geometry']:
            out['geometry'] = []
    for key in ('replacedSections', 'connectingBuses'):
        if trip.get(key):
            out[key] = [{**s, **{k: s[k] + len(before) for k in ('fromIndex', 'toIndex') if s.get(k) is not None}} for s in trip[key]]
    return out


def _one_run(parts: list[tuple]) -> Optional[list]:
    """A run over several legs (abroad.segments, its own leg among them) as one way on the track: each leg put on it on
    its own may meet a station on another track than the next. Made of the feed's legs alone, so the run's trip and line
    draw the same; None until the shapes pass has worked it out."""
    from . import scheduled
    snap = scheduled.shapes.peek()
    if not snap:
        return None
    calls: list[dict] = []
    guide: list = []
    for trip, a, b in parts:
        stops = _corrected(trip['stops'][a:b])
        shape = snap.value.get(trip.get('pattern'))
        piece = [[s['lon'], s['lat']] for s in stops]
        if shape and len(stops) >= 2:
            coords = shape.get('raw', shape['coords'])
            coords = mapping.decode_polyline(coords) if isinstance(coords, str) else coords
            at = stop_distances(coords, stops) if len(coords) >= 2 else []
            cut = slice_between(coords, cumulative(coords), at[0], at[-1]) if at else []
            piece = cut if len(cut) >= 2 else piece
        calls += stops[1:] if calls else stops
        guide = _chain([guide, piece])
    name = mapping.route_name(parts[0][0]['route'])
    return rail_shape(guide, calls, tracks.tracks.usual_along(name, calls))[0]


def _chain(lines: list[list]) -> list:
    """Lines end to end, a shared end point once."""
    out: list = []
    for line in lines:
        out.extend(line[1:] if out and line and line[0] == out[-1] else line)
    return out


def _drawn(parts: list[tuple], deadline: float) -> tuple[list, list[float]]:
    """The line along `parts` (abroad.segments) and each of its stops' distance along it, a shared stop once. Each
    part by its pattern's shape between its first and last stop, or (none loaded) through its stops; the railway's
    track is followed where we have it (road_shape)."""
    from . import scheduled
    snap = scheduled.shapes.peek()
    line: list = []
    distances: list[float] = []
    for trip, a, b in parts:
        stops = trip['stops'][a:b]
        shape = (snap.value if snap else {}).get(trip.get('pattern'))
        raw = []
        if shape:
            at = stop_distances(shape['coords'], stops)
            raw = slice_between(shape['coords'], shape['cum'], at[0], at[-1])
        if shape and shape.get('matched') and len(raw) >= 2:  # cut from a line already on the track
            piece = raw
        else:
            piece, _ = road_shape(raw, stops, 'rail', deadline)
        start = cumulative(line)[-1] if len(line) > 1 else 0.0
        found = [round(start + d, 1) for d in stop_distances(piece, stops)]
        distances.extend(found[1:] if distances else found)
        line = _chain([line, piece])
    return line, distances


def _beyond(row: dict, stop: dict, distance: float) -> dict:
    """A stop of another leg as a stop of the trip, from its row (abroad.whole_run): times by the timetable, live ones
    only where the feed really reports them (never a bulk 0 abroad). `abroad` and `country` for one abroad."""
    [placed] = _corrected([stop])
    return {
        'stopId': stop['gtfsId'], 'name': stopfix.renamed(stop['gtfsId'], stop.get('name') or stop['gtfsId']),
        'latitude': round(placed['lat'], 6), 'longitude': round(placed['lon'], 6), 'distance': distance,
        'scheduledArrival': row['scheduledArrival'], 'scheduledDeparture': row['scheduledDeparture'],
        'effectiveArrival': row.get('effectiveArrival'), 'effectiveDeparture': row.get('effectiveDeparture'),
        'canceled': False, 'typicalSeconds': None, 'dwellSeconds': None,
        **{k: row[k] for k in ('abroad', 'country', 'observedDelaySeconds', 'carriedDelaySeconds') if row.get(k) is not None},
    }


def _run_of(route_name: str, trip_id: str, day: date) -> tuple[list[dict], Optional[dict]]:
    """A train's legs in the timetables in memory around `day` (a night train's are filed on two days), and the one
    that is `trip_id` on `day`; never waiting. A cut copy's piece is not a run of its own."""
    from . import scheduled
    if day is None:
        return [], None
    loaded = {id(t): t for d in (day - timedelta(days=1), day, day + timedelta(days=1)) for t in scheduled.loaded_trips(d)}
    run = next((t for t in loaded.values() if t['id'] == trip_id and scheduled._service_date(t) == day and not t.get('cut')), None)
    legs = abroad.legs_of(route_name, list(loaded.values()))
    night_before(run, day)
    # Through coaches: a carrier whose coaches' legs are not all loaded is not among legs_of's; it is the one asked for.
    return legs if run is None or any(t is run for t in legs) else [*legs, run], run


def night_before(run: Optional[dict], day: date, wait: float = 0) -> None:
    """A train starting in the small hours may have come from abroad on the timetable of the day before (MV 873 from
    Graz), as the through coaches of a night train did in the evening (EN 40465 from Zürich): loads that one, waiting
    up to `wait` s for it. Today's and yesterday's are in today's, always in memory."""
    from . import scheduled
    departures = run and (run.get('scheduledDepartures') or run.get('departures'))
    before, today = day - timedelta(days=1), scheduled.service_day()
    early = departures and departures[0] < abroad.service_day_of(day) + abroad.EARLY
    if departures and (early or abroad.has_through_coaches(mapping.route_name(run.get('route') or {}))) and before not in (today, today - timedelta(days=1)):
        scheduled.day_timetable(before).wait(wait)


def as_coaches(trip: dict, route_name: str, day: date) -> dict:
    """`trip`, a carrier's run (abroad.carrier), as through coaches `route_name` riding in it read it: the carrier's
    stops in Slovenia, the coaches' own stops abroad, ends and name."""
    kept = {k: v for k, v in trip.items() if k not in ('stopsBefore', 'stopsAfter', 'comesFrom', 'longName')}
    stops = trip.get('stops') or []
    static = {'routeName': route_name, 'id': trip['id'], 'destination': stops[-1]['name'] if stops else trip.get('destination')}
    return {**kept, 'destination': static['destination'], **_outside_slovenia(static, stops, day)}


def _outside_slovenia(static: dict, stops: list[dict], day: date) -> dict:
    """An international train's whole run (abroad.whole_run): its stops abroad as text beside `stops`, its real ends
    and the name they make. From the timetable in memory, never waiting: until it's there, the table's ends."""
    out = {}
    if abroad.crosses(static['routeName']):
        legs, run = _run_of(static['routeName'], static['id'], day)
        if run:
            whole = abroad.whole_run(run, legs, abroad.kept_delays(legs))
            out.update({'stopsBefore': whole['before']} if whole['before'] else {})
            out.update({'stopsAfter': whole['after']} if whole['after'] else {})
            out.update({'comesFrom': whole['comes']} if whole['comes'] else {})
            # A leg the feed cuts at the border goes on to where the whole run ends, in Slovenia too.
            goes = whole['goes'] or (_named(whole['after'][-1]) if whole['after'] else None)
            out.update({'destination': goes} if goes else {})
    origin, destination = out.get('comesFrom') or static.get('comesFrom'), out.get('destination') or static['destination']
    first = _named(out['stopsBefore'][0]) if out.get('stopsBefore') else stops[0]['name'] if stops else None
    if stops and (origin or out.get('stopsBefore') or destination != stops[-1]['name']):
        out['longName'] = f'{origin or first} – {destination}'
    return out


def _named(row: dict) -> str:
    """A stop of another leg (abroad._row) by the name it goes under."""
    return stopfix.renamed(row.get('stopId'), row['name'])


# ---------------------------------------------------------------- lines

_whole = _Store(120, 500)
_run_days = _Store(3600, 500)
RUN_DAYS_Q = 'query($id: String!) { route(id: $id) { trips { activeDates } } }'
NEXT_RUN = 14  # days: how far ahead a line's stops abroad are read from, on a day without its train


def _next_run(route_id: str, day: date) -> Optional[date]:
    """The first day after `day` the route's train runs, its timetable waited for briefly; None when not within
    NEXT_RUN, or the timetable server does not say."""
    from . import scheduled
    found = _run_days.get((route_id, day))
    if found is None:
        try:
            route = otp().query(RUN_DAYS_Q, {'id': route_id}, timeout=(3, 5)).get('route') or {}
        except UpstreamError:
            route = {}
        dates = [d for t in route.get('trips') or [] for d in t.get('activeDates') or []]
        first, last = _yyyymmdd(day), _yyyymmdd(day + timedelta(days=NEXT_RUN))
        found = min((d for d in dates if first < d <= last), default='')
        # No dates at all is "not said" (abroad.check_dates), not "never": asked again soon.
        _run_days.put((route_id, day), found, None if dates else PARTIAL_TTL)
    if not found:
        return None
    then = date(int(found[:4]), int(found[4:6]), int(found[6:]))
    today = scheduled.service_day()
    recent = then in (today, today - timedelta(days=1))  # in today's timetable (loaded_trips reads no other)
    (scheduled.timetable if recent else scheduled.day_timetable(then)).wait(COPY_WAIT)
    return then


def whole_line(line: dict, patterns: list[dict], day: date) -> tuple[dict, list[dict]]:
    """A train's line over its whole run, as its trips are shown (whole_trip): a pattern the feed cuts at a border gets
    the other legs' stops, with `numberChange`, drawn along them; the line's ends, name and companies follow. Every stop
    abroad says so (`abroad`, `country`). A train that stays as listed, or whose run is not loaded, keeps its stops.
    Neither argument is changed; the departures are the same runs, timed at their real first station. Reads the
    timetables in memory (the line view has just waited for the day's, for its replaced runs); on a day without the
    train, the next day's that has it (_next_run), whose stops these then are."""
    patterns = [{**p, 'stops': [{**s, **_marks(s.get('name'), s.get('stopId'))} for s in p['stops']]} for p in patterns]
    if not abroad.crosses(line.get('name')):
        return line, patterns
    out, companies, first, asked = [], [], None, day
    # its own departures: a sibling train's (views._with_sibling_trains) say nothing about this line's
    if not any(d.get('routeId', line['id']) == line['id'] for p in patterns for d in p.get('departures') or []):
        day = _next_run(line['id'], day) or day
    for pattern in patterns:
        key = (line['id'], day, pattern['id'], tuple(s['stopId'] for s in pattern['stops']))
        found = _whole.get(key)
        if not found and (found := _whole_pattern(line, pattern, day)):
            _whole.put(key, found)  # only what was just joined: a hit must not renew it
        if not found:  # never kept: right after a restart it would hold the border station
            out.append(pattern)
            continue
        whole, names = found
        if pattern.get('departures') and whole['stops'][0]['stopId'] != pattern['stops'][0]['stopId']:
            whole = {**whole, 'departures': _from_their_start(pattern['departures'], asked)}
        out.append({**{k: v for k, v in pattern.items() if k != 'goesTo'}, **whole})
        if first is None:
            first, companies = whole, names
    if first is None:
        return line, patterns
    origin, destination = (abroad.end_text(s['name'], s['stopId']) or s['name'] for s in (first['stops'][0], first['stops'][-1]))
    return {**line, 'origin': origin, 'destination': destination, 'longName': f'{origin} – {destination}',
            **({'operatorName': ' · '.join(companies)} if len(companies) > 1 else {})}, out


def _from_their_start(departures: list[dict], day: date) -> list[dict]:
    """Departures read at each run's real first station, where the stops under them begin: a train from abroad leaves
    Graz, while the feed's own stretch of it begins at the border. A run not in memory keeps its time."""
    from . import scheduled
    names = {t['id']: mapping.route_name(t['route']) for d in (day - timedelta(days=1), day, day + timedelta(days=1))
             for t in scheduled.loaded_trips(d)}
    timed = []
    for departure in departures:
        trip_id = abroad.sz_trip(departure['tripId'], day) or departure['tripId']
        legs, run = _run_of(names.get(trip_id, ''), trip_id, day)
        head, _ = abroad.segments(run, legs) if run else ([], [])
        if head:
            first, stop, _ = head[0]
            departure = {**departure, 'departure': datetime.fromtimestamp(first['scheduledDepartures'][stop], LJUBLJANA).isoformat()}
        timed.append(departure)
    return sorted(timed, key=lambda d: d['departure'])


def _whole_pattern(line: dict, pattern: dict, day: date) -> Optional[tuple[dict, list[str]]]:
    """(the fields of `pattern` that the whole run changes, its companies in running order), by one of its trips of
    `day`, or another of the route's that runs that day; None when none goes further than the pattern does (a train
    that does not run on `day` keeps its stops: none are guessed)."""
    from . import scheduled
    ids = [d['tripId'] for d in pattern.get('departures') or [] if d.get('routeId', line['id']) == line['id']]
    own_ids = set(ids)  # the variant's own trips; another of the route's may be another variant's
    ids += [t['id'] for t in scheduled.loaded_trips(day) if t['route'].get('gtfsId') == line['id']]
    for trip_id in dict.fromkeys(ids):
        mapped = abroad.sz_trip(trip_id, day)  # SŽ's trip, when this variant is a foreign feed's copy of it
        legs, run = _run_of(line['name'], mapped or trip_id, day)
        head, tail = abroad.segments(run, legs) if run else ([], [])
        if not head and not tail:
            continue
        parts = [*head, (run, 0, len(run['stops'])), *tail]
        stops: list[tuple[dict, list[str]]] = []  # (stop, its ids: two legs may know a shared station by two)
        for trip, a, b in parts:
            for i, stop in enumerate(trip['stops'][a:b]):
                if stops and not i:
                    stops[-1][1].append(stop['gtfsId'])
                else:
                    stops.append((stop, [stop['gtfsId']]))
        listed_now = pattern['stops']
        # A copy lists its own calls, halts SŽ's train passes among them: SŽ's are the train's, between the same ends.
        if not (_calls_at(stops, [listed_now[0], listed_now[-1]]) if mapped and trip_id in own_ids else len(stops) > len(listed_now) and _calls_at(stops, listed_now)):
            continue
        shape, distances = _drawn(parts, time.monotonic() + ROAD_WAIT)
        once = _one_run(parts)
        if once:
            shape, distances = once, stop_distances(once, [stop for stop, _ in stops])
        own = {s['stopId']: s for s in pattern['stops']}
        changes = abroad.number_changes(run, legs)
        listed = []
        for (stop, names), distance in zip(stops, distances):
            entry = next((own[i] for i in names if i in own), None)
            if entry is None:
                [placed] = _corrected([stop])
                entry = {'stopId': stop['gtfsId'], 'name': stopfix.renamed(stop['gtfsId'], stop.get('name') or stop['gtfsId']),
                         'latitude': round(placed['lat'], 6), 'longitude': round(placed['lon'], 6)}
            change = next((changes[i] for i in names if i in changes), None)
            listed.append({**entry, 'distance': distance, **_marks(stop.get('name'), stop['gtfsId']), **({'numberChange': change} if change else {})})
        goes = abroad.end_text(listed[-1]['name'], listed[-1]['stopId'])
        companies = list(dict.fromkeys(abroad.operator_of(trip) for trip, _, _ in parts))
        return ({'stops': listed, 'geometry': shape, 'length': round(cumulative(shape)[-1], 1) if len(shape) > 1 else 0.0,
                 'headsign': goes or listed[-1]['name'], **({'goesTo': goes} if goes else {})},
                [c for c in companies if c] if all(companies) else [])
    return None


def _marks(name: Optional[str], stop_id: Optional[str]) -> dict:
    """What a line's stop abroad says about itself; {} for one in Slovenia."""
    if not abroad.is_abroad_stop(name, stop_id):
        return {}
    country = abroad.country_of(name, stop_id)
    return {'abroad': True, **({'country': country} if country else {})}


def _calls_at(stops: list[tuple[dict, list[str]]], listed: list[dict]) -> bool:
    """Whether the run calling at `stops` calls at every station of `listed`, in that order."""
    rest = iter(stops)
    return all(any(s['stopId'] in ids or abroad._station(stop) == abroad._station(s) for stop, ids in rest) for s in listed)

def load_line(route_id: str, day: Optional[date] = None) -> Optional[dict]:
    day = day or service_day()
    if closures.is_synthetic_line(route_id):  # buses SŽ announced but no feed carries (closures.py)
        from . import scheduled
        return scheduled.synthetic_line(route_id, day)
    key = (route_id, day)
    hit = _lines.get(key)
    if hit is not None:
        return hit
    route = supplement.otp_route(route_id, day) if supplement.owns(route_id) else None
    route = route or otp().query(LINE_Q, {'id': route_id, 'date': _yyyymmdd(day)}).get('route')
    route = supplement.corrected_route(route, day) if route else supplement.added_route(route_id, day)
    if not route:
        return None
    route = onward.extended_route(route, day)  # a train the feed ends short goes on to its real end
    line, complete = build_line(route, day, time.monotonic() + LINE_ROAD_WAIT)
    _lines.put(key, line, None if complete else PARTIAL_TTL)
    return line


def _departures(trips_today: list[dict]) -> list[dict]:
    """Today's trips of a pattern by first departure, in local time (the line screen's trip switcher)."""
    out = []
    for t in trips_today:
        st = t.get('departureStoptime') or {}
        if st.get('scheduledDeparture') is None or st.get('serviceDay') is None:
            continue
        at = datetime.fromtimestamp(st['serviceDay'] + st['scheduledDeparture'], LJUBLJANA)
        out.append((at, {'tripId': t['gtfsId'], 'departure': at.isoformat()}))
    return [d for _, d in sorted(out, key=lambda item: item[0])]


def build_line(route: dict, day: date, deadline: Optional[float] = None) -> tuple[dict, bool]:
    """The line screen from OTP's route: variants busiest first, with shapes, stops and today's departures."""
    patterns = []
    complete = True
    replacement = mapping.is_replacement(route)
    rail = mapping.mode_of(route.get('mode')) == 'rail'
    for p in route.get('patterns') or []:
        stops = _corrected(p.get('stops') or [], replacement)
        if not abroad.touches_slovenia(stops, lambda s: s.get('name'), lambda s: s.get('gtfsId')):
            continue
        goes = abroad.end_text(stops[-1].get('name'), stops[-1].get('gtfsId'))
        if rail and not goes:
            goes = abroad.train_ends(mapping.route_name(route), stops[0].get('name'), stops[-1].get('name'))[1]
        raw = p.get('shapeCoordinates') or mapping.decode_polyline((p.get('patternGeometry') or {}).get('points') or '')
        bay = None
        if not rail:  # as its trips: from a bay, into a bay. Which one by its first trip of the day (no number shown here).
            times = [st['serviceDay'] + st['scheduledDeparture'] for st in ((t.get('departureStoptime') or {}) for t in p.get('tripsForDate') or [])
                     if st.get('serviceDay') is not None and st.get('scheduledDeparture') is not None]
            stops, bay = platforms.place(stops, min(times, default=None), stops[-1].get('name') or p.get('headsign') or '')
        geometry, done = road_shape(raw, stops, mapping.mode_of(route.get('mode')), deadline, replacement, from_bay=bool(bay),
                                    own_way=mapping.vehicle_of(route) in mapping.OWN_WAY)
        complete = complete and (done or rail)  # a train's track is not waited for (see _build_static)
        distances = stop_distances(geometry, stops)
        patterns.append({
            'id': p['code'], 'directionId': mapping.direction_key(p.get('directionId')),
            'headsign': goes or p.get('headsign') or (stops[-1]['name'] if stops else ''),
            **({'goesTo': goes} if goes else {}),
            'tripCount': len(p.get('tripsForDate') or []),
            'departures': _departures(p.get('tripsForDate') or []),
            # A line run on demand: the day's opening hours instead of departures (empty: closed that day). The cable
            # car has both: its non-stop hours beside its rides on the full hour.
            **({'frequent': sorted({(w['from'], w['to'], w['everySeconds'], w.get('onlyIfSkiClosed', False)): w for w in p['frequent']}.values(), key=lambda w: w['from'])}
               if 'frequent' in p else {}),
            'length': round(cumulative(geometry)[-1], 1) if len(geometry) > 1 else 0.0,
            'geometry': geometry,
            'stops': [{'stopId': s['gtfsId'], 'name': stopfix.renamed(s['gtfsId'], s.get('name') or s['gtfsId']), 'latitude': round(s['lat'], 6),
                       'longitude': round(s['lon'], 6), 'distance': d,
                       **({'approximate': True} if s.get('approximate') else {})} for s, d in zip(stops, distances)],
        })
    # Busiest variants first; rare variants (depot runs, school trips) last.
    patterns.sort(key=lambda p: (-p['tripCount'], p['directionId'], -len(p['stops'])))
    agency = route.get('agency') or {}
    origin, destination = mapping.route_ends(route)
    if rail:  # an international train's line: its real ends abroad (abroad.train_ends)
        comes, goes = abroad.train_ends(mapping.route_name(route), origin, destination)
        # the real ends of a train the feed has short (onward.py)
        comes, goes = comes or route.get('onwardFrom'), goes or route.get('onwardTo')
        origin, destination = comes or origin, goes or destination
    long_name = (f'{origin} – {destination}' if rail and (comes or goes) else route.get('longName')) or ''
    ends = None if rail else mapping.popular_ends(patterns, (origin, destination))
    if ends and not (stopgroups.similar(ends[0], origin) and stopgroups.similar(ends[1], destination)):
        origin, destination = ends  # named by where most of its buses go, not by the feed's long name
        long_name = f'{origin} – {destination}'
    line = {
        'id': route['gtfsId'], 'name': mapping.route_name(route) or route['gtfsId'], 'longName': long_name, **mapping.city_of(route),
        'operatorId': agency.get('gtfsId') or f'{route["gtfsId"].split(":")[0]}:unknown', 'operatorName': agency.get('name') or '',
        'mode': mapping.mode_of(route.get('mode')), 'color': f'#{route["color"]}' if route.get('color') else None,
        **mapping.vehicle_field(route), **({'season': route['season']} if route.get('season') else {}),
        'origin': origin, 'destination': destination, 'serviceDate': day.isoformat(), 'patterns': patterns[:12],
        'provisional': not complete,
        # An SŽ replacement bus: the line screen draws it in the replacement orange, not the railway's blue.
        **({'replacement': True} if replacement else {}),
    }
    return line, complete
