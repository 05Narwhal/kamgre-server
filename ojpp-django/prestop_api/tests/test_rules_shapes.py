"""Rules for shapes (geometry.py), for where a stop stands on its road (stopplace.py, stopfix.py) and for a bus line
spliced from the feed and the road router (roads.py). The railway lines drawn from the checked-in track have their
rules in test_rail_data.py, which loads it."""
import math

from django.test import SimpleTestCase
from hypothesis import assume, given
from hypothesis import strategies as st

from prestop_api import geometry, raillines, roads, stopfix, stopplace

from .rules import breaking, cases

KY = geometry.KY
KX = 111_320 * math.cos(math.radians(46.0))


def lonlat(x: float, y: float) -> list:
    """Metres east and north of a corner near Ljubljana -> [lon, lat]."""
    return [14.5 + x / KX, 46.0 + y / KY]


def metres(p: list) -> tuple[float, float]:
    return (p[0] - 14.5) * KX, (p[1] - 46.0) * KY


def off(p: list, line: list) -> float:
    """Metres from a point to a line."""
    px, py = metres(p)
    best = math.inf
    for a, b in zip(line, line[1:] or line):
        (ax, ay), (bx, by) = metres(a), metres(b)
        dx, dy = bx - ax, by - ay
        t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / ((dx * dx + dy * dy) or 1e-12)))
        best = min(best, math.hypot(px - ax - t * dx, py - ay - t * dy))
    return best


def length(line: list) -> float:
    return geometry.cumulative(line)[-1]


# Any line at all, on a coarse grid, so that it often runs back over itself: out and back along a street, a loop, a stop
# at the same point twice.
grid = st.integers(-8, 8).map(lambda n: n * 125)
lines = st.lists(st.builds(lonlat, grid, grid), min_size=2, max_size=12)
# A line that never comes back to where it was: every step goes east.
steps = st.lists(st.tuples(st.integers(40, 400), st.integers(-150, 150)), min_size=2, max_size=12)


def eastward(moves: list) -> list:
    x = y = 0
    out = [lonlat(0, 0)]
    for dx, dy in moves:
        x, y = x + dx, y + dy
        out.append(lonlat(x, y))
    return out


# Distances along a line, as parts of its length.
parts = st.lists(st.floats(0, 1), min_size=1, max_size=6).map(sorted)


def stop_at(p: list, **more) -> dict:
    return {'lon': p[0], 'lat': p[1], **more}


