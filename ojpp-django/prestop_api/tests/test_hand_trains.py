"""Whole trains the national feed lacks (data/gtfs/IJPP, HŽPP's R 7350 and 7351 Varaždin – Lendava, ÖBB's IC 371 and
night trains EN 1276 and 1277 over Maribor and Graz; KG5 T2), read by supplement.py as runs added to the feed's and by scheduled.py
as trains."""
from datetime import date, datetime
from unittest import mock
from zoneinfo import ZoneInfo

from django.test import SimpleTestCase

from prestop_api import abroad, city_journeys, mapping, supplement, trips

LOCAL = ZoneInfo('Europe/Ljubljana')
MONDAY = date(2027, 1, 4)
SATURDAY = date(2027, 1, 9)
SUMMER = date(2027, 7, 4)  # a Sunday both night trains run
LENDAVA, CAKOVEC, VARAZDIN = 'IJPP:INTL-7900070', 'IJPP:INTL-7800054', 'IJPP:INTL-78-VARAZDIN'
GRAZ = 'IJPP:INTL-8100173'


def _clock(at: float) -> str:
    return f'{datetime.fromtimestamp(at, LOCAL):%H:%M}'


class HandKeptTrains(SimpleTestCase):
    def setUp(self):
        feed = supplement.parse('IJPP', supplement._local_zip(str(supplement.LOCAL_GTFS / 'IJPP')))
        self.feeds = {'IJPP': feed}
        for target, kwargs in ((supplement.gtfs, {'get': mock.Mock(return_value=mock.Mock(value=self.feeds))}),
                               (supplement, {'feeds': mock.Mock(return_value={'IJPP': 'x'}), '_listed': frozenset()})):
            patch = mock.patch.multiple(target, **kwargs)
            patch.start()
            self.addCleanup(patch.stop)

    def test_the_folder_adds_to_the_national_feed_and_never_replaces_it(self):
        feed = self.feeds['IJPP']
        self.assertEqual(set(feed['replaces'].values()), {'add'})
        self.assertEqual(set(feed['replaces']), set(feed['routes']))
        self.assertEqual(supplement.whole(self.feeds), {})

    def test_the_trains_run_on_working_days_to_lendava_and_back(self):
        runs = {mapping.route_name(r['route']): r for r in supplement.rail_runs(MONDAY)}
        self.assertEqual(sorted(runs), ['R 7350', 'R 7351'])
        there = runs['R 7350']
        self.assertEqual((there['stops'][0]['name'], _clock(there['departures'][0]), there['stops'][-1]['name'], _clock(there['arrivals'][-1])),
                         ('Varaždin', '10:16', 'Lendava', '11:22'))
        self.assertEqual((_clock(runs['R 7351']['departures'][0]), _clock(runs['R 7351']['arrivals'][-1])), ('11:32', '12:18'))
        self.assertEqual(supplement.rail_runs(SATURDAY), [])
        self.assertTrue(abroad.is_abroad_stop('Varaždin', VARAZDIN))
        self.assertEqual(abroad.country_of('Varaždin', VARAZDIN), 'HR')

    # Maribor - Graz night trains were in no board and no train page (KG5 T2, ÖBB's file): Graz 01:59 - Maribor 03:06.
    def test_the_night_trains_run_past_midnight_over_maribor_and_graz(self):
        runs = {mapping.route_name(r['route']): r for r in supplement.rail_runs(SUMMER)}
        self.assertEqual(sorted(runs), ['EN 1276', 'EN 1277'])
        calls = lambda run: {s['name']: (_clock(a), _clock(d)) for s, a, d in zip(run['stops'], run['arrivals'], run['departures'])}  # noqa: E731
        south, north = calls(runs['EN 1277']), calls(runs['EN 1276'])
        self.assertEqual((south['Graz Hbf'], south['Maribor'], south['Rijeka'][0]), (('01:34', '01:59'), ('03:06', '03:11'), '10:00'))
        self.assertEqual((north['Maribor'], north['Graz Hbf']), (('01:09', '01:10'), ('02:13', '02:16')))
        self.assertNotIn('Šentilj', south)  # nobody boards or leaves there
        for run in runs.values():
            self.assertEqual(run['departures'], sorted(run['departures']))
        self.assertEqual(supplement.rail_runs(MONDAY)[0]['route']['shortName'], 'R 7350')  # summer only

    def test_the_night_train_opens_last_nights_run_until_it_is_in(self):
        [trip_id] = [i for i, t in self.feeds['IJPP']['trips'].items() if self.feeds['IJPP']['routes'][t['routeId']]['shortName'] == 'EN 1277']

        def day_at(hour, minute):
            now = datetime(2027, 7, 5, hour, minute, tzinfo=LOCAL).timestamp()
            with mock.patch('prestop_api.sources._safe', return_value=False), mock.patch.object(trips, '_static') as static:
                static.get.return_value = {'mode': 'rail'}
                return trips._load_own([trip_id], date(2027, 7, 5), now + 1, now)[trip_id]['serviceDate']

        self.assertEqual(day_at(9, 0), date(2027, 7, 4))  # long past the night, still on the way to Rijeka
        self.assertEqual(day_at(10, 20), date(2027, 7, 5))

    def test_a_board_shows_the_night_train_after_midnight_and_where_it_ends(self):
        start = int(datetime(2027, 7, 5, 1, tzinfo=LOCAL).timestamp())
        rows = supplement.corrected_board(GRAZ, [], start, 2 * 3600, {})
        self.assertEqual([(mapping.route_name(r['trip']['route']), _clock(r['serviceDay'] + r['scheduledDeparture']),
                           r['trip']['arrivalStoptime']['stop']['name']) for r in rows],
                         [('EN 1277', '01:59', 'Rijeka'), ('EN 1276', '02:16', 'Warszawa Wschodnia')])
        self.assertEqual(abroad.place('Warszawa Wschodnia'), 'Varšava / Warszawa')
        self.assertEqual(abroad.country_of_place('Varšava / Warszawa'), 'PL')
        self.assertEqual(abroad.country_of('Warszawa Wschodnia', 'IJPP:INTL-51-WARSZAWA'), 'PL')
        self.assertEqual(abroad.country_of('Bohumín', 'IJPP:INTL-54-BOHUMIN'), 'CZ')

    def test_the_evening_train_from_graz_goes_on_to_ljubljana_from_3_october(self):
        [run] = [r for r in supplement.rail_runs(date(2027, 10, 4)) if r['route']['shortName'] == 'IC 371']
        calls = [(s['name'], _clock(a), _clock(d)) for s, a, d in zip(run['stops'], run['arrivals'], run['departures'])]
        self.assertEqual((calls[0], calls[-2:]), (('Graz Hbf', '21:28', '21:28'), [('Maribor', '22:36', '22:40'), ('Ljubljana', '01:01', '01:01')]))
        self.assertNotIn('IC 371', [r['route']['shortName'] for r in supplement.rail_runs(date(2027, 10, 2))])

    def test_they_yield_to_the_feed_once_it_lists_the_number(self):
        supplement.feed_lists(['7350', '7352'])
        self.assertEqual([mapping.route_name(r['route']) for r in supplement.rail_runs(MONDAY)], ['R 7351'])
        self.assertEqual([line['shortName'] for line in supplement.rail_lines()], ['R 7351', 'IC 371', 'EN 1276', 'EN 1277'])
        self.assertIs(supplement._feeds(), supplement._feeds())  # one object: city_journeys keys its caches by it
        supplement.feed_lists(['7350', '7351'])
        self.assertEqual(supplement.rail_runs(MONDAY), [])
        self.assertEqual(supplement.whole(supplement._feeds()), {})  # still a correction with nothing to add

    def test_a_search_takes_only_the_modes_asked_for(self):
        city_journeys._cache.update(feeds=None, days={}, near={}, along={}, hubs=None)
        self.addCleanup(city_journeys._cache.update, feeds=None, days={}, near={}, along={}, hubs=None)
        day = datetime(2027, 1, 4, 10, tzinfo=LOCAL).timestamp()
        with mock.patch.object(city_journeys.trainlive, 'trip_updates', return_value={}):
            ridden = lambda modes: [r for r in city_journeys._network(day, day + 3600, [], modes)[0] if r]  # noqa: E731
            self.assertEqual(ridden(['bus']), [])
            self.assertTrue(ridden(['rail']))
        # Its stops are the national feed's own stations: no town to plan by way of.
        near = {'name': 'Lendava', 'latitude': 46.556618, 'longitude': 16.446321}
        self.assertIsNone(city_journeys._hub_for(near, {'name': 'Ljubljana', 'latitude': 46.058, 'longitude': 14.51}))
