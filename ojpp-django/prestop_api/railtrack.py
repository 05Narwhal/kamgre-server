"""The railway track the trains run on, for train lines that must follow it: Slovenia's (data/slovenia_rail.json,
scripts/build-slovenia-rail.py) and, of the lines abroad, the ways of the trains that call in Slovenia
(data/rail_abroad.json, scripts/build-rail-abroad.py), both from OpenStreetMap: every track, both of a double line.
Two tracks are joined only where one ends on the other (a switch, as mapped), and a way along them never reverses at
such a joint.

The feed's shapes mostly lie on the track, but not everywhere: north of Maribor most of them still run through the old
Pekel tunnel, abandoned for the new line; near Semič and Pavlovci they cut across where the line was rebuilt; a
pattern with no shape is its stops joined by straight lines. `follow` keeps a shape where it lies on the track and,
where it leaves it, takes the way along the track from where it left to where it comes back. Abroad only a straight
piece of the feed is replaced (a dense shape there may be on a line the file does not hold), and a train with no shape
is taken from station to station (`between`). The track is read from the files only; nothing here asks OpenStreetMap.
"""
import hashlib
import heapq
import json
import logging
import math
import threading
from pathlib import Path

from . import border, geometry

logger = logging.getLogger(__name__)

DATA = Path(__file__).resolve().parent / 'data' / 'slovenia_rail.json'
ABROAD = DATA.with_name('rail_abroad.json')
RULES = 3       # in the stored keys of lines: raise it when they are worked out differently
SCALE = 1_000_000  # the files' coordinates are whole 1 / SCALE degrees
STRAIGHT = 300.0  # m: abroad, a segment this long that leaves the track is a straight piece of the feed
ASIDE = 3000.0    # m: how far either side of a straight piece the shape may be off the track and still be replaced with it
STEP = 25.0     # m between the track's points
TURN = 100.0    # degrees: a way turning more than this from one stretch of track to the next would have to reverse
BESIDE = STEP   # m: a way may set off from a track point this much further off than the nearest (the other track)
OFF = 35.0      # m: a shape further than this from any track has left it
CLOSE = 12.0    # m: a shape this close to the track is back on it
END = 150.0     # m: a shape starting or ending this close to the track (a station beside it) starts or ends on it
DETOUR = 2.5    # the way along the track may be this many times as long as the stretch it replaces ...
SLACK = 1000.0  # ... plus this; a longer way is another line, so the stretch stays as it is
STRAY = 50.0    # m: a line further than this from the track does not follow it (the check, `strays`)
REACH = 2000.0  # m: `strays` reports how far a stretch strays up to this
CHORD = 1000.0  # m: a straight segment this long is a chord unless the track runs straight there too
CELL = 50.0
AROUND = ((0, 0), (-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (-1, 1), (1, -1), (1, 1))  # the nearest cells first
_KX = 111_320 * math.cos(math.radians(46.1))


def _xy(p) -> tuple[float, float]:
    return p[0] * _KX, p[1] * geometry.KY


class Track:
    def __init__(self, tracks: list[list]):
        self.points: list[list] = []
        self.xy: list[tuple[float, float]] = []
        self.links: list[list[tuple[int, float]]] = []
        self.left: list[list] = []  # stretches `follow` found off the track but had no way along it for: [from, to]
        self.grid: dict[tuple[int, int], list[int]] = {}
        joints: dict[tuple[int, int], int] = {}  # where tracks end -> the one point they share there
        for coords in tracks:
            dense = geometry.densify(coords, STEP)
            previous = -1
            for k, p in enumerate(dense):
                end = k in (0, len(dense) - 1)
                at = (round(p[0] * SCALE), round(p[1] * SCALE)) if end else None
                i = joints.get(at) if end else None
                if i is None:
                    i = len(self.points)
                    self.points.append(p)
                    self.xy.append(_xy(p))
                    self.links.append([])
                    self.grid.setdefault(self._cell(*self.xy[i]), []).append(i)
                    if end:
                        joints[at] = i
                if previous >= 0 and previous != i and all(j != previous for j, _ in self.links[i]):
                    self._join(previous, i)
                previous = i

    @staticmethod
    def _cell(x: float, y: float) -> tuple[int, int]:
        return int(x // CELL), int(y // CELL)

    def _join(self, i: int, j: int) -> None:
        d = math.dist(self.xy[i], self.xy[j])
        self.links[i].append((j, d))
        self.links[j].append((i, d))

    def _around(self, x: float, y: float, radius: float):
        cx, cy = self._cell(x, y)
        span = math.ceil(radius / CELL)
        for a in range(cx - span, cx + span + 1):
            for b in range(cy - span, cy + span + 1):
                for i in self.grid.get((a, b), ()):
                    if (self.xy[i][0] - x) ** 2 + (self.xy[i][1] - y) ** 2 <= radius * radius:
                        yield i

    def on(self, x: float, y: float) -> bool:
        """Within OFF of the track."""
        # A segment that close has an end within OFF + STEP / 2 of the point, less than a cell: its own and the 8 around.
        cx, cy = self._cell(x, y)
        xy, links, reach = self.xy, self.links, OFF * OFF
        for a, b in AROUND:
            for i in self.grid.get((cx + a, cy + b), ()):
                ax, ay = xy[i]
                px, py = x - ax, y - ay
                if px * px + py * py <= reach:
                    return True
                for j, d in links[i]:
                    dx, dy = xy[j][0] - ax, xy[j][1] - ay
                    s = px * dx + py * dy
                    if 0 < s < d * d and (px * dy - py * dx) ** 2 <= reach * d * d:
                        return True
        return False

    def distance(self, x: float, y: float, radius: float = OFF) -> float:
        """Metres from the nearest track, or `radius` when none is closer."""
        best = radius
        # A segment within `radius` has a point within radius + STEP: each point stands for the segment it starts.
        for i in self._around(x, y, radius + STEP):
            ax, ay = self.xy[i]
            for b, _ in self.links[i]:
                dx, dy = self.xy[b][0] - ax, self.xy[b][1] - ay
                t = max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / ((dx * dx + dy * dy) or 1e-9)))
                best = min(best, math.hypot(x - ax - t * dx, y - ay - t * dy))
        return best

    def _by(self, p: list) -> dict[int, float]:
        """The track points a way at `p` may set off from or arrive at -> what choosing each costs: the nearest within
        END and any barely further off, as the other track of a double line is."""
        q = _xy(p)
        near = [(math.dist(self.xy[i], q), i) for i in self._around(*q, END)]
        least = min(near, default=(0.0, 0))[0]
        return {i: 2 * d for d, i in near if d <= least + BESIDE}

    def _reverses(self, before: int, at: int, after: int) -> bool:
        """Going `before` - `at` - `after` turns more than TURN: at a switch, from one branch straight back into the other."""
        (ax, ay), (bx, by), (cx, cy) = self.xy[before], self.xy[at], self.xy[after]
        ux, uy, vx, vy = bx - ax, by - ay, cx - bx, cy - by
        return ux * vx + uy * vy < math.cos(math.radians(TURN)) * math.hypot(ux, uy) * math.hypot(vx, vy)

    def _search(self, starts: dict, goals: dict, to: tuple, limit: float) -> list[int] | None:
        """A* from any of `starts` to any of `goals` (point -> what choosing it costs) towards `to`, never reversing;
        None when that is longer than `limit` metres. A state is a point and the one the way came from."""
        h = lambda i: math.dist(self.xy[i], to)  # noqa: E731
        best = {(i, -1): cost for i, cost in starts.items()}
        came: dict[tuple[int, int], tuple[int, int]] = {}
        queue = [(cost + h(i), cost, i, -1) for i, cost in starts.items()]
        heapq.heapify(queue)
        found = None  # (cost with the goal's, state)
        while queue:
            guess, cost, i, before = heapq.heappop(queue)
            if found and guess >= found[0]:
                break
            if cost > best.get((i, before), math.inf):
                continue
            if i in goals and (not found or cost + goals[i] < found[0]):
                found = (cost + goals[i], (i, before))
            for j, d in self.links[i]:
                c = cost + d
                if j != before and c < best.get((j, i), math.inf) and c + h(j) <= limit \
                        and (before < 0 or not self._reverses(before, i, j)):
                    best[j, i] = c
                    came[j, i] = (i, before)
                    heapq.heappush(queue, (c + h(j), c, j, i))
        if not found:
            return None
        state = found[1]
        path = [state[0]]
        while state in came:
            state = came[state]
            path.append(state[0])
        return path[::-1]

    def lies(self, coords: list) -> bool:
        """`coords` are on the track all the way."""
        return all(self.on(*_xy(p)) for p in geometry.densify(coords, STEP))

    def between(self, a: list, b: list, length: float | None = None) -> list | None:
        """The way along the track from the station at `a` to the one at `b`; None when either has no track within END
        or the way is longer than DETOUR allows (of `length`, the straight line when not given)."""
        # Any track of the station, the nearer the better: its one nearest point may be a siding's end, or the track
        # the way would have to reverse from.
        starts, goals = ({i: 2 * math.dist(self.xy[i], q) for i in self._around(*q, END)} for q in (_xy(a), _xy(b)))
        if not starts or not goals:
            return None
        path = self._search(starts, goals, _xy(b), DETOUR * (length or geometry.distance(a, b)) + SLACK)
        return None if path is None or len(path) < 2 else [self.points[k] for k in path]

    def _stretch(self, coords: list, i: int, done: int, cross: bool) -> tuple[int, int]:
        """From which point to which the straight piece coords[i]..coords[i+1] is replaced: out to the last point on the
        track before it and the first after it, ASIDE at most each way and not back past `done`. `cross`: over other
        straight pieces too."""
        def further(a: list, b: list, aside: float) -> float | None:
            aside += geometry.distance(a, b)
            return None if aside > ASIDE or not cross and straight_abroad(a, b) else aside

        start, stop, aside = i, i + 1, 0.0
        while start > done and not self.on(*_xy(coords[start])):
            aside = further(coords[start - 1], coords[start], aside)
            if aside is None:
                break
            start -= 1
        aside = 0.0
        while stop + 1 < len(coords) and not self.on(*_xy(coords[stop])):
            aside = further(coords[stop], coords[stop + 1], aside)
            if aside is None:
                break
            stop += 1
        return start, stop

    def _straighten(self, coords: list) -> list:
        """`coords` with each straight piece abroad replaced by the way along the track, where there is one. The shape is
        often beside the track around such a piece, so first with the stretch up to where it is on the track (`_stretch`),
        else the piece alone, else with the straight pieces next to it (a chain of short ones beside the track)."""
        out = [coords[0]]
        changed = False
        i = done = 0  # coords[done:i] are in `out` as they are
        while i + 1 < len(coords):
            a, b = coords[i], coords[i + 1]
            way = None
            if straight_abroad(a, b) and not self.lies([a, b]):
                tried = set()
                for start, stop in (self._stretch(coords, i, done, False), (i, i + 1), self._stretch(coords, i, done, True)):
                    if (start, stop) not in tried:
                        tried.add((start, stop))
                        way = self.between(coords[start], coords[stop], geometry.cumulative(coords[start:stop + 1])[-1])
                    if way:
                        break
                if way is None:
                    self.left.append([a, b])
            if way:
                del out[len(out) - (i - start):]
                out[-1:] = way  # from the track point nearest the start, or that point would stick out of the line
                changed = True
                i = done = stop
            else:
                out.append(b)
                i += 1
        return out if changed else coords

    def follow(self, coords: list) -> list:
        """`coords` where they lie on the track, and the way along it where they leave it."""
        if len(coords) < 2:
            return coords
        given, coords = coords, self._straighten(coords)
        points = geometry.densify(coords, STEP)
        xy = [_xy(p) for p in points]
        # Abroad only _straighten changes a shape. A straight piece between two points in Slovenia is in Slovenia, even
        # where it dips over the border on the way (Vidina - Rogatec, 2 km and 480 m off the track).
        inside = [border.contains(*p) for p in coords]
        home = [inside[0]]
        for a, b, both in zip(coords, coords[1:], map(min, inside, inside[1:])):
            home += [both or border.contains(*p) for p in geometry.densify([a, b], STEP)[1:]]
        off = [h and not self.on(*q) for h, q in zip(home, xy)]
        if not any(off):
            return coords if coords is given else geometry.simplify(coords, geometry.SHAPE_POINTS)
        out: list = []
        i, n = 0, len(points)
        kept = 0  # out ends with points[kept:i] as they are; before them it may end with a way along the track
        while i < n:
            if not off[i]:
                out.append(points[i])
                i += 1
                continue
            j = i
            while j + 1 < n and off[j + 1]:
                j += 1
            # A shape drifts off gradually: the way replaces it from where it is beside the track again (CLOSE), not
            # from where it is just within OFF, or the line jogs sideways onto the track.
            while i - 1 > kept and home[i - 1] and self.distance(*xy[i - 1]) > CLOSE:
                i -= 1
                out.pop()
            while j + 1 < n and (off[j + 1] or home[j + 1] and self.distance(*xy[j + 1]) > CLOSE):
                j += 1
            way = self._way(points, xy, i, j)
            if way is None:
                out += points[i:j + 1]
                self.left.append([points[i], points[j]])
                i = kept = j + 1
                continue
            # The way starts at the track point nearest the point before the run and ends at the one nearest the point
            # after it: those two give way to it, or the line would step back to them.
            if i > kept:
                out.pop()
            out += way
            i = kept = j + 2
        return geometry.simplify(out, geometry.SHAPE_POINTS)

    def strays(self, coords: list, limit: float = STRAY) -> list[dict]:
        """The stretches of `coords` further than `limit` from the track, with their length and worst distance: the
        check that a line follows the track."""
        points = geometry.densify(coords, STEP)
        far = [0.0 if self.on(*_xy(p)) else self.distance(*_xy(p), limit + 1) for p in points]
        out, i = [], 0
        while i < len(points):
            if far[i] <= limit:
                i += 1
                continue
            j = i
            while j + 1 < len(points) and far[j + 1] > limit:
                j += 1
            out.append({'from': points[i], 'to': points[j], 'length': geometry.cumulative(points[i:j + 1])[-1],
                        'worst': max(self.distance(*_xy(p), REACH) for p in points[i:j + 1])})
            i = j + 1
        return out

    def chords(self, coords: list, length: float = CHORD, limit: float = STRAY) -> list[list]:
        """The segments of `coords` longer than `length` that leave the track by more than `limit` on the way: a
        straight line from station to station where the track curves. A long straight on straight track is not one."""
        return [[a, b] for a, b in zip(coords, coords[1:]) if geometry.distance(a, b) > length and self.strays([a, b], limit)]

    def _way(self, points: list, xy: list, i: int, j: int) -> list | None:
        """The way along the track in place of the off-track run i..j, between the points on the track either side of
        it; at a loose end, from the track point nearest that end if it lies within END of the track. None when there is
        no such way."""
        n = len(points)
        start = i - 1 if i > 0 else (i if self.distance(*xy[i], END) < END else None)
        stop = j + 1 if j + 1 < n else (j if self.distance(*xy[j], END) < END else None)
        if start is None or stop is None:
            return None
        starts, goals = self._by(points[start]), self._by(points[stop])
        if not starts or not goals:
            return None
        path = self._search(starts, goals, xy[stop], DETOUR * geometry.cumulative(points[start:stop + 1])[-1] + SLACK)
        return None if path is None else [self.points[k] for k in path]


