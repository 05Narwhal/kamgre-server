import json
import math
from unittest import mock

from django.test import SimpleTestCase

from prestop_api import border, geometry, railtrack, scheduled

from .shared_track import shared_track

KX = railtrack._KX


def at(x: float, y: float) -> list:
    """Metres east and north of a point near Ljubljana, as [lon, lat]."""
    return [14.5 + x / KX, 46.0 + y / geometry.KY]


def arch(radius: float = 2000) -> list:
    """Track curving north in a half circle from (-radius, 0) to (radius, 0)."""
    return [at(-radius * math.cos(math.pi * k / 60), radius * math.sin(math.pi * k / 60)) for k in range(61)]


def straight(km: float = 6) -> list:
    return [at(0, 0), at(km * 1000, 0)]


def worst(track: railtrack.Track, line: list) -> float:
    return max(track.distance(*railtrack._xy(p), 5000) for p in geometry.densify(line, 10))


class FollowTests(SimpleTestCase):
    def test_a_shape_abroad_where_the_files_have_no_track_is_left_as_it_is_and_noted(self):
        track = railtrack.Track([straight()])
        line = [[15.44, 47.07], [15.60, 47.40]]  # in Austria, far from the track
        self.assertIs(track.follow(line), line)
        self.assertEqual(track.left, [line])

    def test_a_shape_on_the_track_is_kept_as_it_is(self):
        track = railtrack.Track([straight()])
        line = [at(500, 8), at(5500, 8)]
        self.assertIs(track.follow(line), line)

    def test_stops_joined_by_a_straight_line_are_taken_along_the_curving_track(self):
        track = railtrack.Track([arch()])
        chord = [at(-2000, 0), at(2000, 0)]
        self.assertGreater(worst(track, chord), 1900)
        followed = track.follow(chord)
        self.assertLess(worst(track, followed), railtrack.OFF)
        self.assertGreater(geometry.cumulative(followed)[-1], 6000)  # the half circle, 6.3 km, not the 4 km chord

    def test_a_shape_on_an_abandoned_alignment_is_put_on_the_track_in_use(self):
        # North of Maribor most shapes still run 500 m off the new line, through the old Pekel tunnel.
        track = railtrack.Track([straight()])
        old = [at(0, 0), at(2000, 0), at(2500, 500), at(3500, 500), at(4000, 0), at(6000, 0)]
        followed = track.follow(old)
        self.assertLess(worst(track, followed), railtrack.CLOSE)
        self.assertAlmostEqual(geometry.cumulative(followed)[-1], 6000, delta=30)

    def test_no_hook_where_a_shape_drifting_off_joins_the_track_again(self):
        track = railtrack.Track([straight()])
        drift = [at(0, 0), at(1500, 0), at(2500, 60), at(3500, 60), at(4500, 0), at(6000, 0)]
        line = [railtrack._xy(p) for p in track.follow(drift)]
        for a, b, c in zip(line, line[1:], line[2:]):
            # every step goes on east: none turns back towards where the line came from
            self.assertGreater((b[0] - a[0]) * (c[0] - b[0]) + (b[1] - a[1]) * (c[1] - b[1]), 0)

    def test_where_the_track_has_a_gap_the_shape_stays_and_is_noted(self):
        # A line OpenStreetMap does not have yet: there is no way along the track, so the feed's shape is all there is.
        track = railtrack.Track([[at(0, 0), at(2000, 0)], [at(4000, 0), at(6000, 0)]])
        line = [at(0, 0), at(2000, 0), at(3000, 300), at(4000, 0), at(6000, 0)]
        followed = track.follow(line)
        self.assertGreater(worst(track, followed), 250)
        self.assertEqual(len(track.left), 1)

    def test_a_much_longer_way_round_is_another_line_and_is_not_taken(self):
        # Track only round a 20 km loop: a shape cutting 1 km across it is not put on the loop.
        loop = [at(0, 0), at(0, 10_000), at(1000, 10_000), at(1000, 0)]
        track = railtrack.Track([loop, [at(-3000, 0), at(0, 0)], [at(1000, 0), at(4000, 0)]])
        line = [at(-3000, 0), at(0, 0), at(500, 300), at(1000, 0), at(4000, 0)]
        self.assertLess(geometry.cumulative(track.follow(line))[-1], 8000)

    def test_a_station_beside_the_track_at_the_end_starts_the_line_on_the_track(self):
        track = railtrack.Track([straight()])
        followed = track.follow([at(0, 100), at(3000, 0), at(6000, 0)])
        self.assertLess(worst(track, followed), railtrack.OFF)

    def test_a_shape_starting_far_from_any_track_is_left_as_it_is_there(self):
        track = railtrack.Track([straight()])
        followed = track.follow([at(0, 400), at(3000, 0), at(6000, 0)])
        self.assertGreater(worst(track, followed), 300)


