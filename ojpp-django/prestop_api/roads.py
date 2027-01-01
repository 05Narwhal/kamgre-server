"""Road geometry where a feed's bus shape is missing or wrong.

Some IJPP patterns come without a GTFS shape, so OTP draws straight lines from stop to
stop; many departures from Ljubljana AP still start at the old bus station although the
stop has moved. Such stop-to-stop segments are routed along roads a bus may use
(Valhalla with `bus` costing, so bus-only streets count) and spliced into the shape.

A segment is re-routed when a stop at either end lies far off the shape, when the shape
runs straight between the stops without a single point in between (how feeds without shapes
look), or when `manage.py road_shapes` found the shape off the road there: sparse shapes
(points hundreds of metres apart) cut corners, so a point half-way between two distant shape
points is located on the road network once, offline, and the result kept in
`data/shape_checks.json`. Routed legs are stored in the database, so each is requested once;
a background worker fetches them and callers wait only up to a deadline.
"""
import csv
import functools
import json
import logging
import math
import os
import queue
import re
import threading
import time
from pathlib import Path
from typing import Iterable, Optional

from django.conf import settings
from django.db import close_old_connections

from . import geometry, mapping
from .upstream import session

logger = logging.getLogger(__name__)

OFF_SHAPE = 100       # m: a stop further than this from the shape means the shape is wrong there
STRAIGHT = 150        # m: longer stop-to-stop runs without shape points are feed straight lines
SPARSE = 150          # m: shape points further apart than this may cut a corner (checked by road_shapes)
OFF_ROAD = 25         # m: a checked point further than this from a bus road means the shape is wrong there
CHECKS = Path(__file__).resolve().parent / 'data' / 'shape_checks.json'
ACCEPTED = Path(__file__).resolve().parent / 'data' / 'accepted_detours.csv'
END_SLACK = 15        # m: shape points this close to a stop do not count as "in between"
MAX_LOCATIONS = 10    # per Valhalla request (the public server's limit)
REQUEST_GAP = 0.35    # s between requests to the public server
RETRY_AFTER = 600     # s before a failed request is tried again
DETOUR = (4, 1000)    # a routed leg longer than 4x the straight line and 1 km more is a router loop
STATION_OFF_SHAPE = 12  # m: a bus station stop further than this from the shape: the line drives past the station
STATION_DRIVEWAY = 80   # m: at most this far from the street, a trip starting or ending at a bus station reaches its stop
# m: a line that comes back within 30 m of where it was 300 m before drives a loop. IJPP's shapes into Ljubljana AP from the
# west drive past it on Masarykova, turn and come back (378-564 m) before jumping to the stop; a bus does not.
LOOP = (300, 30)
DETOUR_FLAG = (2.5, 500)  # a stop-to-stop stretch longer than 2.5x the straight line and 500 m more is reported
TURN_ROUND = 150          # m: a routed leg looping within this of its ends turned round at a stop
# A bus station's stop ("Maribor AP", "Avtobusna postaja Ljubljana"): buses drive into its yard to stop there.
BUS_STATION = re.compile(r'(^|\W)(ap|avtobusna postaja|avt\.? ?post\.?)(\W|$)')

_gate = threading.Lock()  # one Valhalla request at a time across the router and the matcher


def _gap() -> float:
    """Seconds to pause after a background request (settings.PRESTOP_VALHALLA_GAP; 0 for a local router)."""
    return getattr(settings, 'PRESTOP_VALHALLA_GAP', REQUEST_GAP)


def leg_key(a: dict, b: dict) -> str:
    return f'{a["lat"]:.5f},{a["lon"]:.5f};{b["lat"]:.5f},{b["lon"]:.5f}'


def shapeless(coords: list, stops: list[dict]) -> bool:
    """True when the feed sent no shape (OTP then returns the stops as the line)."""
    return len(coords) < 2 or len(coords) <= len(stops) + 1


_checks: dict = {'stamp': None, 'value': {}}
_checks_lock = threading.Lock()


def checks() -> dict[str, float]:
    """Leg key -> metres the feed's shape is off the road there (`data/shape_checks.json`), re-read when it changes."""
    try:
        stamp = os.stat(CHECKS).st_mtime
    except OSError:
        return {}
    with _checks_lock:
        if _checks['stamp'] != stamp:
            try:
                _checks.update(stamp=stamp, value=json.loads(CHECKS.read_text(encoding='utf-8')))
            except (OSError, ValueError) as e:
                logger.warning('shape_checks.json unreadable: %r', e)
                _checks.update(stamp=stamp, value={})
        return _checks['value']


# Tunnels where the feed has no points: its line crosses the hill as a straight chord, which map matching keeps.
TUNNELS = ((13.685, 45.537, 13.713, 45.545),)  # Markovec, Koper - Izola (west, south, east, north)
CHORD = 400  # m between two points of the line: a chord, not a road drawn point by point


def through_tunnel(coords: list, stops: list[dict]) -> list[bool]:
    """Per segment between stops: whether the line crosses one of TUNNELS on a chord, so the leg is routed."""
    bad = [False] * max(0, len(stops) - 1)
    chords = [(a, b) for a, b in zip(coords, coords[1:]) if geometry.distance(a, b) > CHORD
              and any(w <= (a[0] + b[0]) / 2 <= e and s <= (a[1] + b[1]) / 2 <= n for w, s, e, n in TUNNELS)]
    if not chords:
        return bad
    along = [a for a, _ in geometry.project_stops(coords, stops)]
    for a, b in chords:
        middle = [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2]
        at = geometry.project_stops(coords, [{'lon': middle[0], 'lat': middle[1]}])[0][0]
        for i in range(len(bad)):
            if along[i] <= at <= along[i + 1]:
                bad[i] = True
    return bad


