"""Rules of what is in Slovenia and what is abroad (abroad, border): see tests/rules.py."""
import json
import tempfile
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase
from hypothesis import given
from hypothesis import strategies as st

from prestop_api import abroad, border

from .rules import cases

RINGS = json.loads(border.DATA.read_text(encoding='utf-8'))['rings']
HOME = [('Ljubljana', 'IJPP:1122804'), ('Dobova', 'IJPP:1122711'), ('Sežana', 'IJPP:1122995'), ('Koper Koper', 'IJPP:1122861')]
ABROAD = [('Zagreb Glavni kolodvor', 'IJPP:INTL-7800020'), ('Wien Hbf', 'IJPP:INTL-8103000'), ('Gorizia Stazione (I)', 'IJPP:1'),
          ('Villa Opicina', 'IJPP:INTL-8300200')]


def every_edge(lon: float, lat: float) -> bool:
    """The plain ray test over the whole border."""
    inside = False
    for ring in RINGS:
        for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
            if (y1 > lat) != (y2 > lat) and lon < (x2 - x1) * (lat - y1) / (y2 - y1) + x1:
                inside = not inside
    return inside


points = st.tuples(st.floats(13.2, 16.8), st.floats(45.2, 47.1))


class BorderRules(SimpleTestCase):
    # A point is inside Slovenia or outside it: what the banded test says is what a walk over every edge says.
    @cases(200)
    @given(points)
    def test_the_border_test_agrees_with_a_walk_over_the_whole_border(self, point):
        self.assertEqual(border.contains(*point), every_edge(*point))

    # ...and the same whatever way the border is walked: from any point of a ring, in either direction.
    @cases(10)
    @given(st.integers(0, 10_000), st.booleans(), st.lists(points, min_size=20, max_size=20))
    def test_the_answer_does_not_depend_on_how_the_border_is_walked(self, turn, backwards, asked):
        rings = []
        for ring in RINGS:
            open_ring = ring[:-1] if ring[0] == ring[-1] else ring
            k = turn % len(open_ring)
            walked = open_ring[k:] + open_ring[:k]
            walked = walked[::-1] if backwards else walked
            rings.append([*walked, walked[0]])
        expected = [border.contains(*p) for p in asked]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'ring.json'
            path.write_text(json.dumps({'rings': rings}), encoding='utf-8')
            with mock.patch.object(border, 'DATA', path):
                border._bands.cache_clear()
                try:
                    self.assertEqual([border.contains(*p) for p in asked], expected)
                finally:
                    border._bands.cache_clear()

    # A trip with a stop in Slovenia is shown to its real ends: the stretch at home runs from its first stop here to its
    # last, and it names a place abroad exactly on the sides where it goes on.
    @cases(60)
    @given(st.lists(st.sampled_from(HOME + ABROAD), min_size=1, max_size=8))
    def test_a_trip_touching_slovenia_keeps_its_real_ends(self, stops):
        name, stop_id = (lambda s: s[0]), (lambda s: s[1])
        at_home = [i for i, s in enumerate(stops) if s in HOME]
        self.assertEqual(abroad.touches_slovenia(stops, name, stop_id), bool(at_home))
        a, b, comes, goes = abroad.trim(stops, name, stop_id)
        if not at_home:
            self.assertEqual((a, b, comes, goes), (0, 0, None, None))
            return
        self.assertEqual((a, b), (at_home[0], at_home[-1] + 1))
        self.assertEqual(comes, abroad.place(stops[0][0]) if stops[0] in ABROAD else None)
        self.assertEqual(goes, abroad.place(stops[-1][0]) if stops[-1] in ABROAD else None)
