"""The railway lines in service, for the map: every stretch of track drawn once.

A line counts when the timetable has a train on it on any day of the coming week: the Velenje and Ajdovščina lines have
no train on a Sunday or a holiday, and the Koroška line none on a Saturday, and they are lines all the same. A closure
does not take a line off the map either, while the feed still lists its trains: that is a disruption, not a line gone.
A train that calls in Slovenia is drawn along its whole way, to its last station abroad (KG2, abroad.py): every station
the map shows lies on a line. One that goes abroad counts with a train as far ahead as a station abroad is shown
(abroad.AHEAD_DAYS), so a diversion starting in six weeks leaves no station floating. One that never calls here is not drawn.

All operators share one network for now, so a track two operators use is one line, all drawn in the railway's blue.
Neighbouring countries' services (an S-Bahn, a Maribor - Graz train) will want a line of their own beside it: give each
such service its own `index` in `_load`, and the map a `line-offset` per service.

Lines follow the track (railtrack.py): the feed's shapes are taken as the feed gives them, not thinned as the moving
trains' are (scheduled.shapes keeps 400 points, cutting corners by hundreds of metres on a long international train),
and where a shape still leaves the track, the way along the track replaces it before the merge. A train the feed gives
only its stops for is drawn leg by leg (`merge_unshaped`): as another train's shape over the same two stops runs, else
along the track from station to station.
"""
import logging
import math
from datetime import timedelta

from . import abroad, geometry, mapping, onward, railtrack, scheduled, supplement, sz, trips
from .upstream import Cached, otp

log = logging.getLogger(__name__)

DAYS = 8          # today and the same weekday next week, so a week's every weekday is seen even across a holiday
TOLERANCE = 35.0  # m: closer than this to a line already kept is that line (double track, station tracks)
WANDER = 120.0    # m: a stretch that never gets further than this from the kept lines is the same line, wandering
THINNED_SPACING = 500.0  # m between a pattern's points: a long international train's shape, thinned (geometry.MAX_POINTS)
THINNED_WANDER = 1500.0  # m: such a shape cuts corners by this much, so it only adds what no other train runs
STEP = 25.0       # m between the points compared
JOIN = 600.0      # m: how far a new stretch is drawn on beside a kept line to where it can join it
ON = 1.5          # m: a stretch this close to a kept line runs on it
SLANT = 6.0       # m along for each m across, where a stretch leaves a line it is only beside
REACH = 400.0  # m: a shape ending this close to its terminus is drawn on to the station (the coordinate of the stop)
BESIDE = 60.0  # m: a stop this near the shape's end is beside its track: drawing to its point would step sideways off it
MIN_LENGTH = 1000.0  # m: a shorter stretch with a loose end is a shape's approach to its platform, not a line
_KX = 111_320 * math.cos(math.radians(46.1))