def bad_segments(coords: list, stops: list[dict], checked: Optional[dict] = None) -> list[bool]:
    """For each stop-to-stop segment, whether the shape is unusable there."""
    if len(stops) < 2:
        return []
    if shapeless(coords, stops):
        return [geometry.distance([a['lon'], a['lat']], [b['lon'], b['lat']]) > 30 for a, b in zip(stops, stops[1:])]
    checked = checks() if checked is None else checked
    cum = geometry.cumulative(coords)
    proj = geometry.project_stops(coords, stops)
    out = []
    for i, ((a, off_a), (b, off_b)) in enumerate(zip(proj, proj[1:])):
        inner = sum(1 for d in cum if a + END_SLACK < d < b - END_SLACK)
        off_road = checked.get(leg_key(stops[i], stops[i + 1]), 0) > OFF_ROAD if checked else False
        looped = b - a > LOOP[0] and geometry.loop(geometry.slice_between(coords, cum, a, b), *LOOP) is not None
        out.append(off_a > OFF_SHAPE or off_b > OFF_SHAPE or (inner == 0 and b - a > STRAIGHT) or off_road or looped)
    return out


def detours(coords: list, stops: list[dict]) -> list[dict]:
    """Stop-to-stop stretches of a drawn line that a bus does not drive: much longer than the straight path between
    the stops (DETOUR_FLAG) or looping back on themselves (LOOP). Empty for a sound line."""
    if len(coords) < 2 or len(stops) < 2:
        return []
    cum = geometry.cumulative(coords)
    along = [a for a, _ in geometry.project_stops(coords, stops)]
    out = []
    for i, (a, b) in enumerate(zip(along, along[1:])):
        length = b - a
        straight = geometry.distance([stops[i]['lon'], stops[i]['lat']], [stops[i + 1]['lon'], stops[i + 1]['lat']])
        looped = geometry.loop(geometry.slice_between(coords, cum, a, b), *LOOP) if length > LOOP[0] else None
        if looped or length > max(DETOUR_FLAG[0] * straight, straight + DETOUR_FLAG[1]):
            out.append({'segment': i, 'from': stops[i].get('name'), 'to': stops[i + 1].get('name'), 'length': round(length),
                        'straight': round(straight), 'loop': round(looped[0]) if looped else None})
    return out


def sparse_points(coords: list, cum: list[float], a: float, b: float, most: int = 3) -> list[list]:
    """Points half-way across the (at most `most`) longest gaps over SPARSE metres in the shape between
    distances `a` and `b`: where a sparse shape would cut a corner."""
    marks = [a, *(d for d in cum if a < d < b), b]
    gaps = sorted(((y - x, x) for x, y in zip(marks, marks[1:]) if y - x > SPARSE), reverse=True)[:most]
    return [geometry.point_at(coords, cum, x + length / 2) for length, x in gaps]


def bus_station(stop: dict) -> bool:
    """Whether a stop is a bus station's (a stop of the trip, or an OTP place with `stop.gtfsId`)."""
    from .platforms import station_key
    stop_id = stop.get('gtfsId') or (stop.get('stop') or {}).get('gtfsId')
    return bool(station_key(stop_id)) or bool(BUS_STATION.search(mapping.fold(stop.get('name') or '')))


def into_stations(coords: list, stops: list[dict], bad: list[bool]) -> list[bool]:
    """`bad` with the segments on both sides of a bus station's stop marked when the shape only passes by it on the
    street (feed and map-matched shapes stay on the road beside Ljubljana, Maribor or Nova Gorica AP): routed, the
    line drives into the yard to the stop, and a bus standing there is drawn in the station, not on the road."""
    near = [k for k, s in enumerate(stops) if bus_station(s)]
    if not near or len(coords) < 2:
        return bad
    proj = geometry.project_stops(coords, stops)
    out = list(bad)
    for k in near:
        if proj[k][1] > STATION_OFF_SHAPE:
            for i in (k - 1, k):
                if 0 <= i < len(out):
                    out[i] = True
    return out


def to_station_ends(coords: list, stops: list[dict]) -> list:
    """The line from the street to its first and last stop when that is a bus station whose yard has no road the router
    knows (Maribor, Nova Gorica, Murska Sobota AP lie 18-36 m from the nearest one): a bus waiting to leave or just
    arrived stands at the station, not on the street beside it."""
    if len(coords) < 2 or len(stops) < 2:
        return coords
    out = list(coords)
    first, last = [stops[0]['lon'], stops[0]['lat']], [stops[-1]['lon'], stops[-1]['lat']]
    if bus_station(stops[0]) and STATION_OFF_SHAPE < geometry.distance(out[0], first) <= STATION_DRIVEWAY:
        out.insert(0, first)
    if bus_station(stops[-1]) and STATION_OFF_SHAPE < geometry.distance(out[-1], last) <= STATION_DRIVEWAY:
        out.append(last)
    return out


