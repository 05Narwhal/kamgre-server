"""The check that every train is drawn as a train runs (linecheck.py): its faults on a small made-up track, and none on
real lines put on the real one."""
import json

from django.test import SimpleTestCase

from prestop_api import geometry, linecheck, railtrack
from prestop_api.management.commands import rail_check

from .shared_track import shared_track
from .test_railtrack import at, straight


def kinds(faults: list) -> list[str]:
    return [f['kind'] for f in faults]


def double() -> railtrack.Track:
    """Two tracks 4 m apart, the southern one run eastwards, the northern one westwards: trains keep left abroad of
    nowhere, here simply as the files' `oneway` says."""
    return railtrack.Track([[at(0, 4), at(3000, 4)], [at(0, 0), at(3000, 0)]], oneway=[1, -1])


class FaultTests(SimpleTestCase):
    def test_a_line_on_the_track_has_none(self):
        self.assertEqual(linecheck.check(railtrack.Track([straight(3)]), [at(0, 1), at(3000, 1)])[0], [])

    def test_beside_the_track_is_off_it(self):
        [fault] = linecheck.check(railtrack.Track([straight(3)]), [at(0, 0), at(1000, 0), at(1500, 20), at(2000, 0), at(3000, 0)])[0]
        self.assertEqual(fault['kind'], 'off')
        self.assertAlmostEqual(fault['value'], 20, delta=1)

    def test_a_hop_to_the_other_track_where_there_is_no_switch_is_a_jump(self):
        faults, _ = linecheck.check(double(), [at(0, 4), at(1000, 4), at(1100, 0), at(3000, 0)])
        self.assertIn('jump', kinds(faults))

    def test_a_corner_no_train_takes_is_a_turn_but_not_at_a_stop_it_turns_back_at(self):
        track = railtrack.Track([[at(0, 0), at(1000, 0)], [at(1000, 0), at(1000, 1000)]])
        line = [at(0, 0), at(1000, 0), at(1000, 1000)]
        self.assertEqual(kinds(linecheck.check(track, line)[0]), ['turn'])
        there_and_back = [at(0, 0), at(1000, 0), at(0, 0)]
        stop = [{'lon': at(1000, 0)[0], 'lat': at(1000, 0)[1]}]
        self.assertEqual(kinds(linecheck.check(track, there_and_back, stop)[0]), [])

    def test_the_other_track_of_a_double_line_is_the_wrong_side(self):
        faults, stats = linecheck.check(double(), [at(0, 0), at(3000, 0)])  # eastwards on the westbound one
        self.assertEqual(kinds(faults), ['wrong'])
        self.assertAlmostEqual(stats['wrong'], 3000, delta=20)
        self.assertEqual(linecheck.check(double(), [at(0, 4), at(3000, 4)])[0], [])

    def test_nothing_to_look_at(self):
        self.assertEqual(linecheck.check(double(), []), ([], {'length': 0.0, 'double': 0.0, 'wrong': 0.0}))
        self.assertEqual(linecheck.check(double(), [at(0, 0)])[0], [])


class RealLineTests(SimpleTestCase):
    """The quick form of `manage.py rail_check`: a few hard places on the real track."""

    def test_trains_put_on_the_real_track_pass(self):
        track = shared_track()
        ljubljana, zidani_most, maribor = [14.51194, 46.05832], [15.1717, 46.0853], [15.65942, 46.56436]
        pragersko, litija = [15.66334, 46.39731], [14.82406, 46.05781]
        for places in ((ljubljana, litija, zidani_most, pragersko, maribor), (maribor, pragersko, zidani_most, litija, ljubljana)):
            stops = [{'gtfsId': f'x:{n}', 'lon': p[0], 'lat': p[1]} for n, p in enumerate(places)]
            guide = [p for a, b in zip(places, places[1:]) for p in track.between(a, b)]
            line, gaps = track.match(guide, stops)
            line = geometry.simplify(line, len(line), railtrack.EXACT)
            faults, stats = linecheck.check(track, line, stops)
            self.assertEqual((gaps, faults), ([], []))
            self.assertGreater(stats['double'], 100_000)
            self.assertLess(stats['wrong'] / stats['double'], 0.01)


class WiderTests(SimpleTestCase):
    def test_the_trains_own_track_is_found_where_it_runs_far_from_the_other(self):
        # Two tunnels through a mountain: the westbound one 150 m north for a while. The shape runs through the other.
        west = [at(6000, 4), at(4500, 4), at(4000, 150), at(2000, 150), at(1500, 4), at(0, 4)]
        track = railtrack.Track([[at(-500, 0), at(0, 0)], [at(0, 0), at(6000, 0)], [at(6000, 0), at(6500, 0)],
                                 [at(6500, 0), at(6000, 4)], west, [at(0, 4), at(-500, 0)]], oneway=[0, 1, 0, 0, 1, 0])
        line, gaps = track.match([at(6500, 0), at(6000, 0), at(0, 0), at(-500, 0)])
        faults, stats = linecheck.check(track, line)
        self.assertEqual((gaps, faults, stats['wrong']), ([], [], 0.0))


class ReversalTests(SimpleTestCase):
    def test_a_stop_whose_point_lies_short_of_where_the_train_turns_round_has_no_gap(self):
        # Zalaegerszeg: in from the north, out the way it came; the stop's point 60 m short of the turning place.
        track = railtrack.Track([[at(0, 0), at(3000, 0)]])
        guide = [at(0, 0), at(3000, 0), at(0, 0)]
        stop = lambda x: {'lon': at(x, 0)[0], 'lat': at(x, 0)[1]}  # noqa: E731
        for x in (2940, 3000):
            stops = [stop(0), stop(x), stop(0)]
            line, gaps = track.match(guide, stops)
            self.assertEqual((gaps, linecheck.check(track, line, stops)[0]), ([], []))
            self.assertAlmostEqual(geometry.cumulative(line)[-1], 6000, delta=150)  # it may turn at the stop's point or at the end


class KnownTests(SimpleTestCase):
    def test_the_list_excuses_only_its_place_or_a_small_step_of_the_map_of_lines(self):
        listed = json.loads(rail_check.KNOWN.read_text(encoding='utf-8'))
        self.assertTrue(all(e['reason'] and (e['within'] <= 2000 if 'at' in e else e['lines'] == 'map') for e in listed))
        step = {'kind': 'off', 'at': at(0, 0), 'value': 6.0}
        self.assertTrue(rail_check.known(step, 'map of lines x#1', listed))
        self.assertIsNone(rail_check.known(step, 'LP 1 Ljubljana – Litija', listed))
        self.assertIsNone(rail_check.known({**step, 'value': 30.0}, 'map of lines x#1', listed))
        zurich = {'kind': 'off', 'at': [8.526, 47.368], 'value': 100.0}
        self.assertTrue(rail_check.known(zurich, 'EN 40414', listed))
        self.assertIsNone(rail_check.known({**zurich, 'kind': 'wrong'}, 'EN 40414', listed))


class JointTests(SimpleTestCase):
    def test_a_stop_right_at_a_switch_still_knows_its_tracks_number(self):
        track = railtrack.Track([[at(0, 0), at(500, 0)], [at(500, 0), at(1000, 0)], [at(500, 0), at(1000, 20)]], refs={0: '2'})
        joint = next(i for i in range(len(track.points)) if len(track.links[i]) == 3)
        other = next(i for i in range(len(track.points)) if len(track.links[i]) == 1 and track.points[i] == at(1000, 20))
        self.assertEqual(track._calls([joint, other], '2'), {joint: 0.0, other: railtrack.NOT_NAMED})
