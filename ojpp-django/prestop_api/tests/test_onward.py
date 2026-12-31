"""The calls of a train beyond where the feed ends it (onward.py): R 7983 to Venezia Mestre, R 7985 to Treviso."""
from datetime import date, datetime
from unittest import mock
from zoneinfo import ZoneInfo

from django.test import SimpleTestCase

from prestop_api import abroad, mapping, onward, raillines, replacement, scheduled, trainlive, variants
from prestop_statistics import rollup

LOCAL = ZoneInfo('Europe/Ljubljana')
SATURDAY = date(2027, 1, 2)  # listed by the operator
TUESDAY = date(2027, 1, 5)   # not listed
NOVA = {'gtfsId': 'IJPP:1123032', 'name': 'Nova Gorica', 'lat': 45.954963, 'lon': 13.63494}
GORIZIA = {'gtfsId': 'IJPP:INTL-8300096', 'name': 'Gorizia Centrale', 'lat': 45.933304, 'lon': 13.606936}
UDINE, MESTRE, TREVISO = 'IJPP:INTL-8300115', 'IJPP:INTL-8302589', 'IJPP:INTL-8300130'


def _at(day: date, clock: str) -> int:
    h, m = clock.split(':')
    return abroad.service_day_of(day) + int(h) * 3600 + int(m) * 60


def _route(number: str, mode: str = 'RAIL') -> dict:
    return {'gtfsId': f'IJPP:r{number}', 'shortName': f'R {number}', 'longName': None, 'mode': mode, 'agency': {'gtfsId': 'IJPP:1161'}}


def _trip(number='7983', leaves='18:10', arrives='18:27', day=SATURDAY, stops=(NOVA, GORIZIA), mode='RAIL') -> dict:
    times = [_at(day, leaves), _at(day, arrives)]
    return {'id': f'IJPP:INTL-t{number}', 'route': _route(number, mode), 'pattern': 'p', 'headsign': None, 'stops': list(stops),
            'arrivals': list(times), 'departures': list(times), 'delays': [None, None], 'scheduledArrivals': list(times),
            'scheduledDepartures': list(times), 'serviceDay': abroad.service_day_of(day), 'canceled': False}


class Learned(SimpleTestCase):
    """What abroad.learn keeps between days is put back after each test."""

    def setUp(self):
        for name in ('_feed_ends', '_carriers', '_home'):
            patch = mock.patch.dict(getattr(abroad, name), clear=True)
            patch.start()
            self.addCleanup(patch.stop)


