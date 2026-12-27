"""Rules of the GTFS import (gtfs_import): see prestop_api/tests/rules.py."""
from django.test import SimpleTestCase
from hypothesis import given
from hypothesis import strategies as st

from prestop_api.tests.rules import cases
from prestop_data.gtfs_import import parse_gtfs_time


class ImportRules(SimpleTestCase):
    # A time past 24:00 is stored as the clock time it is on the next morning (the stored field holds no day).
    @cases(120)
    @given(st.integers(0, 71), st.integers(0, 59), st.integers(0, 59))
    def test_a_time_past_24_reads_the_same_on_the_clock(self, h, m, s):
        stored = parse_gtfs_time(f'{h:02}:{m:02}:{s:02}')
        self.assertEqual((stored.hour, stored.minute, stored.second), (h % 24, m, s))
