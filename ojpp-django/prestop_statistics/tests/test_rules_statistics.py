"""Rules of the statistics and of the learned stays (aggregation, rollup, bus_rollup, stays, train_stays): see
prestop_api/tests/rules.py."""
import random
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase
from hypothesis import given
from hypothesis import strategies as st

from prestop_api.tests.rules import cases
from prestop_statistics import aggregation, bus_rollup, rollup, stays, train_stays

DAY = date(2026, 12, 7)
SEEN = datetime(2026, 12, 7, 6, tzinfo=timezone.utc)
trip_delays = st.lists(st.integers(-600, 3600), min_size=1, max_size=6)


class Rows:
    """Stands in for TripDelay.objects: every filter is the same rows."""

    def __init__(self, rows):
        self.rows = rows

    def filter(self, *a, **k):
        return self

    exclude = only = filter

    def __iter__(self):
        return iter(self.rows)


def stored(rows):
    return mock.patch('prestop_statistics.models.TripDelay.objects', Rows(rows))


class FigureRules(SimpleTestCase):
    # A day's figures are means over its trips: between the best and the worst of them, late never below 0, and the
    # order the trips come in changes nothing.
    @cases(120)
    @given(st.lists(st.lists(st.integers(-900, 3600), max_size=6), max_size=8), st.randoms(use_true_random=False))
    def test_a_days_figures_stay_within_its_trips(self, trips, order):
        out = aggregation.summarize(trips)
        kept = [t for t in trips if t]
        self.assertEqual((out['tripCount'], out['eventCount']), (len(kept), sum(map(len, kept))))
        if not kept:
            self.assertIsNone(out['meanSignedDelaySeconds'])
            self.assertIsNone(out['p95LateSeconds'])
            return
        every = [d for t in kept for d in t]
        self.assertTrue(min(every) - 0.05 <= out['meanSignedDelaySeconds'] <= max(every) + 0.05)
        for key in ('meanLateSeconds', 'p95LateSeconds'):
            self.assertTrue(0 <= out[key] <= max(0, max(every)) + 0.05, key)
        shuffled = [order.sample(t, len(t)) for t in order.sample(trips, len(trips))]
        self.assertEqual(aggregation.summarize(shuffled), out)

    # A share is between 0 and 1 and a median between the smallest and the largest value, whatever order they come in.
    @cases(200)
    @given(st.lists(st.integers(-900, 3600), min_size=1, max_size=30), st.randoms(use_true_random=False))
    def test_shares_and_medians_stay_within_bounds(self, values, order):
        self.assertTrue(0 <= aggregation._on_time(values) <= 1)
        self.assertTrue(min(values) <= aggregation._median(values) <= max(values))
        self.assertIn(aggregation.nearest_rank(values, 0.85), values)
        shuffled = order.sample(values, len(values))
        self.assertEqual((aggregation._on_time(shuffled), aggregation._median(shuffled)), (aggregation._on_time(values), aggregation._median(values)))

    # A day without a measurement says so with no figures, never with 0, and the coverage is a share of what was planned.
    @cases()
    @given(st.lists(st.tuples(st.integers(0, 5), trip_delays), max_size=12),
           st.dictionaries(st.tuples(st.integers(0, 5).map(lambda i: DAY + timedelta(i)), st.sampled_from(['0', '1'])), st.integers(0, 4), max_size=8))
    def test_a_day_without_measurements_has_no_figures(self, trips, planned):
        rows = [SimpleNamespace(service_date=DAY + timedelta(i), stop_delays=dict(enumerate(d))) for i, d in trips]
        with stored(rows):
            out = aggregation.daily_statistics('r', DAY, DAY + timedelta(5), 'all', 'observed', planned or None)
        self.assertEqual([o['date'] for o in out], [(DAY + timedelta(i)).isoformat() for i in range(6)])
        for day in out:
            self.assertEqual(day['status'] == 'available', day['tripCount'] > 0)
            if not day['tripCount']:
                self.assertIsNone(day['meanSignedDelaySeconds'])
                self.assertEqual(day['status'] == 'no_service', day['scheduledTripCount'] == 0)
            self.assertTrue(day['coverage'] is None or 0 <= day['coverage'] <= 1)

    # The order the recorded trips come in changes nothing of a route's reliability.
    @cases()
    @given(st.lists(st.tuples(st.integers(0, 20), st.sampled_from(['a', 'b', 'c']), trip_delays), max_size=20), st.randoms(use_true_random=False))
    def test_the_order_of_the_days_changes_nothing(self, trips, order):
        rows = [(DAY - timedelta(i), trip, SEEN - timedelta(i), sum(d) / len(d), sum(max(0, x) for x in d) / len(d)) for i, trip, d in trips]

        def reliability(rows):
            with mock.patch.object(aggregation, '_trip_rows', side_effect=lambda route, a, b: [r for r in rows if a <= r[0] <= b]), \
                    mock.patch.object(aggregation, 'trip_starts', return_value={'a': '07:10', 'b': '16:40'}):
                return aggregation.route_reliability('r', DAY)
        out = reliability(rows)
        self.assertEqual(reliability(order.sample(rows, len(rows))), out)
        self.assertTrue(out['onTimeShare'] is None or 0 <= out['onTimeShare'] <= 1)
        for hour in out['byHour']:
            signed = [r[3] for r in rows]
            self.assertTrue(min(signed) - 0.05 <= hour['medianDelaySeconds'] <= max(signed) + 0.05)  # given to a tenth


