"""Staying on the train (train_stays.py, spec 2026-10-31 H5–H7): candidates, what a day says, levels, the gate, the
nightly record and relearn, and joined trains from SŽ's notices. A synthetic week: a real pair, a coincidence, a class
mismatch and a replaced day."""
from datetime import date, timedelta
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase

from prestop_statistics import train_stays as ts
from prestop_statistics.models import RecorderDay, TrainCoverDay, TrainDay, TrainLinkDay, TrainStay

TODAY = date(2026, 11, 6)
H = 3600


def run(number, *stops, name=None):
    """stops: (name, arrival, departure) in s after midnight."""
    return {'number': number, 'name': name or f'RG {number}', 'trip': f'IJPP:{number}',
            'stops': [{'id': f'IJPP:{n.lower().replace(" ", "")}', 'name': n, 'arr': a, 'dep': d} for n, a, d in stops]}


RUNS = {r['number']: r for r in (
    # the real pair: 3295 ends at Ivančna Gorica 08:00, 3294 leaves from there 08:10
    run('3295', ('Ljubljana', 7 * H, 7 * H), ('Grosuplje', 7 * H + 1200, 7 * H + 1260), ('Ivančna Gorica', 8 * H, 8 * H)),
    run('3294', ('Ivančna Gorica', 8 * H + 600, 8 * H + 600), ('Grosuplje', 8 * H + 1800, 8 * H + 1860), ('Ljubljana', 9 * H, 9 * H)),
    # a coincidence: 500 ends at Maribor 10:00, 501 leaves at 10:15 with another set
    run('500', ('Celje', 9 * H, 9 * H), ('Maribor', 10 * H, 10 * H)),
    run('501', ('Maribor', 10 * H + 900, 10 * H + 900), ('Ptuj', 11 * H, 11 * H)),
    # a class mismatch: 700 ends at Jesenice 12:00, 701 leaves 12:08
    run('700', ('Kranj', 11 * H, 11 * H), ('Jesenice', 12 * H, 12 * H)),
    run('701', ('Jesenice', 12 * H + 480, 12 * H + 480), ('Kranj', 13 * H, 13 * H)),
    # too long a wait to be a candidate
    run('800', ('Koper', 6 * H, 6 * H), ('Divača', 7 * H, 7 * H)),
    run('801', ('Divača', 9 * H, 9 * H), ('Koper', 10 * H, 10 * H)),
)}


def stops(delays: list):
    return [{'id': 'x', 'name': 'x', 'delay': d} for d in delays]


def rollup(day, number, delays, **extra):
    TrainDay.objects.create(service_date=day, number=number, route_id='IJPP:r', trip_id=f'IJPP:{number}', stops=stops(delays), **extra)


class Candidates(TestCase):
    def test_turn_arounds_within_90_min(self):
        found = {(c['from'], c['to']) for c in ts.candidates(RUNS)}
        self.assertIn(('3295', '3294'), found)
        self.assertIn(('500', '501'), found)
        self.assertIn(('700', '701'), found)
        self.assertNotIn(('800', '801'), found)  # 2 h
        c = next(c for c in ts.candidates(RUNS) if c['from'] == '3295')
        self.assertEqual((c['arrival'], c['departure'], c['station_name']), (8 * H, 8 * H + 600, 'Ivančna Gorica'))

    def test_delays_near_the_ends(self):
        self.assertEqual(ts.end_delay(stops([60, 300, None])), 300)  # its last reported of the last three
        self.assertEqual(ts.start_delay(stops([None, 420, 480])), 420)  # SŽ rarely reports a train at its origin
        self.assertIsNone(ts.start_delay(stops([None, None, None, 300])))