def abroad(x: float, y: float) -> list:
    """Metres east and north of a point in Austria."""
    return [15.5 + x / KX, 47.2 + y / geometry.KY]


class AbroadTests(SimpleTestCase):
    def track(self) -> railtrack.Track:
        return railtrack.Track([[abroad(-2000 * math.cos(math.pi * k / 60), 2000 * math.sin(math.pi * k / 60)) for k in range(61)]])

    def test_a_straight_piece_of_a_shape_is_replaced_by_the_way_along_the_track(self):
        # Treviso - Conegliano and the others are filed as one straight piece per station leg.
        track = self.track()
        followed = track.follow([abroad(-2000, 0), abroad(2000, 0)])
        self.assertTrue(track.lies(followed))
        self.assertGreater(geometry.cumulative(followed)[-1], 6000)
        self.assertEqual(track.left, [])

    def test_a_dense_shape_off_the_track_is_left_as_it_is(self):
        # Another line, which the file may not hold: only straight pieces are replaced.
        track = self.track()
        line = geometry.densify([abroad(-2000, 0), abroad(2000, 0)], 100)
        self.assertIs(track.follow(line), line)

    def test_a_straight_piece_does_not_swallow_the_next_one(self):
        # A - B 8 km and B - C 40 km, B beside the track, no track at C: A - B still has its way.
        track = railtrack.Track([[abroad(0, 0), abroad(4000, 1500), abroad(8000, 0)]])
        line = [abroad(0, 0), abroad(8000, 50), abroad(8000, 40_000)]
        followed = track.follow(line)
        self.assertGreater(max(p[1] for p in followed[:-1]), abroad(0, 1400)[1])  # along the bend, not straight
        self.assertEqual(followed[-1], line[-1])
        self.assertEqual(track.left, [[line[1], line[2]]])

    def test_a_straight_piece_alone_is_replaced_when_the_stretch_around_it_has_no_way(self):
        # Beyond the piece the shape leaves for a line the files lack: the piece itself still has its way.
        track = railtrack.Track([[abroad(0, 0), abroad(1000, 400), abroad(2000, 0)]])
        away = [abroad(2000 + 100 * k, 60 + 100 * k) for k in range(20)]
        followed = track.follow([abroad(0, 0), *away])
        self.assertGreater(max(p[1] for p in followed[:30]), abroad(0, 300)[1])
        self.assertEqual(followed[-1], away[-1])
        self.assertEqual(track.left, [])

    def test_a_chain_of_short_straight_pieces_beside_the_track_is_replaced_together(self):
        track = railtrack.Track([[abroad(0, 0), abroad(3000, 0)]])
        line = [abroad(0, 0), abroad(1000, 200), abroad(2000, 200), abroad(3000, 0)]
        followed = track.follow(line)
        self.assertTrue(track.lies(followed))
        self.assertEqual(track.left, [])

    def test_between_two_stations(self):
        track = self.track()
        self.assertGreater(geometry.cumulative(track.between(abroad(-2000, 60), abroad(2000, 0)))[-1], 6000)
        self.assertIsNone(track.between(abroad(-2000, 0), abroad(2000, 900)))  # no track at the second

    def test_between_does_not_take_a_much_longer_way_round(self):
        track = railtrack.Track([[abroad(0, 0), abroad(0, 9000), abroad(500, 9000), abroad(500, 0)]])
        self.assertIsNone(track.between(abroad(0, 0), abroad(500, 0)))


