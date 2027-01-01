"""Whether a bus's drawn line could be a bus's way: on a road it may drive, on its own side of a divided road, with no
sharp turn back away from a stop. Run over every bus line of the coming week by `manage.py road_check`, and over a few
stretches by the tests. The roads are OpenStreetMap's (scripts/build-bus-roads.py), not the router's answer."""
import math
import struct
from array import array
from typing import Iterable

from . import geometry, roads as shapes

RECORD = struct.Struct('<4iBI')  # as scripts/build-bus-roads.py writes it: lat, lon, lat, lon (1e-7°), flags, way id
ONE_WAY, TRACK, MOTORWAY, ROUNDABOUT = 1, 2, 4, 8

STEP = 5.0          # m between the points of the line looked at
OFF = 3.0           # m: further than this from any road is off it
FED = 10.0          # m: a farm track counts where the feed's own line runs this near (village roads mapped as tracks)
FAR = 60.0          # m: how far a road is looked for; further away the fault says this much
ALIGNED = 0.8       # |cosine| from which a road runs the line's way rather than across it
WRONG = 40.0        # m against a one-way road, in one stretch, before it is a fault
TURN = 150.0        # degrees over REACH before and after a point: out and straight back
REACH = 15.0        # m
AT_STOP = 60.0      # m: a bus may turn back this close to a stop
YARD = 80.0         # m from a bus station's stop: its yard, where OpenStreetMap often has no road
ENDS = 100.0        # m from either end: backing out of a bay or into it
OWN_TURN = 150.0    # m: a turn back this close to one of the feed's own is marked as the feed's (a terminus with no stop)

CELL_LAT, CELL_LON = 5000, 7000          # 1e-7°: some 55 m either way at 46°
M_LAT = 110_574 / 1e7
M_LON = 111_320 * math.cos(math.radians(46.1)) / 1e7


def _key(y: int, x: int) -> int:
    return y * 1_000_000 + x


def _cells(line: list) -> Iterable[int]:
    """The cells a [lon, lat] line passes, each with its neighbours: where a road could matter to it."""
    for lon, lat in geometry.densify(line, 40.0):
        y, x = int(lat * 1e7) // CELL_LAT, int(lon * 1e7) // CELL_LON
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                yield _key(y + dy, x + dx)