STOPS = {1: ('IJPP:1122804', 'Ljubljana'), 2: ('IJPP:1122995', 'Sežana'), 3: ('IJPP:1122711', 'Dobova'), 4: ('IJPP:INTL-7800020', 'Zagreb')}
runs = st.tuples(st.sampled_from(['LP 2001', 'LP 2002', 'RG 2003']), st.dictionaries(st.sampled_from(['1', '2', '3', '4']), st.integers(-300, 3600), max_size=4),
                 st.booleans())


def trip_info(name: str) -> dict:
    return {'route': f'IJPP:{name}', 'name': name, 'mode': 'RAIL', 'departure': 25_000, 'times': {p: 25_000 + p * 600 for p in STOPS}, 'stops': STOPS}


class RollupRules(SimpleTestCase):
    def trains(self, rows, info):
        with stored(rows):
            trains, stations, _ = rollup.build(DAY, trip_stops=lambda ids: {i: info[i] for i in ids}, day_tracks=lambda day: {}, plan=lambda day: None)
        return trains, stations

    # A train's figures lie within what was reported of it, its station's within the trains there, shares between 0
    # and 1, and the order the rows are read in changes nothing: also where one number ran twice.
    @cases(80)
    @given(st.lists(runs, max_size=6), st.randoms(use_true_random=False))
    def test_the_trains_of_a_day_do_not_depend_on_the_order_read(self, made, order):
        rows = [SimpleNamespace(trip_id=f't{i}', route_id=f'r{i}', operator_id=rollup.SZ_OPERATOR, stop_delays=delays, canceled=canceled, service_date=DAY)
                for i, (_, delays, canceled) in enumerate(made)]
        info = {f't{i}': trip_info(name) for i, (name, _, _) in enumerate(made)}
        trains, stations = self.trains(rows, info)
        self.assertEqual(len({t['number'] for t in trains}), len(trains))
        for t in trains:
            values = [s['delay'] for s in t['stops'] if s['delay'] is not None]
            if values:
                self.assertTrue(min(values) <= t['avg_delay'] <= max(values) == t['max_delay'])
                self.assertIn(t['final_delay'], values)
                self.assertTrue(0 <= t['on_time_share'] <= 1)
            else:
                self.assertEqual((t['avg_delay'], t['on_time_share']), (None, None))
        for s in stations:
            self.assertTrue(0 <= s['on_time_share'] <= 1)
            self.assertLessEqual(s['trains'], len(trains))
            self.assertTrue(all(0 <= on_time <= n for n, on_time, _ in s['hours'].values()))
        self.assertEqual(self.trains(order.sample(rows, len(rows)), info), (trains, stations))

    # Of two runs of one number that say as much, the one that was reported is kept, not one a bus ran unreported.
    def test_of_two_alike_runs_the_reported_one_is_kept(self):
        rows = [SimpleNamespace(trip_id='t1', route_id='r', operator_id=rollup.SZ_OPERATOR, stop_delays={}, canceled=False, service_date=DAY)]
        with mock.patch.object(rollup, 'replaced_runs', return_value={'t1': 'part', 't9': 'whole'}):
            trains, _ = self.trains(rows, {'t1': trip_info('LP 2001'), 't9': trip_info('LP 2001')})
        self.assertEqual([t['trip_id'] for t in trains], ['t1'])

    @cases(80)
    @given(st.lists(st.tuples(st.sampled_from(['a', 'b']), st.dictionaries(st.sampled_from(['1', '2', '3']), st.integers(-900, 3600), max_size=3),
                              st.booleans(), st.integers(0, 23)), max_size=10), st.randoms(use_true_random=False))
    def test_the_bus_lines_of_a_day_add_up(self, made, order):
        rows = [SimpleNamespace(trip_id=f't{i}', route_id=line, operator_id='LPP:1', stop_delays=delays, canceled=canceled,
                                first_seen=SEEN.replace(hour=hour)) for i, (line, delays, canceled, hour) in enumerate(made)]
        known = SimpleNamespace(mode='bus', stops=[(1, 's1', 'A', 600), (2, 's2', 'B', 4200), (3, 's3', 'C', 7800)])

        def build(rows):
            with stored(rows), mock.patch.object(bus_rollup, '_stops_of', side_effect=lambda ids: {i: known for i in ids}):
                return bus_rollup.build(DAY, routes={})[:2]
        lines, stations = build(rows)
        for line in lines:
            ran = [r for r in rows if r.route_id == line['route_id'] and not r.canceled and r.stop_delays]
            self.assertEqual((line['trips'], line['canceled']), (len(ran), sum(r.canceled for r in rows if r.route_id == line['route_id'])))
            self.assertTrue(0 <= line['on_time'] <= line['trips'] and 0 <= line['late'] <= line['trips'] - line['on_time'])
            self.assertTrue(0 <= line['delay_sum'])
            self.assertEqual(line['max_delay'], max([0, *(d for r in ran for d in r.stop_delays.values())]) if ran else None)
            self.assertEqual(sum(n for n, _, _ in line['hours'].values()), line['trips'])
        for s in stations:
            self.assertTrue(0 <= s['on_time_share'] <= 1)
        self.assertEqual(build(order.sample(rows, len(rows))), (lines, stations))