class KeyTests(SimpleTestCase):
    def test_two_stations_kept_as_having_no_way_stay_so_for_a_point_a_few_centimetres_away(self):
        a, b = [15.4400001, 47.07], [15.60, 47.40]
        with mock.patch.object(railtrack, '_stored', return_value=[[15.44, 47.07], b]):
            self.assertIsNone(railtrack.between(a, b))

    def test_only_lines_abroad_are_stored_under_the_abroad_file_too(self):
        inland = [at(0, 0), at(1000, 0)]
        outside = [[15.44, 47.07], [15.60, 47.40]]
        before = [railtrack.store_key(inland), railtrack.store_key(outside)]
        with mock.patch.dict(railtrack._version, abroad='another file'):
            self.assertEqual(railtrack.store_key(inland), before[0])
            self.assertNotEqual(railtrack.store_key(outside), before[1])


    def test_a_new_way_of_working_lines_out_stores_every_line_anew(self):
        inland = [at(0, 0), at(1000, 0)]
        before = railtrack.store_key(inland)
        with mock.patch.object(railtrack, 'RULES', railtrack.RULES + 1), mock.patch.dict(railtrack._version, value=None, abroad=None):
            self.assertNotEqual(railtrack.store_key(inland), before)


class JoinTests(SimpleTestCase):
    """Tracks are joined only where one ends on the other, and a way never reverses at such a joint."""

    def test_two_tracks_side_by_side_without_a_switch_are_not_joined(self):
        # A double line: 4 m apart is no way from one track to the other.
        track = railtrack.Track([[at(0, 0), at(1500, 0)], [at(1400, 4), at(3000, 4)]])
        self.assertIsNone(track.between(at(0, 0), at(3000, 4)))

    def test_a_way_goes_through_a_switch_but_never_back_from_it(self):
        stem = [at(0, 0), at(1000, 0)]
        straight_on = [at(1000, 0), at(2000, 0)]
        aside = [at(1000, 0), at(1300, 30), at(2000, 400)]
        track = railtrack.Track([stem, straight_on, aside])
        self.assertIsNotNone(track.between(at(0, 0), at(2000, 400)))
        # From one branch into the other the train would have to reverse at the switch.
        self.assertIsNone(track.between(at(2000, 0), at(2000, 400), 5000))


class CheckTests(SimpleTestCase):
    def test_a_long_chord_where_the_track_curves_is_reported(self):
        track = railtrack.Track([arch()])
        chord = [at(-2000, 0), at(2000, 0)]
        self.assertEqual(track.chords(chord), [chord])
        (stray,) = track.strays(chord)
        self.assertGreater(stray['length'], 3000)
        self.assertGreater(stray['worst'], 1900)

    def test_a_long_straight_on_straight_track_is_not_a_chord(self):
        track = railtrack.Track([straight(12)])
        line = [at(0, 5), at(12_000, 5)]  # Pragersko - Hoce runs 11.7 km straight
        self.assertEqual(track.chords(line), [])
        self.assertEqual(track.strays(line), [])

    def test_a_short_wobble_is_not_a_chord_but_a_stray_all_the_same(self):
        track = railtrack.Track([straight()])
        line = [at(0, 0), at(2000, 0), at(2200, 160), at(2400, 0), at(6000, 0)]
        self.assertEqual(track.chords(line), [])
        self.assertEqual(len(track.strays(line)), 1)


def stop(x: float, y: float = 0, ref: str = '') -> dict:
    lon, lat = at(x, y)
    return {'gtfsId': f'T:{x:.0f},{y:.0f}{ref}', 'lon': lon, 'lat': lat}


