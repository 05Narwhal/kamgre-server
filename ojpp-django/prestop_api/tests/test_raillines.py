from datetime import date
from unittest import mock

from django.test import SimpleTestCase

from prestop_api import abroad, border, geometry, mapping, raillines, railtrack

SZ = 'IJPP:1161'
HOME = {'gtfsId': 'IJPP:1122804', 'name': 'Ljubljana'}
AWAY = {'gtfsId': 'IJPP:INTL-8100173', 'name': 'Graz Hauptbahnhof'}
DAY = date(2026, 11, 1)
METRE = 1 / geometry.KY
METRE_X = 1 / raillines._KX
TRAIN = [{'gtfsId': 'IJPP:trip'}]
# These lines lie near Ljubljana, where the real track would pull them onto itself: railtrack has its own tests.
AS_DRAWN = mock.patch.object(raillines.railtrack, 'load', new=lambda: mock.Mock(
    follow=lambda coords: coords, between=lambda a, b: None, lies=lambda coords: False, left=[]))


def east(lat: float, km: float, start: float = 14.5) -> list:
    """A straight line due east."""
    return [[start, lat], [start + km * 1000 * METRE_X, lat]]


def detailed(lat: float, km: float = 5) -> list:
    """A straight line due east with a point every 100 m: a pattern that is not thinned."""
    return geometry.densify(east(lat, km), 100)


def length(line: list) -> float:
    return geometry.cumulative(line)[-1]


def shape(coords: list, stops: int = 3) -> dict:
    cum = geometry.cumulative(coords)
    return {'coords': coords, 'cum': cum, 'distances': [cum[-1] * i / (stops - 1) for i in range(stops)]}


def pattern(code: str = 'p', stops: list | None = None, **days) -> dict:
    return {'code': code, 'stops': [HOME] * 3 if stops is None else stops, **(days or {'d1': TRAIN})}


def route(*patterns, agency: str = SZ, name: str = 'LP 1', mode: str = 'RAIL') -> dict:
    return {'gtfsId': 'IJPP:1', 'shortName': name, 'mode': mode, 'agency': {'gtfsId': agency}, 'patterns': list(patterns)}


def stops(*points: list) -> list[dict]:
    """The stops of a pattern with no shape, at these places."""
    return [{'name': f'Stop {k}', 'lon': p[0], 'lat': p[1]} for k, p in enumerate(points)]


def detour(off: float, along: float = 1000) -> list:
    """Along the main line, off it by `off` metres over `along` metres of track, and back on it."""
    x = lambda m: 14.5 + m * METRE_X  # noqa: E731
    return [[14.5, 46.0], [x(2000), 46.0], [x(2100), 46.0 + off * METRE], [x(2000 + along - 100), 46.0 + off * METRE], [x(2000 + along), 46.0], [x(5000), 46.0]]