PREVIOUS = [('r1', 25_000, 'p'), ('r2', 26_000, 'p')]


@st.composite
def departures(draw):
    """What one departure was seen to continue from, a day after another; None: that day says nothing."""
    days = draw(st.lists(st.tuples(st.sampled_from([stays.CONTINUES, stays.DEPOT, None]), st.sampled_from(PREVIOUS)), max_size=25))
    return [stays.Obs(DAY + timedelta(i), 'F', ('r', 27_000, 'p'), origin, prev if origin == stays.CONTINUES else None, 26_900, 0, 0)
            for i, (origin, prev) in enumerate(days)]


@st.composite
def mostly_the_same(draw):
    """Several departures that mostly continue the same previous one: the histories `sure` is made of."""
    groups = {}
    for n in range(draw(st.integers(1, 5))):
        odd = draw(st.sets(st.integers(0, 29), max_size=3))
        groups[('workday', 'r', n)] = [stays.Obs(DAY + timedelta(i), 'F', ('r', n, 'p'), stays.CONTINUES, PREVIOUS[i in odd], 26_900, 0, 0)
                                       for i in range(draw(st.integers(0, 30)))]
    return groups


class StayRules(SimpleTestCase):
    # Nothing is called sure that the days before it missed: with the setting learned from the record, every day it
    # would have been called sure, it was.
    @cases(120)
    @given(st.one_of(mostly_the_same(), departures().map(lambda h: {('workday', 'r', 1): h})))
    def test_nothing_is_sure_that_the_record_missed(self, groups):
        setting = stays.tune(groups).get('F')
        if setting is None:
            return
        self.assertGreaterEqual(setting, stays.SURE_DAYS)
        for history in groups.values():
            for i, today in enumerate(history):
                before = stays.stats(history[:i])
                if today.origin and before and before.pattern == today.key[2] and stays.level(before, setting) == 'sure':
                    self.assertEqual(today.outcome, before.top)
            now = stays.stats(history)
            if now and stays.level(now, setting) == 'sure':  # ...and the latest days all agree with what it says
                self.assertEqual([o.outcome for o in history if o.origin][-setting:], [now.top] * setting)

    # A later day never changes what an earlier day was predicted from.
    @cases(120)
    @given(departures(), st.integers(0, 25))
    def test_a_later_day_never_changes_an_earlier_prediction(self, history, cut):
        whole = list(stays.points({'k': history}))
        early = list(stays.points({'k': history[:cut]}))
        self.assertEqual(early, whole[:len(early)])
        self.assertTrue(all(o.day >= history[cut].day for o, _ in whole[len(early):]) if cut < len(history) else early == whole)

    # The same for trains: a pair with one day against it is never sure or likely, the learned setting never missed, and
    # a later day changes no earlier prediction.
    @cases(120)
    @given(st.lists(st.lists(st.sampled_from([train_stays.AGREE] * 8 + [train_stays.CONTRADICT, train_stays.LATER, train_stays.SILENT]), max_size=25),
                    min_size=1, max_size=5), st.integers(0, 25))
    def test_no_train_stays_sure_past_a_miss(self, records, cut):
        groups = {(f'{n}', f'{n}b'): [(DAY + timedelta(i), result) for i, result in enumerate(r)] for n, r in enumerate(records)}
        setting = train_stays.tune(groups)
        for history in groups.values():
            outcomes = [r for _, r in history]
            if train_stays.CONTRADICT in outcomes:
                self.assertEqual(train_stays.level(outcomes, setting), '')
        if setting is not None:
            for _, result, prior in train_stays.points(groups):
                if train_stays.level(prior, setting) == 'sure':
                    self.assertNotEqual(result, train_stays.CONTRADICT)
        early = list(train_stays.points({k: h[:cut] for k, h in groups.items()}))
        whole = list(train_stays.points(groups))
        self.assertTrue(all(p in whole for p in early))