class Legs(Learned):
    def test_a_train_the_feed_ends_short_goes_on_to_its_end(self):
        [leg] = onward.legs([_trip()])
        self.assertEqual([s['name'] for s in leg['stops']], ['Gorizia Centrale', 'Udine', 'Pordenone', 'Conegliano', 'Treviso Centrale', 'Venezia Mestre'])
        self.assertEqual((leg['id'], leg['cut'], leg['serviceDay']), ('IJPP:INTL-t7983', True, abroad.service_day_of(SATURDAY)))
        # in at the feed's time, out at the operator's
        self.assertEqual((leg['arrivals'][0], leg['departures'][0], leg['arrivals'][-1]), (_at(SATURDAY, '18:27'), _at(SATURDAY, '18:32'), _at(SATURDAY, '20:48')))
        self.assertEqual([s['name'] for s in onward.legs([_trip('7985', '12:11', '12:25')])[0]['stops']][-1], 'Treviso Centrale')

    def test_only_on_the_listed_days_of_the_listed_train_at_the_joint(self):
        self.assertEqual(onward.legs([_trip(day=TUESDAY)]), [])
        self.assertEqual(onward.legs([_trip('7982')]), [])
        self.assertEqual(onward.legs([_trip(mode='BUS')]), [])
        self.assertEqual(onward.legs([_trip(stops=(GORIZIA, NOVA))]), [])  # it ends in Nova Gorica
        self.assertEqual(len(onward.legs([_trip(), _trip()])), 1)  # listed on two routes: one train

    def test_times_that_conflict_are_not_joined(self):
        # As R 7974 does: the feed 14 minutes from the operator at Gorizia.
        self.assertEqual(onward.legs([_trip(arrives='18:37')]), [])
        self.assertEqual(onward.legs([_trip(arrives='18:09')]), [])

    def test_a_run_the_feed_lists_beyond_the_joint_itself_is_left_as_it_is(self):
        mestre = {'gtfsId': MESTRE, 'name': 'Venezia Mestre', 'lat': 45.482031, 'lon': 12.23208}
        copy = _trip(leaves='18:32', arrives='20:48', stops=(GORIZIA, mestre))
        self.assertEqual(onward.legs([_trip(), copy]), [])
        self.assertEqual(len(onward.legs([_trip(), {**copy, 'serviceDay': abroad.service_day_of(TUESDAY)}])), 1)  # another day's

    def test_a_replacement_bus_is_the_feeds_runs_alone(self):
        times = [_at(SATURDAY, '18:10'), _at(SATURDAY, '18:40')]
        bus = {**_trip(), 'id': 'IJPP:bus', 'route': {**_route('79830', 'BUS'), 'shortName': 'BUS 79830'},
               'arrivals': times, 'departures': times, 'scheduledArrivals': times, 'scheduledDepartures': times}
        trips = scheduled._one_each([_trip(), bus])
        run, leg = trips[0], trips[-1]
        with mock.patch.object(scheduled.closures, 'inputs', return_value=None):
            plan = scheduled._derive_into({'key': None}, trips)
        self.assertEqual([s['busTripId'] for s in plan['sections'][run['id']]], ['IJPP:bus'])
        self.assertEqual(plan['trips'][run['id']], [run])
        self.assertEqual((replacement.crossed(plan, leg), replacement.beyond(plan, leg)), ([], (None, None)))
        self.assertEqual(rollup.replaced_runs(SATURDAY, plan), {run['id']: 'whole'})  # it never ran

    def test_the_timetable_learns_the_trains_real_end(self):
        trips = scheduled._one_each([_trip()])
        self.assertEqual(len(trips), 2)
        self.assertEqual(abroad.train_ends('R 7983', 'Nova Gorica', 'Gorizia Centrale')[1], 'Benetke / Venezia Mestre')
        run, legs = trips[0], abroad.legs_of('R 7983', trips)
        whole = abroad.whole_run(run, legs)
        self.assertEqual((whole['goes'], [s['name'] for s in whole['after']][-1], whole['before']), ('Benetke / Venezia Mestre', 'Venezia Mestre', []))

    def test_on_the_map_it_stands_at_the_joint_until_it_leaves(self):
        [leg] = onward.legs([_trip('7985', '12:11', '12:25')])  # ten minutes at Gorizia
        for clock in ('12:27', '12:36'):
            at = scheduled.locate(leg, None, _at(SATURDAY, clock))
            self.assertEqual((at['stop'], at['stopped']), (0, True))
        self.assertIsNone(scheduled.locate(leg, None, _at(SATURDAY, '12:24')))  # still the feed's leg
        self.assertEqual(scheduled.locate(leg, None, _at(SATURDAY, '12:40'))['stop'], 1)

    def test_a_bus_on_the_slovenian_stretch_does_not_hide_the_train_beyond(self):
        [leg] = onward.legs([_trip('7985', '12:11', '12:25')])
        now = _at(SATURDAY, '12:30')
        # The plan's replaced stretch counts the feed's stops; it must not be read against the leg's.
        section = {'fromIndex': 0, 'toIndex': 1, 'start': now - 1800, 'end': now + 1800, 'stations': []}
        derived = {'sections': {leg['id']: [section]}, 'synthetic': [], 'suppressed': {}, 'trips': {}}
        with mock.patch.object(scheduled.timetable, 'get', return_value=mock.Mock(value=[leg])), \
                mock.patch.object(scheduled.shapes, 'get', return_value=mock.Mock(value={})), \
                mock.patch.object(scheduled, '_derive', return_value=derived), \
                mock.patch.object(scheduled, '_single_track', return_value={}), \
                mock.patch.object(scheduled.trainlive, 'of', return_value=None):
            [vehicle] = scheduled.vehicles(now, live={})
        self.assertEqual((vehicle['name'], vehicle['stopped'], vehicle['nextStop']), ('R 7985', True, 'Gorizia Centrale'))

    def test_looked_up_by_number_only_the_feeds_run_is_found(self):
        trips = scheduled._one_each([_trip()])
        plan = {'trips': {trips[0]['id']: trips}}
        self.assertEqual(trainlive._by_number(plan)['7983'], trips[:1])


