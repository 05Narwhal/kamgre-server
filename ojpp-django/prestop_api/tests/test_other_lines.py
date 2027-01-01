"""The coast boat, the castle funicular, the Pohorje cable car and the car train (KG5 M1): the folders of data/gtfs as
committed, read as the server reads them."""
from datetime import date, datetime, timedelta
from typing import Optional
from unittest import mock

from django.test import SimpleTestCase, TestCase, override_settings

from prestop_api import cabins, city_journeys, gps_habit, journeys, lift_journeys, mapping, other_lines, names, pricing, sources, stopgroups, stopservice, supplement, trainlive, trips
from prestop_api.roads import repair_in_bays

NAMES = ('Zlatoperka', 'GradVzpenjaca', 'PohorskaVzpenjaca')
FEEDS = {name: supplement.parse(name, supplement._local_zip(str(supplement.LOCAL_GTFS / name))) for name in NAMES}
MONDAY, FRIDAY, SUNDAY = date(2026, 7, 6), date(2026, 7, 10), date(2026, 7, 12)


def board(stop_id: str, day: date, hour: int = 0, kind: str = 'departure') -> list[dict]:
    start = int(datetime(day.year, day.month, day.day, hour, tzinfo=supplement.LOCAL).timestamp())
    calls = supplement.stoptimes(stop_id, start, (27 - hour) * 3600, 100, {})  # to 3:00 the next night
    return mapping.build_board(stop_id, calls, kind, [])