def _decode(flat: list[int]) -> list[list[float]]:
    x, y = flat[0], flat[1]
    out = [[x / SCALE, y / SCALE]]
    for k in range(2, len(flat), 2):
        x, y = x + flat[k], y + flat[k + 1]
        out.append([x / SCALE, y / SCALE])
    return out


def straight_abroad(a: list, b: list) -> bool:
    return geometry.distance(a, b) > STRAIGHT and not (border.contains(*a) and border.contains(*b))


def load(abroad: bool = True) -> Track:
    """The track from the files: seconds and some 180 MB with the lines abroad (50 MB without), so a caller keeps it
    only while it needs it."""
    files = (DATA, ABROAD) if abroad else (DATA,)
    return Track([_decode(t) for path in files for t in json.loads(path.read_text(encoding='utf-8'))['tracks']])


KEEP = 120.0  # s the track stays loaded after its last use by `along`: only while new shapes are being worked out
STORE_PREFIX = 't:'  # RoadLeg keys of shapes along the track
_held: dict = {'track': None, 'abroad': False, 'timer': None}
_holding = threading.Lock()
_version: dict = {'value': None, 'abroad': None}


def _let_go() -> None:
    with _holding:
        _held.update(track=None, abroad=False, timer=None)


def _track_version(abroad: bool = False) -> str:
    """Changes with the track file and RULES, so a new track or a new way of working lines out means new shapes, and the old
    rows are simply no longer asked for. `abroad`: of a line that needs the lines abroad too, their file with it."""
    if _version['value'] is None:
        _version['value'] = hashlib.sha1(DATA.read_bytes() + str(RULES).encode()).hexdigest()
    if not abroad:
        return _version['value']
    if _version['abroad'] is None:
        _version['abroad'] = hashlib.sha1(ABROAD.read_bytes()).hexdigest()
    return _version['value'] + _version['abroad']