def _cell(x: float, y: float) -> tuple[int, int]:
    return int(x // TOLERANCE), int(y // TOLERANCE)


def _near(index: dict, x: float, y: float, radius: float = TOLERANCE) -> bool:
    cx, cy = _cell(x, y)
    span = math.ceil(radius / TOLERANCE)
    for i in range(cx - span, cx + span + 1):
        for j in range(cy - span, cy + span + 1):
            for px, py, *_ in index.get((i, j), ()):
                if (px - x) ** 2 + (py - y) ** 2 <= radius ** 2:
                    return True
    return False


def _nearest(index: dict, x: float, y: float) -> tuple[float, float, float]:
    """(metres away, x, y) of the closest place on the kept lines near (x, y): on a piece of one, not only at its
    points, which are STEP apart."""
    cx, cy = _cell(x, y)
    best = (math.inf, x, y)
    for i in (cx - 1, cx, cx + 1):
        for j in (cy - 1, cy, cy + 1):
            for px, py, _, (qx, qy) in index.get((i, j), ()):
                dx, dy = qx - px, qy - py
                t = max(0.0, min(1.0, ((x - px) * dx + (y - py) * dy) / ((dx * dx + dy * dy) or 1e-9)))
                d = math.hypot(x - px - t * dx, y - py - t * dy)
                if d < best[0]:
                    best = (d, px + t * dx, py + t * dy)
    return best


def _join(index: dict, local: list, end: int, stop: int, step: int) -> tuple[int, list]:
    """Where a stretch off the kept lines, ending at `end`, is joined to them: (its own point to draw from, what goes
    before it). Looked for from `end` towards `stop`, JOIN at most: where the stretch is on a kept line (the switch it
    left by) it is drawn to there. Where it only comes near one (the other track of a double line, no switch in the
    data), it leaves that line at a slant, SLANT m along for each m across: a step sideways is no railway."""
    tried = []
    for k in range(end, stop, step)[:int(JOIN / STEP)]:
        d, x, y = _nearest(index, *local[k])
        tried.append((d, k, [x / _KX, y / geometry.KY]))
        if d <= ON:
            return k, []
    least = min(t[0] for t in tried)
    d, k, place = next(t for t in tried if t[0] <= least + ON)
    return max(0, min(len(local) - 1, k - step * math.ceil(SLANT * d / STEP))), [place]


def _spacing(shape: list) -> float:
    return geometry.cumulative(shape)[-1] / len(shape)


def merge(shapes: list[list], index: dict | None = None, wander=WANDER, min_length: float = MIN_LENGTH) -> list[list]:
    """Lines covering `shapes` once: each shape adds only what lies off the lines kept so far (`index`, which it adds
    to), joined to them where it leaves and comes back. The most detailed shapes go first, so the lines follow them.
    `wander`: metres, or a function that gives them for one stretch off the lines."""
    index = {} if index is None else index
    out = []
    for shape in sorted(shapes, key=_spacing):
        points = geometry.densify(shape, STEP)
        local = [(p[0] * _KX, p[1] * geometry.KY) for p in points]
        off = [not _near(index, x, y) for x, y in local]
        kept = []
        i = 0
        while i < len(points):
            if not off[i]:
                i += 1
                continue
            j = i
            while j + 1 < len(points) and off[j + 1]:
                j += 1
            joined = i > 0 and j + 1 < len(points)
            run = points[i:j + 1]
            stray = wander(run) if callable(wander) else wander
            away = any(not _near(index, *local[k], stray) for k in range(i, j + 1))
            if away and (joined or geometry.cumulative(run)[-1] >= min_length):
                # Where it leaves or rejoins a kept line, it runs on to that line, so no gap shows at a junction.
                first, last = i, j
                before = after = []
                if i > 0:
                    first, before = _join(index, local, i - 1, kept[-1][1] if kept else -1, -1)
                if j + 1 < len(points):
                    last, after = _join(index, local, j + 1, len(points), 1)
                line = [*before, *points[first:last + 1], *after]
                out.append(geometry.simplify(line, len(line), railtrack.EXACT))
                kept.append((i, j))
            i = j + 1
        # Added once the shape is done, or each point would count as covered by the one before it.
        for a, b in kept:
            for k in range(a, b + 1):
                index.setdefault(_cell(*local[k]), []).append((*local[k], points[k], local[min(k + 1, b)]))
    return out


def _query(day) -> str:
    dates = ' '.join(f'd{n}: tripsForDate(serviceDate: "{day + timedelta(days=n):%Y%m%d}") {{ gtfsId }}' for n in range(DAYS))
    return '{ routes(transportModes: [RAIL]) { gtfsId shortName mode agency { gtfsId } patterns { code stops { gtfsId name } trips { activeDates } %s } } }' % dates


def _gap(a: list, b: list) -> float:
    return math.hypot((a[0] - b[0]) * _KX, (a[1] - b[1]) * geometry.KY)


def _kind(shape: dict, stops: list[dict]) -> str:
    """How far a pattern's shape can be trusted: 'detailed' (also every one already on the track); 'thinned' (a long
    international train's); or 'unshaped', its stops joined by straight lines (LP 4208 through the Bohinj valley has
    no shape in the feed)."""
    if shape.get('matched') or shape['cum'][-1] / len(shape['coords']) <= THINNED_SPACING:
        return 'detailed'
    return 'unshaped' if len(shape['coords']) <= len(stops) else 'thinned'


def _running(routes: list[dict], shapes: dict):
    """(operator, stops, shape) of each train pattern with a shape to place its stops on and a train in the coming week,
    or, going abroad, within abroad.AHEAD_DAYS."""
    today = scheduled.service_day()
    for route in routes:
        if mapping.is_replacement(route):
            continue
        operator = (route.get('agency') or {}).get('gtfsId') or f'{route["gtfsId"].split(":")[0]}:unknown'
        for pattern in route.get('patterns') or []:
            shape = shapes.get(pattern['code'])
            stops = pattern.get('stops') or []
            # Stops that do not match the shape's cannot be placed on it.
            if not shape or len(shape['distances']) != len(stops):
                continue
            # A day wider than the stations' own look ahead (stopservice.py), which is taken at another time: a
            # station that is shown always has its line.
            if any(pattern.get(f'd{n}') for n in range(DAYS)) or (abroad.runs_ahead(pattern, today, abroad.AHEAD_DAYS + 1)
                    and any(abroad.is_abroad_stop(s.get('name'), s.get('gtfsId')) for s in stops)):
                yield operator, stops, shape


def stretches(routes: list[dict], shapes: dict, kind: str = 'detailed') -> dict[str, list[list]]:
    """Operator -> the ways of the patterns of this `kind` that call in Slovenia and have a train in the coming week."""
    seen: dict[str, list[list]] = {}
    for operator, stops, shape in _running(routes, shapes):
        if _kind(shape, stops) != kind:
            continue
        # A stretch beyond the feed's end (onward.py) is the way on of a train that calls here, wholly abroad.
        if len(stops) < 2 or not (shape.get('onward') or abroad.touches_slovenia(stops, lambda s: s.get('name'), lambda s: s.get('gtfsId'))):
            continue
        if kind == 'unshaped':  # its stops themselves, by name and place
            places = [geometry.point_at(shape['coords'], shape['cum'], d) for d in shape['distances']]
            coords = [{'name': s.get('name') or '', 'lon': p[0], 'lat': p[1]} for s, p in zip(stops, places)]
        else:
            coords = geometry.slice_between(shape['coords'], shape['cum'], shape['distances'][0], shape['distances'][-1])
            first, last = shape.get('ends') or (None, None)
            if first and BESIDE < _gap(coords[0], first) <= REACH:  # a shape that ends short of its terminus: the line reaches the station
                coords = [first, *coords]
            if last and BESIDE < _gap(coords[-1], last) <= REACH:
                coords = [*coords, last]
        if len(coords) > 1:
            seen.setdefault(operator, []).append(coords)
    return seen


def merge_unshaped(parts: list[list[dict]], index: dict, way=lambda a, b: None) -> list[list]:
    """The legs of the trains with stops only. A leg with a `way` (another train's shape, or along the track) is merged
    like any line. One with none is stops joined by a straight line, which can cut across a mountain, so it is drawn
    only to reach a stop no line reaches."""
    out = []
    for part in parts:
        for a, b in zip(part, part[1:]):
            line = way(a, b)
            if line:
                out += merge([line], index)
                continue
            leg = [[a['lon'], a['lat']], [b['lon'], b['lat']]]
            if not all(_near(index, c[0] * _KX, c[1] * geometry.KY, WANDER) for c in leg):
                out += merge([leg], index)
    return out


def _on_track(entry: dict, raw: list, stops: list[dict], shapes: dict) -> dict:
    """`entry` with the pattern's way on the track, as its trip and line draw it, where the shapes pass has stored it;
    `feed` keeps what it was made from."""
    found, _ = trips.rail_shape(raw, stops, shapes=shapes) if len(stops) >= 2 else (None, False)
    if not found:
        return entry
    found, cum = railtrack.shared(found)
    return {**entry, 'coords': found, 'cum': cum, 'distances': geometry.stop_distances(found, stops), 'feed': entry, 'matched': True}


def _load_shapes() -> dict[str, dict]:
    """pattern code -> the pattern's way on the track, else the feed's shape (Douglas-Peucker at 3 m), its lengths and
    the stops' distances along it."""
    complete = railtrack.passed()
    out, made = {}, []  # made: (code, the shape as it came, its stops), put on the track once all of them are read
    for route in otp().query(scheduled.SHAPES_Q, timeout=(5, 90))['routes']:
        for p in route.get('patterns') or []:
            stops = p.get('stops') or []
            points = (p.get('patternGeometry') or {}).get('points') or ''
            coords = trips.mended(mapping.decode_polyline(points), stops)
            if len(coords) < 2:
                coords = [[s['lon'], s['lat']] for s in stops]
            if len(coords) < 2:
                continue
            coords, cum = railtrack.shared(geometry.simplify(coords, geometry.SHAPE_POINTS))
            out[p['code']] = {'coords': coords, 'cum': cum, 'distances': geometry.stop_distances(coords, stops),
                              'ends': [[stops[0]['lon'], stops[0]['lat']], [stops[-1]['lon'], stops[-1]['lat']]] if stops else None,
                              'stops': [sz.station_key(s.get('name') or '') for s in stops]}
            made.append((p['code'], points, stops))  # encoded: every pattern's points at once would not fit
    for code, shape in onward.shapes().items():
        stops = shape['stops']
        out[code] = {**shape, 'ends': [[stops[0]['lon'], stops[0]['lat']], [stops[-1]['lon'], stops[-1]['lat']]],
                     'stops': [sz.station_key(s['name']) for s in stops], 'onward': True}
        made.append((code, shape['coords'], stops))
    for line in supplement.rail_lines():  # whole trains the feed lacks (data/gtfs/IJPP)
        for p in line['patterns']:
            stops = p['stops']
            shape = onward.along_rails(stops)
            out[p['code']] = {**shape, 'ends': [[stops[0]['lon'], stops[0]['lat']], [stops[-1]['lon'], stops[-1]['lat']]],
                              'stops': [sz.station_key(s['name']) for s in stops]}
            made.append((p['code'], shape['coords'], stops))
    # A pattern with no shape borrows from the others: all of them, as they came, so its line is the same whenever asked.
    for code, raw, stops in made:
        out[code] = _on_track(out[code], mapping.decode_polyline(raw) if isinstance(raw, str) else raw, stops, out)
    trips.forget_mended()
    railtrack.pace(feed_shapes, 6 * 3600, complete)
    if complete:
        _complete[:] = [out]
    return out


_complete: list = []  # feed_shapes' value that was read after the shapes pass had been through
feed_shapes = Cached(_load_shapes, ttl=6 * 3600, max_stale=48 * 3600, revalidate=6 * 3600)
_legs: dict = {'shapes': None, 'index': {}}
SPARSE = 2     # points per stop: at most this many is no real shape, only its stops joined (a real one has hundreds a leg)
LEG_GAP = 4    # stops apart a leg is looked for in another train's shape


def _leg_index(shapes: dict) -> dict:
    """(station, a later station) -> (a pattern with a real shape between them, their indices there, reversed), for
    `shape_from_others`: this direction before the other, and neighbouring stops before ones a few apart (a train
    that skips a station another calls at). By the station's name: the feed has Solkan under two stop ids."""
    if _legs['shapes'] is not shapes:
        index: dict = {}
        # Borrowed as the feed has them, not as the track has them: what is made from them must not depend on whether the
        # shapes pass has been there (railtrack.matched keys on it).
        fed = [s.get('feed', s) for s in shapes.values()]
        real = [s for s in fed if s.get('stops') and all(s['stops']) and len(s['coords']) > SPARSE * len(s['stops'])]
        for turned in (False, True):
            for gap in range(1, LEG_GAP + 1):
                for shape in real:
                    names = shape['stops']
                    for k in range(len(names) - gap):
                        index.setdefault((names[k + gap], names[k]) if turned else (names[k], names[k + gap]), (shape, k, k + gap, turned))
        _legs.update(shapes=shapes, index=index)
    return _legs['index']


def shape_from_others(stops: list[dict], way=None, shapes: dict | None = None) -> list | None:
    """The shape of a pattern the feed gives only its stops for (some runs of LP 4208 and 4292, whose sibling runs have a
    shape), leg by leg from any train with a real shape over the same two stops, either way, else from `way(a, b)` (two
    [lon, lat]: along the track, or None). Stops stay joined straight where neither has one; None when no leg has a
    shape, or the shapes are not read yet and there is no `way`. `shapes`: feed_shapes' while they are being loaded. The sibling goes first: the track file has gaps (the
    Bohinj line), where a real shape lies on it yet no way along it is found."""
    if shapes is None and (snap := feed_shapes.peek()):
        shapes = snap.value
    if len(stops) < 2 or not (shapes or way):
        return None
    index = _leg_index(shapes) if shapes else {}
    out: list = []
    found = False
    for a, b in zip(stops, stops[1:]):
        hit = index.get((sz.station_key(a.get('name') or ''), sz.station_key(b.get('name') or '')))
        ends = [[a['lon'], a['lat']], [b['lon'], b['lat']]]
        leg = None
        if hit:
            shape, k, m, turned = hit
            part = geometry.slice_between(shape['coords'], shape['cum'], shape['distances'][k], shape['distances'][m])
            if len(part) >= 2:
                leg = part[::-1] if turned else part
        if leg is None and way:
            leg = way(*ends)
        found = found or leg is not None
        leg = leg or ends
        out += leg[1:] if out and leg[0] == out[-1] else leg  # two ways may meet a station on different tracks
    return out if found else None


_built: dict = {'key': None, 'lines': []}


def _load() -> list[dict]:
    """The coming week's lines. The merge takes seconds, so it runs again only when the stretches have changed."""
    routes = otp().query(_query(scheduled.service_day()), timeout=(5, 90))['routes']
    abroad.check_dates([p for route in routes for p in route.get('patterns') or []])
    routes = [*routes, *onward.rail_routes(routes, scheduled.service_day()), *supplement.rail_lines()]
    shapes = feed_shapes.get().value
    followed: dict = {}
    track: list = []  # loaded for a rebuild only, and let go after it

    def follow(coords: list) -> list:
        # Many patterns share a stretch: each is taken along the track once.
        key = repr(coords)
        if key not in followed:
            followed[key] = loaded().follow(coords)
        return followed[key]

    def loaded():
        track[:] = track or [railtrack.load()]
        return track[0]

    legs: dict = {}

    def way(a: dict, b: dict) -> list | None:
        # A leg with no shape of its own, as `shape_from_others` gives it, along the track.
        key = (a['name'], a['lon'], a['lat'], b['name'], b['lon'], b['lat'])
        if key not in legs:
            line = shape_from_others([a, b], loaded().between)
            legs[key] = line and follow(line)
        return legs[key]

    def wander(run: list) -> float:
        # A stretch of a thinned shape that lies on the track is a line of its own, not a corner cut: the Zimmerberg
        # tunnel runs within 1.5 km of the lake line.
        return WANDER if loaded().lies(run) else THINNED_WANDER

    def along(add):
        return lambda parts, index: add([follow(part) for part in parts], index)

    found = [(stretches(routes, shapes), along(merge)),
             (stretches(routes, shapes, 'thinned'), along(lambda parts, index: merge(parts, index, wander))),
             (stretches(routes, shapes, 'unshaped'), lambda parts, index: merge_unshaped(parts, index, way))]
    key =[{operator: sorted(hash(repr(part)) for part in parts) for operator, parts in group.items()} for group, _ in found]
    if key != _built['key']:
        index: dict = {}  # shared: see the top of this file
        lines: list[dict] = []
        for group, add in found:
            # The operator with the most stretches first: the others add only what it does not run.
            for operator, parts in sorted(group.items(), key=lambda item: (-len(item[1]), item[0])):
                for part in add(parts, index):
                    part = geometry.simplify(part, len(part), railtrack.EXACT)
                    lines.append({'id': f'{operator}#{len(lines)}', 'operatorId': operator, 'geometry': [[round(x, 5), round(y, 5)] for x, y in part]})
        # The track files lack a way there (a new line OpenStreetMap does not have yet, or a train abroad that
        # build-rail-abroad.py has not seen), so it is drawn as the feed has it.
        left = {repr(sorted(s)): s for s in (track[0].left if track else [])}
        if left:
            log.warning('rail lines: %d stretches off the track with no way along it, e.g. %s', len(left), list(left.values())[:3])
        _built.update(key=key, lines=lines)
    # `shapes` may be the old value, still served while a new one is being read.
    railtrack.pace(network, 6 * 3600, bool(_complete) and shapes is _complete[0])
    return _built['lines']


network = Cached(_load, ttl=6 * 3600, max_stale=48 * 3600, revalidate=6 * 3600)
