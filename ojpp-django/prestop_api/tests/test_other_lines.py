"""The coast boat, the castle funicular, the Pohorje cable car and the car train (KG5 M1): the folders of data/gtfs as
committed, read as the server reads them."""
from datetime import date, datetime
from unittest import mock

from django.test import SimpleTestCase

from prestop_api import city_journeys, gps_habit, mapping, pricing, stopgroups, stopservice, supplement, trips
from prestop_api.roads import repair_in_bays

NAMES = ('Zlatoperka', 'GradVzpenjaca', 'PohorskaVzpenjaca')
FEEDS = {name: supplement.parse(name, supplement._local_zip(str(supplement.LOCAL_GTFS / name))) for name in NAMES}
MONDAY, FRIDAY, SUNDAY = date(2026, 7, 6), date(2026, 7, 10), date(2026, 7, 12)


def board(stop_id: str, day: date, hour: int = 0, kind: str = 'departure') -> list[dict]:
    start = int(datetime(day.year, day.month, day.day, hour, tzinfo=supplement.LOCAL).timestamp())
    calls = supplement.stoptimes(stop_id, start, (27 - hour) * 3600, 100, {})  # to 3:00 the next night
    return mapping.build_board(stop_id, calls, kind, [])


def clock(row: dict) -> str:
    return datetime.fromisoformat(row['scheduledAt']).astimezone(supplement.LOCAL).strftime('%H:%M')