def _key(coords: list, version: str) -> str:
    text = ';'.join(f'{x:.5f},{y:.5f}' for x, y in coords)
    return STORE_PREFIX + hashlib.sha1(f'{version}|{text}'.encode()).hexdigest()


def _goes_abroad(coords: list) -> bool:
    return not all(border.contains(*p) for p in coords)


def store_key(coords: list) -> str:
    """RoadLeg key of a shape along this track: a hash of the track file and the shape's points (5 decimals)."""
    return _key(coords, _track_version(_goes_abroad(coords)))


def _stored(key: str) -> list | None:
    try:
        from .models import RoadLeg
        row = RoadLeg.objects.filter(key=key).first()
        return row.geometry if row and len(row.geometry) >= 2 else None
    except Exception as e:  # worked out again: slower, nothing more
        logger.warning('Rail shapes unavailable: %r', e)
        return None


def _store(key: str, coords: list) -> None:
    try:
        from .models import RoadLeg
        RoadLeg.objects.bulk_create([RoadLeg(key=key, geometry=coords)], ignore_conflicts=True)
    except Exception as e:
        logger.warning('Could not store a rail shape: %r', e)


def _on_track(abroad: bool, work):
    """`work(track)` with the track held only while new shapes are being worked out (see `load`); None when a file
    cannot be read."""
    with _holding:
        track = _held['track']
        if track is None or abroad and not _held['abroad']:
            try:
                track = load(abroad)
            except (OSError, ValueError, KeyError) as e:
                logger.warning('Rail track not read: %r', e)
                return None
            _held.update(track=track, abroad=abroad)
        if _held['timer']:
            _held['timer'].cancel()
        _held['timer'] = threading.Timer(KEEP, _let_go)
        _held['timer'].daemon = True
        _held['timer'].start()
    found = work(track)
    track.left.clear()  # kept for raillines' rebuild; here it would only grow
    return found


