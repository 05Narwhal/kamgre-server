"""The proof of the waiting rule (train_waits.py, KG4 T2): what counts as a case and as right, what knew what when,
the nightly record, the gate and the command."""
from datetime import date, datetime, timedelta
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase

from prestop_api import raillayout, trainwaits
from prestop_api.tests.test_trainwaits import LINE, m
from prestop_statistics import blocks, train_waits as tw
from prestop_statistics.models import TrainDay, TrainWaitDay

DAY = date(2026, 11, 5)


def run(number, *calls):
    return {'number': number, 'stops': [{'id': f'IJPP:{p}', 'name': p, 'arr': m(a), 'dep': m(d)} for p, a, d in calls]}


RUNS = {'1': run('1', ('A', 0, 0), ('C', 10, 10)), '2': run('2', ('D', 0, 0), ('C', 8, 11), ('A', 21, 21))}


def rows(late=8, measured=8, replaced='none'):
    def row(number, delays):
        return {'stops': [{'id': s['id'], 'delay': None if d is None else m(d)} for s, d in zip(RUNS[number]['stops'], delays)],
                'canceled': False, 'replaced': replaced}
    return {'1': row('1', [late, late]), '2': row('2', [0, 0, measured])}


def judged(**kwargs):
    return tw.judge(LINE, DAY, tw.trains_of(RUNS, rows(**kwargs)))


class Cases(TestCase):
    def test_right_within_3_min_and_wrong_beyond_either_way(self):
        for measured, hits in ((8, 1), (5, 1), (11, 1), (4, 0), (12, 0), (0, 0)):
            got = judged(measured=measured)
            self.assertEqual((got['cases'], got['hits']), (1, hits), measured)
        self.assertEqual(got['detail'][0], {'train': '2', 'for': '1', 'point': 'C', 'predicted': m(8), 'measured': 0, 'right': False})

    def test_never_reported_afterwards_is_not_scored(self):
        got = judged(measured=None)
        self.assertEqual((got['cases'], got['unscored']), (0, 1))

    def test_a_small_wait_is_no_case(self):
        self.assertEqual(judged(late=3)['detail'], [])

    def test_no_hindsight(self):
        # Train 1 is first heard of at C, at 10 + 8: train 2 left C at 11, so nothing could be said then.
        data = rows()
        data['1']['stops'][0]['delay'] = None
        self.assertEqual(tw.judge(LINE, DAY, tw.trains_of(RUNS, data))['detail'], [])

    def test_a_replaced_train_is_left_out(self):
        data = rows()
        data['1']['replaced'] = 'part'
        self.assertEqual(tw.judge(LINE, DAY, tw.trains_of(RUNS, data))['detail'], [])


class Stored(TestCase):
    def setUp(self):
        patch = mock.patch.object(raillayout, 'layout', return_value=LINE)
        patch.start()
        self.addCleanup(patch.stop)
        tw._nightly.update(day=None, todo=[])

    def day_of(self, day, cases, hits, version=trainwaits.RULE):
        TrainWaitDay.objects.create(day=day, version=version, cases=cases, hits=hits)

    def test_record_needs_the_days_timetable_and_known_replacements(self):
        self.assertIsNone(tw.record(DAY, runs={}, rows=rows()))  # OTP no longer has it
        self.assertFalse(TrainWaitDay.objects.exists())
        self.assertEqual(tw.record(DAY, runs=RUNS, rows=rows(replaced=None))['cases'], 0)
        self.assertEqual(tw.record(DAY, runs=RUNS, rows=rows())['cases'], 1)
        self.assertEqual(TrainWaitDay.objects.get().hits, 1)

    def test_the_gate(self):
        today = date(2026, 11, 30)
        for i in range(1, 14):
            self.day_of(today - timedelta(days=i), 8, 8)
        self.assertFalse(tw.gate(today)['open'])  # 13 days, 104 cases
        self.day_of(today - timedelta(days=14), 8, 0)
        got = tw.gate(today)
        self.assertEqual((got['cases'], got['days'], got['open']), (112, 14, True))  # 93 %
        self.day_of(today - timedelta(days=15), 8, 0)
        self.assertFalse(tw.gate(today)['open'])  # 87 %
        TrainWaitDay.objects.filter(hits=0).update(version=trainwaits.RULE - 1)  # an older rule's days say nothing
        self.assertEqual(tw.gate(today)['cases'], 104)
        self.assertFalse(tw.gate(today + timedelta(days=tw.KEEP_DAYS))['cases'])

    def test_nightly_judges_stored_days_once_and_survives_a_bad_one(self):
        for day in (DAY, DAY - timedelta(days=1)):
            TrainDay.objects.create(service_date=day, number='1', route_id='r', trip_id='t', stops=[], replaced='none')
        self.day_of(DAY - timedelta(days=100), 1, 1)

        def timetable(day):
            if day != DAY:
                raise OSError('OTP has no such day')
            return RUNS

        now = datetime(2026, 11, 6, 5, tzinfo=blocks._tz()).timestamp()
        with mock.patch.object(tw.train_stays, 'timetable', side_effect=timetable):
            self.assertEqual(list(tw.nightly(now)), [DAY.isoformat()])  # one day a poll
            self.assertEqual(TrainWaitDay.objects.count(), 1)
            self.assertIsNone(tw.nightly(now + 60))  # the bad one
            self.assertIsNone(tw.nightly(now + 120))
            self.assertEqual(tw.train_stays.timetable.call_count, 2)
        self.assertEqual(list(TrainWaitDay.objects.values_list('day', flat=True)), [DAY])  # and the old one is gone

    def test_status_and_backtest_commands(self):
        self.day_of(date.today() - timedelta(days=1), 4, 3)
        out = StringIO()
        call_command('train_waits', '--status', stdout=out)
        self.assertIn('not shown to riders', out.getvalue())
        self.assertIn('3 of 4, 75%', out.getvalue())
        TrainDay.objects.create(service_date=DAY, number='1', route_id='r', trip_id='t', replaced='none',
                                stops=[{'id': 'IJPP:A', 'time': 0, 'delay': 0}, {'id': 'IJPP:C', 'time': 600, 'delay': 0}])
        out = StringIO()
        call_command('train_waits', '--backtest', stdout=out)
        self.assertIn('approximate', out.getvalue())
        self.assertEqual(TrainWaitDay.objects.count(), 1)