class Outcome(TestCase):
    LINK = {'arrival': 8 * H, 'departure': 8 * H + 600}  # 10 min gap: slack 6 min with the 4 min turn

    def judge(self, a, b, **extra):
        return ts.outcome({**self.LINK, 'from_delay': a, 'to_delay': b, **extra})

    def test_cases(self):
        self.assertEqual(self.judge(900, 540), ts.AGREE)          # 15 min late - 6 slack = 9 expected, 9 seen
        self.assertEqual(self.judge(900, 0), ts.CONTRADICT)       # B left on time
        self.assertEqual(self.judge(900, 300), ts.CONTRADICT)     # clearly less late
        self.assertEqual(self.judge(900, 1500), ts.LATER)         # much later: its own reasons, says neither
        self.assertEqual(self.judge(0, 0), ts.SILENT)             # A on time says nothing
        self.assertEqual(self.judge(480, 0), ts.SILENT)           # slack absorbs a small delay: 2 min expected
        self.assertEqual(self.judge(None, 0), ts.NODATA)
        self.assertEqual(self.judge(900, 540, skipped='replaced'), ts.SKIPPED)

    def test_levels(self):
        self.assertEqual(ts.level([ts.AGREE] * 4, 4), 'sure')
        self.assertEqual(ts.level([ts.AGREE] * 3, 4), 'likely')
        self.assertEqual(ts.level([ts.AGREE] * 4 + [ts.CONTRADICT], 4), '')
        self.assertEqual(ts.level([ts.AGREE, ts.LATER, ts.LATER, ts.LATER], 4), '')  # later days are no evidence
        self.assertEqual(ts.level([ts.AGREE] * 6, None), 'likely')

    def test_tune_raises_min_days_until_no_sure_miss(self):
        d = [TODAY - timedelta(days=k) for k in range(10, 0, -1)]
        groups = {('1', '2'): [(d[i], ts.AGREE) for i in range(4)] + [(d[4], ts.CONTRADICT)],
                  ('3', '4'): [(d[i], ts.AGREE) for i in range(6)]}
        self.assertEqual(ts.tune(groups), 5)  # 4 agreeing days would have said `sure` before the contradiction
        self.assertEqual(ts.backtest(groups, 5)['sure'], {'predicted': 1, 'hits': 1})

    def test_probably_needs_enough_backtest_for_its_bound(self):
        d = [TODAY - timedelta(days=k) for k in range(30, 0, -1)]
        many = {(str(i), str(i + 100)): [(day, ts.AGREE) for day in d] for i in range(20)}  # 20 pairs, 28 predictions each
        self.assertEqual(ts.tune_probably(many, None), 2)
        few = {('1', '2'): [(day, ts.AGREE) for day in d[:8]]}  # 6 predictions, all right: still under the bound
        self.assertIsNone(ts.tune_probably(few, None))
        self.assertEqual(ts.backtest(many, None, 2)['probably'], {'predicted': 20 * 28, 'hits': 20 * 28})

    def test_a_train_going_on_as_two_gets_none(self):
        self.assertEqual(ts.unique({('1', '2'): 'sure', ('1', '3'): 'likely', ('4', '5'): 'likely'}), {('4', '5'): 'likely'})