class ShapeRules(SimpleTestCase):
    # A simplified line starts and ends where the line did, and no point of the line is further than 3 m from it.
    @cases(150)
    @given(lines)
    def test_a_simplified_line_keeps_its_ends_and_stays_within_the_tolerance(self, line):
        out = geometry.simplify(line)
        self.assertEqual((out[0], out[-1]), (line[0], line[-1]))
        self.assertEqual(breaking(line, lambda p: off(p, out) <= 3.01), [])

    # A line out along a straight street and back keeps the far end (the rule above found it cut off).
    def test_a_line_out_and_back_along_a_straight_street_keeps_the_far_end(self):
        line = [lonlat(0, 0), lonlat(1000, 0), lonlat(500, 0)]
        self.assertEqual(geometry.simplify(line), line)

    # A line cut down to a number of points has no more than that, and still its two ends.
    @cases()
    @given(lines, st.integers(2, 6))
    def test_a_line_is_never_longer_than_the_points_it_may_have(self, line, limit):
        out = geometry.simplify(line, limit)
        self.assertLessEqual(len(out), limit)
        self.assertEqual((out[0], out[-1]), (line[0], line[-1]))

    # Points added to a line leave no piece longer than the step, keep every point of it and do not change its length.
    @cases(150)
    @given(lines, st.sampled_from([geometry.DENSE_STEP, geometry.RAIL_DENSE_STEP]))
    def test_a_densified_line_has_no_long_piece_and_is_the_same_line(self, line, step):
        out = geometry.densify(line, step)
        self.assertEqual(breaking(zip(out, out[1:]), lambda ab: geometry.distance(*ab) <= step + 0.2), [])
        rest = iter(out)
        self.assertTrue(all(any(p == q for q in rest) for p in line))  # in order
        self.assertEqual(breaking(out, lambda p: off(p, line) <= 0.2), [])

    # The way along a line only goes forward: whatever stops are asked for, each is at least as far along as the one
    # before it, and none is past the end.
    @cases(150)
    @given(lines, st.lists(st.builds(lonlat, grid, grid), min_size=1, max_size=6))
    def test_the_stops_of_a_line_only_go_forward(self, line, places):
        along = [a for a, _ in geometry.project_stops(line, [stop_at(p) for p in places])]
        self.assertEqual(along, sorted(along))
        self.assertTrue(0 <= along[0] and along[-1] <= length(line) + 0.01)

    # A stop that stands on its line is found where it stands (a line that does not come back past it).
    @cases(150)
    @given(steps, parts)
    def test_a_stop_on_its_line_is_found_on_it(self, moves, where):
        line = eastward(moves)
        cum = geometry.cumulative(line)
        true = [w * cum[-1] for w in where]
        found = geometry.project_stops(line, [stop_at(geometry.point_at(line, cum, d)) for d in true])
        self.assertEqual(breaking(zip(true, found), lambda f: f[1][1] < 0.5 and abs(f[1][0] - f[0]) < 0.5), [])

    # A line cut at any places gives pieces that lie on it and add up to the whole of it.
    @cases(150)
    @given(lines, parts)
    def test_the_pieces_of_a_line_add_up_to_the_line(self, line, where):
        cum = geometry.cumulative(line)
        marks = [0.0, *(w * cum[-1] for w in where), cum[-1]]
        pieces = [geometry.slice_between(line, cum, a, b) for a, b in zip(marks, marks[1:])]
        self.assertAlmostEqual(sum(length(p) for p in pieces), cum[-1], delta=0.0005 * cum[-1] + 0.1)  # each piece has its own flat plane
        self.assertEqual(breaking((p for piece in pieces for p in piece), lambda p: off(p, line) < 0.05), [])

    # Tidying a railway shape (a stub to the station's point, a step sideways onto it) never makes it longer, and its
    # ends move by less than a stub.
    @cases(150)
    @given(st.lists(st.tuples(st.integers(20, 400), st.integers(-60, 60)), min_size=2, max_size=12))
    def test_tidying_a_rail_shape_never_lengthens_it(self, moves):
        line = eastward(moves)
        for tidy, moved in ((geometry.smooth_kinks, 0.01), (geometry.trim_spurs, 2 * geometry.SPUR + 0.01)):
            out = tidy(line)
            self.assertLessEqual(length(out), length(line) + 0.1)
            self.assertLessEqual(geometry.distance(out[0], line[0]), moved)
            self.assertLessEqual(geometry.distance(out[-1], line[-1]), moved)


# Where lines pass a stop: within a few metres of one road, each with its direction of travel (None: it turns round).
nudge = st.integers(-4, 4)
passes_near = st.lists(st.tuples(nudge, nudge, st.one_of(st.none(), st.integers(0, 359))), min_size=1, max_size=4)
# One way only: all directions within a few degrees of each other.
one_way = st.tuples(st.integers(0, 359), st.lists(st.tuples(nudge, nudge, st.integers(-10, 10)), min_size=1, max_size=4))
far = st.integers(-90, 90)


def passing(x: int, y: int, heading) -> tuple:
    p = lonlat(x, y)
    return p[1], p[0], heading if heading is None else heading % 360


def pole_at(xy):
    return None if xy is None else tuple(reversed(lonlat(*xy)))


def gap(a: tuple, b: tuple) -> float:
    return geometry.distance([a[1], a[0]], [b[1], b[0]])


