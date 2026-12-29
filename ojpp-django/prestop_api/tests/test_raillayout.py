"""Where the railway has one track and where trains can pass (raillayout.py and its data file)."""
from datetime import date

from django.test import SimpleTestCase

from prestop_api import raillayout

H = 3600


def made(tracks: dict | None = None, passing: dict | None = None, extra: list | None = None):
    """A line A - b - C - D (km 5 each); b is a halt, A, C and D pass."""
    passing = {'A': True, 'b': False, 'C': True, 'D': True, **(passing or {})}
    tracks = {'Ab': 1, 'bC': 1, 'CD': 1, **(tracks or {})}
    stretches = [{'id': s, 'a': s[0], 'b': s[1], 'km': 5.0, 'tracks': t} for s, t in tracks.items()] + (extra or [])
    return raillayout.Layout({'points': [{'id': p, 'stops': [p], 'passing': v} for p, v in passing.items()], 'stretches': stretches})


def train(*calls):
    return [(stop, at, at) for stop, at in calls]


class LayoutTests(SimpleTestCase):
    def test_a_block_runs_from_one_passing_place_to_the_next(self):
        way = made().way('A', 'D')
        self.assertEqual([(b['from'], b['to']) for b in made().blocks(way)], [('A', 'C'), ('C', 'D')])

    def test_the_same_block_has_one_id_in_both_directions(self):
        model = made()
        self.assertEqual(model.blocks(model.way('A', 'C'))[0]['id'], model.blocks(model.way('C', 'A'))[0]['id'])

    def test_unknown_is_never_one_track(self):
        for model in (made(tracks={'bC': None}), made(passing={'b': None})):
            self.assertEqual([(b['from'], b['to']) for b in model.blocks(model.way('A', 'D'))], [('C', 'D')])

    def test_works_make_a_stretch_unknown_only_while_they_last(self):
        model = made()
        model.stretches['Ab']['works'] = {'from': '2027-01-02', 'to': '2027-01-03'}
        self.assertIsNone(model.tracks('Ab', date(2027, 1, 3)))
        self.assertEqual(model.tracks('Ab', date(2027, 1, 4)), 1)
        self.assertIsNone(model.tracks('Ab'))  # no day given: not known to be open

    def test_two_ways_of_about_the_same_length_are_no_way(self):
        ring = [{'id': 'AE', 'a': 'A', 'b': 'E', 'km': 6.0, 'tracks': 1}, {'id': 'EC', 'a': 'E', 'b': 'C', 'km': 5.0, 'tracks': 1}]
        model = made(extra=ring)
        self.assertIsNone(model.way('A', 'C'))
        self.assertIsNotNone(model.way('C', 'D'))

    def test_two_opposite_trains_on_one_track_at_once_are_a_conflict(self):
        trains = [('1', train(('A', 0), ('b', 300), ('C', 600))), ('2', train(('C', 120), ('b', 420), ('A', 720)))]
        self.assertEqual([c['trains'] for c in made().conflicts(trains)], [('1', '2')])

    def test_a_train_that_can_wait_where_it_does_not_stop_is_no_conflict(self):
        # 2 runs D - A with no stop in between and 18 minutes to do it in: it can wait at C for 1.
        trains = [('1', train(('A', 0), ('C', 600))), ('2', train(('D', 0), ('A', 1080)))]
        self.assertEqual(made().conflicts(trains), [])

    def test_a_leg_to_a_stop_that_is_no_point_is_left_out(self):
        self.assertEqual(made().occupancy(train(('A', 0), ('nowhere', 600), ('C', 900))), [])


class DataTests(SimpleTestCase):
    """The file scripts/build-rail-layout.py wrote."""

    def setUp(self):
        self.model = raillayout.layout()
        self.ids = {p['name']: p['id'] for p in self.model.points.values()}

    def tracks(self, a: str, b: str, day=date(2027, 2, 1)) -> set:
        way = self.model.way(self.ids[a], self.ids[b])
        return {self.model.tracks(s, day) for s, _, _ in way}

    def test_every_stretch_has_a_count_or_says_why_not(self):
        for s in self.model.stretches.values():
            self.assertIn(s['tracks'], (1, 2, None), s['id'])
            self.assertTrue(s['tracks'] is not None or s.get('why'), s['id'])
            self.assertIn(s['a'], self.model.points)
            self.assertIn(s['b'], self.model.points)

    def test_the_double_and_single_lines_of_the_country(self):
        self.assertEqual(self.tracks('Zidani Most', 'Dobova'), {2})
        self.assertEqual(self.tracks('Celje', 'Pragersko'), {2})
        self.assertEqual(self.tracks('Divača', 'Sežana'), {2})
        for a, b in (('Kranj', 'Jesenice'), ('Maribor', 'Šentilj'), ('Pragersko', 'Ormož'), ('Grosuplje', 'Kočevje')):
            self.assertEqual(self.tracks(a, b), {1}, f'{a} - {b}')

    def test_the_line_being_rebuilt_is_unknown_until_the_works_end(self):
        self.assertEqual(self.tracks('Brezovica', 'Borovnica'), {None})
        self.assertEqual(self.tracks('Brezovica', 'Borovnica', date(2028, 1, 1)), {2})

    def test_halts_do_not_pass_trains_and_crossing_stations_without_stops_do(self):
        self.assertFalse(self.model.points[self.ids['Reteče']]['passing'])
        self.assertTrue(self.model.points[self.ids['Cvetkovci']]['passing'])
        self.assertEqual(self.model.points[self.ids['Cirkovce Polje']]['mainTracks'], 2)  # its row runs over a page's end