class Week(TestCase):
    """Nine days before TODAY: 3295 is late on five of them and 3294 leaves late by that less the slack; 500 and 501
    are both late once for the same storm and otherwise 501 leaves on time; 700/701 agree but are planned in two
    series; one day 3294 was replaced by buses."""

    def setUp(self):
        self.days = [TODAY - timedelta(days=k) for k in range(9, 0, -1)]
        for i, day in enumerate(self.days):
            self.roll(day, i)

    @staticmethod
    def roll(day, i, late=None):
        RecorderDay.objects.create(day=day, feed='*', seconds=86000, version=2)
        late = i % 2 == 0 if late is None else late  # five late days for 3295
        rollup(day, '3295', [0, 300, 900 if late else 0])
        rollup(day, '3294', [None, 540 if late else 0, 560 if late else 0], replaced='part' if i == 2 else 'none')
        rollup(day, '500', [600, 1200])
        rollup(day, '501', [600 if i == 3 else 0, 600 if i == 3 else 0])
        rollup(day, '700', [0, 900])
        rollup(day, '701', [480, 480])
        rollup(day, '800', [0, 0])
        rollup(day, '801', [0, 0])

    def record_all(self, classes=None):
        for day in self.days:
            ts.record(day, RUNS, ts.rollups(day), classes)

    def test_learns_the_real_pair_only(self):
        classes = {'700': {'series': '312'}, '701': {'series': '813'}}
        self.record_all(classes)
        self.assertEqual(TrainCoverDay.objects.count(), 9)
        self.assertEqual(TrainLinkDay.objects.filter(skipped='class').count(), 9)
        self.assertEqual(TrainLinkDay.objects.filter(skipped='replaced', from_number='3295').count(), 1)
        summary = ts.learn(TODAY)
        stays = {(s.from_number, s.to_number): s for s in TrainStay.objects.all()}
        self.assertEqual(set(stays), {('3295', '3294')}, summary)
        stay = stays[('3295', '3294')]
        # 5 late days, one replaced: 4 agreeing days
        self.assertEqual((stay.level, stay.agree_days, stay.slack, stay.station_name), ('sure', 4, 360, 'Ivančna Gorica'))
        self.assertEqual(summary['backtest']['sure'], {'predicted': 0, 'hits': 0})

    def test_a_coincidence_is_not_learned(self):
        self.record_all()
        ts.learn(TODAY)
        self.assertFalse(TrainStay.objects.filter(from_number='500').exists())  # one storm day, then on time

    def test_gate_closed_learns_nothing(self):
        RecorderDay.objects.filter(day=self.days[4]).update(seconds=40000)  # a day the collector was down
        self.record_all()
        summary = ts.learn(TODAY)
        self.assertFalse(TrainStay.objects.exists())
        self.assertIsNone(summary['gate'])

    def test_a_sure_miss_is_logged_and_caps_the_pair(self):
        self.record_all()
        ts.learn(TODAY)
        self.assertEqual(TrainStay.objects.get(from_number='3295').level, 'sure')
        self.roll(TODAY, 1)
        TrainDay.objects.filter(service_date=TODAY, number__in=('3295', '3294')).delete()
        rollup(TODAY, '3295', [0, 0, 1200])
        rollup(TODAY, '3294', [0, 0, 0])
        with self.assertLogs('prestop_statistics.train_stays', 'WARNING'):
            check = ts.record(TODAY, RUNS, ts.rollups(TODAY))
        self.assertEqual(check['check']['sure'][1], 1)  # 3295/3294 missed (700/701, sure here too without classes, hit)
        ts.learn(TODAY + timedelta(days=1))
        self.assertFalse(TrainStay.objects.filter(from_number='3295').exists())  # a contradiction: none at all

    def test_nightly_backfills_the_stored_days_then_learns(self):
        from datetime import datetime
        at = datetime(TODAY.year, TODAY.month, TODAY.day, 5, 0, tzinfo=ts.blocks._tz()).timestamp()
        ts._nightly['day'] = None
        classes = {'700': {'series': '312'}, '701': {'series': '813'}}
        with mock.patch.object(ts, 'timetable', return_value=RUNS), mock.patch('prestop_api.zamudil.classes', return_value=classes),                 mock.patch.object(ts, 'joined_pairs', return_value=frozenset()):
            out = ts.nightly(at)
            self.assertIsNone(ts.nightly(at))  # once a night
        # yesterday, plus 7 of the 8 days before (BACKFILL a night): the gate opens on the 8 days in a row
        self.assertEqual(TrainCoverDay.objects.count(), 8)
        self.assertEqual(out['gate'], (TODAY - timedelta(days=1)).isoformat())
        # 3295/3294: 3 agreeing days stored so far. 700/701: zamudil keeps no class for past dates, so the backfilled
        # days count for it (holds() refuses it while today's classes differ).
        self.assertEqual({(s.from_number, s.level) for s in TrainStay.objects.all()}, {('3295', 'likely'), ('700', 'sure')})


FULL = 86_000       # the collector ran almost all of a day (≥ 95 %)
SHORT = 40_000      # only about half of it