class MatchTests(SimpleTestCase):
    """One way on the track from a train's first station to its last (Track.match)."""

    def double(self) -> railtrack.Track:
        """A double line 3 km east, its tracks 4.5 m apart, trains keeping left: eastbound on the northern one."""
        return railtrack.Track([[at(0, 4.5), at(3000, 4.5)], [at(0, 0), at(3000, 0)]], oneway=[1, -1])

    def offsets(self, line: list) -> set:
        """How far north each stored point lies, in half metres."""
        return {round((p[1] - 46.0) * geometry.KY * 2) / 2 for p in line}

    def test_each_direction_takes_the_left_track_wherever_the_feed_drew_the_shape(self):
        east = [at(0, -20), at(3000, -20)]  # 20 m south of both tracks, as the feed's shapes lie beside them
        line, gaps = self.double().match(east, [stop(0), stop(1500), stop(3000)])
        self.assertEqual((self.offsets(line), gaps), ({4.5}, []))
        back = [at(3000, 30), at(0, 30)]  # and 25 m north of them
        line, gaps = self.double().match(back, [stop(3000), stop(1500), stop(0)])
        self.assertEqual((self.offsets(line), gaps), ({0.0}, []))

    def station(self) -> railtrack.Track:
        """A single line with a three track station between two switches: track 1 straight through, 2 and 3 north."""
        def loop(y: float) -> list:
            return [at(1000, 0), at(1100, y), at(1900, y), at(2000, 0)]
        return railtrack.Track([[at(0, 0), at(1000, 0)], [at(1000, 0), at(2000, 0)], [at(2000, 0), at(3000, 0)], loop(8), loop(16)],
                               refs={1: '1', 3: '2', 4: '3'}, service=[3, 4])

    def test_a_train_calls_on_its_platform_and_otherwise_stays_on_the_straight_track(self):
        stops = [stop(0), stop(1500, 8), stop(3000)]
        guide = [at(0, 9), at(3000, 9)]  # the feed's shape lies beside track 2
        line, _ = self.station().match(guide, stops, {1: '3'})
        self.assertEqual(max(self.offsets(line)), 16.0)  # by its usual track, through the switches
        line, _ = self.station().match(guide, stops)
        self.assertEqual(self.offsets(line), {0.0})

    def test_a_branch_off_the_other_track_is_reached_by_the_crossover_not_by_running_wrong_side_all_the_way(self):
        # Eastbound on the northern track to the crossover at 1000, onto the southern one, where the branch leaves it.
        north = [[at(0, 4.5), at(1000, 4.5)], [at(1000, 4.5), at(3000, 4.5)]]
        south = [[at(0, 0), at(1060, 0)], [at(1060, 0), at(1500, 0)], [at(1500, 0), at(3000, 0)]]
        cross = [at(1000, 4.5), at(1060, 0)]
        branch = [at(1500, 0), at(1800, -20), at(2500, -200)]
        track = railtrack.Track([*north, *south, cross, branch], oneway=[1, 1, -1, -1, -1, 0, 0], service=[5])
        line, gaps = track.match([at(0, 0), at(1500, 0), at(1800, -20), at(2500, -200)], [stop(0), stop(2500, -200)])
        self.assertEqual(gaps, [])
        first = [p for p in line if (p[0] - 14.5) * KX < 900]
        self.assertEqual(self.offsets(first), {4.5})

    def test_a_train_that_turns_back_at_a_station_does_so_and_nowhere_else(self):
        # A - switch - B at the line's end, then back over the switch to C on the branch.
        track = railtrack.Track([[at(0, 0), at(1000, 0)], [at(1000, 0), at(2000, 0)], [at(1000, 0), at(700, 30), at(0, 400)]])
        guide = [at(0, 0), at(2000, 0), at(1000, 0), at(700, 30), at(0, 400)]
        line, gaps = track.match(guide, [stop(0), stop(2000), stop(0, 400)])
        self.assertEqual(gaps, [])
        self.assertAlmostEqual(geometry.cumulative(line)[-1], 2000 + 1000 + 1093, delta=30)
        # Passing the switch without a call at B, there is no way onto the branch from A: the stretch keeps the shape.
        line, gaps = track.match([at(0, 0), at(950, 0), at(700, 30), at(0, 400)], [stop(0), stop(0, 400)])
        self.assertLess(geometry.cumulative(line)[-1], 2200)

    def test_where_the_track_is_missing_only_that_piece_keeps_the_shape_and_is_listed(self):
        track = railtrack.Track([[at(0, 0), at(4000, 0)], [at(5000, 0), at(12_000, 0)]])
        line, gaps = track.match([at(0, 10), at(12_000, 10)], [stop(0), stop(12_000)])
        self.assertEqual(len(gaps), 1)
        west, east = gaps[0]
        self.assertGreater((west[0] - 14.5) * KX, 1900)
        self.assertLess((east[0] - 14.5) * KX, 7100)
        self.assertLess(max(track.distance(*railtrack._xy(p), 100) for p in line if (p[0] - 14.5) * KX > 7100), 0.5)

    def test_a_shape_is_put_on_the_track_only_by_the_shapes_pass_and_then_read_by_everyone(self):
        kept: dict = {}
        shape, stops = [at(0, 10), at(3000, 10)], [stop(0), stop(3000)]
        with mock.patch.object(railtrack, '_stored', kept.get), mock.patch.object(railtrack, '_store', kept.__setitem__), \
                mock.patch.object(railtrack, '_on_track', lambda abroad, work: work(self.double())):
            self.assertIsNone(railtrack.matched(shape, stops))
            with railtrack.computing() as lacking:
                made = railtrack.matched(shape, stops)
            self.assertEqual((railtrack.matched(shape, stops), lacking), (made, []))
            self.assertIsNone(railtrack.matched(shape, stops, {1: '2'}))  # another platform is another line
        self.assertEqual(self.offsets(made), {4.5})


