"""Rail shapes without the sideways stub onto the station's point (geometry.trim_spurs)."""
import math

from django.test import SimpleTestCase

from prestop_api import geometry

M = 1 / 111_320  # about a metre of longitude at the equator; the tests only need the proportions
LAT = 1 / 110_574


def east(x, y=0.0):
    """A point x metres east and y metres north of Ljubljana station (14.513, 46.058)."""
    return [14.513 + x * M / 0.6943, 46.058 + y * LAT]  # cos(46.058°) ≈ 0.6943


class TrimSpursTests(SimpleTestCase):
    def test_a_shape_that_starts_on_the_station_point_beside_the_track_starts_on_the_track(self):
        # Ljubljana: the stop is 10 m north of the track, the shape steps down onto it and runs east.
        shape = [east(0, 10), east(0, 0), east(680, 0), east(900, 5)]
        self.assertEqual(geometry.trim_spurs(shape), shape[1:])
        # SŽ's stub comes in short collinear pieces (7.7 m + 2.2 m) before the turn.
        pieces = [east(0, 10), east(0, 2.3), east(0, 0), east(20, 0), east(680, 0)]
        self.assertEqual(geometry.trim_spurs(pieces), pieces[2:])
        # And the same at the end of a shape.
        self.assertEqual(geometry.trim_spurs(shape[::-1]), shape[1:][::-1])

    def test_an_out_and_back_spike_to_a_stop_is_dropped(self):
        shape = [east(-300, 0), east(0, 0), east(0, 12), east(5, 0), east(300, 0)]
        self.assertEqual(geometry.trim_spurs(shape), [east(-300, 0), east(0, 0), east(5, 0), east(300, 0)])

    def test_real_curves_and_long_ends_stay(self):
        curve = [east(0, 0), east(100, 0), east(180, 40), east(230, 110), east(250, 200)]
        self.assertEqual(geometry.trim_spurs(curve), curve)
        long_end = [east(0, 80), east(0, 0), east(500, 0)]  # 80 m: a real branch, not a stub
        self.assertEqual(geometry.trim_spurs(long_end), long_end)
        self.assertEqual(geometry.trim_spurs(long_end[:2]), long_end[:2])


def arc(radius, step, degrees, x0=0.0, y0=0.0):
    """Points every `step` metres along a left-hand curve of `radius`, starting east-bound at (x0, y0)."""
    count = int(math.radians(degrees) * radius / step)
    return [east(x0 + radius * math.sin(k * step / radius), y0 + radius * (1 - math.cos(k * step / radius))) for k in range(count + 1)]


def max_turn(coords):
    pts = geometry._local(coords, coords[0][1])
    pts = [p for i, p in enumerate(pts) if i == 0 or math.dist(p, pts[i - 1]) > 0.5]
    return max((geometry._turn(a, b, c) for a, b, c in zip(pts, pts[1:], pts[2:])), default=0.0)


class KinkTests(SimpleTestCase):
    def test_a_sideways_step_onto_the_station_point_mid_route_is_dropped(self):
        # Zidani Most (RG 1611, metres from the station): the line steps 5 m aside onto the station's point and back.
        through = [(60.0, -48.5), (42.2, -30.2), (24.5, -11.8), (6.7, 6.5), (-0.2, -0.1), (-18.7, 20.5), (-37.1, 41.1), (-55.5, 61.7)]
        # … with 130 m of the straight line either side.
        through = [(60.0 + 17.8 * k, -48.5 - 18.3 * k) for k in range(5, 0, -1)] + through + [(-55.5 - 18.4 * k, 61.7 + 20.6 * k) for k in range(1, 6)]
        out = geometry.trim_spurs([east(x, y) for x, y in through])
        self.assertLess(max_turn(out), 6.0)  # a turnout, not the 90° step
        # The 7 m shift to the other track is spread out: no point turns, and it starts well before the station.
        self.assertGreater(len(through) - len(out), 3)

    def test_a_step_out_and_back_onto_the_same_track_leaves_it_straight(self):
        shape = [east(x, 0) for x in range(-300, 301, 30)]
        shape[10] = east(0, 6)  # the station's point, 6 m beside the track
        out = geometry.trim_spurs(shape)
        self.assertTrue(all(abs(p[1] - 46.058) / LAT < 0.1 for p in out))

    def test_every_station_kink_on_a_long_line_goes(self):
        line = [east(x, 0) for x in range(0, 3000, 30)]
        for at in (600, 1500, 2400):  # three stations, each stepping 6–9 m off the track
            i = at // 30
            line[i] = east(at + 4, 7)
            line[i + 1] = east(at + 9, -1)
        out = geometry.trim_spurs(line)
        self.assertTrue(all(abs(p[1] - 46.058) / LAT < 1.5 for p in out), 'every point back on the track')

    def test_dense_and_sparse_curves_stay(self):
        for curve in (arc(190, 5, 90), arc(300, 30, 120), arc(150, 12, 60)):
            self.assertEqual(geometry.smooth_kinks(curve), curve)
        # A reversal (out and back on one track) is a turn of the route, not a kink.
        reversal = [east(0, 0), east(30, 0), east(60, 0), east(30, 0.5), east(0, 0.5)]
        self.assertEqual(geometry.smooth_kinks(reversal), reversal)


