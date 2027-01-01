"""The check that every bus is drawn on its road (roadcheck.py): its faults on a few made-up roads."""
from django.test import SimpleTestCase

from prestop_api import geometry, roadcheck

LON_M, LAT_M = 1 / 77_180, 1 / 110_574


def at(east: float, north: float) -> list:
    return [14.5 + east * LON_M, 46.1 + north * LAT_M]


# A two-way street, and a divided road 12 m apart: the southern carriageway runs east, the northern one west.
STREET = ([at(0, 0), at(1000, 0)], 0)
SOUTH = ([at(0, 500), at(1000, 500)], roadcheck.ONE_WAY)
NORTH = ([at(1000, 512), at(0, 512)], roadcheck.ONE_WAY)


def check(ways: list, line: list, stops: list | tuple = ()) -> list[dict]:
    return roadcheck.check(roadcheck.Roads.of(ways), line, stops)


class FaultTests(SimpleTestCase):
    def test_a_line_on_its_road_has_none(self):
        self.assertEqual(check([STREET], [at(0, 1), at(1000, -1)]), [])
        self.assertEqual(check([SOUTH, NORTH], [at(0, 500), at(1000, 500)]), [])
        self.assertEqual(check([SOUTH, NORTH], [at(1000, 512), at(0, 512)]), [])

    def test_beside_the_road_is_off_it(self):
        [fault] = check([STREET], [at(0, 0), at(400, 0), at(500, 15), at(600, 0), at(1000, 0)])
        self.assertEqual(fault['kind'], 'off')
        self.assertAlmostEqual(fault['value'], 15, delta=1)

    def test_a_station_yard_and_the_way_to_a_stop_off_every_road_are_no_fault(self):
        line = [at(0, 0), at(500, 0), at(500, 40), at(500, 0), at(1000, 0)]
        station = {**dict(zip(('lon', 'lat'), at(500, 40))), 'name': 'Nova Gorica AP'}
        farm = {**dict(zip(('lon', 'lat'), at(500, 40))), 'name': 'Pri kmetiji'}
        self.assertEqual(check([STREET], line, [station]), [])
        self.assertEqual(check([STREET], line, [farm]), [])
        self.assertIn('off', [f['kind'] for f in check([STREET], line)])
        elsewhere = [at(0, 0), at(200, 0), at(250, 15), at(300, 0), at(1000, 0)]
        self.assertEqual([f['kind'] for f in check([STREET], elsewhere, [station])], ['off'])
        # Beside a stop off the road, a stretch that does not get to it is off like any other.
        beside = [at(0, 0), at(440, 0), at(470, 15), at(480, 0), at(1000, 0)]
        self.assertEqual([f['kind'] for f in check([STREET], beside, [farm])], ['off'])

    def test_a_farm_track_counts_only_where_the_feeds_own_line_runs_along_it(self):
        village = [(STREET[0], 0), ([at(200, 0), at(300, 40), at(700, 40), at(800, 0)], roadcheck.TRACK)]
        line = [at(0, 0), at(200, 0), at(300, 40), at(700, 40), at(800, 0), at(1000, 0)]
        roads = roadcheck.Roads.of(village)
        self.assertEqual(roadcheck.check(roads, line, feed=line), [])
        beside = [at(0, 0), at(1000, 0)]  # the feed keeps to the road: the track is a wrong turning
        self.assertEqual([f['kind'] for f in roadcheck.check(roads, line, feed=beside)], ['off'])

    def test_the_other_carriageway_is_the_wrong_one(self):
        [fault] = check([SOUTH, NORTH], [at(0, 512), at(1000, 512)])
        self.assertEqual(fault['kind'], 'wrong')
        self.assertGreater(fault['length'], 900)

    def test_a_crossing_one_way_street_is_not_driven_against(self):
        crossing = ([at(500, -100), at(500, 100)], roadcheck.ONE_WAY)
        self.assertEqual(check([STREET, crossing], [at(1000, 0), at(0, 0)]), [])

    def test_out_and_straight_back_is_a_turn_back_but_not_at_a_stop(self):
        side = ([at(500, 0), at(500, 40)], 0)
        line = [at(0, 0), at(500, 0), at(500, 40), at(500, 0), at(1000, 0)]
        self.assertEqual([f['kind'] for f in check([STREET, side], line)], ['back'])
        stop = dict(zip(('lon', 'lat'), at(500, 40)))
        self.assertEqual(check([STREET, side], line, [stop]), [])

    def test_a_turn_back_the_feed_makes_too_is_the_buses_way(self):
        side = ([at(500, 0), at(500, 40)], 0)
        line = [at(0, 0), at(500, 0), at(500, 40), at(500, 0), at(1000, 0)]
        roads = roadcheck.Roads.of([STREET, side])
        [turn] = roadcheck.check(roads, line, feed=[at(0, 3), at(505, 3), at(505, 45), at(503, 2), at(1000, 2)])
        self.assertTrue(turn['own'])
        [turn] = roadcheck.check(roads, line, feed=[at(0, 3), at(1000, 3)])
        self.assertNotIn('own', turn)

    def test_only_the_roads_beside_the_lines_are_loaded(self):
        far = ([at(0, 5000), at(1000, 5000)], 0)
        line = [at(0, 0), at(1000, 0)]
        roads = roadcheck.Roads(
            [(round(a[1] * 1e7), round(a[0] * 1e7), round(b[1] * 1e7), round(b[0] * 1e7), 0, 1)
             for way, _ in (STREET, far) for a, b in zip(way, way[1:])], [line])
        self.assertEqual(len(roads.flags), 1)
        self.assertEqual(roadcheck.check(roads, geometry.densify(line, 30)), [])