class MergeTests(SimpleTestCase):
    def test_the_same_track_twice_is_one_line(self):
        lines = raillines.merge([east(46.0, 5), east(46.0, 5)])
        self.assertEqual(len(lines), 1)
        self.assertAlmostEqual(length(lines[0]), 5000, delta=20)  # east() measures at a fixed latitude

    def test_a_shape_running_the_other_way_adds_nothing(self):
        line = east(46.0, 5)
        self.assertEqual(len(raillines.merge([line, line[::-1]])), 1)

    def test_a_shorter_pattern_on_the_same_track_covers_it_once(self):
        lines = raillines.merge([east(46.0, 2), east(46.0, 5)])
        self.assertAlmostEqual(sum(map(length, lines)), 5000, delta=60)

    def test_double_track_is_one_line(self):
        self.assertEqual(len(raillines.merge([east(46.0, 5), east(46.0 + 10 * METRE, 5)])), 1)

    def test_a_line_far_away_stays_its_own(self):
        self.assertEqual(len(raillines.merge([east(46.0, 5), east(46.1, 5)])), 2)

    def test_a_branch_adds_only_the_branch_and_starts_on_the_main_line(self):
        main = east(46.0, 5)
        fork = main[0][0] + 2000 * METRE_X
        branch = [main[0], [fork, 46.0], [fork + 1000 * METRE_X, 46.0 + 3000 * METRE]]
        lines = raillines.merge([main, branch])
        self.assertEqual(len(lines), 2)
        ends = [end[1] for line in lines for end in (line[0], line[-1])]
        self.assertTrue(any(abs(lat - 46.0) < METRE for lat in ends))
        self.assertLess(min(map(length, lines)), 3300)  # the branch alone, not the 2 km it shares

    def test_a_branch_joins_where_it_leaves_the_line_without_stepping_sideways(self):
        main = detailed(46.0)
        x = lambda m: 14.5 + m * METRE_X  # noqa: E731
        # It bends off at 2 km, 1 m north for every 10 m east: 35 m off (the merge's tolerance) only 350 m on.
        branch = [main[0], [x(2000), 46.0], [x(3000), 46.0 + 100 * METRE]]
        off = raillines.merge([main, geometry.densify(branch, 100)])[1]
        self.assertAlmostEqual((off[0][1] - 46.0) / METRE, 0, delta=1.6)
        self.assertLess(max(abs((b[1] - a[1]) / METRE) / max(geometry.distance(a, b), 1) for a, b in zip(off, off[1:])), 0.15)

    def test_a_shape_wandering_beside_the_track_is_dropped_however_long(self):
        self.assertEqual(len(raillines.merge([east(46.0, 5), detour(60, along=3000)])), 1)

    def test_a_real_detour_stays(self):
        self.assertEqual(len(raillines.merge([east(46.0, 5), detour(400, along=1000)])), 2)

    def test_a_shapes_short_approach_to_its_platform_is_dropped(self):
        main = detailed(46.0)  # the more detailed shape, so it goes first
        approach = [main[0], [14.5 + 3000 * METRE_X, 46.0], [14.5 + 3300 * METRE_X, 46.0 + 400 * METRE]]
        self.assertEqual(len(raillines.merge([main, approach])), 1)

    def test_the_detailed_shape_wins_over_a_thinned_one_on_the_same_track(self):
        fine = [[14.5 + k * 100 * METRE_X, 46.0 + (20 if k % 2 else 0) * METRE] for k in range(50)]
        lines = raillines.merge([[fine[0], fine[-1]], fine])
        self.assertEqual(len(lines), 1)
        self.assertGreater(len(lines[0]), 2)

    def test_a_thinned_shape_cutting_a_corner_adds_nothing(self):
        index = {}
        self.assertEqual(len(raillines.merge([east(46.0, 5)], index)), 1)
        self.assertEqual(raillines.merge([detour(400, along=1000)], index, raillines.THINNED_WANDER), [])

    def test_a_shared_index_adds_only_what_the_earlier_lines_lack(self):
        index = {}
        raillines.merge([east(46.0, 5)], index)
        self.assertEqual(raillines.merge([east(46.0, 5)], index), [])


class StretchTests(SimpleTestCase):
    def test_a_line_with_no_train_today_but_one_this_week_counts(self):
        """The Velenje and Ajdovščina lines on a Sunday and a holiday."""
        found = raillines.stretches([route(pattern(d0=[], d1=TRAIN))], {'p': shape(detailed(46.0))})
        self.assertEqual(len(found[SZ]), 1)

    def test_a_train_on_the_last_day_of_the_week_counts(self):
        last = f'd{raillines.DAYS - 1}'
        self.assertEqual(len(raillines.stretches([route(pattern(**{last: TRAIN}))], {'p': shape(detailed(46.0))})[SZ]), 1)

    def test_a_pattern_with_no_train_all_week_does_not_count(self):
        self.assertEqual(raillines.stretches([route(pattern(d0=[], d1=[]))], {'p': shape(detailed(46.0))}), {})

    def test_a_replacement_bus_does_not_count(self):
        bus = route(pattern(), name='BUS 18969', mode='RAIL')
        self.assertEqual(raillines.stretches([bus], {'p': shape(detailed(46.0))}), {})

    def test_a_pattern_without_a_shape_is_skipped(self):
        self.assertEqual(raillines.stretches([route(pattern())], {}), {})

    def test_stops_that_do_not_match_the_shape_are_skipped(self):
        self.assertEqual(raillines.stretches([route(pattern(stops=[HOME] * 4))], {'p': shape(detailed(46.0))}), {})

    def test_a_train_going_abroad_is_drawn_to_its_last_stop(self):
        found = raillines.stretches([route(pattern(stops=[HOME, HOME, AWAY]))], {'p': shape(detailed(46.0, 4))})
        self.assertAlmostEqual(length(found[SZ][0]), 4000, delta=20)

    def test_a_train_only_abroad_counts_for_nothing(self):
        self.assertEqual(raillines.stretches([route(pattern(stops=[AWAY] * 3))], {'p': shape(detailed(46.0))}), {})

    def test_patterns_are_asked_for_by_how_far_their_shape_can_be_trusted(self):
        sparse = {'p': shape(geometry.densify(east(46.0, 20), 1000))}  # more points than stops, 1 km apart
        unshaped = {'p': shape(east(46.0, 5))}  # as many points as stops or fewer, far apart
        self.assertEqual(raillines.stretches([route(pattern())], sparse), {})
        self.assertEqual(len(raillines.stretches([route(pattern())], sparse, 'thinned')[SZ]), 1)
        self.assertEqual(raillines.stretches([route(pattern())], unshaped, 'thinned'), {})
        self.assertEqual(len(raillines.stretches([route(pattern())], unshaped, 'unshaped')[SZ]), 1)