class Status(TestCase):
    """I14: `manage.py train_stays --status` on synthetic weeks. RUNS has 8 trains: 8 reported is 100 %, 7 is 87.5 %."""

    def cover(self, ago, collector=FULL, reported=8, trains=8):
        return TrainCoverDay.objects.create(day=TODAY - timedelta(days=ago), trains=trains, reported=reported, collector_seconds=collector)

    def status(self):
        return ts.status(TODAY, runs_of=lambda day: RUNS)

    def test_gate_open(self):
        for ago in range(1, 8):
            self.cover(ago)
        stay = {'station': 'IJPP:x', 'station_name': 'Ivančna Gorica', 'kind': 'continues', 'arrival': 0, 'departure': 600, 'slack': 0, 'informative_days': 4,
                'agree_days': 4, 'last_seen': TODAY, 'learned_on': TODAY}
        TrainStay.objects.create(from_number='3295', to_number='3294', level='sure', **stay)
        TrainStay.objects.create(from_number='700', to_number='701', level='likely', **stay)
        s = self.status()
        self.assertEqual((s['streak'], s['open'], s['opens'], s['sure'], s['likely']), (7, True, TODAY, 1, 1))
        self.assertEqual(len(s['days']), 7)
        self.assertTrue(all(d['counts'] for d in s['days']))
        self.assertNotIn('unreported', s)
        self.assertEqual(s['sentence'], f'The gate is open since {TODAY}, and riders can see 1 sure and 1 likely train stays.')

    def test_gate_open_with_nothing_learned_says_so(self):
        for ago in range(1, 8):
            self.cover(ago)
        s = self.status()
        self.assertTrue(s['open'])
        self.assertIn('riders see no train stay', s['sentence'])

    def test_gate_closed_on_the_collector(self):
        for ago in range(2, 8):
            self.cover(ago)
        self.cover(1, collector=SHORT)
        s = self.status()
        self.assertEqual((s['streak'], s['open']), (0, False))
        self.assertEqual(s['opens'], TODAY + timedelta(days=7))
        self.assertEqual(s['days'][-1]['misses'], ['collector'])
        self.assertNotIn('unreported', s)  # SŽ's reports are not what holds it shut
        self.assertIn('the collector ran only 46%', s['sentence'])

    def test_gate_closed_on_reported_lists_who_is_never_reported(self):
        for ago in range(1, 8):
            self.cover(ago, reported=7)
            day = TODAY - timedelta(days=ago)
            for number in RUNS:
                if number != '801':
                    rollup(day, number, [0, 60])
        s = self.status()
        self.assertEqual((s['streak'], s['open']), (0, False))
        self.assertEqual(s['days'][-1]['misses'], ['reported'])
        self.assertEqual([n['number'] for n in s['unreported']['never']], ['801'])
        self.assertEqual(s['unreported']['categories']['RG'], [7, 8])
        self.assertEqual(s['unreported']['trains'], 8)
        self.assertIn('SŽ reported too few trains', s['sentence'])

    def test_streak_counts_towards_the_earliest_opening(self):
        for ago in range(1, 4):
            self.cover(ago)
        self.cover(4, reported=7)
        s = self.status()
        self.assertEqual((s['streak'], s['open']), (3, False))
        self.assertEqual(s['opens'], TODAY + timedelta(days=4))  # 4 more days from today, open the day after the last
        self.assertIn('3 of 7 days in a row', s['sentence'])

    def test_tonights_run_not_done_yet_keeps_the_streak(self):
        for ago in range(2, 5):
            self.cover(ago)  # yesterday has no row before 04:30
        s = self.status()
        self.assertEqual(s['streak'], 3)
        self.assertEqual(s['opens'], TODAY + timedelta(days=3))

    def test_a_day_rolled_up_but_not_recorded_is_worked_out_without_storing_it(self):
        RecorderDay.objects.create(day=TODAY - timedelta(days=1), feed='*', seconds=FULL, version=2)
        for number in RUNS:
            rollup(TODAY - timedelta(days=1), number, [0, 60])
        s = self.status()
        self.assertEqual(s['days'][-1]['recorded'], False)
        self.assertEqual((s['days'][-1]['counts'], s['streak'], s['open']), (True, 1, False))  # does not open the gate by itself
        self.assertEqual(TrainCoverDay.objects.count(), 0)

    def test_nothing_recorded_at_all(self):
        s = self.status()
        self.assertEqual((s['days'], s['streak'], s['open'], s['opens']), ([], 0, False, TODAY + timedelta(days=7)))
        self.assertIn('no day has been recorded yet', s['sentence'])

    def test_it_changes_nothing(self):
        self.cover(1)
        before = (TrainCoverDay.objects.count(), TrainLinkDay.objects.count(), TrainStay.objects.count())
        with self.assertNumQueries(4):  # four SELECTs, none per row
            ts.status(TODAY, runs_of=lambda day: RUNS)
        self.assertEqual(before, (TrainCoverDay.objects.count(), TrainLinkDay.objects.count(), TrainStay.objects.count()))

    def test_the_command_prints_the_table_and_the_sentence(self):
        self.cover(1, reported=7)
        out = StringIO()
        with mock.patch.object(ts, '_runs', return_value=RUNS), mock.patch('prestop_api.trips.service_day', return_value=TODAY):
            call_command('train_stays', '--status', stdout=out)
        text = out.getvalue()
        self.assertIn('no (reported)', text)
        self.assertIn('Streak: 0/7', text)
        self.assertIn('Reported / in the timetable, by category', text)
        self.assertEqual(text.strip().splitlines()[-1], f'The gate is closed and stays closed while this holds: none of the last 1 days counted, because SŽ reported too few trains on every one of them.')


