"""A usual day's delays by the hour (usual.py, KG5 R1)."""
from datetime import date, datetime, timedelta, timezone

from django.test import SimpleTestCase, TestCase, override_settings

from prestop_statistics import usual
from prestop_statistics.models import TripDelay, TripStops
from prestop_statistics.rollup import SZ_OPERATOR

TODAY = date(2026, 3, 18)  # a Wednesday with no holiday near it
NOON = 12 * 3600
LOCMEM = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache', 'LOCATION': 'usual-tests'}}


def stops(*times, name='Kranj'):
    return [[i + 1, f'IJPP:{100 + i}', name, at] for i, at in enumerate(times)]


class BinTests(SimpleTestCase):
    def test_early_each_minute_and_the_tail(self):
        self.assertEqual([usual.bin_of(d) for d in (-600, -60, -59, 0, 59, 60, 179, 180, 300, 899, 900, 86_400)],
                         [0, 0, 1, 1, 1, 2, 3, 4, 6, 15, 16, 16])


class CountTests(SimpleTestCase):
    def count(self, rows, stops_of):
        found = usual.count_day(rows, stops_of)
        return {mode: {hour: {i: n for i, n in enumerate(row) if n} for hour, row in hours.items()} for mode, hours in found.items()}

    def test_a_vehicle_counts_once_an_hour_with_its_last_delay_there(self):
        rows = [('t', 'LPP:lpp', {'1': 0, '2': 200, '3': 600})]
        found = self.count(rows, {'t': ('bus', stops(NOON + 60, NOON + 1800, NOON + 3700))})
        self.assertEqual(found['buses'], {12: {4: 1}, 13: {11: 1}})

    def test_trains_apart_from_buses_and_szs_buses_in_neither(self):
        rows = [('rail', SZ_OPERATOR, {'1': 0}), ('replacement', SZ_OPERATOR, {'1': 900}), ('bus', 'LPP:lpp', {'1': 300}), ('boat', 'x:1', {'1': 0})]
        found = self.count(rows, {'rail': ('rail', stops(NOON)), 'replacement': ('bus', stops(NOON)), 'bus': ('bus', stops(NOON)), 'boat': ('ferry', stops(NOON))})
        self.assertEqual(found, {'trains': {12: {1: 1}}, 'buses': {12: {6: 1}}})

    def test_bad_records_are_left_out(self):
        rows = [('unknown trip', 'LPP:lpp', {'1': 0}), ('t', 'LPP:lpp', {'1': None, '2': 'x', '9': 60}), ('n', 'LPP:lpp', None), ('u', 'LPP:lpp', {'1': 60})]
        found = self.count(rows, {'t': ('bus', stops(NOON, NOON)), 'n': ('bus', stops(NOON)), 'u': ('bus', stops(None))})
        self.assertEqual(found, {'trains': {}, 'buses': {}})

    def test_a_call_after_midnight_is_not_counted_as_this_days(self):
        found = self.count([('t', 'LPP:lpp', {'1': 0, '2': 0})], {'t': ('bus', stops(23 * 3600 + 600, 24 * 3600 + 600))})
        self.assertEqual(list(found['buses']), [23])

    def test_yesterday_is_counted_only_once_the_night_is_over(self):
        self.assertEqual(usual.complete_from(datetime(2026, 3, 18, 0, 1, tzinfo=usual.LOCAL)), date(2026, 3, 17))
        self.assertEqual(usual.complete_from(datetime(2026, 3, 18, 4, 0, tzinfo=usual.LOCAL)), date(2026, 3, 18))