@functools.lru_cache(maxsize=1)
def accepted_detours() -> frozenset:
    """Leg keys whose long way round was checked by hand and is the road (`data/accepted_detours.csv`)."""
    try:
        with open(ACCEPTED, newline='', encoding='utf-8') as handle:
            return frozenset(row['leg_key'].strip() for row in csv.DictReader(line for line in handle if not line.startswith('#')) if row.get('leg_key'))
    except OSError:
        return frozenset()


def plausible(leg: list, a: dict, b: dict) -> bool:
    """False for a leg that loops far away or turns round, e.g. when the router snaps a stop to the far side of
    a divided road and drives on to turn around. A long way round that both routers give and a person checked
    (accepted_detours) stays: it is the road, however far."""
    crow = geometry.distance([a['lon'], a['lat']], [b['lon'], b['lat']])
    length = geometry.cumulative(leg)[-1]
    if length > max(DETOUR[0] * crow, crow + DETOUR[1]) and leg_key(a, b) not in accepted_detours():
        return False
    # A loop out of its first stop or into its last: the router put the stop on the far side of a divided road and drove
    # on to turn round (1 km at Ljubljana Hajdrihova). Switchbacks on a mountain road loop in between and are fine.
    looped = geometry.loop(leg, *LOOP)
    return not looped or TURN_ROUND < looped[2] and looped[3] < length - TURN_ROUND


def untangle(leg: list) -> list:
    """A routed leg without the loop it drives to turn round at either end: the router put the stop on the far side of
    the road, drove past it and came back (772 m round the block at Celje station). The bus stops where it first passes
    the stop instead. Without this the whole leg was refused, and SŽ's direct Ljubljana - Celje bus, whose only leg is
    that one, was drawn as a 61 km straight line."""
    for _ in range(2):  # one loop at each end
        looped = geometry.loop(leg, *LOOP)
        if not looped:
            break
        cum = geometry.cumulative(leg)
        _, _, start, end = looped
        if end >= cum[-1] - TURN_ROUND:
            part = geometry.slice_between(leg, cum, 0, start)
        elif start <= TURN_ROUND:
            part = geometry.slice_between(leg, cum, end, cum[-1])
        else:
            break  # a loop in between (switchbacks) is the road itself
        if len(part) < 2:
            break
        leg = part
    return leg


def splice(coords: list, stops: list[dict], bad: list[bool], legs: dict[str, list]) -> list:
    """The shape between the first and last stop, with bad segments replaced by routed legs.

    A bad segment without a (plausible) routed leg stays as the feed has it (a straight line
    when there is no shape)."""
    if shapeless(coords, stops):
        coords = [[s['lon'], s['lat']] for s in stops]
    cum = geometry.cumulative(coords)
    along = [a for a, _ in geometry.project_stops(coords, stops)]
    out: list = []
    for i, is_bad in enumerate(bad):
        leg = legs.get(leg_key(stops[i], stops[i + 1])) if is_bad else None
        leg = untangle(leg) if leg and len(leg) > 2 else leg
        if leg and len(leg) > 1 and plausible(leg, stops[i], stops[i + 1]):
            part = leg
        elif is_bad and (along[i] >= along[i + 1] or shapeless(coords, stops)):
            part = [[stops[i]['lon'], stops[i]['lat']], [stops[i + 1]['lon'], stops[i + 1]['lat']]]
        else:
            part = geometry.slice_between(coords, cum, along[i], along[i + 1])
        if out and part and out[-1] == part[0]:
            part = part[1:]
        out.extend(part)
    return out if len(out) > 1 else coords


# ---------------------------------------------------------------- store

class _Legs:
    """Routed legs: memory in front of the `RoadLeg` table. An empty leg means no route."""

    def __init__(self):
        self._memory: dict[str, list] = {}

    def get_many(self, keys: list[str]) -> dict[str, list]:
        found = {k: self._memory[k] for k in keys if k in self._memory}
        missing = [k for k in keys if k not in found]
        if missing:
            try:
                from .models import RoadLeg
                for row in RoadLeg.objects.filter(key__in=missing):
                    self._memory[row.key] = found[row.key] = row.geometry
            except Exception as e:  # the map still works with straight segments
                logger.warning('Road legs unavailable: %r', e)
        return found

    def stored(self, keys: list[str]) -> set:
        """Which of `keys` the table has, without reading their lines."""
        from .models import RoadLeg
        return set(RoadLeg.objects.filter(key__in=keys).values_list('key', flat=True))

    def put_many(self, legs: dict[str, list], keep: bool = True):
        """`keep` False: to the table only, for a pass over thousands of long lines."""
        if keep:
            self._memory.update(legs)
        try:
            from .models import RoadLeg
            RoadLeg.objects.bulk_create([RoadLeg(key=k, geometry=v) for k, v in legs.items()], ignore_conflicts=True)
        except Exception as e:
            logger.warning('Could not store road legs: %r', e)


legs = _Legs()


# ---------------------------------------------------------------- routing

def route_window(stops: list[dict]) -> Optional[list[list]]:
    """One Valhalla request through up to MAX_LOCATIONS stops: a leg per consecutive pair,
    None when there is no road route (a leg may then be empty), raises on transport errors."""
    body = {'locations': [{'lat': s['lat'], 'lon': s['lon'], 'type': 'break'} for s in stops],
            'costing': 'bus', 'directions_type': 'none'}
    resp = session().post(settings.PRESTOP_VALHALLA_URL, json=body, timeout=(5, 20))
    if resp.status_code == 400:  # no route between these points
        logger.info('No road route: %s', resp.text[:200])
        return None
    resp.raise_for_status()
    trip = resp.json()['trip']
    return [mapping.decode_polyline(leg['shape'], precision=6) for leg in trip['legs']]


