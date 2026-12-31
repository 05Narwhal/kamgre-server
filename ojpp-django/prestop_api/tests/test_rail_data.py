"""The checked-in track (data/slovenia_rail.json and rail_abroad.json) has no hole: every station leg of the trains that
call in Slovenia has a way along it. scripts/scan-rail-lines.py scans the drawn lines against OpenStreetMap itself."""
import csv
import json
import math

from django.test import SimpleTestCase

from prestop_api import border, geometry, raillines, railtrack

from .shared_track import shared_track

WINDOW = 30.0   # m: the direction of a way is taken over stretches this long ...
TURN = 80.0     # degrees: ... and turning this much from one to the next is a way that doubles back, or a bridge taken as a switch


class Cells:
    """Lines as points every 10 m, to ask which of them comes close to a place."""

    def __init__(self, lines: list, cell: float = 150.0):
        self.cell, self.grid = cell, {}
        for n, line in enumerate(lines):
            self.add(line, n)

    def add(self, line: list, n: int) -> None:
        for p in geometry.densify(line, 10):
            x, y = railtrack._xy(p)
            self.grid.setdefault((int(x // self.cell), int(y // self.cell)), []).append((x, y, n))

    def near(self, p: list, radius: float, skip: int | None = None) -> int | None:
        """A line within `radius` of `p`."""
        x, y = railtrack._xy(p)
        cx, cy, span = int(x // self.cell), int(y // self.cell), math.ceil(radius / self.cell)
        for i in range(cx - span, cx + span + 1):
            for j in range(cy - span, cy + span + 1):
                for px, py, n in self.grid.get((i, j), ()):
                    if n != skip and (px - x) ** 2 + (py - y) ** 2 <= radius * radius:
                        return n
        return None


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
        cls.track = shared_track()
        cls.ways, cls.drawn, cls.cells = {}, [], []

    def way(self, k: int):
        """The k-th station leg along the track, worked out once for all the rules here."""
        if k not in self.ways:
            _, ax, ay, _, bx, by, _ = self.data['legs'][k]
            self.ways[k] = self.track.between([ax, ay], [bx, by])
        return self.ways[k]

    def lines(self) -> list:
        """The lines the map draws from every station leg."""
        if not self.drawn:
            self.drawn.extend(raillines.merge([self.way(k) for k in range(len(self.data['legs']))], min_length=0))
        return self.drawn

    def drawn_cells(self) -> Cells:
        if not self.cells:
            self.cells.append(Cells(self.lines()))
        return self.cells[0]

    # No drawn line has a gap: every station leg has a line along all of it (T3's holes, as a rule over the data).
    def test_every_station_leg_has_a_line_along_all_of_it(self):
        drawn = self.drawn_cells()
        bare = [(row[0], row[3]) for k, row in enumerate(self.data['legs'])
                if any(drawn.near(p, raillines.WANDER + 10) is None for p in geometry.densify(self.way(k), 25))]
        self.assertEqual(bare, [])

    # No track is drawn twice: only where a line leaves or joins another does it run along it.
    def test_no_track_is_drawn_twice(self):
        earlier, twice = Cells([]), []
        for n, line in enumerate(self.lines()):
            points = geometry.densify(line, 10)
            length = geometry.cumulative(points)
            doubled = 10 * sum(1 for p, s in zip(points, length) if 100 < s < length[-1] - 100 and earlier.near(p, 20) is not None)
            if doubled > 100:
                twice.append((n, doubled, points[len(points) // 2]))
            earlier.add(line, n)
        self.assertEqual(twice, [])

    # No line breaks off in the open: each of its ends is on another line, or at a station.
    def test_every_line_ends_on_another_line_or_at_a_station(self):
        drawn = self.drawn_cells()
        stations = Cells([[row[1:3], row[1:3]] for row in self.data['legs']] + [[row[4:6], row[4:6]] for row in self.data['legs']])
        loose = [p for n, line in enumerate(self.lines()) for p in (line[0], line[-1])
                 if stations.near(p, 300) is None and drawn.near(p, 40, skip=n) is None]
        self.assertEqual(loose, [])

    # No drawn line cuts straight across where the track curves (T3's shortcuts over 300 m).
    def test_no_drawn_line_is_a_straight_shortcut(self):
        self.assertEqual([c for line in self.lines() for c in self.track.chords(line, 300)], [])

    # A line that is on the track already is left as it is.
    def test_following_a_way_on_the_track_changes_nothing(self):
        self.assertEqual([row[0] + ' - ' + row[3] for k, row in enumerate(self.data['legs'])
                          if self.track.follow(self.way(k)) is not self.way(k)], [])

    # Two stations in Slovenia joined straight are taken along the track; where there is no way, that is noted.
    def test_a_straight_line_in_slovenia_is_taken_along_the_track_or_noted(self):
        silent = []
        for name_a, ax, ay, name_b, bx, by, _ in self.data['legs']:
            if not (border.contains(ax, ay) and border.contains(bx, by)):
                continue
            self.track.left.clear()
            if self.track.chords(self.track.follow([[ax, ay], [bx, by]]), 300) and not self.track.left:
                silent.append(f'{name_a} - {name_b}')
        self.assertEqual(silent, [])

    def test_every_station_leg_has_a_way_along_the_track(self):
        wrong = []
        for k, (name_a, _, _, name_b, _, _, metres) in enumerate(self.data['legs']):
            way = self.way(k)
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

    # R 7350 Varaždin - Čakovec was drawn straight: no feed pattern has the trains KamGre adds itself.
    def test_the_trains_kamgre_adds_follow_the_track(self):
        folder = railtrack.ABROAD.parent / 'gtfs' / 'IJPP'

        def table(name):
            with (folder / name).open(encoding='utf-8-sig', newline='') as file:
                return list(csv.DictReader(file))

        stops = {s['stop_id']: (s['stop_name'], [float(s['stop_lon']), float(s['stop_lat'])]) for s in table('stops.txt')}
        runs = {}
        for row in table('stop_times.txt'):
            runs.setdefault(row['trip_id'], []).append((int(row['stop_sequence']), row['stop_id']))
        legs = {}
        for run in runs.values():
            calls = [stops[i] for _, i in sorted(run)]
            legs.update({frozenset((a[0], b[0])): (a[1], b[1]) for a, b in zip(calls, calls[1:])})
        straight = {names for names, ends in legs.items() if not railtrack.between(*ends)}
        self.assertTrue(legs)
        # EN 1276 and 1277 only: Westbahnhof is a dead end, and no track is kept beyond Wien.
        self.assertEqual(straight, {frozenset(pair) for pair in (
            ('Wiener Neustadt Hbf', 'Wien Westbahnhof'), ('Wien Westbahnhof', 'Wien Meidling Bahnhof'), ('Wien Hbf', 'Bohumín'),
            ('Bohumín', 'Katowice'), ('Katowice', 'Warszawa Wschodnia'))})

    def test_the_file_abroad_is_small_and_credits_openstreetmap(self):
        self.assertLess(railtrack.ABROAD.stat().st_size, 200 * 1024)
        self.assertIn('OpenStreetMap contributors', self.data['source'])
