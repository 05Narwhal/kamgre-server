"""R2 (from R1): today's run of a departure is not the other direction's, which leaves in the same minute."""
from datetime import date, timedelta

from django.test import TestCase
from django.utils import timezone

from prestop_statistics import stays
from prestop_statistics.models import VehicleTrip

DAY = date(2026, 12, 29)


def run(trip, pattern, seen=0, day=DAY):
    now = timezone.now() - timedelta(seconds=seen)
    VehicleTrip.objects.create(service_date=day, trip_id=trip, vehicle_id=f'v-{trip}', route_id='LPP:18', start=36000, end=37000,
                               end_delay=60, version=2, pattern=pattern, first_seen=now, last_seen=now)


class RunTodayTests(TestCase):
    def taken(self, pattern='', across=False):
        found = stays.run_today('LPP:18', 36000, DAY, pattern, across)
        return found and found['tripId']

    def test_the_other_direction_seen_last_is_not_taken(self):
        run('there', 'aaaa', seen=30)
        run('back', 'bbbb')
        self.assertEqual(self.taken('aaaa'), 'there')
        self.assertEqual(self.taken(), 'back')

    def test_only_the_other_direction_is_seen(self):
        run('back', 'bbbb')
        self.assertIsNone(self.taken('aaaa'))

    def test_a_stay_across_patterns_takes_a_changed_timetable_but_not_the_other_direction(self):
        run('new', 'cccc')
        self.assertEqual(self.taken('aaaa', across=True), 'new')
        run('yesterday-there', 'aaaa', day=DAY - timedelta(days=1))  # a pattern changed between days is not two directions
        self.assertEqual(self.taken('aaaa', across=True), 'new')
        run('yesterday-back', 'cccc', day=DAY - timedelta(days=1))  # two patterns in one minute of one day are
        self.assertIsNone(self.taken('aaaa', across=True))