@override_settings(CACHES=LOCMEM)
class UsualTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        usual._memo.clear()
        self.addCleanup(usual._memo.clear)
        for i in range(10):
            TripStops.objects.create(trip_id=f't{i}', route_id='r', mode='rail', stops=stops(NOON), seen=TODAY)

    def day(self, day, delays):
        seen = datetime(day.year, day.month, day.day, 11, tzinfo=timezone.utc)
        TripDelay.objects.bulk_create([TripDelay(service_date=day, trip_id=f't{i}', route_id='r', operator_id=SZ_OPERATOR, direction='0',
                                                 stop_delays={'1': d}, first_seen=seen, last_seen=seen) for i, d in enumerate(delays)])

    def warm(self):
        while usual.warm(TODAY, budget=30):
            pass

    def test_three_days_say_nothing_about_a_usual_one(self):
        for weeks in (1, 2, 3):
            self.day(TODAY - timedelta(weeks=weeks), [0] * 10)
        self.warm()
        self.assertIsNone(usual.usual(TODAY, 12))

    def test_shares_of_the_same_kind_of_day_at_that_hour(self):
        for weeks in (1, 2, 3, 4):
            self.day(TODAY - timedelta(weeks=weeks), [0] * 8 + [400] * 2)
            self.day(TODAY - timedelta(weeks=weeks, days=-3), [2000] * 10)  # the Saturday of that week
        self.warm()
        found = usual.usual(TODAY, 12)
        self.assertEqual((found['kind'], found['hour'], found['trains']['days']), ('workday', 12, 4))
        self.assertEqual((found['trains']['shares'][1], found['trains']['shares'][7]), (0.8, 0.2))
        self.assertEqual(len(found['trains']['shares']), usual.BINS)
        self.assertNotIn('buses', found)
        self.assertIsNone(usual.usual(TODAY, 3))

    def test_a_thin_hour_of_a_day_is_not_counted_and_older_than_eight_weeks_is_not_asked(self):
        for weeks in (1, 2, 3):
            self.day(TODAY - timedelta(weeks=weeks), [0] * 10)
        self.day(TODAY - timedelta(weeks=4), [0] * 7)
        self.day(TODAY - timedelta(weeks=9), [0] * 10)
        self.warm()
        self.assertIsNone(usual.usual(TODAY, 12))

    def test_the_week_has_each_weekdays_share_on_time_and_nothing_where_little_is_known(self):
        for weeks in (1, 2, 3):
            self.day(TODAY - timedelta(weeks=weeks), [0] * 8 + [400] * 2)          # Wednesdays
            self.day(TODAY - timedelta(weeks=weeks, days=1), [0] * 6)              # Tuesdays: 18 vehicles, too few
        for weeks in (1, 2):
            self.day(TODAY - timedelta(weeks=weeks, days=2), [0] * 10)             # Mondays: two days, too few
        self.assertIsNone(usual.week(TODAY))  # nothing is reckoned by a request
        self.warm()
        usual._memo.clear()
        found = usual.week(TODAY)
        self.assertEqual([len(found['trains']), {len(row) for row in found['trains']}], [7, {24}])
        self.assertEqual(found['trains'][2][12], 0.8)
        self.assertEqual([found['trains'][0][12], found['trains'][1][12], found['trains'][2][3]], [None, None, None])
        self.assertNotIn('buses', found)

    def test_a_holiday_on_a_working_day_says_nothing_about_that_weekday(self):
        today = date(2026, 5, 13)  # 27 April, a Monday, is a holiday
        for monday in (date(2026, 4, 27), date(2026, 4, 20), date(2026, 4, 13)):
            self.day(monday, [900] * 10 if monday == date(2026, 4, 27) else [0] * 10)
        while usual.warm(today, budget=30):
            pass
        self.assertIsNone(usual.week(today))  # without the holiday only two Mondays are left

    def test_a_request_reckons_nothing_and_each_day_is_reckoned_once(self):
        for weeks in (1, 2, 3, 4):
            self.day(TODAY - timedelta(weeks=weeks), [0] * 10)
        with self.assertNumQueries(0):
            self.assertIsNone(usual.usual(TODAY, 12))
        self.assertEqual(usual.warm(TODAY, budget=0), 1)  # a round stops when its time is up
        self.warm()
        with self.assertNumQueries(0):
            self.assertEqual(usual.warm(TODAY), 0)