class OtherLines(SimpleTestCase):
    def setUp(self):
        for patcher in (mock.patch.object(supplement, '_feeds', return_value=FEEDS), mock.patch.object(gps_habit, 'ghost_mode', return_value='off'),
                        mock.patch.object(supplement, '_hand_kept', return_value=dict.fromkeys(NAMES, ''))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_the_boat_sails_july_mondays_and_sundays_never_fridays_or_in_winter(self):
        self.assertEqual([(clock(r), r['destination']) for r in board('Zlatoperka:izola', MONDAY)],
                         [('08:00', 'Koper'), ('09:10', 'Piran'), ('11:45', 'Koper'), ('15:00', 'Piran'), ('16:40', 'Koper'), ('18:45', 'Piran')])
        row = board('Zlatoperka:piran', MONDAY)[0]
        self.assertEqual((row['mode'], row['vehicle'], row['destination']), ('bus', 'ferry', 'Izola pomol'))
        self.assertEqual(board('Zlatoperka:izola', FRIDAY), [])
        self.assertEqual(board('Zlatoperka:ankaran', MONDAY), [])
        self.assertEqual([clock(r) for r in board('Zlatoperka:ankaran', SUNDAY)], ['09:00', '13:15'])
        # No date of 2027 is made up: nothing sails, and the piers count as served by no run.
        self.assertEqual(board('Zlatoperka:izola', date(2027, 7, 5)), [])
        self.assertNotIn('Zlatoperka:izola', supplement.running_stops([date(2026, 12, 7)]))
        self.assertEqual(supplement.routes()['Zlatoperka:boat']['season'], {'from': '2026-07-06', 'to': '2026-08-27'})

    def test_the_funicular_has_opening_hours_and_no_departures(self):
        self.assertEqual(board('GradVzpenjaca:spodnja', date(2027, 2, 1)), [])
        for day, hours in ((date(2027, 2, 1), ('09:00', '19:00')), (date(2027, 7, 1), ('09:00', '22:00')),
                           (date(2026, 12, 31), ('09:00', '17:00')), (date(2027, 1, 1), ('10:00', '19:00'))):
            with self.subTest(day=day):
                found = supplement.frequent(['GradVzpenjaca:spodnja'], day)
                self.assertEqual([(f['from'], f['to'], f['everySeconds'], f['destination'], f['color']) for f in found], [(*hours, 240, 'Ljubljanski grad', '#9A5B1E')])
        self.assertEqual(supplement.frequent(['GradVzpenjaca:spodnja'], date(2028, 2, 1)), [])
        line, _ = trips.build_line(supplement.otp_route('GradVzpenjaca:funicular', date(2027, 2, 1)), date(2027, 2, 1))
        self.assertEqual((line['mode'], line['vehicle'], [(p['frequent'], p['departures']) for p in line['patterns']]),
                         ('rail', 'funicular', [([{'from': '09:00', 'to': '19:00', 'everySeconds': 240}], [])] * 2))
        # Its stops are served (they stay on the map and in search), though no trip calls there.
        self.assertLessEqual({'GradVzpenjaca:spodnja', 'GradVzpenjaca:zgornja'}, supplement.running_stops([date(2027, 2, 1)]))

    def test_the_cable_car_on_the_hour_not_mondays_at_eight_or_six_later_on_thursdays(self):
        hours = lambda day: [clock(r) for r in board('PohorskaVzpenjaca:spodnja', day, 3)]
        monday = hours(date(2026, 12, 28))
        self.assertEqual((monday[0], monday[-1], len(monday), {'08:00', '18:00'} & set(monday)), ('07:00', '21:00', 13, set()))
        self.assertLessEqual({'08:00', '18:00'}, set(hours(date(2026, 12, 29))))
        thursday = hours(date(2026, 12, 31))
        self.assertEqual((thursday[-3:], len(thursday)), (['00:00', '01:00', '02:00'], 20))
        # The operator's calendar ends with 2026: no hour of 2027 is made up.
        self.assertEqual(hours(date(2027, 1, 4)), [])
        self.assertEqual(supplement.routes()['PohorskaVzpenjaca:cablecar']['season'], {'from': '2026-01-01', 'to': '2026-12-31'})

    def test_after_the_season_its_stops_leave_the_map_but_a_railway_station_stays(self):
        stops = mapping.build_stops(supplement.stops() + [{'gtfsId': 'IJPP:3', 'name': 'Podbrdo', 'lat': 46.2, 'lon': 13.97, 'routes': [{'gtfsId': 'IJPP:r', 'mode': 'RAIL'}]}])
        ids = {s['id'] for s in stops}
        unserved = ids - supplement.running_stops([date(2027, 1, 4)])
        self.assertEqual(stopservice.empty_markers(stops, unserved, set()),
                         {i for i in ids if i.startswith(('Zlatoperka:', 'PohorskaVzpenjaca:'))})

    def test_a_boat_arriving_at_the_loops_own_pier_names_where_it_came_from(self):
        arrivals = [(clock(r), r['destination']) for r in board('Zlatoperka:izola', MONDAY, kind='arrival')]
        self.assertEqual(arrivals[0], ('09:05', 'Koper pomol'))
        self.assertIn('Piran pomol', [name for _, name in arrivals])

    def test_a_boat_and_a_cable_are_drawn_as_their_own_shapes_never_matched(self):
        with mock.patch('prestop_api.roads.repair_in_bays', wraps=repair_in_bays) as roads, \
                mock.patch('prestop_api.railtrack.along') as rails:
            for name, route, day in (('Zlatoperka', 'boat', MONDAY), ('PohorskaVzpenjaca', 'cablecar', date(2026, 12, 28)),
                                     ('GradVzpenjaca', 'funicular', date(2027, 1, 4))):
                line, complete = trips.build_line(supplement.otp_route(f'{name}:{route}', day), day)
                self.assertTrue(complete)
                for p in line['patterns']:
                    distances = [s['distance'] for s in p['stops']]
                    self.assertEqual(distances, sorted(distances), (name, p['headsign']))
                    self.assertGreater(len(p['geometry']), 2 if name != 'GradVzpenjaca' else 1)
            roads.assert_not_called()
            rails.assert_not_called()
        # The boat calls at Izola three times: each call lies further along its own way.
        weekday = next(p for p in trips.build_line(supplement.otp_route('Zlatoperka:boat', MONDAY), MONDAY)[0]['patterns'] if len(p['stops']) == 5)
        self.assertGreater(weekday['stops'][-1]['distance'], 2 * weekday['stops'][2]['distance'])
        self.assertEqual({s['name']: s.get('approximate') for s in weekday['stops']}, {'Izola pomol': None, 'Koper pomol': True, 'Piran pomol': None})

    def test_nothing_live_is_expected_of_them_and_no_town_search_rides_them_yet(self):
        noon = datetime(2026, 7, 6, 12, tzinfo=supplement.LOCAL).timestamp()
        self.assertEqual(supplement.running(noon), [])
        self.assertEqual(supplement.timetable_runs(noon, 600, 600), [])
        self.assertEqual(city_journeys._feeds(), {})

    def test_a_pier_stays_apart_from_a_bus_stop_beside_it(self):
        stops = mapping.build_stops(supplement.stops() + [
            {'gtfsId': 'IJPP:1', 'name': 'Piran pomol', 'lat': 45.52647, 'lon': 13.56667, 'routes': [{'gtfsId': 'IJPP:r', 'mode': 'BUS'}]}])
        merged, groups = stopgroups.merge(stops)
        by_id = {s['id']: s for s in merged}
        self.assertEqual(groups, {})
        self.assertEqual((by_id['Zlatoperka:piran']['vehicle'], by_id['Zlatoperka:piran']['modes'], by_id['IJPP:1'].get('vehicle')), ('ferry', ['bus'], None))
        self.assertEqual((by_id['GradVzpenjaca:spodnja']['vehicle'], by_id['GradVzpenjaca:spodnja']['modes']), ('funicular', ['rail']))
        self.assertTrue(by_id['Zlatoperka:koper']['approximate'])
        self.assertEqual(stopgroups.places(merged), {})

    def test_a_station_with_car_trains_only_stays_a_railway_station(self):
        avt = {'gtfsId': 'IJPP:a', 'mode': 'RAIL', 'shortName': 'AVT 850', 'agency': {'gtfsId': 'IJPP:1161'}}
        stop, = mapping.build_stops([{'gtfsId': 'IJPP:2', 'name': 'Podbrdo', 'lat': 46.2, 'lon': 13.97, 'routes': [avt]}])
        self.assertNotIn('vehicle', stop)

    def test_the_car_train_is_the_feeds_own_avt_trains(self):
        route = {'shortName': 'AVT 850', 'mode': 'RAIL', 'agency': {'gtfsId': 'IJPP:1161'}}
        self.assertEqual(mapping.vehicle_of(route), 'carTrain')
        self.assertEqual(mapping.vehicle_of({'shortName': 'AVT850', 'agencyId': 'IJPP:1161', 'mode': 'RAIL'}), 'carTrain')
        for other in ({**route, 'shortName': 'LP 4203'}, {**route, 'shortName': 'AVTOBUS'}, {**route, 'mode': 'BUS'},
                      {**route, 'agency': {'gtfsId': 'IJPP:1119'}}, {}):
            self.assertIsNone(mapping.vehicle_of(other), other)


class Fares(SimpleTestCase):
    """Each connection against the operator's list (read 2026-12-31), in euro cents."""

    def priced(self, route, origin, destination, mode='bus', name='', language='en', **profile):
        end = lambda s: {'stopId': s, 'name': s}
        ride = {'mode': mode, 'tripId': 'x:t', 'routeId': route, 'routeName': name, 'origin': end(origin), 'destination': end(destination),
                'geometry': [[14.0, 46.0], [14.001, 46.0]], 'effectiveDeparture': '2026-07-06T08:00:00+02:00', 'effectiveArrival': '2026-07-06T09:00:00+02:00'}
        journey = pricing.price_journey({'legs': [ride]}, profile, language)
        return ride['price']['amountCents'], journey['legs'][0]['price']['basis']

    def test_the_boat_by_pair_of_piers_either_way_with_every_stop_of_the_timetable_priced(self):
        listed = {('izola', 'koper'): 800, ('izola', 'piran'): 900, ('izola', 'ankaran'): 900, ('koper', 'piran'): 1200,
                  ('ankaran', 'koper'): 600, ('ankaran', 'piran'): 1300}
        for (a, b), cents in listed.items():
            for origin, destination in ((a, b), (b, a)):
                self.assertEqual(self.priced('Zlatoperka:boat', f'Zlatoperka:{origin}', f'Zlatoperka:{destination}')[0], cents, (origin, destination))
        self.assertEqual({p for pair in listed for p in pair}, {s.split(':')[1] for s in FEEDS['Zlatoperka']['stops']})
        self.assertEqual(self.priced('Zlatoperka:boat', 'Zlatoperka:izola', 'Zlatoperka:piran')[1],
                         'Zlatoperka 2026, single ticket (return 16 €; under 14 4,50 €); bicycle 2 €, bought on board')

    def test_funicular_and_cable_car_at_full_price_whatever_cards_are_held(self):
        for name, route, cents in (('GradVzpenjaca', 'funicular', 330), ('PohorskaVzpenjaca', 'cablecar', 1000)):
            got = self.priced(f'{name}:{route}', f'{name}:spodnja', f'{name}:zgornja', mode='rail', language='sl', cards=['urbana-monthly'])
            self.assertEqual(got[0], cents, got)
            self.assertNotIn('Urbana', got[1])

    def test_a_pair_the_list_does_not_name_is_unknown_never_free(self):
        for origin, destination in (('Zlatoperka:izola', 'Zlatoperka:izola'), ('Zlatoperka:izola', None)):
            self.assertIsNone(self.priced('Zlatoperka:boat', origin, destination)[0])

    def test_the_car_trains_passenger_pays_the_listed_fare_between_each_pair_of_stations(self):
        for a, b, cents in (('Most na Soči', 'Bohinjska Bistrica', 360), ('Podbrdo', 'Bohinjska Bistrica', 180), ('Podbrdo', 'Most na Soči', 320),
                            ('Most na Soči', 'Nova Gorica', 410), ('Podbrdo', 'Nova Gorica', 580), ('Bohinjska Bistrica', 'Nova Gorica', 670)):
            for origin, destination in ((a, b), (b, a)):
                # The geometry is 80 m long: the fare comes from the list's distance.
                self.assertEqual(self.priced('IJPP:1', origin, destination, mode='rail', name='AVT 850')[0], cents, (origin, destination))
