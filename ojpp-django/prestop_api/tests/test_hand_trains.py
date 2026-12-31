"""Whole trains the national feed lacks (data/gtfs/IJPP, HŽPP's R 7350 and 7351 Varaždin – Lendava; KG5 T2), read by
supplement.py as runs added to the feed's and by scheduled.py as trains."""
from datetime import date, datetime
from unittest import mock
from zoneinfo import ZoneInfo

from django.test import SimpleTestCase

from prestop_api import abroad, city_journeys, mapping, supplement

LOCAL = ZoneInfo('Europe/Ljubljana')
MONDAY = date(2027, 1, 4)
SATURDAY = date(2027, 1, 9)
LENDAVA, CAKOVEC, VARAZDIN = 'IJPP:INTL-7900070', 'IJPP:INTL-7800054', 'IJPP:INTL-78-VARAZDIN'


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

    def test_they_yield_to_the_feed_once_it_lists_the_number(self):
        supplement.feed_lists(['7350', '7352'])
        self.assertEqual([mapping.route_name(r['route']) for r in supplement.rail_runs(MONDAY)], ['R 7351'])
        self.assertEqual([line['shortName'] for line in supplement.rail_lines()], ['R 7351'])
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