def spans(stop_ids: list[str], day: date, if_ski_closed: bool = False) -> list[tuple[str, str]]:
    return sorted((f['from'], f['to']) for f in supplement.frequent(stop_ids, day) if f.get('onlyIfSkiClosed', False) == if_ski_closed)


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

    def test_the_night_into_2027_runs_up_to_midnight_then_non_stop_down_and_round_trips(self):
        day = date(2026, 12, 31)
        self.assertEqual([clock(r) for r in board('PohorskaVzpenjaca:spodnja', day, 21)], ['21:00', '22:00', '23:00', '00:00', '01:00', '02:00'])
        self.assertEqual([clock(r) for r in board('PohorskaVzpenjaca:zgornja', day, 21)], ['21:00', '22:00', '23:00', '01:00', '02:00'])
        self.assertEqual(spans(['PohorskaVzpenjaca:zgornja'], day), [('00:00', '01:00')])
        self.assertEqual(spans(['PohorskaVzpenjaca:spodnja'], day), [])

    def test_a_day_on_carried_on_regular_hours_says_so_and_health_asks_for_the_calendar(self):
        # No calendar is missing now: the mechanism, for the year one is.
        span = {'PohorskaVzpenjaca:cablecar': {'from': '2028-01-01', 'to': '2028-12-31', 'remindAfter': '2028-01-31'}}
        with mock.patch.dict(FEEDS['PohorskaVzpenjaca'], {'regular': span}):
            self.assertEqual(supplement.regular_stop(['PohorskaVzpenjaca:spodnja'], date(2028, 1, 4)), 2028)
            self.assertIsNone(supplement.regular_stop(['GradVzpenjaca:spodnja', 'IJPP:1'], date(2028, 1, 4)))
            status = lambda day: {h['id']: h['status'] for h in other_lines.health(day)}['city-timetables:PohorskaVzpenjaca']
            self.assertEqual((status(date(2028, 1, 31)), status(date(2028, 2, 1))), ('live', 'stale'))
        self.assertIsNone(supplement.regular_stop(['PohorskaVzpenjaca:spodnja'], date(2027, 1, 2)))

    def test_health_asks_for_next_years_calendar_two_weeks_before_the_lifts_end(self):
        status = lambda day: {h['id']: h['status'] for h in other_lines.health(day)}
        self.assertEqual(set(status(date(2027, 12, 16)).values()), {'live'})
        self.assertEqual(status(date(2027, 12, 17)), {'city-timetables:GradVzpenjaca': 'stale', 'city-timetables:PohorskaVzpenjaca': 'stale'})

    def test_a_lifts_station_is_found_by_its_former_name_and_its_lines(self):
        self.assertEqual(supplement.other_names('GradVzpenjaca:spodnja'), ['Vzpenjača Krekov trg', 'Vzpenjača na Ljubljanski grad'])
        self.assertEqual(supplement.other_names('PohorskaVzpenjaca:zgornja'), ['Pohorska vzpenjača, zgornja postaja', 'Pohorska vzpenjača'])
        self.assertEqual(supplement.other_names('IJPP:1'), [])
        self.assertEqual({(r['shortName'], r['longName']) for rid, r in supplement.routes().items() if 'Vzpenjaca' in rid},
                         {('GRAD', 'Vzpenjača na Ljubljanski grad'), ('POH', 'Pohorska vzpenjača')})

    def test_the_search_finds_both_lifts_by_old_and_new_names(self):
        markers = mapping.build_stops(supplement.stops())
        with mock.patch.object(stopservice, 'searchable', return_value=markers), mock.patch.object(sources.stops, 'get', return_value=mock.Mock(value={})), \
                mock.patch.object(sources, 'vocabulary', return_value=names.Vocabulary([m['name'] for m in markers])):
            found = lambda q: {s['id'] for _, s in sources.ranked_stations(q, 10)}
            funicular = {'GradVzpenjaca:spodnja', 'GradVzpenjaca:zgornja'}
            self.assertEqual(found('vzpenjača krekov trg'), {'GradVzpenjaca:spodnja'})
            self.assertEqual(found('ljubljanski grad'), funicular)
            self.assertEqual(found('pohorska vzpenjača'), {'PohorskaVzpenjaca:spodnja', 'PohorskaVzpenjaca:zgornja'})
            self.assertLessEqual(funicular, found('vzpenjača'))
            self.assertEqual(len(found('spodnja postaja')), 2)

    def test_after_the_season_its_stops_leave_the_map_but_a_railway_station_stays(self):
        stops = mapping.build_stops(supplement.stops() + [{'gtfsId': 'IJPP:3', 'name': 'Podbrdo', 'lat': 46.2, 'lon': 13.97, 'routes': [{'gtfsId': 'IJPP:r', 'mode': 'RAIL'}]}])
        ids = {s['id'] for s in stops}
        unserved = ids - supplement.running_stops([date(2028, 1, 4)])
        self.assertEqual(stopservice.empty_markers(stops, unserved, set()),
                         {i for i in ids if i.startswith(('Zlatoperka:', 'PohorskaVzpenjaca:', 'GradVzpenjaca:'))})

    def test_a_boat_arriving_at_the_loops_own_pier_names_where_it_came_from(self):
        arrivals = [(clock(r), r['destination']) for r in board('Zlatoperka:izola', MONDAY, kind='arrival')]
        self.assertEqual(arrivals[0], ('09:05', 'Koper pomol'))
        self.assertIn('Piran pomol', [name for _, name in arrivals])

    def test_a_boat_and_a_cable_are_drawn_as_their_own_shapes_never_matched(self):
        with mock.patch('prestop_api.roads.repair_in_bays', wraps=repair_in_bays) as roads, \
                mock.patch('prestop_api.railtrack.along') as rails:
            for name, route, day in (('Zlatoperka', 'boat', MONDAY), ('PohorskaVzpenjaca', 'cablecar', date(2027, 1, 4)),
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

    def test_nothing_live_is_expected_of_them_and_the_city_search_takes_the_boat_only(self):
        noon = datetime(2026, 7, 6, 12, tzinfo=supplement.LOCAL).timestamp()
        self.assertEqual(supplement.running(noon), [])
        self.assertEqual(supplement.timetable_runs(noon, 600, 600), [])
        self.assertEqual(list(city_journeys._feeds()), ['Zlatoperka'])

    def test_the_gateway_is_given_a_piers_and_a_lifts_position_not_an_id_it_does_not_know(self):
        # Koper - Piran pomol and Maribor - the cable car's top answered LOCATION_NOT_FOUND on the real gateway (KG5 Z).
        for stop_id in ('Zlatoperka:piran', 'PohorskaVzpenjaca:zgornja', 'GradVzpenjaca:spodnja'):
            place = {'name': 'x', 'latitude': 45.5, 'longitude': 13.5, 'stopId': stop_id}
            self.assertEqual(journeys._location(place)['location'], {'coordinate': {'latitude': 45.5, 'longitude': 13.5}})
        station = {'name': 'Koper', 'latitude': 45.5, 'longitude': 13.5, 'stopId': 'IJPP:1123012'}
        with mock.patch.object(journeys, '_merged', return_value=False), mock.patch.object(journeys, 'site_stops', return_value=set()):
            self.assertEqual(journeys._location(station)['location'], {'stopLocation': {'stopLocationId': 'IJPP:1123012'}})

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

    def test_the_funiculars_lower_station_is_at_krekov_trg_and_its_upper_one_at_the_castle(self):
        # M1 had the two swapped. OpenStreetMap: the castle (way 5821190) at 46.04885, 14.50857.
        line, = [l for l in lift_journeys.lines() if l['route']['vehicle'] == 'funicular']
        castle = {'latitude': 46.04885, 'longitude': 14.50857}
        self.assertLess(lift_journeys._meters(castle, line['top']), 80)
        self.assertGreater(lift_journeys._meters(castle, line['base']), 150)
        up = FEEDS['GradVzpenjaca']['shapes']['up']
        self.assertEqual((up[0], up[-1]), ([line['base']['lon'], line['base']['lat']], [line['top']['lon'], line['top']['lat']]))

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


IZOLA = ('Izola', 45.5386, 13.6594)
PIRAN = ('Piran', 45.5283, 13.5683)
KOPER = ('Koper', 45.5481, 13.7301)
ANKARAN = ('Ankaran', 45.5778, 13.7365)
CASTLE = ('Ljubljanski grad', 46.04885, 14.50857)
OLD_TOWN = ('Stari trg', 46.0472, 14.5067)
BEZIGRAD = ('Bežigrad', 46.0680, 14.5103)  # too far to walk to the funicular's lower station
MARIBOR = ('Maribor', 46.5590, 15.6470)
POHORJE = ('Hotel Bellevue', 46.5137, 15.5790)


def spot(place: tuple) -> dict:
    return {'name': place[0], 'latitude': place[1], 'longitude': place[2]}


def asked(origin: tuple, destination: tuple, when: str, mode: str = 'departAt', **body) -> dict:
    return journeys.parse_request({'origin': spot(origin), 'destination': spot(destination), 'dateTime': when, 'timeMode': mode,
                                   'modes': ['walk', 'bus', 'rail'], **body}, False)


def otp(*edges) -> dict:
    return {'planConnection': {'edges': [{'node': {'walkTime': 0, 'legs': legs}} for legs in edges]}}


def stamp(t: str) -> float:
    return datetime.fromisoformat(t).timestamp()


def ridden(data: dict) -> list[list[tuple]]:
    """Per connection, its rides: (vehicle, from, to, leaves, arrives)."""
    return [[(l['route'].get('vehicle'), l['from']['name'], l['to']['name'], l['start']['scheduledTime'][11:16], l['end']['scheduledTime'][11:16])
             for l in e['node']['legs'] if l['transitLeg']] for e in data['planConnection']['edges']]


class Planned(TestCase):
    """The planner's side (KG5 M3), with OTP's answers made here."""

    def setUp(self):
        for patcher in (mock.patch.object(supplement, '_feeds', return_value=FEEDS), mock.patch.object(gps_habit, 'ghost_mode', return_value='off'),
                        mock.patch.object(trainlive, 'trip_updates', return_value={}), mock.patch.object(city_journeys, '_hubs', return_value=[])):
            patcher.start()
            self.addCleanup(patcher.stop)
        city_journeys._cache.update(of=None)
        city_journeys._hub_answers.clear()
        self.queries = []

    def boats(self, req: dict, data: Optional[dict] = None) -> list[list[tuple]]:
        return ridden(city_journeys.add(data or otp(), req, None, None, 0)[0])

    def lifts(self, req: dict, *answer) -> dict:
        def query(_, variables):
            self.queries.append(variables)
            return otp(*answer)
        return lift_journeys.add(otp(), req, query, 2)

    def walk(self, origin: tuple, destination: tuple, start: str, minutes: int) -> dict:
        a, b = (city_journeys._spot(spot(p)) for p in (origin, destination))
        return city_journeys._walk(a, b, stamp(start), minutes * 60, minutes * 60)

    def test_izola_to_piran_takes_the_boat_on_a_july_monday_not_on_a_friday_nor_in_december(self):
        monday = self.boats(asked(IZOLA, PIRAN, '2026-07-06T08:30:00+02:00'))
        self.assertEqual(monday[0], [('ferry', 'Izola pomol', 'Piran pomol', '09:10', '09:55')])
        self.assertEqual(self.boats(asked(IZOLA, PIRAN, '2026-07-10T08:30:00+02:00')), [])
        req = asked(IZOLA, PIRAN, '2026-12-07T08:30:00+01:00')
        data, anchors = city_journeys.add(otp(), req, None, None, 0)
        self.assertEqual((ridden(data), anchors), ([], None))  # out of season: not even the cursors change

    def test_a_sunday_boat_goes_to_ankaran(self):
        self.assertEqual(self.boats(asked(IZOLA, ANKARAN, '2026-07-12T08:00:00+02:00'))[0],
                         [('ferry', 'Izola pomol', 'Ankaran Valdoltra pomol', '08:15', '08:55')])
        self.assertEqual(self.boats(asked(IZOLA, ANKARAN, '2026-07-06T08:00:00+02:00')), [])

    def test_a_faster_bus_does_not_take_the_boat_off_the_list(self):
        bus = [{**self.walk(IZOLA, PIRAN, '2026-07-06T09:20:00+02:00', 20), 'mode': 'BUS', 'transitLeg': True,
                'route': {'gtfsId': 'IJPP:r', 'shortName': '1', 'mode': 'BUS'}, 'trip': None}]
        found = self.boats(asked(IZOLA, PIRAN, '2026-07-06T09:00:00+02:00'), otp(bus))
        self.assertEqual([r[0][0] for r in found], [None, 'ferry'])

    def test_the_switch_off_or_a_search_by_bike_alone_takes_no_boat(self):
        self.assertEqual(self.boats(asked(IZOLA, PIRAN, '2026-07-06T08:30:00+02:00', boatsAndCables=False)), [])
        self.assertEqual(self.boats(asked(IZOLA, PIRAN, '2026-07-06T08:30:00+02:00', modes=['bike'])), [])
        with self.assertRaises(journeys.RequestError):
            asked(IZOLA, PIRAN, '2026-07-06T08:30:00+02:00', boatsAndCables='no')

    def test_a_change_between_a_bus_and_the_boat_takes_ten_minutes(self):
        def run(boat: bool, stops: list, departs: int, arrives: int) -> dict:
            return {'boat': boat, 'stops': stops, 'dep': [departs, arrives], 'arr': [departs, arrives],
                    'board': [True, True], 'alight': [True, True]}
        def found(second_leaves: int, boat: bool) -> int:
            runs = [run(False, ['A', 'B'], 1000, 2000), run(boat, ['B', 'C'], second_leaves, 4000)]
            at = {'A': [(0, 0)], 'B': [(0, 1), (1, 0)], 'C': [(1, 1)]}
            with mock.patch.object(city_journeys, '_neighbours', lambda s: {s: 0.0}):
                return len(city_journeys._options(runs, at, {'A': 0.0}, {'C': 0.0}, 0, 3000, 180, 1.33))
        self.assertEqual([found(2000 + gap, False) for gap in (180, 599, 600)], [1, 1, 1])
        self.assertEqual([found(2000 + gap, True) for gap in (180, 599, 600)], [0, 0, 1])

    def test_from_an_otp_ride_the_boat_is_taken_ten_minutes_later_or_not_at_all(self):
        def to_izola(arrives: str) -> list[dict]:
            leg = self.walk(BEZIGRAD, ('Izola pomol', 45.537658, 13.654924), '2026-07-06T07:00:00+02:00', 5)
            return [{**leg, 'mode': 'BUS', 'transitLeg': True, 'route': {'gtfsId': 'IJPP:r', 'mode': 'BUS'},
                     'end': {'scheduledTime': arrives, 'estimated': None}}]
        req = asked(BEZIGRAD, PIRAN, '2026-07-06T07:00:00+02:00')
        net = city_journeys._network(stamp('2026-07-06T06:00:00+02:00'), stamp('2026-07-06T20:00:00+02:00'), [], city_journeys._modes(req))
        def sails(arrives: str) -> Optional[list[str]]:
            legs = city_journeys._onward(to_izola(arrives), req, net)
            return legs and [l['start']['scheduledTime'][11:16] for l in legs if l['route'] and l['route'].get('vehicle')]
        # The 09:10 boat takes a rider off a bus by 09:00, not one who gets off at 09:01; the 15:00 one is taken when walking would be slower.
        self.assertEqual([sails(f'2026-07-06T{t}:00+02:00') for t in ('09:00', '09:01', '14:30')], [['09:10'], None, ['15:00']])

    @override_settings(PRESTOP_PREDICTIONS=False)
    def test_the_boat_is_a_leg_with_its_price_and_no_delay_or_road_shape(self):
        req = asked(IZOLA, PIRAN, '2026-07-06T08:30:00+02:00')
        data, _ = city_journeys.add(otp(), req, None, None, 0)
        with mock.patch('prestop_api.roads.repair_in_bays') as roads:
            journey = pricing.price_journey(journeys.build_journeys(data, req, [])[0], {}, 'en')
        roads.assert_not_called()
        leg = next(l for l in journey['legs'] if l['mode'] != 'walk')
        self.assertEqual((leg['mode'], leg['vehicle'], leg['headsign'], leg['price']['amountCents'], leg['predictedDelaySeconds']),
                         ('bus', 'ferry', 'Piran', 900, None))
        self.assertGreater(len(leg['geometry']), 2)

    def test_from_far_away_the_funicular_is_added_to_otps_way_to_krekov_trg(self):
        answer = [self.walk(BEZIGRAD, ('Spodnja postaja', 46.050136, 14.509685), '2027-07-05T12:00:00+02:00', 15)]
        data = self.lifts(asked(BEZIGRAD, CASTLE, '2027-07-05T12:00:00+02:00'), answer)
        self.assertEqual(ridden(data), [[('funicular', 'Spodnja postaja', 'Zgornja postaja', '12:19', '12:20')]])
        self.assertEqual((len(self.queries), self.queries[0]['destination']['location']['coordinate']),
                         (1, {'latitude': 46.050136, 'longitude': 14.509685}))
        legs = data['planConnection']['edges'][0]['node']['legs']
        self.assertEqual(([l['mode'] for l in legs], legs[1]['trip'], legs[1]['frequent']),
                         (['WALK', 'FUNICULAR', 'WALK'], None, {'from': '09:00', 'to': '22:00', 'everySeconds': 240}))

    @override_settings(PRESTOP_PREDICTIONS=False)
    def test_near_the_lower_station_it_is_walk_ride_walk_with_no_search_and_a_fare(self):
        req = asked(('Vodnikov trg', 46.0509, 14.5085), CASTLE, '2027-07-05T07:00:00+02:00')
        data = self.lifts(req)
        journey, = journeys.build_journeys(data, req, [])
        leg = pricing.price_journey(journey, {}, 'en')['legs'][1]
        self.assertEqual(self.queries, [])
        self.assertEqual((leg['mode'], leg['vehicle'], leg['tripId'], leg['frequent']['from'], leg['price']['amountCents']),
                         ('rail', 'funicular', None, '09:00', 330))
        self.assertEqual(leg['scheduledDeparture'][11:16], '09:04')  # not before it opens
        self.assertEqual(journey['legs'][0]['scheduledArrival'][11:16], '09:00')

    def test_down_from_the_castle_and_arriving_by_a_time(self):
        down = self.lifts(asked(CASTLE, ('Vodnikov trg', 46.0509, 14.5085), '2027-07-05T12:00:00+02:00'))
        self.assertEqual(ridden(down)[0][0][:3], ('funicular', 'Zgornja postaja', 'Spodnja postaja'))
        by = self.lifts(asked(('Vodnikov trg', 46.0509, 14.5085), CASTLE, '2027-07-05T12:00:00+02:00', 'arriveBy'))
        legs = by['planConnection']['edges'][0]['node']['legs']
        self.assertLessEqual(stamp(legs[-1]['end']['scheduledTime']), stamp('2027-07-05T12:00:00+02:00'))
        self.assertGreater(stamp(legs[-1]['end']['scheduledTime']), stamp('2027-07-05T11:55:00+02:00'))

    def test_the_funicular_is_no_detour_and_not_offered_when_closed_or_switched_off(self):
        for req in (asked(BEZIGRAD, OLD_TOWN, '2027-07-05T12:00:00+02:00'),  # under the castle, not at it
                    asked(('Vodnikov trg', 46.0509, 14.5085), CASTLE, '2027-07-05T22:30:00+02:00'),
                    asked(BEZIGRAD, CASTLE, '2027-07-05T12:00:00+02:00', boatsAndCables=False),
                    asked(BEZIGRAD, CASTLE, '2027-07-05T12:00:00+02:00', operators=['IJPP:1161'])):
            self.assertEqual(ridden(self.lifts(req)), [], req['destination'])
        self.assertEqual(self.queries, [])

    def test_the_cable_car_to_pohorje_keeps_to_its_hours(self):
        below = ('Radvanje', 46.5343, 15.6003)
        for when, leaves in (('2027-09-06T07:30:00+02:00', '09:00'), ('2027-09-07T07:30:00+02:00', '08:00')):  # no Monday 8:00
            self.assertEqual(ridden(self.lifts(asked(below, POHORJE, when)))[0][0][3], leaves)
        self.assertEqual(ridden(self.lifts(asked(below, POHORJE, '2028-01-03T07:30:00+01:00'))), [])
        answer = [self.walk(MARIBOR, ('Spodnja postaja', 46.532902, 15.599211), '2027-09-07T09:00:00+02:00', 30)]
        data = self.lifts(asked(MARIBOR, POHORJE, '2027-09-07T09:00:00+02:00'), answer)
        self.assertEqual(ridden(data)[0][0][3:], ('10:00', '10:07'))


class OnTheMapAndOutOfSeason(SimpleTestCase):
    """What the map draws, what search and the line page say when a season is over (other_lines.py, KG5 M4)."""

    def setUp(self):
        for patcher in (mock.patch.object(supplement, '_feeds', return_value=FEEDS),
                        mock.patch.object(other_lines.companies, 'table', return_value={'canonical': set()}),
                        mock.patch.object(other_lines.companies, 'canonical', side_effect=lambda agency, _: agency)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_line_and_its_piers_are_on_the_map_only_while_it_runs(self):
        drawn = lambda day: [l['vehicle'] for l in other_lines.map_lines(day)]
        self.assertEqual(sorted(drawn(MONDAY)), ['carTrain', 'ferry'])  # the cables' calendars start in December 2026
        self.assertEqual(sorted(drawn(date(2026, 12, 31))), ['cableCar', 'carTrain', 'funicular'])
        self.assertEqual(sorted(drawn(date(2028, 1, 4))), ['carTrain'])

    def test_a_stretch_the_boat_sails_twice_is_drawn_once(self):
        boat = next(l for l in other_lines.map_lines(MONDAY) if l['vehicle'] == 'ferry')
        edges = [frozenset((tuple(a), tuple(b))) for part in boat['geometry'] for a, b in zip(part, part[1:])]
        self.assertEqual(len(edges), len(set(edges)))
        self.assertGreater(len(edges), 20)
        self.assertEqual({s['name']: s.get('approximate') for s in boat['stops']},
                         {'Ankaran Valdoltra pomol': True, 'Izola pomol': None, 'Koper pomol': True, 'Piran pomol': None})

    def test_out_of_season_says_when_it_ran_and_never_a_new_date(self):
        routes, stops = other_lines.idle(date(2027, 1, 4))
        self.assertEqual(routes, {'Zlatoperka:boat': {'from': '2026-07-06', 'to': '2026-08-27'}})
        self.assertEqual(stops['Zlatoperka:ankaran'], {'from': '2026-07-06', 'to': '2026-08-27'})
        self.assertNotIn('GradVzpenjaca:spodnja', stops)

    def test_the_boats_line_page_has_its_timetable_by_days_and_its_fares(self):
        extra = other_lines.line_extra({'id': 'Zlatoperka:boat', 'vehicle': 'ferry'}, date(2026, 12, 7))
        self.assertEqual([(g['days'], len(g['runs']), [s['name'].split()[0] for s in g['stops']]) for g in extra['timetable']], [
            ([1, 2, 3, 4], 3, ['Izola', 'Koper', 'Izola', 'Piran', 'Izola']),
            ([7], 2, ['Izola', 'Ankaran', 'Koper', 'Izola', 'Piran', 'Izola'])])
        self.assertEqual(extra['timetable'][0]['runs'][0][1], {'arrival': '08:30', 'departure': '08:35'})
        self.assertEqual(extra['outOfSeason'], {'from': '2026-07-06', 'to': '2026-08-27'})
        self.assertEqual(extra['operatorUrl'], 'https://www.zlatoperka.com/')
        self.assertIn(('Izola pomol', 'Piran pomol', 900), [(r['from'], r['to'], r['oneWayCents']) for r in extra['fares']['rows']])
        self.assertNotIn('timetable', other_lines.line_extra({'id': 'GradVzpenjaca:funicular', 'vehicle': 'funicular'}, MONDAY))

    def test_the_car_trains_fares_are_those_of_the_stations_on_its_line(self):
        line = {'id': 'IJPP:1', 'vehicle': 'carTrain', 'patterns': [{'stops': [{'name': 'Bohinjska Bistrica'}, {'name': 'Podbrdo'}]}]}
        rows = other_lines.line_extra(line, MONDAY)['fares']['rows']
        self.assertEqual(rows, [{'from': 'Podbrdo', 'to': 'Bohinjska Bistrica', 'oneWayCents': 180, 'carCents': [1060, 1520, 2110]}])
        self.assertEqual(other_lines.line_extra({'id': 'IJPP:2', 'mode': 'rail'}, MONDAY), {})

    def test_search_finds_a_pier_out_of_season_and_the_map_does_not(self):
        markers = mapping.build_stops(supplement.stops())
        gone = frozenset(m['id'] for m in markers if m['id'].startswith('Zlatoperka:')) | {'IJPP:empty'}
        markers = markers + [{'id': 'IJPP:empty', 'name': 'Prazno', 'modes': ['bus']}]
        snapshot = mock.Mock(value={'list': markers})
        with mock.patch.object(stopservice.sources.stops, 'get', return_value=snapshot), mock.patch.object(stopservice, 'hidden', return_value=gone), \
                mock.patch.object(other_lines, 'idle', return_value=({}, {'Zlatoperka:izola': {'from': '2026-07-06', 'to': '2026-08-27'}})):
            found = {m['id']: m.get('outOfSeason') for m in stopservice.searchable()}
            self.assertNotIn('Zlatoperka:izola', {m['id'] for m in stopservice.markers()})
            self.assertEqual(stopservice.markers('Zlatoperka:izola')[0]['outOfSeason'], {'from': '2026-07-06', 'to': '2026-08-27'})
        self.assertEqual(found['Zlatoperka:izola'], {'from': '2026-07-06', 'to': '2026-08-27'})
        # A pier hidden for having nothing to show is still found (with a date only once its season is known); an
        # empty bus stop stays out.
        self.assertIsNone(found['Zlatoperka:piran'])
        self.assertNotIn('IJPP:empty', found)


# The operator's "Koledar obratovanja 2027" (visitpohorje.si), its legend written a second time here, apart from the
# day-by-day table the rides are made from (data/gtfs/PohorskaVzpenjaca/days.txt).
def days_of(month: int, *numbers) -> set[date]:
    return {date(2027, month, d) for n in numbers for d in (range(n[0], n[1] + 1) if isinstance(n, tuple) else [n])}


CLOSED = days_of(4, (5, 7), (12, 14), (19, 21)) | days_of(5, (3, 5)) | days_of(10, (4, 6), (11, 13), (18, 20))
NIGHT_HOLIDAYS = days_of(1, (3, 6)) | days_of(2, (15, 26)) | days_of(12, (27, 31))
BIKE_LISTED = days_of(4, (26, 29)) | days_of(5, 6, 17, 27) | days_of(6, 22, 25) | days_of(8, 5, 15) | days_of(10, (25, 29)) | days_of(11, 1, 18)
BIKE_HOURS = {4: ('10:00', '18:00'), 5: ('10:00', '18:00'), 6: ('10:00', '19:00'), 7: ('10:00', '19:00'), 8: ('10:00', '19:00'),
              9: ('10:00', '18:00'), 10: ('10:00', '17:00'), 11: ('10:00', '16:00')}


def calendar_2027(day: date) -> tuple[list[str], list[tuple[str, str]], list[tuple[str, str]]]:
    """(rides on the full hour, non-stop hours, non-stop only if the ski slopes are closed) of a day of 2027."""
    if day in CLOSED:
        return [], [], []
    weekday, month = day.weekday(), day.month  # 0 Monday
    windows, if_closed, night = [], [], False
    if month in (1, 2, 3, 12):
        windows.append(('07:45', '15:00') if month == 3 else ('08:45', '16:00'))
        night = weekday in (3, 4, 5) or day in NIGHT_HOLIDAYS
        if night:
            windows.append(('17:45', '00:00' if (month, day.day) == (12, 31) else '21:00'))
        if month == 3 and (weekday >= 4 or day.day == 29):
            if_closed.append(('10:00', '17:00'))
    elif weekday >= 4 or day in BIKE_LISTED:
        windows.append(BIKE_HOURS[month])
    elif month in (7, 8) or (month == 6 and day.day >= 28):
        windows.append(('11:00', '19:00'))
    hours = [f'{h:02d}:00' for h in range(7, 22)]
    if weekday == 0 and not night:
        hours.remove('18:00' if month in (1, 2, 3, 12) else '08:00')
    inside = lambda h: any(a <= h <= ('24:00' if b == '00:00' else b) for a, b in windows)
    return [h for h in hours if not inside(h)], windows, if_closed


class CableCar2027(SimpleTestCase):
    def setUp(self):
        for patcher in (mock.patch.object(supplement, '_feeds', return_value=FEEDS), mock.patch.object(gps_habit, 'ghost_mode', return_value='off')):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_every_day_of_2027_has_the_calendars_rides_and_non_stop_hours_both_ways(self):
        day, count = date(2027, 1, 1), 0
        while day.year == 2027:
            hours, windows, if_closed = calendar_2027(day)
            for end in ('spodnja', 'zgornja'):
                stop = f'PohorskaVzpenjaca:{end}'
                self.assertEqual([clock(r) for r in board(stop, day, 3)], hours, (day, end))
                self.assertEqual((spans([stop], day), spans([stop], day, True)), (windows, if_closed), (day, end))
            day, count = day + timedelta(days=1), count + 1
        self.assertEqual(count, 365)
        self.assertEqual((board('PohorskaVzpenjaca:spodnja', date(2028, 1, 4), 3), spans(['PohorskaVzpenjaca:spodnja'], date(2028, 1, 4))), ([], []))

    def test_days_read_off_the_calendar_itself(self):
        got = lambda *d: (len(board('PohorskaVzpenjaca:spodnja', date(2027, *d), 3)), spans(['PohorskaVzpenjaca:spodnja'], date(2027, *d)))
        ski, night = ('08:45', '16:00'), ('17:45', '21:00')
        self.assertEqual(got(1, 1), (3, [ski, night]))                          # 7:00, 8:00, 17:00
        self.assertEqual(got(1, 4), (3, [ski, night]))                          # a Monday with night skiing keeps all
        self.assertEqual(got(1, 11), (6, [ski]))                                # a ski Monday: 8:00 runs, 18:00 not
        self.assertEqual(got(3, 27), (3, [('07:45', '15:00'), night]))          # 7:00, 16:00, 17:00
        self.assertEqual(got(4, 5), (0, []))                                    # the special inspection
        self.assertEqual(got(7, 1), (6, [('11:00', '19:00')]))
        self.assertEqual(got(9, 6), (14, []))                                   # a grey Monday: no 8:00
        self.assertEqual(got(12, 31), (3, [ski, ('17:45', '00:00')]))

    def test_the_line_page_has_both_the_full_hours_and_the_non_stop_hours(self):
        def page(day: date) -> list:
            line, _ = trips.build_line(supplement.otp_route('PohorskaVzpenjaca:cablecar', day), day)
            return [(len(p['departures']), [(w['from'], w['to'], w['everySeconds'], w.get('onlyIfSkiClosed', False)) for w in p['frequent']]) for p in line['patterns']]

        self.assertEqual(page(date(2027, 3, 7)), [(7, [('07:45', '15:00', 0, False), ('10:00', '17:00', 0, True)])] * 2)
        self.assertEqual(page(date(2027, 9, 7)), [(15, [])] * 2)
        self.assertEqual(page(date(2027, 10, 5)), [(0, [])] * 2)

    def test_the_planner_takes_a_cabin_at_once_in_non_stop_hours_else_the_full_hour(self):
        line = next(l for l in lift_journeys.lines() if l['route']['vehicle'] == 'cableCar')
        at = lambda *when: datetime(2027, *when, tzinfo=supplement.LOCAL).timestamp()
        leaves = lambda run: (datetime.fromtimestamp(run['dep'][0], supplement.LOCAL).strftime('%H:%M'), run['window'] and run['window'][:2], run['wait'])
        self.assertEqual(leaves(lift_journeys.ride_after(line, True, at(1, 2, 10, 3))), ('10:03', (31500, 57600), 0))
        self.assertEqual(leaves(lift_journeys.ride_after(line, True, at(1, 2, 16, 30))), ('17:00', None, 0))
        self.assertEqual(leaves(lift_journeys.ride_before(line, True, at(1, 2, 17, 30))), ('17:00', None, 0))
        self.assertEqual(leaves(lift_journeys.ride_before(line, True, at(1, 2, 16, 30))), ('16:00', (31500, 57600), 0))
        # The Bike Park's hours on a March Sunday hold only if the ski slopes are closed: never planned with.
        self.assertEqual(leaves(lift_journeys.ride_after(line, True, at(3, 7, 15, 30))), ('16:00', None, 0))
        self.assertEqual(leaves(lift_journeys.ride_before(line, False, at(3, 7, 15, 55))), ('15:00', (27900, 54000), 0))


class CableCarCabins(SimpleTestCase):
    """The Pohorje cable car's cabins by its timetable (cabins.py, KG5-b K4)."""

    def at(self, *when):
        with mock.patch.object(supplement, '_feeds', return_value=FEEDS):
            return {v['id'].split('scheduled-')[1]: v for v in cabins.vehicles(datetime(*when, tzinfo=supplement.LOCAL).timestamp())}

    def test_a_cabin_hangs_on_its_cable_by_the_timetable_and_is_never_live(self):
        found = self.at(2027, 9, 1, 10, 3, 30)  # half way through the 7 minutes
        self.assertEqual(sorted(found), ['down-10', 'up-10'])
        up = found['up-10']
        self.assertEqual((up['vehicle'], up['routeName'], up['quality'], up['delaySeconds'], up['nextStop'], up['stopped']),
                         ('cableCar', 'POH', 'scheduled', None, 'Zgornja postaja', False))
        self.assertEqual(up['tripId'], 'PohorskaVzpenjaca:up-10')
        self.assertTrue(mapping.fits_contract(up))
        self.assertTrue(46.516018 < up['latitude'] < 46.532902 and 15.579414 < up['longitude'] < 15.599211)
        self.assertAlmostEqual(up['latitude'], 46.5244, delta=0.002)  # half the cable, not the lower station
        self.assertGreater(found['down-10']['latitude'], 46.516018)

    def test_none_between_the_rides_at_night_or_on_the_funicular(self):
        self.assertEqual(self.at(2027, 9, 1, 10, 30), {})
        self.assertEqual(self.at(2027, 3, 3, 10, 3), {})  # non-stop: no run of the timetable to place
        self.assertEqual(self.at(2027, 3, 3, 3, 0), {})
        self.assertEqual(self.at(2027, 3, 1, 18, 3), {})  # Monday at 18:00 does not run
        self.assertEqual({v['vehicle'] for v in self.at(2027, 3, 3, 7, 0).values()}, {'cableCar'})