class LoaderTests(SimpleTestCase):
    def test_a_loader_works_out_no_way_the_pass_has_not_stored(self):
        stops = [{'gtfsId': 'a', 'name': 'A', 'lon': 14.5, 'lat': 46.0}, {'gtfsId': 'b', 'name': 'B', 'lon': 14.52, 'lat': 46.0}]
        raw = [[14.5, 46.0], [14.505, 46.001], [14.51, 46.001], [14.515, 46.001], [14.52, 46.0]]
        with mock.patch.object(railtrack, '_stored', return_value=None), \
                mock.patch.object(railtrack.Track, 'follow', side_effect=AssertionError('follow')), \
                mock.patch.object(railtrack.Track, 'match', side_effect=AssertionError('match')), \
                mock.patch.object(railtrack, 'along', side_effect=AssertionError('along')):
            entry = scheduled._rail_entry(raw, stops)
        self.assertFalse(entry['matched'])
        self.assertEqual(entry['coords'], [raw[0], raw[1], raw[3], raw[4]])  # the feed's own, thinned


class FileTests(SimpleTestCase):
    def test_the_track_file_is_small_credits_openstreetmap_and_stays_in_slovenia(self):
        self.assertLess(railtrack.DATA.stat().st_size, 400 * 1024)
        data = json.loads(railtrack.DATA.read_text(encoding='utf-8'))
        self.assertIn('OpenStreetMap contributors', data['source'])
        points = [p for flat in data['tracks'] for p in railtrack._decode(flat)]
        self.assertGreater(len(points), 5000)
        self.assertEqual([p for p in points if not border.contains(*p)], [])

    def test_the_track_reaches_the_main_stations(self):
        track = shared_track()
        for name, lon, lat in [('Ljubljana', 14.5132, 46.0582), ('Zidani Most', 15.1686, 46.0842), ('Maribor', 15.6563, 46.5616),
                               ('Koper', 13.7470, 45.5436), ('Jesenice', 14.0548, 46.4367)]:
            self.assertLess(track.distance(*railtrack._xy([lon, lat]), 500), 300, name)