class Boards(Learned):
    def _rows(self, stop_id: str, kind: str, trips: list) -> list[tuple]:
        start = _at(SATURDAY, '00:00')
        calls = onward.stoptimes(stop_id, onward.legs(trips), start, start + 86400)
        rows = mapping.build_board(stop_id, calls, kind, [], foreign=True)
        return [(r['routeName'], r['scheduledAt'], r['destination']) for r in rows]

    def test_the_stations_beyond_list_the_onward_calls(self):
        at = lambda clock: mapping.iso(_at(SATURDAY, clock))  # noqa: E731
        venice = 'Benetke / Venezia Mestre'
        self.assertEqual(self._rows(UDINE, 'departure', [_trip()]), [('R 7983', at('19:00'), venice)])
        self.assertEqual(self._rows(MESTRE, 'arrival', [_trip()]), [('R 7983', at('20:48'), 'Nova Gorica')])
        self.assertEqual(self._rows(MESTRE, 'departure', [_trip()]), [])
        # At the joint only the way on: the feed's own row has the arrival.
        self.assertEqual(self._rows(GORIZIA['gtfsId'], 'departure', [_trip()]), [('R 7983', at('18:32'), venice)])
        self.assertEqual(self._rows(GORIZIA['gtfsId'], 'arrival', [_trip()]), [])

    def test_a_board_in_slovenia_names_the_real_end(self):
        def destination(day, arrives):
            began = abroad.service_day_of(day)
            st = {'serviceDay': began, 'scheduledDeparture': 65400, 'scheduledArrival': 65400, 'realtimeDeparture': 65400, 'stopPosition': 0,
                  'trip': {'gtfsId': 'IJPP:INTL-t7983', 'route': _route('7983'),
                           'departureStoptime': {'stopPosition': 0, 'scheduledDeparture': 65400, 'stop': NOVA},
                           'arrivalStoptime': {'stopPosition': 1, 'scheduledArrival': _at(day, arrives) - began, 'stop': GORIZIA}}}
            [row] = mapping.build_board(NOVA['gtfsId'], [st], 'departure', [])
            return row['destination']

        self.assertEqual(destination(SATURDAY, '18:27'), 'Benetke / Venezia Mestre')
        self.assertEqual(destination(TUESDAY, '18:27'), 'Gorica / Gorizia')
        self.assertEqual(destination(SATURDAY, '18:50'), 'Gorica / Gorizia')


class Lines(Learned):
    def setUp(self):
        super().setUp()
        for target, kwargs in ((onward, {'_current': mock.DEFAULT}),):
            patch = mock.patch.multiple(target, **kwargs)
            patch.start()['_current'].return_value = True
            self.addCleanup(patch.stop)
        straight = mock.patch.object(onward.railtrack, 'between', return_value=None)
        straight.start()
        onward.shape.cache_clear()
        self.addCleanup(onward.shape.cache_clear)
        self.addCleanup(straight.stop)

    def test_the_patterns_go_on_and_add_the_station_the_feed_lacks(self):
        found = [{'routeId': 'IJPP:r7983', 'stops': [NOVA['gtfsId'], GORIZIA['gtfsId']], 'last': 'Gorizia Centrale'},
                 {'routeId': 'IJPP:r7974', 'stops': [GORIZIA['gtfsId'], NOVA['gtfsId']], 'last': 'Nova Gorica'}]
        patterns, stops = onward.extended_patterns(found, [_route('7983'), _route('7974'), None])
        self.assertEqual((patterns[0]['stops'][-1], patterns[0]['last'], patterns[1]), (MESTRE, 'Venezia Mestre', found[1]))
        venice = next(s for s in stops if s['gtfsId'] == MESTRE)
        self.assertEqual((venice['name'], [r['gtfsId'] for r in venice['routes']]), ('Venezia Mestre', ['IJPP:r7983']))
        self.assertIn(MESTRE, abroad.reached(stops, patterns))
        runs = variants.train_runs({'IJPP:r7983': {**_route('7983'), 'agencyId': 'IJPP:1161'}}, patterns,
                                   {NOVA['gtfsId']: 'Nova Gorica', MESTRE: 'Venezia Mestre'})
        self.assertEqual((runs['IJPP:r7983']['from'], runs['IJPP:r7983']['to']), ('Nova Gorica', 'Benetke / Venezia Mestre'))

    def test_a_lines_stops_go_on(self):
        route = {**_route('7985'), 'patterns': [{'code': 'p', 'stops': [NOVA, GORIZIA], 'patternGeometry': None, 'tripsForDate': []}]}
        out = onward.extended_route(route, SATURDAY)
        self.assertEqual((out['patterns'][0]['stops'][-1]['name'], out['onwardTo']), ('Treviso Centrale', 'Treviso Centrale'))
        self.assertEqual(out['patterns'][0]['shapeCoordinates'][0], [NOVA['lon'], NOVA['lat']])
        # A day with no run (the feed has these trains on the listed days only) still shows where the line goes.
        self.assertEqual(onward.extended_route(route, TUESDAY)['onwardTo'], 'Treviso Centrale')
        other = {**_route('7982'), 'patterns': route['patterns']}
        self.assertEqual(onward.extended_route(other, SATURDAY), other)

    def test_the_line_map_draws_the_way_on(self):
        route = {**_route('7983'), 'patterns': [{'code': 'p', 'stops': [NOVA, GORIZIA]}]}
        [beyond] = onward.rail_routes([route], SATURDAY)
        shape = onward.shape(beyond['patterns'][0]['code'])
        stops = beyond['patterns'][0]['stops']
        with mock.patch.object(raillines.scheduled, 'service_day', return_value=SATURDAY):
            drawn = list(raillines._running([beyond], {beyond['patterns'][0]['code']: shape}))
        self.assertEqual(len(drawn), 1)
        self.assertEqual(len(shape['distances']), len(stops))

    def test_the_stations_beyond_have_trains_only_with_a_listed_date_ahead(self):
        self.assertIn(MESTRE, onward.served(date(2026, 12, 29), 60))
        self.assertIn(TREVISO, onward.served(date(2027, 6, 12), 60))
        self.assertEqual(onward.served(date(2027, 12, 11), 60), set())