class Roads:
    """The pieces of road near a set of lines, found by cell."""

    def __init__(self, pieces: Iterable[tuple[int, int, int, int, int, int]], lines: Iterable[list] | None = None):
        wanted = None if lines is None else {k for line in lines for k in _cells(line)}
        self.ends = array('i')      # four per piece
        self.flags = array('B')
        self.ways = array('I')
        self.cells: dict[int, list[int]] = {}
        for ay, ax, by, bx, flags, way in pieces:
            y0, y1 = (ay, by) if ay < by else (by, ay)
            x0, x1 = (ax, bx) if ax < bx else (bx, ax)
            keys = [_key(y, x) for y in range(y0 // CELL_LAT, y1 // CELL_LAT + 1) for x in range(x0 // CELL_LON, x1 // CELL_LON + 1)]
            if wanted is not None and wanted.isdisjoint(keys):
                continue
            n = len(self.flags)
            self.ends.extend((ay, ax, by, bx))
            self.flags.append(flags)
            self.ways.append(way)
            for k in keys:
                self.cells.setdefault(k, []).append(n)
        self._seen: dict[tuple, list] = {}  # (piece of a line) -> its samples: lines share most of their roads

    @classmethod
    def load(cls, path, lines: Iterable[list] | None = None) -> 'Roads':
        def pieces():
            with open(path, 'rb') as f:
                while chunk := f.read(RECORD.size * 65536):
                    yield from RECORD.iter_unpack(chunk)
        return cls(pieces(), lines)

    @classmethod
    def of(cls, ways: Iterable[tuple[list, int]]) -> 'Roads':
        """From ([lon, lat] line, flags) ways, for tests."""
        return cls((round(a[1] * 1e7), round(a[0] * 1e7), round(b[1] * 1e7), round(b[0] * 1e7), flags, n)
                   for n, (way, flags) in enumerate(ways) for a, b in zip(way, way[1:]))

    def at(self, lon: float, lat: float, vx: float, vy: float) -> tuple[float, bool, int, float]:
        """(metres to the nearest road up to FAR, whether the only roads within OFF that run the line's way (vx east,
        vy north) are one-way against it, the nearest road's way id, metres to the nearest farm track up to FAR)."""
        y, x = lat * 1e7, lon * 1e7
        cy, cx = int(y) // CELL_LAT, int(x) // CELL_LON
        best, way, track = FAR, 0, FAR
        along = against = False
        norm = math.hypot(vx, vy) or 1.0
        ends = self.ends
        for reach in (1, 2):  # the neighbours; the next ring only when nothing is near
            for dy in range(-reach, reach + 1):
                for dx in range(-reach, reach + 1):
                    if reach == 2 and max(abs(dy), abs(dx)) < 2:
                        continue
                    for n in self.cells.get(_key(cy + dy, cx + dx), ()):
                        ay, ax, by, bx = ends[4 * n:4 * n + 4]
                        px, py = (x - ax) * M_LON, (y - ay) * M_LAT
                        ux, uy = (bx - ax) * M_LON, (by - ay) * M_LAT
                        length2 = ux * ux + uy * uy
                        t = 0.0 if not length2 else max(0.0, min(1.0, (px * ux + py * uy) / length2))
                        d = math.hypot(px - t * ux, py - t * uy)
                        if self.flags[n] & TRACK:
                            track = min(track, d)
                            continue
                        if d < best:
                            best, way = d, self.ways[n]
                        if d <= OFF and length2:
                            cos = (ux * vx + uy * vy) / (math.sqrt(length2) * norm)
                            if abs(cos) >= ALIGNED:
                                if cos > 0 or not self.flags[n] & ONE_WAY:
                                    along = True
                                else:
                                    against = True
            if best < FAR:
                break
        return best, against and not along, way, track

    def roundabout(self, lon: float, lat: float, radius: float = 20.0) -> bool:
        y, x = lat * 1e7, lon * 1e7
        cy, cx = int(y) // CELL_LAT, int(x) // CELL_LON
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                for n in self.cells.get(_key(cy + dy, cx + dx), ()):
                    if self.flags[n] & ROUNDABOUT:
                        ay, ax = self.ends[4 * n], self.ends[4 * n + 1]
                        if math.hypot((x - ax) * M_LON, (y - ay) * M_LAT) <= radius:
                            return True
        return False

    def samples(self, a: list, b: list) -> list[tuple[float, float, bool, int, float]]:
        """(share of the way from a to b, metres off, wrong way, way id, metres to a track) every STEP along a piece."""
        key = (a[0], a[1], b[0], b[1])
        found = self._seen.get(key)
        if found is None:
            vx, vy = (b[0] - a[0]) * M_LON, (b[1] - a[1]) * M_LAT
            n = max(1, math.ceil(geometry.distance(a, b) / STEP))
            found = self._seen[key] = [
                (k / n, *self.at(a[0] + (b[0] - a[0]) * k / n, a[1] + (b[1] - a[1]) * k / n, vx, vy)) for k in range(n)]
        return found


def check(roads: Roads, line: list, stops: list | tuple = (), inside=None, feed: list | None = None) -> list[dict]:
    """Faults of the [lon, lat] `line` a bus is drawn along: {'kind': 'off' | 'wrong' | 'back', 'at': [lon, lat],
    'value': metres off, metres driven against a one-way road, or degrees; 'length': metres it goes on for; 'way': the
    OpenStreetMap way nearest there}. `inside(lon, lat)`: where the roads are known (others are not looked at). `feed`: the
    line the feed gave: a turn back it makes too is marked 'own' (a terminus, or the feed's mistake)."""
    faults: list[dict] = []
    if len(line) < 2:
        return faults
    cum = geometry.cumulative(line)
    off = wrong = None  # [worst value, point, way, start, end] of the stretch going on
    fed = None  # the feed's line, indexed when a track is met
    # Where a line may leave the road: a bus station's yard, and (the stretch that gets there) the way to a stop that
    # itself stands off every road.
    yards, aside = [], []
    for s in stops:
        if s.get('lat') is not None:
            away = roads.at(s['lon'], s['lat'], 1.0, 0.0)[0]
            if shapes.bus_station(s):
                yards.append(([s['lon'], s['lat']], max(YARD, away + STEP)))
            elif away > OFF:
                aside.append(([s['lon'], s['lat']], away + STEP))

    def close(kind: str, run, value: float) -> None:
        if kind == 'off' and aside:
            for centre, reach in aside:  # the stretch reaches the stop, and goes no further off the road than the stop is
                near = geometry.slice_between(line, cum, max(0.0, run[3] - reach), min(cum[-1], run[4] + reach))
                if value <= reach and len(near) > 1 and geometry.project_stops(near, [{'lon': centre[0], 'lat': centre[1]}])[0][1] <= STEP:
                    return
        faults.append({'kind': kind, 'at': [round(v, 5) for v in run[1]], 'value': round(value, 1),
                       'length': round(run[4] - run[3]), 'way': run[2]})

    for i, (a, b) in enumerate(zip(line, line[1:])):
        if a == b:
            continue
        if inside and not (inside(*a) and inside(*b)):
            samples = []
        else:
            samples = roads.samples(a, b)
        if not samples:
            if off:
                close('off', off, off[0])
            if wrong and wrong[4] - wrong[3] >= WRONG:
                close('wrong', wrong, wrong[4] - wrong[3])
            off = wrong = None
        for share, d, against, way, track in samples:
            s = cum[i] + share * (cum[i + 1] - cum[i])
            point = [a[0] + (b[0] - a[0]) * share, a[1] + (b[1] - a[1]) * share]
            if d > OFF and track <= OFF and feed:
                fed = fed or Roads.of([(feed, 0)])
                if fed.at(point[0], point[1], 1.0, 0.0)[0] <= FED:
                    d = track
            if d > OFF and not any(geometry.distance(point, centre) <= reach for centre, reach in yards):
                if off is None:
                    off = [d, point, way, s, s]
                elif d > off[0]:
                    off[:3] = d, point, way
                off[4] = s
            elif off:
                close('off', off, off[0])
                off = None
            if against:
                if wrong is None:
                    wrong = [0.0, point, way, s, s]
                wrong[4] = s
            elif wrong and s - wrong[4] > STEP * 1.5:
                if wrong[4] - wrong[3] >= WRONG:
                    close('wrong', wrong, wrong[4] - wrong[3])
                wrong = None
    if off:
        close('off', off, off[0])
    if wrong and wrong[4] - wrong[3] >= WRONG:
        close('wrong', wrong, wrong[4] - wrong[3])

    calls = [[s['lon'], s['lat']] for s in stops if s.get('lat') is not None]
    own = None
    for degrees, point in turns_back(line, cum):  # the feed's own turns are marked, not left out
        if (inside and not inside(*point)) or any(geometry.distance(point, c) <= AT_STOP for c in calls) or roads.roundabout(*point):
            continue
        if feed and own is None:
            dense = geometry.densify(feed, STEP)
            own = [p for _, p in turns_back(dense, geometry.cumulative(dense))]
        faults.append({'kind': 'back', 'at': [round(v, 5) for v in point], 'value': round(degrees), 'length': 0, 'way': 0,
                       **({'own': True} if any(geometry.distance(point, p) <= OWN_TURN for p in own or ()) else {})})
    return faults


def turns_back(line: list, cum: list[float]) -> list[tuple[float, list]]:
    """(degrees, point) of each place where the line goes out and straight back, away from its two ends."""
    found: list = []
    worst = None  # (degrees, distance along, point) of the turn at this place
    for i in range(1, len(line) - 1):
        d = cum[i]
        if d < ENDS or cum[-1] - d < ENDS:
            continue
        a, b, c = geometry.point_at(line, cum, d - REACH), line[i], geometry.point_at(line, cum, d + REACH)
        if geometry.distance(a, b) <= 5 or geometry.distance(b, c) <= 5:
            continue
        turn = geometry._turn(*geometry._local([a, b, c], b[1]))
        if turn <= TURN:
            continue
        if worst and d - worst[1] > 2 * REACH:
            found.append((worst[0], worst[2]))
            worst = None
        if not worst or turn > worst[0]:
            worst = (turn, d, b)
    if worst:
        found.append((worst[0], worst[2]))
    return found