NOTICE = ('Garnitura vlaka RG 619 iz Maribora se v Zidanem Mostu združi z garnituro vlaka RG 630 iz Dobove in nadaljuje vožnjo '
          'proti Ljubljani. Prestop potnikov iz vlaka RG 619 na vlak RG 630 za potovanje v smeri Ljubljane tako ni potreben.\n\n'
          'Garnitura vlaka RG 618 iz Ljubljane do Zidanega Mosta vozi združeno z garnituro vlaka RG 631 (Ljubljana - Zidani Most - '
          'Dobova). Na postaji Zidani Most se obe omenjeni garnituri ločita. Prva potuje v smeri Dobove (vlak RG 631), druga pa '
          'nadaljuje vožnjo v smeri Maribora (vlak RG 618). Prestop potnikov tako ni potreben, bodite pa pozorni na izbiro '
          'ustrezne garniture za želeno smer potovanja (prva garnitura: Smer Dobova, druga garnitura: Smer Maribor).\n\n'
          'Hvala za razumevanje.')
ZM = {r['number']: r for r in (
    run('619', ('Maribor', 4 * H, 4 * H), ('Celje', 5 * H, 5 * H), ('Zidani Most', 5 * H + 1620, 5 * H + 1620)),
    run('630', ('Dobova', 4 * H, 4 * H), ('Zidani Most', 5 * H + 1920, 5 * H + 2280), ('Ljubljana', 6 * H + 2100, 6 * H + 2100)),
    run('631', ('Ljubljana', 15 * H, 15 * H), ('Zidani Most', 16 * H + 1920, 16 * H + 2040), ('Dobova', 17 * H, 17 * H)),
    run('618', ('Zidani Most', 16 * H + 2400, 16 * H + 2400), ('Celje', 17 * H, 17 * H), ('Maribor', 17 * H + 3120, 17 * H + 3120)),
)}