class UnshapedTests(SimpleTestCase):
    """LP 4208 through the Bohinj valley: its stops joined by straight lines, across the mountain."""

    def test_a_straight_leg_between_stops_on_the_lines_is_not_drawn_however_far_it_cuts(self):
        index = {}
        curve = geometry.densify([[14.5, 46.0], [14.55, 46.05], [14.6, 46.0]], 100)  # 5 km off the chord between its ends
        raillines.merge([curve], index)
        self.assertEqual(raillines.merge_unshaped([stops(curve[0], curve[-1])], index), [])

    def test_a_leg_to_a_stop_no_line_reaches_is_drawn(self):
        index = {}
        raillines.merge([detailed(46.0)], index)
        out = raillines.merge_unshaped([stops([14.5, 46.0], [14.5, 46.05])], index)
        self.assertEqual(len(out), 1)
        self.assertGreater(length(out[0]), 5000)

    def test_a_leg_drawn_to_a_stop_no_line_reaches_follows_the_track(self):
        index = {}
        raillines.merge([detailed(46.0)], index)
        # The track to the lone stop bends 1 km east of the straight leg on its way north.
        bend = [[14.5, 46.0], [14.5 + 1000 * METRE_X, 46.025], [14.5, 46.05]]
        track = railtrack.Track([bend])
        (out,) = raillines.merge_unshaped([stops([14.5, 46.0], [14.5, 46.05])], index,
                                          lambda a, b: track.between([a['lon'], a['lat']], [b['lon'], b['lat']]))
        self.assertEqual(track.strays(out), [])
        self.assertGreater(max(x for x, _ in out), 14.5 + 900 * METRE_X)

    def test_a_leg_between_stops_other_lines_reach_is_drawn_along_its_own_track(self):
        # Ormož - Središče: no shape, and a line at each end, so the straight-leg rule alone left a hole between them.
        a, b = [14.5, 46.0], [14.56, 46.0]
        index = {}
        raillines.merge([[[14.5, 45.97], a], [b, [14.56, 45.97]]], index)
        self.assertEqual(raillines.merge_unshaped([stops(a, b)], index), [])  # no track known: the old rule
        track = railtrack.Track([[a, [14.53, 46.004], b]])
        (out,) = raillines.merge_unshaped([stops(a, b)], index, lambda one, two: track.between(a, b))
        self.assertGreater(length(out), 4500)
        self.assertTrue(track.lies(out))

    def test_two_legs_meeting_a_station_on_different_tracks_keep_both_their_ends(self):
        three = stops([14.5, 46.0], [14.51, 46.0], [14.52, 46.0])
        ways = [[[14.5, 46.0], [14.51, 46.0]], [[14.51, 46.0004], [14.52, 46.0004]]]
        with mock.patch.object(raillines.feed_shapes, 'peek', return_value=None):
            line = raillines.shape_from_others(three, lambda a, b: ways[0] if a == [14.5, 46.0] else ways[1])
        self.assertEqual(line, ways[0] + ways[1])

    def test_a_train_with_only_its_stops_borrows_from_shapes_still_being_loaded(self):
        a, b = stops([14.5, 46.0], [14.52, 46.0])
        a, b = {**a, 'name': 'A'}, {**b, 'name': 'B'}
        coords = [[14.5, 46.0], [14.505, 46.004], [14.51, 46.004], [14.515, 46.004], [14.52, 46.0]]
        shapes = {'x': {'coords': coords, 'cum': geometry.cumulative(coords), 'distances': geometry.stop_distances(coords, [a, b]),
                        'stops': [raillines.sz.station_key('A'), raillines.sz.station_key('B')]}}
        with mock.patch.object(raillines.feed_shapes, 'peek', return_value=None):
            line = raillines.shape_from_others([a, b], None, shapes)
        self.assertEqual(len(line), len(coords))

    def test_operators_keep_their_own_stretches(self):
        routes = [route(pattern('p')), route(pattern('q'), agency='IJPP:INTL-HZPP')]
        found = raillines.stretches(routes, {'p': shape(detailed(46.0)), 'q': shape(detailed(46.0))})
        self.assertEqual(sorted(found), [SZ, 'IJPP:INTL-HZPP'])