class _Worker:
    def __init__(self):
        self._queue: 'queue.Queue[tuple[list[dict], threading.Event]]' = queue.Queue()
        self._pending: dict[str, threading.Event] = {}
        self._failed: dict[str, float] = {}
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None

    def request(self, stops: list[dict], missing: set[str]) -> list[threading.Event]:
        """Queue windows covering the missing legs of a run of stops; events fire when done."""
        events = []
        now = time.time()
        with self._lock:
            for start in range(0, len(stops) - 1, MAX_LOCATIONS - 1):
                window = stops[start:start + MAX_LOCATIONS]
                keys = {leg_key(a, b) for a, b in zip(window, window[1:])} & missing
                keys = {k for k in keys if now - self._failed.get(k, 0) > RETRY_AFTER}
                if not keys:
                    continue
                pending = {self._pending[k] for k in keys if k in self._pending}
                if len(pending) and all(k in self._pending for k in keys):
                    events.extend(pending)
                    continue
                event = threading.Event()
                for k in keys:
                    self._pending[k] = event
                self._queue.put((window, event))
                events.append(event)
            if events and (not self._thread or not self._thread.is_alive()):
                self._thread = threading.Thread(target=self._run, name='prestop-roads', daemon=True)
                self._thread.start()
        return events

    def _run(self):
        while True:
            try:
                window, event = self._queue.get(timeout=60)
            except queue.Empty:
                return
            keys = [leg_key(a, b) for a, b in zip(window, window[1:])]
            try:
                with _gate:
                    routed = route_window(window)
                found = {k: (routed[i] if routed and i < len(routed) else []) for i, k in enumerate(keys)}
                legs.put_many(found)
            except Exception as e:
                logger.warning('Road routing failed: %r', e)
                with self._lock:
                    self._failed.update({k: time.time() for k in keys})
            finally:
                with self._lock:
                    for k in keys:
                        if self._pending.get(k) is event:
                            del self._pending[k]
                event.set()
                close_old_connections()
            time.sleep(_gap())


worker = _Worker()


# ---------------------------------------------------------------- map matching

MATCH_PREFIX = 'm2:'     # RoadLeg keys of map-matched shapes
OLD_MATCH_PREFIX = 'm:'  # those matched before a broken match's parts were joined: drawn until the new one is there
MATCH_CHUNK = 6000       # m of feed shape per request when the whole shape doesn't match in one
MATCH_PIECE = 250        # m: a refused piece is halved until about this short; only then does the feed's line stay
MATCH_STEP = 30          # m: a curve of the feed's line is sent with points at most this far apart, which keeps the match in one part
MATCH_CHORD = 400        # m: a longer straight piece of the feed's line is not filled in (points along a chord pull the match into
LONG_STEP = 1500         # side roads); only one longer than this is cut, as the matcher breaks at 2 km
MATCH_RADIUS = 60        # m: how far from a feed point the matcher looks for its road
MATCH_RUN = 300          # m: where the feed's line is a drawn one, a match this long off it took another road: off
                         # by MATCH_NEAR where the feed is drawn on a road going its way that was not taken,
MATCH_AWAY = 80          # m: else by this (nearer, the feed is only drawn loosely)
ON_ROAD = 15             # m: a feed point this near a road is drawn on it
MATCH_HALVINGS = 20      # requests spent halving one refused piece of MATCH_CHUNK; then it stays as the feed has it.
                         # Each piece has its own: a stretch with no road (abroad) used up the line's, and the rest went unasked
JOIN_ON = 8              # m: a part starting this near the end of the one before: the matcher ran on past and came back
JOIN_BACK = 300          # m of that end looked at
BRIDGE = (3, 100)        # a way routed across a gap between two parts is at most 3 x the gap + 100 m
JUMP = 300               # m: a gap with no such way is drawn straight up to this (refusing the piece instead kept the
                         # feed's line for kilometres: 2.5x the faults of road_check); a wider one is no match
SCRAP = 1000             # m: unless the part beyond a wider one is shorter than this: a scrap (side roads), left out
MATCH_NEAR = 40          # m: a feed point further than this from the matched line means the match took another road
CHORD_SAG = 0.1          # of a straight piece longer than MATCH_CHORD: how much further the road may bend away from it
MATCH_ASTRAY = 150       # m: how far the carriageway a bus drives may lie from a feed's line drawn on the other one
MATCH_FAR = 100          # far feed points a match is still asked about (locate); with more it is refused outright
MATCH_REQUESTS = 600     # of one feed shape, every kind; past it what is still refused stays as the feed has it (stored)
MATCH_SHARE = 0.95       # share of (sampled) feed points that must lie that close
MATCH_LENGTH = (0.9, 1.15)  # matched length / feed length
MATCH_SAMPLE = 50        # m between feed points checked
MATCH_TRACK = (15, 100)  # m: off the feed's line by more than this, for longer than that, a match is asked whether it took a farm track
TRACK_UNDER = 5          # m: the ways this near a matched point are the ones it lies on


def match_key(coords: list, prefix: str = MATCH_PREFIX) -> str:
    """RoadLeg key of a feed shape's map-matched line: a hash of its points (5 decimals)."""
    import hashlib
    text = ';'.join(f'{x:.5f},{y:.5f}' for x, y in coords)
    return prefix + hashlib.sha1(text.encode()).hexdigest()


