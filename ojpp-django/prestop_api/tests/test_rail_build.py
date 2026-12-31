"""scripts/build-slovenia-rail.py: how OpenStreetMap's ways become the track file. Skipped where the script is not (the
public copy of the backend)."""
import importlib.util
from unittest import SkipTest

from django.test import SimpleTestCase

from prestop_api import geometry, railtrack

SCRIPT = railtrack.DATA.parents[4] / 'scripts' / 'build-slovenia-rail.py'
KX = railtrack._KX


def at(x: float, y: float) -> dict:
    """Metres east and north of a point near Ljubljana, as Overpass gives a node's place."""
    return {'lon': 14.5 + x / KX, 'lat': 46.0 + y / geometry.KY}


def way(i: int, *points: tuple, **tags) -> dict:
    return {'id': i, 'geometry': [at(*p) for p in points],
            'tags': {'railway': 'rail', 'usage': 'main', 'ref': '50', **{k.replace('__', ':'): v for k, v in tags.items()}}}


class BuildTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if not SCRIPT.exists():
            raise SkipTest('the web app is not beside the backend')
        spec = importlib.util.spec_from_file_location('build_slovenia_rail', SCRIPT)
        cls.build = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.build)

    def test_an_untagged_double_line_is_run_on_the_left(self):
        # Both drawn west to east: going east the left track is the northern one.
        north = way(1, (0, 4), (500, 4), passenger_lines='2')
        south = way(2, (0, 0), (500, 0), passenger_lines='2')
        self.assertEqual(self.build.directions([north, south]), {1: 1, 2: -1})

    def test_a_line_tagged_as_run_on_the_right_stays_so_where_a_stretch_is_not_tagged(self):
        ways = [way(1, (0, 4), (500, 4), railway__preferred_direction='backward'),
                way(2, (0, 0), (500, 0), railway__preferred_direction='forward'),
                way(3, (500, 4), (900, 4)), way(4, (500, 0), (900, 0))]
        self.assertEqual(self.build.directions(ways), {1: -1, 2: 1, 3: -1, 4: 1})

    def test_single_track_another_line_beside_and_a_big_stations_numbered_track_run_either_way(self):
        single = way(1, (0, 0), (500, 0), passenger_lines='1')
        other = way(2, (0, 4), (500, 4), passenger_lines='2', ref='20')
        platforms = [way(3, (0, 50), (500, 50), railway__track_ref='3', ref=None),
                     way(4, (0, 55), (500, 55), railway__track_ref='4', ref=None)]
        self.assertEqual(self.build.directions([single, other, *platforms]), {1: 0, 2: 0, 3: 0, 4: 0})

    def test_tracks_end_at_a_switch_and_two_that_only_cross_run_straight_on(self):
        ways = [way(1, (0, 0), (100, 0), (200, 0)), way(2, (100, -50), (100, 0), (100, 50))]
        found = self.build.segments(ways, {})
        middle = self.build.node_of(at(100, 0))
        self.assertEqual(len(self.build.chains(found, set())), 4)  # a joint: four tracks end there
        crossed = self.build.chains(found, {middle})
        self.assertEqual(sorted(len(line) for line, *_ in crossed), [3, 3])
        self.assertNotIn(middle, {end for line, *_ in crossed for end in (line[0], line[-1])})