def along(coords: list) -> list:
    """`coords` along the track for a train's shape, worked out once and kept in the RoadLeg table: every worker and
    restart after that reads it without loading the track. As they are when the track cannot be read: a line drawn off
    the track beats no line."""
    abroad = _goes_abroad(coords)
    try:
        key = _key(coords, _track_version(abroad))
    except OSError as e:
        logger.warning('Rail track not read: %r', e)
        return coords
    found = _stored(key)
    if found is not None:
        return found
    found = _on_track(abroad, lambda track: track.follow(coords))
    if found is None:
        return coords
    _store(key, found)
    return found


def between(a: list, b: list) -> list | None:
    """Track.between, worked out once and kept like `along`; two stations with no way are kept as the two of them."""
    ends = [a, b]
    try:
        key = _key(ends, f'between|{_track_version(True)}')
    except OSError as e:
        logger.warning('Rail track not read: %r', e)
        return None
    found = _stored(key)
    if found is None:
        found = _on_track(True, lambda track: track.between(a, b) or ends)
        if found is None:
            return None
        found = geometry.simplify(found, geometry.SHAPE_POINTS)
        _store(key, found)
    # Rounded, as the key is: the two may have been stored for a point a few centimetres away.
    rounded = lambda line: [[round(v, 5) for v in p] for p in line]  # noqa: E731
    return None if rounded(found) == rounded(ends) else found