def _service(action: str) -> str:
    """The local or public Valhalla's address of another action than `route`."""
    return f'{settings.PRESTOP_VALHALLA_URL.rsplit("/", 1)[0]}/{action}'


def _bridge(a: list, b: list) -> Optional[list]:
    """The routed way from `a` to `b` ([lon, lat]), across a gap the matcher left."""
    time.sleep(_gap())
    found = route_window([{'lat': a[1], 'lon': a[0]}, {'lat': b[1], 'lon': b[0]}])
    return found[0] if found else None


def _add(out: list, part: list):
    """`part` added to `out` without its first point twice."""
    out.extend(part[1:] if out and part and out[-1] == part[0] else part)


def _runs_past(line: list, point: list) -> Optional[list]:
    """`line` cut where it passes `point` near its end (within JOIN_ON, in its last JOIN_BACK metres), ending there."""
    cum = geometry.cumulative(line)
    best = None  # (metres off, points kept, the point on the line)
    for i in range(len(line) - 2, -1, -1):
        if cum[-1] - cum[i + 1] > JOIN_BACK:
            break
        (ax, ay), (bx, by), (px, py) = geometry._local([line[i], line[i + 1], point], point[1])
        dx, dy = bx - ax, by - ay
        t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / ((dx * dx + dy * dy) or 1e-9)))
        off = math.hypot(px - ax - t * dx, py - ay - t * dy)
        if off <= JOIN_ON and (best is None or off < best[0] - 0.5):
            on = [line[i][0] + (line[i + 1][0] - line[i][0]) * t, line[i][1] + (line[i + 1][1] - line[i][1]) * t]
            best = (off, i + 1, [round(on[0], 6), round(on[1], 6)])
    return None if best is None else [*line[:best[1]], best[2]]


def joined(parts: list[list], bridge=_bridge, scrap: int = SCRAP) -> Optional[list]:
    """The parts of a match as one line. Valhalla splits a match where it can't get from one feed point to the next:
    mostly the part before runs on a little and the next starts back on it (cut there), else a short gap is left, which
    is routed (`bridge`). A gap with no way across is a straight step up to JUMP; past that the part is left out when
    it is a scrap, else None."""
    out: list = []
    for part in parts:
        if not part:
            continue
        if out:
            cut = _runs_past(out, part[0])
            if cut:
                out = cut
            elif (gap := geometry.distance(out[-1], part[0])) > JOIN_ON:
                way = bridge(out[-1], part[0])
                if way and len(way) > 1 and geometry.cumulative(way)[-1] <= BRIDGE[0] * gap + BRIDGE[1]:
                    _add(out, way)
                elif gap > JUMP:
                    if geometry.cumulative(part)[-1] < scrap:
                        continue
                    if geometry.cumulative(out)[-1] < scrap:
                        out = list(part)
                        continue
                    return None
        _add(out, part)
    return out


def sent(coords: list) -> list:
    """The points of a feed's line as they are sent to be matched (see MATCH_STEP, MATCH_CHORD)."""
    out = list(coords[:1])
    for a, b in zip(coords, coords[1:]):
        d = geometry.distance(a, b)
        _add(out, geometry.densify([a, b], MATCH_STEP if d <= MATCH_CHORD else LONG_STEP))
    return out


def trace(coords: list, bridge=_bridge) -> Optional[list]:
    """Valhalla map matching (`trace_route`, bus costing) of a feed shape onto the road network:
    the matched line, None when Valhalla finds no match; raises on transport errors."""
    body = {'shape': [{'lat': y, 'lon': x} for x, y in sent(coords)], 'costing': 'bus', 'shape_match': 'map_snap',
            'directions_type': 'none', 'trace_options': {'search_radius': MATCH_RADIUS, 'gps_accuracy': 12}}
    resp = session().post(_service('trace_route'), json=body, timeout=(5, 60))
    if resp.status_code == 400:  # nothing to match it to
        logger.info('No map match: %s', resp.text[:200])
        return None
    resp.raise_for_status()
    answer = resp.json()
    parts = []
    # A match that broke comes in parts: the first is `trip`, the rest are `alternates`, in the feed's order.
    for trip in [answer['trip'], *(a['trip'] for a in answer.get('alternates') or [])]:
        line: list = []
        for leg in trip['legs']:
            _add(line, mapping.decode_polyline(leg['shape'], precision=6))
        parts.append(line)
    return joined(parts, bridge)


def on_road(points: list) -> list:
    """Per [lon, lat, heading] point of a feed's line, by the roads within MATCH_NEAR (Valhalla `locate`): 'on' where one
    that takes a bus that way runs within ON_ROAD (the feed is drawn on it), True where one is further, None where they
    all run against the bus (the other carriageway), False where there is none. A point with no heading (None) is one of a
    matched line: 'track' where only a farm track lies under it, else False."""
    out: list = []
    for start in range(0, len(points), MAX_LOCATIONS):
        if start:
            time.sleep(_gap())
        batch = points[start:start + MAX_LOCATIONS]
        body = {'locations': [{'lat': y, 'lon': x, 'radius': MATCH_NEAR} for x, y, _ in batch], 'costing': 'bus', 'verbose': True}
        resp = session().post(_service('locate'), json=body, timeout=(5, 60))
        resp.raise_for_status()
        for (x, y, heading), answer in zip(batch, resp.json()):
            if heading is None:
                under = [(e.get('edge') or {}).get('classification', {}).get('use') for e in answer.get('edges') or []
                         if e.get('correlated_lat') is not None
                         and geometry.distance([x, y], [e['correlated_lon'], e['correlated_lat']]) <= TRACK_UNDER]
                out.append('track' if under and all(use == 'track' for use in under) else False)
                continue
            # A one-way road is listed only as a bus may drive it, a two-way one both ways.
            near = [e for e in answer.get('edges') or [] if e.get('correlated_lat') is not None
                    and geometry.distance([x, y], [e['correlated_lon'], e['correlated_lat']]) <= MATCH_NEAR]
            along = [geometry.distance([x, y], [e['correlated_lon'], e['correlated_lat']]) for e in near
                     if e.get('heading') is None or abs((e['heading'] - heading + 180) % 360 - 180) <= 90]
            out.append(('on' if min(along) <= ON_ROAD else True) if along else None if near else False)
    return out


