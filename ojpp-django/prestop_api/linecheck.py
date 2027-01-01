"""Whether a train's drawn line could be a train's way: on the track, with no turn a train cannot take, changing
track only over a switch, and on the left of a double line. Run over every train of the coming week by
`manage.py rail_check`, and over a few stations by the tests."""
import math

from . import geometry, railtrack

STEP = 5.0        # m between the points of the line looked at
OFF = 3.0         # m: further than this from any track is off it
ON = 1.0          # m: a point this close to a track is on it
TURN = 25.0       # degrees over REACH before and after a point: a curve of some 35 m radius, which no train takes
REACH = 15.0      # m
TURN_BACK = 300.0 # m: a line may turn back this close to a stop (a train reversing there)
SLACK = 15.0      # m: from one track to the next the way along them may be this much longer than the line says
WRONG = 300.0     # m on the other track of a double line, in one stretch, before it is a fault (crossovers are short)


def _segments(track: railtrack.Track, x: float, y: float, radius: float) -> list[tuple[float, int, int, float]]:
    """(metres away, from, to, what going from-to costs per metre) of each track segment within `radius`."""
    out = []
    for i in track._around(x, y, radius + railtrack.STEP):
        ax, ay = track.xy[i]
        for j, _, w in track.links[i]:
            dx, dy = track.xy[j][0] - ax, track.xy[j][1] - ay
            t = max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / ((dx * dx + dy * dy) or 1e-9)))
            d = math.hypot(x - ax - t * dx, y - ay - t * dy)
            if d <= radius:
                out.append((d, i, j, w))
    return out


def _joined(track: railtrack.Track, before: list, now: list, gap: float) -> bool:
    """A train on one of the segments `before` can be on one of `now` after running some `gap` metres."""
    starts = {p: 0.0 for _, i, j, _ in before for p in (i, j)}
    goals = {p: 0.0 for _, i, j, _ in now for p in (i, j)}
    if starts.keys() & goals.keys():
        return True
    to = track.xy[next(iter(goals))]
    # The two segments themselves are up to STEP long each, beside the gap between the points.
    return track._search(starts, goals, to, gap * 1.2 + 2 * railtrack.STEP + SLACK) is not None


def check(track: railtrack.Track, line: list, stops: list | tuple = ()) -> tuple[list[dict], dict]:
    """(faults of the [lon, lat] `line` a train is drawn along, {'length', 'double', 'wrong'} in metres). A fault is
    {'kind': 'off' | 'turn' | 'jump' | 'wrong', 'at': [lon, lat], 'value': metres off, degrees, metres from the last
    point on a track, or metres on the wrong track}."""
    faults: list[dict] = []
    stats = {'length': 0.0, 'double': 0.0, 'wrong': 0.0}
    if len(line) < 2:
        return faults, stats
    points = geometry.densify(line, STEP)
    xy = [railtrack._xy(p) for p in points]
    cum = geometry.cumulative(points)
    stats['length'] = cum[-1]
    calls = [railtrack._xy([s['lon'], s['lat']]) for s in stops if s.get('lat') is not None]

    def fault(kind: str, k: int, value: float) -> None:
        faults.append({'kind': kind, 'at': [round(v, 5) for v in points[k]], 'value': round(value, 1)})

    off = None  # (metres, point) of the worst of the stretch off the track
    last = None  # (point, its segments) last on a track
    wrong = None  # (metres, first point) of the stretch on the other track
    for k, (x, y) in enumerate(xy):
        near = _segments(track, x, y, ON)
        if not near and track.distance(x, y, 1000.0) > OFF:
            d = track.distance(x, y, 1000.0)
            off = (d, k) if off is None or d > off[0] else off
        elif off:
            fault('off', off[1], off[0])
            off = None
        if not near:
            continue
        if last and not _joined(track, last[1], near, cum[k] - cum[last[0]]):
            fault('jump', k, cum[k] - cum[last[0]])
        step = cum[k] - cum[last[0]] if last else 0.0
        last = (k, near)
        # The side: of the segments here that lie along the line, is every one a track run the other way?
        a, b = xy[max(0, k - 1)], xy[min(len(xy) - 1, k + 1)]
        vx, vy = b[0] - a[0], b[1] - a[1]
        sides = []
        for d, i, j, w in near:
            ux, uy = track.xy[j][0] - track.xy[i][0], track.xy[j][1] - track.xy[i][1]
            if vx * ux + vy * uy > 0.9 * math.hypot(vx, vy) * math.hypot(ux, uy):
                back = next(c for n, _, c in track.links[j] if n == i)
                sides.append((d, w >= railtrack.WRONG_WAY, w != back))
        if sides and min(sides)[2]:  # a track trains run one way: half of a double line
            stats['double'] += step
            if min(sides)[1]:
                stats['wrong'] += step
                wrong = (wrong[0] + step, wrong[1]) if wrong else (step, k)
                continue
        if wrong:
            if wrong[0] >= WRONG:
                fault('wrong', wrong[1], wrong[0])
            wrong = None
    if off:
        fault('off', off[1], off[0])
    if wrong and wrong[0] >= WRONG:
        fault('wrong', wrong[1], wrong[0])

    worst = None  # (degrees, point) of the turn at this place
    for k in range(1, len(points) - 1):
        d = cum[k]
        a, b = (railtrack._xy(geometry.point_at(points, cum, v)) for v in (max(0.0, d - REACH), min(cum[-1], d + REACH)))
        (bx, by) = xy[k]
        turn = 0.0
        if math.dist(a, (bx, by)) > 5 and math.dist((bx, by), b) > 5:
            turn = geometry._turn(a, (bx, by), b)
        if turn > TURN and not (turn > 120 and any(math.dist(xy[k], c) <= TURN_BACK for c in calls)):
            worst = (turn, k) if worst is None or turn > worst[0] else worst
        elif worst and d - cum[worst[1]] > 2 * REACH:
            fault('turn', worst[1], worst[0])
            worst = None
    if worst:
        fault('turn', worst[1], worst[0])
    return faults, stats