LENDAVA = {'gtfsId': 'IJPP:INTL-7900070', 'name': 'Lendava / Lendva'}
MURSKO = {'gtfsId': 'IJPP:INTL-7800106', 'name': 'Mursko Središće'}
# R 7353 in the feed, 2026-11-01: from Lendava south over the Mura into Croatia.
TO_CROATIA = [[16.44618, 46.55661], [16.44329, 46.51875], [16.44336, 46.5178], [16.44358, 46.51688], [16.44712, 46.50621]]


class BorderTests(SimpleTestCase):
    def test_the_border(self):
        for name, lon, lat, inside in (('Ljubljana', 14.51, 46.05, True), ('Lendava', 16.44618, 46.55661, True), ('Koper', 13.73, 45.55, True),
                                       ('Mursko Središće', 16.44712, 46.50621, False), ('Graz', 15.44, 47.07, False),
                                       ('Zagreb', 15.98, 45.81, False), ('Trieste', 13.77, 45.65, False), ('Budapest', 19.04, 47.5, False)):
            with self.subTest(name):
                self.assertEqual(border.contains(lon, lat), inside)


class InternationalStopTests(SimpleTestCase):
    def test_slovenias_own_international_stop_is_at_home_and_the_border_point_is_not(self):
        self.assertFalse(abroad.is_abroad_stop(LENDAVA['name'], LENDAVA['gtfsId']))
        self.assertTrue(abroad.is_abroad_stop(MURSKO['name'], MURSKO['gtfsId']))
        self.assertTrue(abroad.is_abroad_stop('Hodos Drzavna meja', 'IJPP:INTL-7943778'))


class QueryTests(SimpleTestCase):
    def test_it_asks_for_each_day_of_the_week_by_date(self):
        query = raillines._query(DAY)
        self.assertIn('d0: tripsForDate(serviceDate: "20261101")', query)
        self.assertIn('d7: tripsForDate(serviceDate: "20261108")', query)
        self.assertNotIn('d8:', query)