def _bearing(a: list, b: list) -> float:
    """Degrees clockwise from north, from `a` to `b` ([lon, lat])."""
    return math.degrees(math.atan2((b[0] - a[0]) * math.cos(math.radians(a[1])), b[1] - a[1])) % 360


def _runs(samples: list, longest: float) -> list:
    """The samples (d, point, ..., drawn) of every stretch longer than `longest` m on a drawn part of the feed's line."""
    out, run = [], []
    for sample in [*samples, None]:
        if run and (sample is None or not sample[4] or sample[0] != run[-1][0] + MATCH_SAMPLE):
            if len(run) * MATCH_SAMPLE > longest:
                out += run
            run = []
        if sample is not None and sample[4]:
            run.append(sample)
    return out


def _took_a_track(matched: list, beside: list, near_road) -> bool:
    """Whether the match left the feed's line for a farm track: 20 to 30 m beside the motorway by Šenčur for 1.3 km,
    which no distance tells from a feed drawn loosely. `beside`: (d, feed point, metres along the match, off, drawn)."""
    by, longest = MATCH_TRACK
    asked = _runs([s for s in beside if s[3] > by], longest)
    if not asked:
        return False
    cum = geometry.cumulative(matched)
    found = near_road([[*geometry.point_at(matched, cum, s[2]), None] for s in asked])
    return bool(_runs([s for s, under in zip(asked, found) if under == 'track'], longest))


def _long_run(far: list, counts) -> bool:
    """Whether the far samples of a feed's line hold a stretch longer than MATCH_RUN on a drawn part of it. `counts`
    of a sample: True adds to the stretch, None neither adds nor ends it, False ends it."""
    run, last = 0, None
    for sample in far:
        d, drawn = sample[0], sample[4]
        if last != d - MATCH_SAMPLE or not drawn:
            run = 0
        last = d
        state = counts(sample) if drawn else False
        if state:
            run += MATCH_SAMPLE
            if run > MATCH_RUN:
                return True
        elif state is False:
            run = 0
    return False


def match_ok(feed: list, matched: Optional[list], near_road=None) -> bool:
    """Whether a matched line stays with the feed shape: about as long, and (nearly) every feed
    point close to it. A match that wandered off along another road, or only matched a part, fails:
    so does one off a drawn stretch of the feed's line for MATCH_RUN (a long chord says nothing of the road
    between its ends). `near_road` (on_road) tells the points apart: one with no road near it is the feed's
    own stray, one with only roads against the bus is the feed drawn on the other carriageway."""
    if not matched or len(matched) < 2 or len(feed) < 2:
        return False
    feed_length, matched_length = geometry.cumulative(feed)[-1], geometry.cumulative(matched)[-1]
    if not feed_length or not MATCH_LENGTH[0] <= matched_length / feed_length <= MATCH_LENGTH[1]:
        return False
    cum = geometry.cumulative(feed)
    at = range(0, int(feed_length) + 1, MATCH_SAMPLE)
    samples = [geometry.point_at(feed, cum, d) for d in at]
    placed = geometry.project_stops(matched, [{'lat': y, 'lon': x} for x, y in samples])
    offsets = [off for _, off in placed]
    far: list = []  # (metres along, the point, the feed's heading there, metres off the match, on a drawn stretch)
    beside: list = []  # for _took_a_track
    i = 0
    for d, sample, (along, off) in zip(at, samples, placed):
        while i < len(cum) - 2 and cum[i + 1] < d:
            i += 1
        chord = cum[i + 1] - cum[i]
        drawn = chord <= MATCH_CHORD
        if off > MATCH_TRACK[0]:
            beside.append((d, sample, along, off, drawn))
        if off > MATCH_NEAR + (0 if drawn else CHORD_SAG * chord):
            far.append((d, sample, _bearing(feed[i], feed[i + 1]), off, drawn))
    allowed = (1 - MATCH_SHARE) * len(offsets)
    if len(far) <= allowed and not _long_run(far, lambda sample: True):
        return not (near_road and _took_a_track(matched, beside, near_road))
    if not near_road or len(far) > MATCH_FAR:
        return False
    found = near_road([[*point, heading] for _, point, heading, _, _ in far])
    # Only roads against the bus there: the feed drew it on the other carriageway, and the match is where it drives.
    road_at = {sample[0]: road for sample, road in zip(far, found)}

    def another_road(sample):
        road, off = road_at[sample[0]], sample[3]
        if road == 'on':  # the feed's own road is there (Lesce ŽP), and the match is not on it
            return True
        if road is None:
            return None if off <= MATCH_ASTRAY else True
        return off > MATCH_AWAY  # a feed drawn loosely, unless the match is well away
    counted = sum(bool(road_at[s[0]]) or (road_at[s[0]] is None and s[3] > MATCH_ASTRAY) for s in far)
    return not _long_run(far, another_road) and counted <= allowed and not _took_a_track(matched, beside, near_road)


