"""The checked-in track (data/slovenia_rail.json and rail_abroad.json) has no hole: every station leg of the trains that
call in Slovenia has a way along it. scripts/scan-rail-lines.py scans the drawn lines against OpenStreetMap itself."""
import json
import math

from django.test import SimpleTestCase

from prestop_api import geometry, railtrack

WINDOW = 30.0   # m: the direction of a way is taken over stretches this long ...
TURN = 80.0     # degrees: ... and turning this much from one to the next is a way that doubles back, or a bridge taken as a switch


def turns(way: list) -> list:
    cum = geometry.cumulative(way)
    points = [railtrack._xy(geometry.point_at(way, cum, k * WINDOW)) for k in range(int(cum[-1] // WINDOW) + 1)]
    out = []
    for p, q, r in zip(points, points[1:], points[2:]):
        ax, ay, bx, by = q[0] - p[0], q[1] - p[1], r[0] - q[0], r[1] - q[1]
        size = math.hypot(ax, ay) * math.hypot(bx, by)
        if size > 100 and (ax * bx + ay * by) / size < math.cos(math.radians(TURN)):
            out.append(q)
    return out


class RailDataTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.data = json.loads(railtrack.ABROAD.read_text(encoding='utf-8'))
        cls.track = railtrack.load()

    def test_every_station_leg_has_a_way_along_the_track(self):
        wrong = []
        for name_a, ax, ay, name_b, bx, by, metres in self.data['legs']:
            way = self.track.between([ax, ay], [bx, by])
            if not way:
                wrong.append(f'{name_a} - {name_b}: no way')
            elif abs(geometry.cumulative(way)[-1] - metres) > 0.1 * metres + 300:
                wrong.append(f'{name_a} - {name_b}: {geometry.cumulative(way)[-1]:.0f} m, built as {metres}')
            elif turns(way):
                wrong.append(f'{name_a} - {name_b}: turns back')
        self.assertEqual(wrong, [])

    def test_the_legs_that_had_holes_are_among_them(self):
        legs = {(row[0], row[3]) for row in self.data['legs']}
        for leg in (('Obrež', 'Središče'), ('Udine', 'Gorizia Centrale'), ('Treviso Centrale', 'Conegliano'), ('Pordenone', 'Udine')):
            with self.subTest(leg):
                self.assertTrue(leg in legs or leg[::-1] in legs)

    def test_the_file_abroad_is_small_and_credits_openstreetmap(self):
        self.assertLess(railtrack.ABROAD.stat().st_size, 200 * 1024)
        self.assertIn('OpenStreetMap contributors', self.data['source'])