@AS_DRAWN
class LoadTests(SimpleTestCase):
    def load(self, routes, shapes):
        client = mock.Mock()
        client.query.return_value = {'routes': routes}
        with (mock.patch.object(raillines.scheduled, 'service_day', return_value=DAY),
              mock.patch.object(raillines, 'otp', return_value=client),
              mock.patch.object(raillines.feed_shapes, 'get', return_value=mock.Mock(value=shapes)),
              mock.patch.object(raillines, 'merge', wraps=raillines.merge) as merge):
            return raillines._load(), merge

    def setUp(self):
        raillines._built.update(key=None, lines=[])

    def test_the_merge_runs_again_only_when_the_stretches_change(self):
        first, merge = self.load([route(pattern())], {'p': shape(detailed(46.0))})
        self.assertEqual(merge.call_count, 1)
        again, merge = self.load([route(pattern())], {'p': shape(detailed(46.0))})
        self.assertEqual(merge.call_count, 0)
        self.assertIs(first, again)
        self.assertEqual(first[0]['operatorId'], SZ)
        self.assertEqual(first[0]['id'], f'{SZ}#0')
        self.assertGreaterEqual(len(first[0]['geometry']), 2)

    def test_a_stretch_only_a_thinned_or_unshaped_pattern_runs_is_still_drawn(self):
        shapes = {'a': shape(detailed(46.0)), 'b': shape(geometry.densify(east(46.2, 20), 1000)), 'c': shape(east(46.4, 5), 2)}
        lines, _ = self.load([route(pattern('a'), pattern('b'), pattern('c', stops=[HOME] * 2))], shapes)
        self.assertEqual(len(lines), 3)
        self.assertEqual(len({line['id'] for line in lines}), 3)

    def test_a_track_two_operators_share_is_one_line_of_the_busier_one(self):
        routes = [route(pattern('a'), pattern('b')), route(pattern('c'), agency='IJPP:INTL-HZPP')]
        shapes = {'a': shape(detailed(46.0)), 'b': shape(detailed(46.0)[::-1]), 'c': shape(detailed(46.0))}
        lines, _ = self.load(routes, shapes)
        self.assertEqual([line['operatorId'] for line in lines], [SZ])

    def test_a_train_going_abroad_is_drawn_to_its_last_station(self):
        coords = geometry.densify(TO_CROATIA, 100)
        cum = geometry.cumulative(coords)
        half = cum[-1] / 2
        near_half = geometry.slice_between(coords, cum, 0, half)
        shapes = {'home': {'coords': near_half, 'cum': geometry.cumulative(near_half), 'distances': [0, half]},
                  'out': {'coords': coords, 'cum': cum, 'distances': [0, half, cum[-1]]}}
        home = {'code': 'home', 'stops': [HOME, HOME], 'd1': TRAIN}
        out = {'code': 'out', 'stops': [HOME, HOME, MURSKO], 'd1': TRAIN}
        lines, _ = self.load([route(home, out)], shapes)
        self.assertAlmostEqual(sum(length(line['geometry']) for line in lines), cum[-1], delta=120)
        self.assertFalse(all(border.contains(*p) for line in lines for p in line['geometry']))

    def test_a_shape_ending_short_of_its_terminus_is_drawn_on_to_the_station(self):
        coords = geometry.densify(TO_CROATIA, 100)
        cum = geometry.cumulative(coords)
        station = [coords[-1][0] + 160 / raillines._KX, coords[-1][1]]  # 160 m past where the feed's shape ends
        out = {'code': 'out', 'stops': [HOME, HOME, MURSKO], 'd1': TRAIN}
        shapes = {'out': {'coords': coords, 'cum': cum, 'distances': [0, cum[-1] / 2, cum[-1]], 'ends': [coords[0], station]}}
        [line] = raillines.stretches([route(out)], shapes)[SZ]
        self.assertEqual(line[-1], station)


class FeedShapeTests(SimpleTestCase):
    """A long international train's shape as the feed gives it, not thinned to 400 points as the moving trains' are."""

    def shapes(self, coords: list, stops: list) -> dict:
        client = mock.Mock()
        client.query.return_value = {'routes': [{'patterns': [
            {'code': 'ic', 'patternGeometry': {'points': mapping.encode_polyline(coords)}, 'stops': [{'lat': s[1], 'lon': s[0]} for s in stops]}]}]}
        with mock.patch.object(raillines, 'otp', return_value=client):
            return raillines._load_shapes()

    def test_a_long_winding_shape_keeps_its_detail_and_counts_as_detailed(self):
        # 300 km winding gently every 300 m, as Koper - Hodos does: the thinning cut such corners by hundreds of metres.
        coords = [[14.0 + k * 300 * METRE_X, 46.0 + (40 * METRE if k % 2 else 0)] for k in range(1000)]
        stops = [coords[0], coords[500], coords[-1]]
        shape = self.shapes(coords, stops)['ic']
        self.assertGreater(len(shape['coords']), geometry.MAX_POINTS)
        self.assertEqual(raillines._kind(shape, [HOME] * 3), 'detailed')
        self.assertEqual(len(shape['distances']), 3)

    def test_a_pattern_without_a_shape_is_its_stops(self):
        stops = [[14.5, 46.0], [14.6, 46.0], [14.7, 46.1]]
        shape = self.shapes([], stops)['ic']
        self.assertEqual(shape['coords'], stops)
        self.assertEqual(raillines._kind(shape, [HOME] * 3), 'unshaped')