class PlacingRules(SimpleTestCase):
    # A stop is moved only when its place is 8 to 60 m off, and then by that much.
    @cases(150)
    @given(st.tuples(far, far), passes_near, st.none() | st.tuples(far, far), st.none() | st.floats(0, 80))
    def test_a_stop_is_moved_only_between_the_limits(self, stop, passes, pole, road):
        lon, lat = lonlat(*stop)
        out = stopplace.place(lat, lon, [passing(*p) for p in passes], pole_at(pole), road)
        if out['move']:
            self.assertTrue(stopplace.MIN_MOVE - 0.2 <= gap((lat, lon), (out['lat'], out['lon'])) <= stopplace.MAX_MOVE + 0.2, out)

    # A stop is never taken across the road: with every line going one way, it ends up on the right of travel.
    @cases(150)
    @given(st.tuples(far, far), one_way, st.none() | st.tuples(far, far))
    def test_a_stop_is_never_moved_across_the_road(self, stop, road, pole):
        heading, offsets = road
        passes = [passing(x, y, heading + turn) for x, y, turn in offsets]
        lon, lat = lonlat(*stop)
        out = stopplace.place(lat, lon, passes, pole_at(pole))
        if out['move']:
            middle = [sum(p[i] for p in passes) / len(passes) for i in (0, 1)]
            travel = stopplace._mean_heading([p[2] for p in passes])
            self.assertGreaterEqual(stopplace._right_of(*middle, travel, out['lat'], out['lon']), -stopplace.SIDE_SLACK - 0.2)

    # A stop put in its place stays there: placing it again moves it no further.
    @cases(150)
    @given(st.tuples(far, far), passes_near, st.none() | st.tuples(far, far))
    def test_placing_a_placed_stop_moves_it_no_further(self, stop, passes, pole):
        passes = [passing(*p) for p in passes]
        lon, lat = lonlat(*stop)
        first = stopplace.place(lat, lon, passes, pole_at(pole))
        if first['move']:
            self.assertFalse(stopplace.place(first['lat'], first['lon'], passes, pole_at(pole))['move'])

    # A road snap moves a stop only when it is more than 40 and at most 150 m off the road: every metre to 1 km.
    def test_a_road_snap_is_used_only_between_the_limits(self):
        key = stopfix.snap_key('a:1', 46.0, 14.5)
        self.assertEqual(breaking(range(1001), lambda d: (stopfix.snapped('a:1', 46.0, 14.5, {key: [46.001, 14.5, d]}) is not None)
                                  == (stopfix.SNAP_METERS < d <= stopfix.MAX_SNAP_METERS)), [])

    # Correcting the stops of a feed a second time changes nothing.
    @cases()
    @given(st.lists(st.tuples(st.sampled_from(['a:1', 'a:2', 'b:1']), st.tuples(far, far), st.tuples(far, far),
                              st.integers(0, 200), st.sampled_from(['', 'override', 'place', 'snap'])), max_size=5, unique_by=lambda s: s[0]))
    def test_correcting_stops_twice_is_correcting_them_once(self, stops):
        overrides = {'stops': {}, 'names': {}}
        snaps = {stopfix.PLACED: {}}
        raw = []
        for stop_id, at, to, off_road, how in stops:
            lon, lat = lonlat(*at)
            new = lonlat(*to)
            raw.append({'gtfsId': stop_id, 'name': 'x', 'lat': lat, 'lon': lon})
            if how == 'override':
                overrides['stops'][stop_id] = (new[1], new[0])
            elif how == 'place':
                snaps[stopfix.PLACED][stopfix.snap_key(stop_id, lat, lon)] = [new[1], new[0], 10, 'right kerb']
            elif how == 'snap':
                snaps[stopfix.snap_key(stop_id, lat, lon)] = [new[1], new[0], off_road]
        once = stopfix.correct(raw, overrides, snaps)
        twice = stopfix.correct(once, overrides, snaps)
        self.assertEqual([(s['lat'], s['lon']) for s in twice], [(s['lat'], s['lon']) for s in once])