class Joined(TestCase):
    def notices(self):
        data = {'notices': [{'summary': 'OBVESTILO: Združeni vlaki iz/do Zidanega Mosta (do nadaljnjega).', 'body': None, 'source': 'sz',
                             'trainNumbers': [619, 631, 632]},
                            {'summary': 'ZIDANI MOST - LJUBLJANA:', 'body': NOTICE, 'source': 'sz', 'trainNumbers': [619, 631, 632]}]}
        return mock.patch('prestop_api.zamudil.copy', return_value={'data': data}), mock.patch('prestop_api.zamudil.enabled', return_value=True)

    def test_a_later_date_takes_today_s_notice_until_further_notice(self):
        from prestop_api import zamudil
        data = {'notices': [{'summary': 'OBVESTILO: Združeni vlaki iz/do Zidanega Mosta (do nadaljnjega).', 'body': None, 'source': 'sz', 'trainNumbers': [619]},
                            {'summary': 'ZIDANI MOST - LJUBLJANA:', 'body': NOTICE, 'source': 'sz', 'trainNumbers': [619]}]}
        copies = {TODAY: {'data': data}, TODAY + timedelta(days=2): {'data': {'notices': []}}}
        with mock.patch('prestop_api.zamudil.copy', side_effect=lambda endpoint, day: copies.get(day)),                 mock.patch('prestop_api.zamudil.enabled', return_value=True), mock.patch('prestop_api.zamudil.today', return_value=TODAY):
            self.assertEqual(len(zamudil.joined_trains(TODAY + timedelta(days=2))), 2)
            self.assertEqual(zamudil.joined_trains(TODAY - timedelta(days=1)), [])  # never backwards
        data['notices'][0]['summary'] = 'OBVESTILO: Združeni vlaki iz/do Zidanega Mosta (1. 11. - 2. 11.).'
        with mock.patch('prestop_api.zamudil.copy', side_effect=lambda endpoint, day: copies.get(day)),                 mock.patch('prestop_api.zamudil.enabled', return_value=True), mock.patch('prestop_api.zamudil.today', return_value=TODAY):
            self.assertEqual(zamudil.joined_trains(TODAY + timedelta(days=2)), [])  # dated: only on its listed days

    def test_parses_two_trains_per_paragraph_and_the_sets(self):
        from prestop_api import zamudil
        a, b = self.notices()
        with a, b:
            found = zamudil.joined_trains(TODAY)
        self.assertEqual([x['trains'] for x in found], [('619', '630'), ('618', '631')])
        self.assertEqual(found[0]['sets'], {})
        self.assertEqual(found[1]['sets'], {'dobova': 1, 'maribor': 2})

    def test_placed_on_the_timetable(self):
        a, b = self.notices()
        with a, b:
            links = ts.notice_links(TODAY, ZM)
        join, split = links
        self.assertEqual((join['from'], join['to'], join['kind'], join['station_name'], join['stretch']),
                         ('619', '630', 'join', 'Zidani Most', ('Zidani Most', 'Ljubljana')))
        self.assertEqual(join['part'], {})
        self.assertEqual((split['from'], split['to'], split['kind'], split['stretch']), ('631', '618', 'split', ('Ljubljana', 'Zidani Most')))
        self.assertEqual(split['part'], {'631': 1, '618': 2})  # only because the notice says so

    def test_train_page_and_journey(self):
        a, b = self.notices()
        with a, b, mock.patch.object(ts, '_runs', return_value=ZM), mock.patch.object(ts, 'table', return_value={'from': {}, 'to': {}}):
            page = ts.links_of('619', TODAY)
            split = ts.links_of('618', TODAY)
            self.assertEqual(ts.journey_level('619', '630', None, TODAY), 'sure')  # SŽ: no change needed
            self.assertIsNone(ts.journey_level('631', '618', None, TODAY))  # a split: the rider picks the set
        self.assertEqual(page['continuesAs'], {'number': '630', 'name': 'RG 630', 'station': 'Zidani Most', 'departure': 5 * H + 2280,
                                               'destination': 'Ljubljana', 'level': 'sure', 'certainty': 'sure', 'kind': 'coupled'})
        self.assertEqual(page['coupledWith'], [{'number': '630', 'name': 'RG 630', 'from': 'Zidani Most', 'to': 'Ljubljana', 'source': 'notice'}])
        self.assertEqual(split['coupledWith'], [{'number': '631', 'name': 'RG 631', 'from': 'Ljubljana', 'to': 'Zidani Most', 'source': 'notice', 'part': 2}])
        self.assertNotIn('continuesAs', split)

    def test_timetable_coupling(self):
        runs = {'1': run('1', ('A', 0, 0), ('B', 600, 660), ('C', 1200, 1200)), '2': run('2', ('A', 30, 30), ('B', 630, 680), ('D', 1300, 1300))}
        self.assertEqual(ts.timetable_coupled(runs), [{'trains': ('1', '2'), 'from': 'A', 'to': 'B', 'source': 'timetable'}])