class DataFile(SimpleTestCase):
    def test_a_file_that_lacks_a_part_leaves_the_trains_where_the_feed_ends_them(self):
        whole = onward.DATA.read_text(encoding='utf-8')
        self.addCleanup(onward.data.cache_clear)
        for broken in ('{"trains": {}, "validTo": "2027-06-12"}', whole.replace('"calls"', '"call"'),
                       whole.replace('IJPP:INTL-8300115', 'IJPP:INTL-x', 1), '[1]', whole[:200]):
            path = mock.Mock(read_text=mock.Mock(return_value=broken))
            path.name = 'broken.json'
            onward.data.cache_clear()
            with mock.patch.object(onward, 'DATA', path), mock.patch.object(onward, 'HZPP', path), self.assertLogs(onward.logger, 'WARNING'):
                self.assertEqual((onward.data()['trains'], onward.legs([_trip()]), onward.shapes(), onward.served(date(2026, 12, 29), 60)),
                                 ({}, [], {}, set()), broken[:60])

    def test_every_run_is_in_time_order_and_meets_the_feed_in_one_station(self):
        data = onward.data()
        self.assertEqual(sorted(data['trains']), ['1280', '1281', '1470', '1471', '7983', '7985'])
        for number, runs in data['trains'].items():
            for run in runs:
                clocks = [t for _, a, d in run['calls'] for t in (a, d) if t]
                self.assertEqual(clocks, sorted(clocks), number)
                self.assertTrue(all(d <= run['validTo'].replace('-', '') for d in run['dates']), number)
                for stop_id, _, _ in onward._beyond(run):
                    self.assertTrue(abroad.is_abroad_stop(data['stations'][stop_id][0], stop_id), (number, stop_id))


SUMMER = date(2027, 7, 3)  # HŽPP lists 1280, 1281, 1470 and 1471
BISTRICA = {'gtfsId': 'IJPP:1123053', 'name': 'Ilirska Bistrica', 'lat': 45.569167, 'lon': 14.235974}
LJUBLJANA = {'gtfsId': 'IJPP:1122804', 'name': 'Ljubljana', 'lat': 46.058, 'lon': 14.511}
RIJEKA, SAPJANE = 'IJPP:INTL-7800013', 'IJPP:INTL-7800067'