class SplicingRules(SimpleTestCase):
    # A bus line made of the feed's shape and the router's legs has no jump in it (all of it lies on one of them) and
    # passes every stop, in order.
    @cases(150)
    @given(steps, parts.filter(lambda p: len(p) > 1), st.lists(st.booleans(), min_size=5, max_size=5),
           st.lists(st.none() | st.integers(-40, 40), min_size=5, max_size=5))
    def test_a_spliced_line_has_no_jump_and_passes_every_stop(self, moves, where, bad, bends):
        line = eastward(moves)
        cum = geometry.cumulative(line)
        stops = [stop_at(geometry.point_at(line, cum, w * cum[-1]), name=str(i)) for i, w in enumerate(where)]
        # A line with hardly more points than stops is the feed's stops joined, not a shape; stops share no spot.
        assume(not roads.shapeless(line, stops) and all((b - a) * cum[-1] >= 30 for a, b in zip(where, where[1:])))
        legs = {}
        for i, (a, b) in enumerate(zip(stops, stops[1:])):
            if bends[i] is not None:  # a routed leg from stop to stop, bent a little to one side
                mid = [(a['lon'] + b['lon']) / 2, (a['lat'] + b['lat']) / 2 + bends[i] / KY]
                legs[roads.leg_key(a, b)] = [[a['lon'], a['lat']], mid, [b['lon'], b['lat']]]
        out = roads.splice(line, stops, bad[:len(stops) - 1], legs)
        sources = [line, *legs.values()]
        middles = ([(a[0] + b[0]) / 2, (a[1] + b[1]) / 2] for a, b in zip(out, out[1:]))
        self.assertEqual(breaking(middles, lambda m: min(off(m, s) for s in sources) < 1.5), [])
        self.assertEqual(breaking(stops, lambda s: off([s['lon'], s['lat']], out) < 1.5), [])
        along = [a for a, _ in geometry.project_stops(out, stops)]
        self.assertEqual(along, sorted(along))


# Trains over stretches that fork, cross and run into each other: points of a grid 500 m wide.
corner = st.integers(-4, 4).map(lambda n: n * 500)
ways = st.lists(st.lists(st.builds(lonlat, corner, corner), min_size=2, max_size=5), min_size=1, max_size=5)


class RailLineRules(SimpleTestCase):
    # No stretch a train runs is left without a line: all of every train's way is within reach of a drawn one.
    @cases(100)
    @given(ways)
    def test_every_stretch_a_train_runs_has_a_line(self, shapes):
        lines = raillines.merge(shapes, min_length=0)
        points = (p for shape in shapes if length(shape) > 0 for p in geometry.densify(shape, 100))
        self.assertEqual(breaking(points, lambda p: min((off(p, l) for l in lines), default=math.inf) <= raillines.WANDER + 5), [])

    # A line starts and ends where a train's way does, or on another line: no gap where two part.
    @cases(100)
    @given(ways)
    def test_a_drawn_line_starts_and_ends_on_another_line_or_where_a_train_does(self, shapes):
        lines = raillines.merge(shapes, min_length=0)
        ends = [p for shape in shapes for p in (shape[0], shape[-1])]
        for n, line in enumerate(lines):
            others = [other for m, other in enumerate(lines) if m != n]
            for p in (line[0], line[-1]):
                self.assertTrue(min(geometry.distance(p, e) for e in ends) <= raillines.TOLERANCE + 5
                                or min((off(p, o) for o in others), default=math.inf) <= raillines.TOLERANCE + 5, (n, p, lines))

    # The same trains again add nothing: a track is drawn once however many run it, and either way round.
    @cases(100)
    @given(ways)
    def test_the_same_trains_again_add_no_line(self, shapes):
        index: dict = {}
        raillines.merge(shapes, index, min_length=0)
        self.assertEqual(raillines.merge([shape[::-1] for shape in shapes] + shapes, index, min_length=0), [])
