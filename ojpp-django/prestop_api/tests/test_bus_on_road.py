"""A bus's line on its road (KG5-c T2): what put lines beside it, each on a small made-up case, and the rules over
generated ones."""
import math
import random
from unittest import mock

from django.test import SimpleTestCase, override_settings

from prestop_api import geometry, roads, trips

LON_M, LAT_M = 1 / 77_180, 1 / 110_574


def at(east: float, north: float) -> list:
    return [14.5 + east * LON_M, 46.1 + north * LAT_M]


def run(a: float, b: float, north: float = 0.0, step: float = 50.0) -> list:
    """Points along a road running east, from `a` to `b` metres."""
    n = max(1, math.ceil((b - a) / step))
    return [at(a + (b - a) * k / n, north) for k in range(n + 1)]


def length(line: list) -> float:
    return geometry.cumulative(line)[-1]


def never_back(line: list) -> bool:
    """Whether the line only ever goes east (the made-up road does): no spur out and back where two parts meet."""
    return all(b[0] >= a[0] - 0.5 * LON_M for a, b in zip(line, line[1:]))


def no_way(a, b):
    raise AssertionError('no gap to route across')


class JoinTests(SimpleTestCase):
    """Valhalla splits a match where it can't get from one feed point to the next; only the first part was read, so the
    match was refused and 6 km of the feed's own line stayed, beside the road (Koper, the A1 at Maribor, Dolenjska)."""

    def test_a_part_that_starts_back_on_the_one_before_is_cut_there(self):
        line = roads.joined([run(0, 1000), run(920, 2000)], no_way)
        self.assertTrue(never_back(line))
        self.assertAlmostEqual(length(line), 2000, delta=2)

    def test_a_short_gap_is_routed(self):
        asked = []
        line = roads.joined([run(0, 1000), run(1085, 2000)], lambda a, b: asked.append((a, b)) or [a, b])
        self.assertEqual(len(asked), 1)
        self.assertAlmostEqual(length(line), 2000, delta=2)

    def test_a_gap_the_router_goes_round_the_town_for_is_a_short_step_not_the_detour(self):
        detour = [at(1000, 0), at(1000, 600), at(1085, 600), at(1085, 0)]
        line = roads.joined([run(0, 1100), run(1185, 2500)], lambda a, b: detour)
        self.assertAlmostEqual(length(line), 2500, delta=2)
        self.assertLess(max(p[1] for p in line), at(0, 1)[1])
        # A kilometre with no way across was drawn straight over the fields (Zagorje).
        self.assertIsNone(roads.joined([run(0, 1100), run(2300, 3500)], lambda a, b: None))
        self.assertAlmostEqual(length(roads.joined([run(0, 1100), run(1120, 2500)], lambda a, b: None)), 2500, delta=2)

    def test_a_scrap_with_no_way_to_it_is_left_out(self):
        scrap = run(1500, 1700, north=80)  # on a side road beside the motorway, 400 m on
        line = roads.joined([run(0, 1100), scrap, run(2100, 3300)],
                            lambda a, b: None if max(a[1], b[1]) > at(0, 40)[1] else run(1100, 2100))
        self.assertAlmostEqual(length(line), 3300, delta=2)
        self.assertLess(max(p[1] for p in line), at(0, 40)[1])

    def test_a_feed_drawn_on_the_other_carriageway_does_not_refuse_the_match(self):
        feed = run(0, 6000)
        match = [*run(0, 1500), *run(1700, 2500, north=100), *run(2700, 6000)]
        seen = []

        def against(points):
            seen.extend(points)
            return [None] * len(points)
        self.assertTrue(roads.match_ok(feed, match, against))
        self.assertAlmostEqual(seen[0][2], 90, delta=1)  # asked with the feed's heading: east
        self.assertFalse(roads.match_ok(feed, match, lambda p: [True] * len(p)))  # its own road is right there
        self.assertFalse(roads.match_ok(feed, match, lambda p: [False] * len(p)))  # no road: the feed's line is kept
        away = [*run(0, 1500), *run(1900, 2300, north=400), *run(2700, 6000)]
        self.assertFalse(roads.match_ok(feed, away, lambda p: [None] * len(p)))

    def test_an_excused_point_does_not_start_the_run_again(self):
        feed = run(0, 20000)
        match = [*run(0, 9000), *run(9100, 9600, north=100), *run(9700, 20000)]  # 500 m on another road

        def one_point_excused(points):
            return [None if i == len(points) // 2 else True for i in range(len(points))]
        self.assertFalse(roads.match_ok(feed, match, one_point_excused))

    def test_a_shape_has_a_ceiling_of_requests_and_keeps_what_it_has(self):
        feed, asked = run(0, 200000, step=200), []

        def request(points):
            asked.append(1)
            east = [(p[0] - 14.5) / LON_M for p in points]
            return points if max(east) <= 6100 else None  # only the first piece matches
        line = roads.match_shape(feed, request, bridge=lambda a, b: None)
        self.assertEqual(len(asked), roads.MATCH_REQUESTS)
        self.assertAlmostEqual(length(line), 200000, delta=100)

    def test_the_roads_by_a_point_are_told_apart_by_which_way_they_run(self):
        def edge(north, heading):
            x, y = at(0, north)
            return {'correlated_lon': x, 'correlated_lat': y, 'heading': heading}
        answers = [{'edges': [edge(5, 88), edge(30, 268)]}, {'edges': [edge(30, 92)]}, {'edges': [edge(5, 268), edge(200, 90)]},
                   {'edges': None}]
        response = mock.Mock(json=mock.Mock(return_value=answers))
        with override_settings(PRESTOP_VALHALLA_URL='http://valhalla.test/route'), \
                mock.patch.object(roads, 'session', return_value=mock.Mock(post=mock.Mock(return_value=response))), mock.patch('time.sleep'):
            self.assertEqual(roads.on_road([[*at(0, 0), 90]] * 4), ['on', True, None, False])

    def test_only_a_farm_track_under_a_point_of_a_match_is_told(self):
        def edge(north, use):
            x, y = at(0, north)
            return {'correlated_lon': x, 'correlated_lat': y, 'edge': {'classification': {'use': use}}}
        answers = [{'edges': [edge(1, 'track'), edge(20, 'road')]}, {'edges': [edge(1, 'track'), edge(2, 'road')]},
                   {'edges': [edge(20, 'track')]}, {'edges': None}]
        response = mock.Mock(json=mock.Mock(return_value=answers))
        with override_settings(PRESTOP_VALHALLA_URL='http://valhalla.test/route'), \
                mock.patch.object(roads, 'session', return_value=mock.Mock(post=mock.Mock(return_value=response))), mock.patch('time.sleep'):
            self.assertEqual(roads.on_road([[*at(0, 0), None]] * 4), ['track', False, False, False])


    def test_however_a_road_is_split_it_comes_back_whole(self):
        dice = random.Random(16)
        for _ in range(200):
            parts, start, end = [], 0.0, 0.0
            while end < 4800:
                end = min(5000.0, start + dice.uniform(200, 1500))
                parts.append(run(start, end, step=dice.uniform(10, 120)))
                start = end + (dice.uniform(-120, -5) if dice.random() < 0.5 else dice.uniform(0, 100))  # overlap or gap
            line = roads.joined(parts, lambda a, b: [a, b])
            self.assertTrue(never_back(line))
            self.assertLess(max(abs(p[1] - at(0, 0)[1]) for p in line), 0.5 * LAT_M)
            self.assertAlmostEqual(length(line), length(run(0, end)), delta=10)

    @override_settings(PRESTOP_VALHALLA_URL='http://valhalla.test/route')
    def test_the_parts_valhalla_answers_with_are_one_line(self):
        def encoded(line):
            out, last = [], [0, 0]
            for lon, lat in line:
                for i, value in enumerate((round(lat * 1e6), round(lon * 1e6))):
                    delta, last[i] = value - last[i], value
                    delta = ~(delta << 1) if delta < 0 else delta << 1
                    while delta >= 0x20:
                        out.append(chr((0x20 | (delta & 0x1f)) + 63))
                        delta >>= 5
                    out.append(chr(delta + 63))
            return ''.join(out)
        answer = {'trip': {'legs': [{'shape': encoded(run(0, 1000))}]}, 'alternates': [{'trip': {'legs': [{'shape': encoded(run(920, 2000))}]}}]}
        with mock.patch.object(roads, 'session') as session:
            session.return_value.post.return_value = mock.Mock(status_code=200, json=lambda: answer)
            line = roads.trace(run(0, 2000), no_way)
        self.assertAlmostEqual(length(line), 2000, delta=2)


class SentTests(SimpleTestCase):
    def test_a_curves_points_are_filled_in_and_a_long_chord_is_not(self):
        feed = [at(0, 0), at(290, 0), at(1190, 0), at(5190, 0)]
        gaps = [geometry.distance(a, b) for a, b in zip(roads.sent(feed), roads.sent(feed)[1:])]
        self.assertTrue(all(g <= 30.5 for g in gaps[:10]))       # 290 m: every 30 m
        self.assertAlmostEqual(gaps[10], 900, delta=2)           # left as the feed has it
        self.assertTrue(all(1000 < g <= 1501 for g in gaps[11:]))  # 4 km would break the match: cut


class RefusedTests(SimpleTestCase):
    """One stray stretch of the feed's line used to leave the whole piece as the feed has it."""

    def test_a_feed_point_on_no_road_does_not_count_against_the_match(self):
        feed = [*run(0, 400), at(500, 90), *run(600, 1000)]  # strays 90 m into a field
        road = run(0, 1000)
        self.assertFalse(roads.match_ok(feed, road))
        self.assertTrue(roads.match_ok(feed, road, lambda points: [False] * len(points)))
        self.assertFalse(roads.match_ok(feed, road, lambda points: [True] * len(points)))  # there is a road: another one was taken

    def test_a_road_beside_the_feeds_for_long_is_another_road_unless_the_feed_is_a_chord(self):
        def no_road_near(points):
            return [False] * len(points)  # every far point is a stray of the feed's by this
        drawn = run(0, 20000)
        over = [*run(0, 9000), *run(9100, 9500, north=100), *run(9600, 20000)]  # 400 m on another road
        self.assertFalse(roads.match_ok(drawn, over, no_road_near))
        briefly = [*run(0, 9000), *run(9100, 9300, north=100), *run(9400, 20000)]
        self.assertTrue(roads.match_ok(drawn, briefly, no_road_near))
        astray = [*run(0, 9000), *run(9100, 9500, north=60), *run(9600, 20000)]  # a feed drawn loosely, no other road there
        self.assertTrue(roads.match_ok(drawn, astray, no_road_near))
        # The feed is drawn on a road of its own (Lesce ŽP): the one 60 m off is another, however near.
        self.assertFalse(roads.match_ok(drawn, astray, lambda points: ['on'] * len(points)))
        chord = [*run(0, 9000), *run(10000, 20000)]  # a kilometre as one segment says nothing of the road there
        bend = [*run(0, 9000), *run(9200, 9800, north=60), *run(10000, 20000)]
        self.assertTrue(roads.match_ok(chord, bend, no_road_near))

    def test_a_match_that_left_the_feed_for_a_farm_track_is_refused(self):
        feed = run(0, 20000)

        def under(answer):  # what lies under the match, asked with no heading; the feed itself is on a road
            return lambda points: [answer if heading is None else 'on' for _, _, heading in points]
        for far_off, metres, refused in ((25, 1300, True),    # 20 to 30 m beside the motorway
                                         (25, 100, False),    # too short to say
                                         (10, 1300, False)):  # the feed drawn a little beside the track
            matched = [*run(0, 9000), *run(9010, 9010 + metres, north=far_off), *run(9020 + metres, 20000)]
            self.assertEqual(roads.match_ok(feed, matched, under('track')), not refused, (far_off, metres))
            self.assertTrue(roads.match_ok(feed, matched, under(False)), (far_off, metres))  # another road of the same street

    def test_a_curve_a_long_straight_piece_cuts_is_still_the_same_road(self):
        feed = [*run(0, 1000), at(1900, 0), *run(1900, 3000)]  # 900 m as one segment
        curve = [*run(0, 1000), at(1200, 70), at(1700, 70), *run(1900, 3000)]
        self.assertTrue(roads.match_ok(feed, curve, lambda p: [True] * len(p)))
        other = [*run(0, 1000), at(1100, 200), at(1800, 200), *run(1900, 3000)]
        self.assertFalse(roads.match_ok(feed, other, lambda p: [True] * len(p)))

    def test_a_refused_shape_is_cut_only_at_the_feeds_own_points(self):
        feed = [*run(0, 2000), at(5000, 0), *run(5000, 7000)]
        ends = set()

        def request(points):
            ends.update({tuple(points[0]), tuple(points[-1])})
        roads.match_shape(feed, request)
        self.assertLessEqual(ends, {tuple(p) for p in feed})

    def test_pieces_with_no_way_between_them_keep_the_feeds_line_there(self):
        feed = run(0, 14000)

        def request(points):
            east = [(p[0] - 14.5) / LON_M for p in points]
            if len(points) == len(feed):
                return None
            # each piece's match ends 200 m short: a gap with no way across
            return [p for p, e in zip(points, east) if e <= max(east) - 200]
        line = roads.match_shape(feed, request, bridge=lambda a, b: None)
        self.assertLessEqual(max(geometry.distance(a, b) for a, b in zip(line, line[1:])), 260)
        self.assertAlmostEqual(line[-1][0], feed[-1][0], delta=260 * LON_M)

    @override_settings(PRESTOP_VALHALLA_URL='http://valhalla.test/route')
    def test_a_stretch_with_no_road_costs_only_its_own_pieces_requests(self):
        feed, asked = run(0, 60000, step=200), []

        def request(points):
            asked.append(1)
            east = [(p[0] - 14.5) / LON_M for p in points]
            return None if min(east) < 40000 else points  # the first 40 km match nothing (abroad)
        line = roads.match_shape(feed, request, bridge=lambda a, b: None)
        self.assertLessEqual(len(asked), 1 + (60000 // roads.MATCH_CHUNK + 1) * (1 + roads.MATCH_HALVINGS))
        self.assertTrue(line)  # the last 20 km were still asked for, and matched
        self.assertAlmostEqual(length(line), 60000, delta=100)

    def test_only_the_stretch_that_does_not_match_keeps_the_feeds_line(self):
        feed = run(0, 12000, north=20)
        bad = (7000, 7300)

        def request(points):
            east = [(p[0] - 14.5) / LON_M for p in points]
            if east[0] < bad[1] and east[-1] > bad[0]:
                return None
            return [[x, at(0, 0)[1]] for x, _ in points]
        line = roads.match_shape(feed, request)
        kept = [(p[0] - 14.5) / LON_M for p in line if p[1] > at(0, 10)[1]]  # still 20 m beside the road
        self.assertTrue(kept)
        self.assertLessEqual(max(kept) - min(kept), 4 * roads.MATCH_PIECE)  # a halved piece on each side of a cut, not 6 km
        self.assertTrue(min(kept) <= bad[0] and max(kept) >= bad[1] - 1)

    @override_settings(PRESTOP_VALHALLA_URL='http://valhalla.test/route', PRESTOP_SHAPE_MATCH=True)
    def test_the_match_stored_before_is_drawn_and_nothing_asked(self):
        feed, old = run(0, 500, north=20), run(0, 500)
        new_key, old_key = roads.match_key(feed), roads.match_key(feed, roads.OLD_MATCH_PREFIX)
        for stored in ({old_key: old}, {old_key: old, new_key: []}):  # not matched yet, or the new way found nothing
            with mock.patch.object(roads.legs, 'get_many', side_effect=lambda keys: {k: stored[k] for k in keys if k in stored}), \
                    mock.patch.object(roads.matcher, 'request') as asked:
                self.assertEqual(roads.matched(feed, 0), (old, False))
            asked.assert_not_called()  # a deploy sends the router no burst
        with mock.patch.object(roads.legs, 'get_many', return_value={}), \
                mock.patch.object(roads.matcher, 'request', return_value=mock.Mock(wait=mock.Mock(return_value=False))):
            self.assertEqual(roads.matched(feed, 0), (None, True))


class SimplifyTests(SimpleTestCase):
    """The shape was thinned to within 3 m, and to more on a long line, so that it lay beside the road close up."""

    def test_simplifying_moves_a_bus_line_at_most_half_a_metre(self):
        dice = random.Random(16)
        for _ in range(30):
            heading, point, line = 0.0, (0.0, 0.0), [at(0, 0)]
            for _ in range(dice.randint(3, 900)):
                heading += dice.gauss(0, 0.12)
                step = dice.uniform(2, 60)
                point = (point[0] + step * math.cos(heading), point[1] + step * math.sin(heading))
                line.append(at(*point))
            out = geometry.bus_line(line)
            stops = [{'lon': p[0], 'lat': p[1]} for p in line]
            self.assertLessEqual(max(off for _, off in geometry.project_stops(out, stops)), 0.55)

    def test_a_bus_is_drawn_that_finely_and_a_train_as_before(self):
        bend = [at(x, 2.0 * math.sin(x / 40)) for x in range(0, 2000, 10)]  # 2 m from side to side: a road's own line
        stops = [{'lon': p[0], 'lat': p[1]} for p in (bend[0], bend[-1])]
        with mock.patch.object(roads, 'repair_in_bays', return_value=(bend, True)):
            drawn, _ = trips.road_shape(bend, stops, 'bus', None)
        self.assertLessEqual(max(off for _, off in geometry.project_stops(drawn, [{'lon': p[0], 'lat': p[1]} for p in bend])), 0.55)