class Summer(Learned):
    """HŽPP's trains (data/trains_hzpp.json): the feed has them to or from a station in Slovenia, where HŽPP has no
    time of its own (KG5 T2)."""

    def setUp(self):
        super().setUp()
        patch = mock.patch.dict(abroad._runs, clear=True)
        patch.start()
        self.addCleanup(patch.stop)

    def _south(self, arrives='08:31', day=SUMMER) -> dict:
        return _trip('1281', '06:30', arrives, day, stops=(LJUBLJANA, BISTRICA))

    def _north(self, leaves='20:35') -> dict:
        return _trip('1280', leaves, '22:19', SUMMER, stops=(BISTRICA, LJUBLJANA))

    def test_a_train_goes_on_to_rijeka_and_another_comes_from_it(self):
        [south] = onward.legs([self._south()])
        self.assertEqual([s['name'] for s in south['stops']], ['Ilirska Bistrica', 'Šapjane', 'Opatija Matulji', 'Rijeka'])
        self.assertEqual((south['departures'][0], south['arrivals'][1], south['arrivals'][-1]),
                         (_at(SUMMER, '08:31'), _at(SUMMER, '09:08'), _at(SUMMER, '10:05')))
        [north] = onward.legs([self._north()])
        self.assertEqual([s['name'] for s in north['stops']], ['Rijeka', 'Opatija Matulji', 'Šapjane', 'Ilirska Bistrica'])
        self.assertEqual((north['departures'][0], north['departures'][-2], north['arrivals'][-1], north.get('standsFrom')),
                         (_at(SUMMER, '19:21'), _at(SUMMER, '20:21'), _at(SUMMER, '20:35'), None))

    def test_not_joined_out_of_season_or_where_the_times_do_not_fit(self):
        self.assertEqual(onward.legs([self._south(day=SATURDAY)]), [])  # January
        self.assertEqual(onward.legs([self._south(arrives='07:00')]), [])  # over an hour before Šapjane
        self.assertEqual(onward.legs([self._south(arrives='09:30')]), [])  # after HŽPP has it at Šapjane
        self.assertEqual(onward.legs([self._north(leaves='20:00')]), [])  # before HŽPP has it at Šapjane
        self.assertEqual(onward.legs([self._north(leaves='23:00')]), [])

    def test_no_time_is_made_up_at_the_joint(self):
        start = _at(SUMMER, '00:00')
        for trip in (self._south(), self._north()):
            self.assertEqual(onward.stoptimes(BISTRICA['gtfsId'], onward.legs([trip]), start, start + 86400), [])

    def test_the_boards_beyond_name_the_trains_other_end(self):
        def rows(stop_id, kind, trip):
            start = _at(SUMMER, '00:00')
            found = mapping.build_board(stop_id, onward.stoptimes(stop_id, onward.legs([trip]), start, start + 86400), kind, [], foreign=True)
            return [(r['scheduledAt'], r['destination']) for r in found]

        self.assertEqual(rows(RIJEKA, 'departure', self._north()), [(mapping.iso(_at(SUMMER, '19:21')), 'Ljubljana')])
        self.assertEqual(rows(RIJEKA, 'arrival', self._south()), [(mapping.iso(_at(SUMMER, '10:05')), 'Ljubljana')])
        self.assertEqual(rows(SAPJANE, 'departure', self._south()), [(mapping.iso(_at(SUMMER, '09:23')), 'Reka / Rijeka')])

    def test_the_feeds_leg_is_learned_to_end_in_rijeka(self):
        scheduled._one_each([self._south(), self._north()])
        day = abroad.service_day_of(SUMMER)
        self.assertEqual(abroad.run_end('IJPP:INTL-t1281', day, 'departure')['name'], 'Rijeka')
        self.assertEqual(abroad.run_end('IJPP:INTL-t1280', day, 'arrival')['name'], 'Rijeka')

    def test_the_line_comes_from_beyond_too(self):
        straight = mock.patch.object(onward.railtrack, 'between', return_value=None)
        current = mock.patch.object(onward, '_current', return_value=True)
        for patch in (straight, current):
            patch.start()
            self.addCleanup(patch.stop)
        onward.shape.cache_clear()
        self.addCleanup(onward.shape.cache_clear)
        found = [{'routeId': 'IJPP:r1280', 'stops': [BISTRICA['gtfsId'], LJUBLJANA['gtfsId']], 'first': 'Ilirska Bistrica', 'last': 'Ljubljana'}]
        [pattern], stops = onward.extended_patterns(found, [_route('1280')])
        self.assertEqual((pattern['stops'][0], pattern['first'], pattern['last']), (RIJEKA, 'Rijeka', 'Ljubljana'))
        self.assertIn(RIJEKA, [s['gtfsId'] for s in stops])
        route = {**_route('1280'), 'patterns': [{'code': 'p', 'stops': [BISTRICA, LJUBLJANA], 'patternGeometry': None}]}
        out = onward.extended_route(route, SUMMER)
        self.assertEqual((out['patterns'][0]['stops'][0]['name'], out['onwardFrom'], out.get('onwardTo')), ('Rijeka', 'Reka / Rijeka', None))
        [beyond] = onward.rail_routes([route], SUMMER)
        self.assertEqual([s['name'] for s in beyond['patterns'][0]['stops']][::3], ['Rijeka', 'Ilirska Bistrica'])

    def test_a_broken_file_is_refused_whole(self):
        run = {'dates': ['20270703'], 'before': True, 'calls': [['a', '09:00', '09:01'], ['b', '10:00', '10:00']]}
        stations = {'a': ['A', 1, 2], 'b': ['B', 1, 2]}
        with self.assertRaises(ValueError):  # a time at the joint of a run that only comes in
            onward._checked({'validTo': '20271211', 'stations': stations, 'trains': {'1': [run]}})