def _in_pieces(feed: list, request, near_road, line=False):
    """(matched or the feed's own line, whether matched, the feed's) along `feed`: halved where the match is refused, so
    that one bad stretch of the feed leaves only itself unmatched. `line`: `feed`'s match where already asked for."""
    if line is False:
        line = request(feed) if len(feed) >= 2 else None
    if match_ok(feed, line, near_road):
        yield line, True, feed
        return
    cum = geometry.cumulative(feed)
    if len(feed) < 3 or cum[-1] < 2 * MATCH_PIECE:
        yield feed, False, feed
        return
    # Cut at the feed's own point nearest the middle: halfway along a long straight piece is out in the fields.
    mid = min(range(1, len(feed) - 1), key=lambda i: abs(cum[i] - cum[-1] / 2))
    for part in (feed[:mid + 1], feed[mid:]):
        yield from _in_pieces(part, request, near_road)


def match_shape(coords: list, request=None, near_road=None, bridge=None) -> list:
    """A feed shape map-matched onto the roads: in one request when that matches the whole shape,
    else in pieces of about MATCH_CHUNK metres, halved again where refused, keeping the feed's own line for a stretch
    that does not match. Empty when no piece matched (the feed shape is then used as it is)."""
    if request is None:
        request, near_road, bridge = trace, near_road or on_road, bridge or _bridge
    asked = [0]  # every request of this shape
    unbounded, locate, over = request, near_road, bridge

    def spent(cost: int) -> bool:
        asked[0] += cost
        return asked[0] > MATCH_REQUESTS

    if locate:
        def near_road(points):  # past the ceiling every far point counts: the piece is refused
            return [True] * len(points) if spent(-(-len(points) // MAX_LOCATIONS)) else locate(points)
    if over:
        def bridge(a, b):
            return None if spent(1) else over(a, b)

    def limited(most: int):
        mine = []

        def ask(points):
            if len(mine) >= most or spent(1):
                return None
            mine.append(1)
            return unbounded(points)
        return ask
    request = limited(1)
    whole = request(coords)
    if match_ok(coords, whole, near_road):
        return whole
    cum = geometry.cumulative(coords)
    cuts = [0]
    for i, d in enumerate(cum):
        if d - cum[cuts[-1]] >= MATCH_CHUNK and i < len(coords) - 1:
            cuts.append(i)
    cuts.append(len(coords) - 1)
    found: list = []
    for a, b in zip(cuts, cuts[1:]):
        one = len(cuts) == 2  # the whole shape is the one piece, asked for already
        found += _in_pieces(coords[a:b + 1], limited(MATCH_HALVINGS + (not one)), near_road, line=whole if one else False)
    out: list = []
    before = False
    for line, ok, feed in found:
        if ok and before:  # two matched pieces may overlap or leave a gap where they meet
            met = joined([out, line], bridge or (lambda a, b: None), scrap=0)
            if met:
                out, line = met, []
            else:  # no way across: the feed's own line there
                line, ok = feed, False
        _add(out, line)
        before = ok
    return out if any(ok for _, ok, _ in found) else []


class _Matcher:
    """Map-matches feed shapes in the background, one at a time; callers wait on an event."""

    def __init__(self):
        self._queue: 'queue.Queue[tuple[str, list, threading.Event]]' = queue.Queue()
        self._pending: dict[str, threading.Event] = {}
        self._failed: dict[str, float] = {}
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None

    def request(self, key: str, coords: list) -> Optional[threading.Event]:
        with self._lock:
            if key in self._pending:
                return self._pending[key]
            if time.time() - self._failed.get(key, 0) < RETRY_AFTER:
                return None
            event = self._pending[key] = threading.Event()
            self._queue.put((key, coords, event))
            if not self._thread or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name='prestop-match', daemon=True)
                self._thread.start()
            return event

    def _run(self):
        while True:
            try:
                key, coords, event = self._queue.get(timeout=60)
            except queue.Empty:
                return
            try:
                def paced(action):
                    def ask(*args):
                        with _gate:
                            try:
                                return action(*args)
                            finally:
                                time.sleep(_gap())
                    return ask
                legs.put_many({key: match_shape(coords, paced(trace), paced(on_road), paced(_bridge))})
            except Exception as e:
                logger.warning('Map matching failed: %r', e)
                with self._lock:
                    self._failed[key] = time.time()
            finally:
                with self._lock:
                    self._pending.pop(key, None)
                event.set()
                close_old_connections()


matcher = _Matcher()


def matched(coords: list, deadline: Optional[float] = None) -> tuple[Optional[list], bool]:
    """(the feed shape map-matched onto the roads or None, whether it is still being matched). None:
    no match, or not matched yet. A shape with a match stored before this way of matching is drawn
    with that one, and nothing is asked: the shapes pass replaces it (road_shapes), so that a deploy
    sends no burst to the router. A shape with neither starts matching in the background and is
    waited for until `deadline`; one still matching then must not be kept as final."""
    if len(coords) < 2 or not settings.PRESTOP_VALHALLA_URL or not getattr(settings, 'PRESTOP_SHAPE_MATCH', True):
        return None, False
    key = match_key(coords)
    found = legs.get_many([key])
    if found.get(key):
        return found[key], False
    old = match_key(coords, OLD_MATCH_PREFIX)
    if earlier := legs.get_many([old]).get(old):
        return earlier, False
    if key not in found:
        event = matcher.request(key, coords)
        if event is None:  # failed a short while ago: the feed's own line for now
            return None, False
        if not event.wait(max(0.0, (deadline or 0) - time.monotonic())):
            return None, True
        found = legs.get_many([key])
    return found.get(key) or None, False


def repair(coords: list, stops: list[dict], deadline: Optional[float] = None, road_only: bool = False, reroute: Iterable[int] = ()) -> tuple[list, bool]:
    """A bus shape that follows roads between all stops. `stops` are dicts with lat/lon.

    Returns (geometry, complete). Missing legs are fetched in the background; the call
    waits for them until `deadline` (time.monotonic()) and is incomplete if they are late.
    `road_only` ignores the feed's shape: SŽ replacement buses come with the railway's, so every
    leg is routed, and a leg still being routed is a straight line between its stops. Otherwise the
    feed's shape is first map-matched onto the roads (`matched`), in the background like the legs.
    `reroute`: segments routed whatever the shape says (a bus leaving a bay drives out of it)."""
    on_roads, matching = None, False
    if road_only:
        coords = [[s['lon'], s['lat']] for s in stops]
    elif not shapeless(coords, stops):
        # The feed's line snapped onto the streets (sparse feed shapes cut corners through buildings);
        # what is still wrong after that (a stop far off it) is routed below. The offline road checks
        # describe the feed's own line, so they don't apply to a matched one.
        on_roads, matching = matched(coords, deadline)
        coords = on_roads or coords
    if len(stops) < 2:
        return coords, not matching
    out, complete = _repair_legs(coords, stops, deadline, matching, on_roads, reroute)
    return to_station_ends(geometry.cut_stubs(out, stops), stops), complete


def repair_in_bays(coords: list, stops: list[dict], deadline: Optional[float] = None, road_only: bool = False, from_bay: bool = False) -> tuple[list, bool]:
    """`repair` for a bus leaving a bay (platforms.py) or ending in one (its last stop `parked`): it drives out of the
    bay to its second stop and into the bay from the last but one, and the line always reaches the bay itself, also
    where the router stops at the road beside it. (geometry, complete)."""
    parked = len(stops) > 1 and bool(stops[-1].get('parked'))
    raw, complete = repair(coords, stops, deadline, road_only=road_only,
                           reroute=(*((0,) if from_bay else ()), *((len(stops) - 2,) if parked else ())))
    if from_bay and len(raw) > 1 and raw[0] != (first := [stops[0]['lon'], stops[0]['lat']]):
        raw = [first, *raw]
    if parked and len(raw) > 1 and raw[-1] != (last := [stops[-1]['lon'], stops[-1]['lat']]):
        raw = [*raw, last]
    return raw, complete


def _repair_legs(coords: list, stops: list[dict], deadline: Optional[float], matching: bool, on_roads, reroute: Iterable[int]) -> tuple[list, bool]:
    bad = into_stations(coords, stops, bad_segments(coords, stops, {} if on_roads else None))
    bad = [b or t for b, t in zip(bad, through_tunnel(coords, stops))]
    for i in reroute:
        if 0 <= i < len(bad):
            bad[i] = True
    if not any(bad):
        return coords, not matching
    keys = [leg_key(stops[i], stops[i + 1]) for i, is_bad in enumerate(bad) if is_bad]
    found = legs.get_many(keys)
    missing = set(keys) - set(found)
    if missing and settings.PRESTOP_VALHALLA_URL:
        events = []
        i = 0
        while i < len(bad):  # each run of consecutive bad segments is routed in one go
            if not bad[i]:
                i += 1
                continue
            j = i
            while j < len(bad) and bad[j]:
                j += 1
            events += worker.request(stops[i:j + 1], missing)
            i = j
        for event in events:
            if not event.wait(max(0.0, (deadline or 0) - time.monotonic())):
                break
        found = legs.get_many(keys)
        missing = set(keys) - set(found)
    for i in reroute:
        if 0 <= i < len(bad) and around_the_town(found.get(key := leg_key(stops[i], stops[i + 1])), coords, stops, i):
            del found[key]
    return splice(coords, stops, bad, found), (not missing or not settings.PRESTOP_VALHALLA_URL) and not matching


def around_the_town(leg: Optional[list], coords: list, stops: list[dict], i: int) -> bool:
    """A routed leg to or from a bay that goes the long way round where the bus's own line goes straight there: the
    router may not drive a yard's road the way buses do (Kranj: 1.6 km round the town for 420 m), so the line keeps
    the feed's way and runs along the yard to the bay. Same limit as the report (DETOUR_FLAG), and well over the feed."""
    if not leg or len(leg) < 2:
        return False
    length = geometry.cumulative(leg)[-1]
    straight = geometry.distance([stops[i]['lon'], stops[i]['lat']], [stops[i + 1]['lon'], stops[i + 1]['lat']])
    if length <= max(DETOUR_FLAG[0] * straight, straight + DETOUR_FLAG[1]):
        return False
    along = [a for a, _ in geometry.project_stops(coords, stops[i:i + 2])]
    return length > 1.3 * max(along[1] - along[0], straight)