class NeverReportedTrains(TestCase):
    """B2: trains SŽ reports on no day (international: Venezia, Zalaegerszeg, Graz ...) are left out of the share."""

    # prod, `train_stays --status` 25 Nov: (day, trains, reported); never reported over the window: ~17 a day
    PROD = [(date(2026, 11, 15), 287, 270), (date(2026, 11, 16), 612, 599), (date(2026, 11, 17), 612, 598),
            (date(2026, 11, 18), 610, 599), (date(2026, 11, 19), 611, 599), (date(2026, 11, 20), 614, 604),
            (date(2026, 11, 21), 275, 257), (date(2026, 11, 22), 286, 270), (date(2026, 11, 23), 612, 600),
            (date(2026, 11, 24), 612, 599)]

    def covers(self, unreported):
        return [{'day': d, 'trains': t, 'reported': r, 'unreported': unreported(t, r), 'collector_seconds': FULL} for d, t, r in self.PROD]

    def test_the_prod_weeks_weekends_count_once_never_reported_trains_are_left_out(self):
        before = ts.complete(self.covers(lambda t, r: None))  # recorded before: the old share
        self.assertEqual(len(before), 10)  # weekends sit at 93-94 %: they count since COVERED is 92 % (Julian, 2026-12-04)
        self.assertEqual(ts.stays.gate_opens(before), date(2026, 11, 22))
        after = ts.complete(self.covers(lambda t, r: t - r))  # every missing train is one SŽ never reports
        self.assertEqual(len(after), 10)
        self.assertEqual(ts.stays.gate_opens(after), date(2026, 11, 22))

    def test_a_day_with_reportable_trains_missing_still_fails(self):
        day = {'day': TODAY, 'trains': 287, 'reported': 240, 'unreported': 17, 'collector_seconds': FULL}
        self.assertEqual(ts.complete([day]), set())  # 240 of 270: 88.9 %
        self.assertEqual(ts.complete([{**day, 'reported': 0, 'unreported': 287}]), set())  # nothing to report: never counts

    def test_never_reported_needs_a_week_of_history_and_ignores_trains_reported_before(self):
        for k in range(1, 8):
            day = TODAY - timedelta(days=k)
            for number in ('3295', '3294', '500', '501', '700', '701', '800'):
                TrainDay.objects.create(service_date=day, number=number, stops=[{'delay': 60 if (number != '800' or k == 3) else None}])
            TrainDay.objects.create(service_date=day, number='801', stops=[{'delay': None}])
        self.assertIsNone(ts.ever_reported(TODAY - timedelta(days=7), TODAY - timedelta(days=2)))  # 6 days: too little
        ever = ts.ever_reported(TODAY - timedelta(days=7), TODAY)
        self.assertNotIn('801', ever)
        self.assertIn('800', ever)  # reported once: missing today counts against the day
        rows = {n: {'stops': stops([60])} for n in RUNS if n not in ('800', '801')}
        cover = ts.observe(TODAY, RUNS, rows, ever=ever)[1]
        self.assertEqual((cover['trains'], cover['reported'], cover['unreported']), (8, 6, 1))
        self.assertFalse(ts.covered(cover))  # 6 of 7: 800 is one SŽ does report
        rows['800'] = {'stops': stops([60])}
        self.assertTrue(ts.covered(ts.observe(TODAY, RUNS, rows, ever=ever)[1]))  # 7 of 7, 801 left out