def at(x, y=0.0):
    lon, lat = east(x, y)
    return {'lon': lon, 'lat': lat}


class MendTests(SimpleTestCase):
    """RG 1897: from Borovnica to Ljubljana, 19 km apart, the feed files 388 km through Italy."""

    STOPS = [at(0), at(10_000), at(29_000)]
    GOOD = [east(x) for x in range(0, 10_001, 500)]
    AWAY = [east(10_000), east(10_000, -100_000), east(29_000, -100_000), east(29_000)]

    def test_a_leg_that_leaves_for_elsewhere_is_taken_the_straight_way_when_that_is_given(self):
        mended = geometry.mend(self.GOOD + self.AWAY[1:], self.STOPS, lambda a, b: [a, b])
        self.assertLess(geometry.cumulative(mended)[-1], 29_100)
        self.assertEqual(mended[:len(self.GOOD)], self.GOOD)
        self.assertEqual(mended[-1], east(29_000))

    def test_a_leg_with_no_way_stays_as_the_feed_has_it(self):
        # A real line may wind this much: a straight line in its place would be worse.
        mended = geometry.mend(self.GOOD + self.AWAY[1:], self.STOPS)
        self.assertIn(east(10_000, -100_000), mended)

    def test_or_taken_the_way_given(self):
        round_ = [east(10_000), east(20_000, 2000), east(29_000)]
        mended = geometry.mend(self.GOOD + self.AWAY[1:], self.STOPS, lambda a, b: round_)
        self.assertIn(east(20_000, 2000), mended)

    def test_a_winding_mountain_leg_stays(self):
        # The Semmering runs about twice the straight line between its ends.
        line = [east(0), east(0, 6000), east(10_000, 6000), east(10_000)]
        self.assertIs(geometry.mend(line, [at(0), at(10_000)]), line)

    def test_stops_without_a_place_and_a_bare_line_are_left_alone(self):
        line = self.GOOD + self.AWAY[1:]
        self.assertIs(geometry.mend(line, [{'name': 'a'}, {'name': 'b'}]), line)
        self.assertEqual(geometry.mend(line[:2], self.STOPS), line[:2])


class LengthTests(SimpleTestCase):
    def test_a_long_run_north_is_measured_at_each_piece_of_it(self):
        # Zagreb to Stuttgart: east-west on the first point's latitude came out some kilometres short.
        line = [[16.0 - 6.8 * k / 30, 45.8 + 3 * k / 30] for k in range(31)]
        pieces = sum(geometry.distance(a, b) for a, b in zip(line, line[1:]))
        self.assertAlmostEqual(geometry.cumulative(line)[-1], pieces, delta=pieces * 0.001)
        [(along, off)] = geometry.project_stops(line, [{'lon': line[-1][0], 'lat': line[-1][1]}])
        self.assertAlmostEqual(along, geometry.cumulative(line)[-1], delta=1)
        self.assertLess(off, 1)

    def test_a_cut_ending_a_rounding_past_the_end_repeats_no_point(self):
        line = [[14.5, 46.0], [14.51, 46.0]]
        cum = geometry.cumulative(line)
        self.assertEqual(len(geometry.slice_between(line, cum, 0, cum[-1] + 0.04)), 2)
