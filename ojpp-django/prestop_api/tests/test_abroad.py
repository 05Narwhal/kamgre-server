"""Slovenia only: places abroad are text, never stops, shapes or vehicles (abroad.py)."""
import csv
import json
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from unittest import mock

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from prestop_api import abroad, journeys, mapping, predictions, trips
from prestop_api.management.commands import foreign_trains
from prestop_statistics.models import TripDelay, TripStops


def _stop(sid, name, lat, lon):
    return {'gtfsId': sid, 'name': name, 'lat': lat, 'lon': lon}


GORIZIA = _stop('IJPP:1167555', 'Gorizia Stazione FF SS (I)', 45.9334, 13.6072)
CORSO = _stop('IJPP:1167558', 'Gorizia Corso Italia 85/89 (I)', 45.9399, 13.6151)
NOVA = _stop('IJPP:ng', 'Nova Gorica AP', 45.9555, 13.6497)
SOLKAN = _stop('IJPP:so', 'Solkan', 45.9710, 13.6520)


def _trip(stops, mode='BUS', name='1', headsign=''):
    return {
        'gtfsId': 'IJPP:t1', 'tripHeadsign': headsign, 'directionId': 0,
        'route': {'gtfsId': 'IJPP:r1', 'shortName': name, 'mode': mode, 'agency': {'gtfsId': 'IJPP:a'}},
        'stoptimes': [{'stopPosition': i, 'stop': s, 'scheduledDeparture': 3600 * 7 + 60 * i} for i, s in enumerate(stops)],
        'shapeCoordinates': [[s['lon'], s['lat']] for s in stops],
    }


def _static(t):
    with mock.patch.object(trips, '_corrected', side_effect=lambda stops, replacement=False: stops), \
            mock.patch.object(trips, 'road_shape', side_effect=lambda raw, *a, **k: (raw, True)), \
            mock.patch.object(trips.platforms, 'place', side_effect=lambda stops, *a: (stops, None)), \
            mock.patch.object(trips.platforms, 'origin_area', return_value=None), \
            mock.patch.object(trips.stopfix, 'renamed', side_effect=lambda sid, name: name):
        return trips._build_static(t)


class PlaceTests(SimpleTestCase):
    def test_feed_stops_abroad_are_known_by_their_country(self):
        self.assertTrue(abroad.is_abroad_stop('Tarvisio autostazione (I)'))
        self.assertTrue(abroad.is_abroad_stop('Bleiburg Bahnhof (A)'))
        self.assertFalse(abroad.is_abroad_stop('Nova Gorica AP'))
        self.assertFalse(abroad.is_abroad_stop('Kidričeva (Center)'))

    def test_international_stations_are_abroad_by_their_country_code(self):
        self.assertTrue(abroad.is_abroad_stop('Szombathely', 'IJPP:INTL-5500028'))
        self.assertTrue(abroad.is_abroad_stop('Rijeka', 'IJPP:INTL-7800013'))
        self.assertTrue(abroad.is_abroad_stop('Villach Hauptbahnhof', 'IJPP:INTL-8100147'))
        self.assertTrue(abroad.is_abroad_stop('Gorizia Centrale', 'IJPP:INTL-8300096'))
        self.assertFalse(abroad.is_abroad_stop('Lendava / Lendva', 'IJPP:INTL-7900070'))  # 79: Slovenia's own
        self.assertTrue(abroad.is_abroad_stop('Hodos Drzavna meja', 'IJPP:INTL-7943778'))  # only the border point
        self.assertFalse(abroad.is_abroad_stop('Maribor', 'IJPP:1122913'))
        self.assertFalse(abroad.is_abroad_stop('Maribor'))

    def test_places_read_as_riders_know_them(self):
        self.assertEqual(abroad.place('Gorizia Corso Italia 85/89 (I)'), 'Gorica / Gorizia')
        self.assertEqual(abroad.place('BELJAK'), 'Beljak / Villach')
        self.assertEqual(abroad.place('OPČINE'), 'Opčine')
        self.assertEqual(abroad.place('Somewhere (A)'), 'Somewhere')

    def test_international_trains_show_their_real_ends(self):
        self.assertEqual(abroad.train_ends('EC 115', 'Jesenice', 'Dobova'), ('München', 'Zagreb'))
        self.assertEqual(abroad.train_ends('RG 310', 'Ljubljana', 'Jesenice'), (None, 'Beljak / Villach'))
        self.assertEqual(abroad.train_ends('MV 481', 'Ljubljana', 'Ilirska Bistrica'), (None, 'Reka / Rijeka'))
        self.assertEqual(abroad.train_ends('LPV 2400', 'Ljubljana', 'Jesenice'), (None, None))  # a domestic train


class TripTests(SimpleTestCase):
    def test_a_trip_into_italy_runs_to_its_end_there(self):
        static = _static(_trip([SOLKAN, NOVA, CORSO, GORIZIA]))
        self.assertEqual([s['name'] for s in static['stops']], ['Solkan', 'Nova Gorica AP', 'Gorizia Corso Italia 85/89 (I)', 'Gorizia Stazione FF SS (I)'])
        self.assertEqual(static['destination'], 'Gorica / Gorizia')
        self.assertNotIn('comesFrom', static)

    def test_a_trip_from_italy_starts_there(self):
        static = _static(_trip([GORIZIA, CORSO, NOVA, SOLKAN]))
        self.assertEqual(len(static['stops']), 4)
        self.assertEqual((static['comesFrom'], static['destination']), ('Gorica / Gorizia', 'Solkan'))

    def test_a_trip_only_abroad_is_none(self):
        self.assertIsNone(_static(_trip([GORIZIA, CORSO])))

    def test_a_train_to_wien_runs_to_wien(self):
        """The feed's international stations (Nov 2026) carry no country mark, only their id."""
        mb = _stop('IJPP:1122913', 'Maribor', 46.56, 15.66)
        spilje = _stop('IJPP:INTL-8100082', 'Spielfeld-Straß', 46.71, 15.63)
        wien = _stop('IJPP:INTL-8100001', 'Wien Hauptbahnhof', 48.18, 16.38)
        lj = _stop('IJPP:1122804', 'Ljubljana', 46.05, 14.51)
        with mock.patch.object(trips.tracks.tracks, 'track', return_value=(None, False)):
            static = _static(_trip([lj, mb, spilje, wien], mode='RAIL', name='EC 70', headsign='Ljubljana - Wien'))
        self.assertEqual([s['name'] for s in static['stops']], ['Ljubljana', 'Maribor', 'Spielfeld-Straß', 'Wien Hauptbahnhof'])
        self.assertEqual(static['destination'], 'Dunaj / Wien')


class SearchTests(SimpleTestCase):
    def test_a_station_abroad_is_found_by_its_slovenian_name_too(self):
        from prestop_api import sources
        villach = {'id': 'IJPP:INTL-8100147', 'name': 'Villach Hbf', 'latitude': 46.61, 'longitude': 13.85, 'modes': ['rail'], 'operatorId': 'IJPP:sz', 'parentId': None, 'platform': None}
        value = {'list': [villach], 'siteOf': {}, 'abroad': {villach['id']: {'r'}}}
        with mock.patch.object(sources.stops, 'get', return_value=mock.Mock(value=value)), \
                mock.patch('prestop_api.stopservice.markers', return_value=[villach]):
            self.assertEqual([p['name'] for p in sources.search_stations('Beljak', 5)], ['Villach Hbf'])
            self.assertEqual([p['name'] for p in sources.search_stations('Villach', 5)], ['Villach Hbf'])


class ReachedTests(SimpleTestCase):
    STOPS = [{'gtfsId': 'IJPP:1', 'name': 'Maribor'}, {'gtfsId': 'IJPP:INTL-8100001', 'name': 'Wien Hbf'},
             {'gtfsId': 'IJPP:INTL-7943778', 'name': 'Hodos Drzavna meja'}, {'gtfsId': 'IJPP:INTL-5500001', 'name': 'Győr'}]

    def test_a_stop_abroad_counts_with_the_lines_that_also_call_here(self):
        runs = [{'routeId': 'ec', 'stops': ['IJPP:1', 'IJPP:INTL-7943778', 'IJPP:INTL-8100001']},
                {'routeId': 'local', 'stops': ['IJPP:INTL-8100001', 'IJPP:INTL-5500001']}]
        self.assertEqual(abroad.reached(self.STOPS, runs), {'IJPP:INTL-8100001': {'ec'}})  # not Győr, nor the border point

    def test_a_live_0_abroad_is_not_a_live_row(self):
        route = {'gtfsId': 'IJPP:ec', 'shortName': 'EC 151', 'mode': 'RAIL', 'agency': {'gtfsId': 'IJPP:sz'}}
        st = {'serviceDay': 0, 'scheduledDeparture': 100, 'realtimeDeparture': 100, 'scheduledArrival': 90, 'realtimeArrival': 90, 'realtime': True,
              'stopPosition': 3, 'trip': {'gtfsId': 'IJPP:t', 'route': route}}
        [here] = mapping.build_board('IJPP:1', [st], 'departure', [])
        [there] = mapping.build_board('IJPP:INTL-8100001', [st], 'departure', [], foreign=True)
        self.assertEqual((here['quality'], there['quality'], there['effectiveAt']), ('predicted', None, None))


class ZagrebTests(SimpleTestCase):
    def test_a_zagreb_ec_keeps_its_stops_in_slovenia_and_reads_zagreb(self):
        jes, lj, dob = _stop('IJPP:jes', 'Jesenice', 46.43, 14.06), _stop('IJPP:lj', 'Ljubljana', 46.05, 14.51), _stop('IJPP:dob', 'Dobova', 45.89, 15.65)
        with mock.patch.object(trips.tracks.tracks, 'track', return_value=(None, False)):
            static = _static(_trip([jes, lj, dob], mode='RAIL', name='EC 115', headsign='Jesenice - Dobova'))
        self.assertEqual([s['name'] for s in static['stops']], ['Jesenice', 'Ljubljana', 'Dobova'])
        self.assertEqual((static['comesFrom'], static['destination']), ('München', 'Zagreb'))


class BoardAndVehicleTests(SimpleTestCase):
    def test_a_board_row_reads_the_real_end(self):
        route = {'gtfsId': 'IJPP:ec', 'shortName': 'EC 115', 'mode': 'RAIL', 'agency': {'gtfsId': 'IJPP:sz'}}
        st = {'stop': {'gtfsId': 'IJPP:lj'}, 'serviceDay': 0, 'scheduledDeparture': 100, 'realtimeDeparture': 100, 'scheduledArrival': 90, 'realtimeArrival': 90, 'stopPosition': 3,
              'trip': {'gtfsId': 'IJPP:t', 'route': route, 'departureStoptime': {'stop': {'gtfsId': 'IJPP:jes', 'name': 'Jesenice'}},
                       'arrivalStoptime': {'stop': {'gtfsId': 'IJPP:dob', 'name': 'Dobova'}}}}
        with mock.patch('prestop_api.stopfix.renamed', side_effect=lambda sid, name: name):
            self.assertEqual(mapping.build_board('IJPP:lj', [st], 'departure', [])[0]['destination'], 'Zagreb')
            self.assertEqual(mapping.build_board('IJPP:lj', [st], 'arrival', [])[0]['destination'], 'München')

    def test_no_vehicle_on_its_way_through_italy(self):
        positions = [{'id': 'v1', 'vehicle': {'trip': {'tripId': 'IJPP:t1'}, 'position': {'latitude': 45.94, 'longitude': 13.61},
                                              'stopId': 'IJPP:1167558', 'timestamp': 1}}]
        names = {'IJPP:1167558': CORSO['name']}
        routes = {'IJPP:r1': {'mode': 'BUS'}}
        self.assertEqual(mapping.build_vehicles(positions, {}, {'IJPP:t1': {'routeId': 'IJPP:r1'}}, routes, names, now=10), [])


    def test_no_vehicle_on_its_way_to_an_international_station(self):
        positions = [{'id': 'v1', 'vehicle': {'trip': {'tripId': 'IJPP:t1'}, 'position': {'latitude': 47.75, 'longitude': 16.12},
                                              'stopId': 'IJPP:INTL-8100035', 'timestamp': 1}}]
        names = {'IJPP:INTL-8100035': 'Leibnitz'}
        routes = {'IJPP:r1': {'mode': 'RAIL'}}
        self.assertEqual(mapping.build_vehicles(positions, {}, {'IJPP:t1': {'routeId': 'IJPP:r1'}}, routes, names, now=10), [])


class OneStopBusTests(SimpleTestCase):
    """Sežana - Opčine: the bus's only stop in Slovenia is Sežana; it still shows there, going to Opčine."""

    def bus(self, **ends):
        stop = {'gtfsId': 'IJPP:sez', 'name': 'Sežana', 'lat': 45.7066, 'lon': 13.8692}
        return {'id': 'IJPP:sub-1', 'source': 'timetable', 'synthetic': True, 'serviceDay': 0, 'stops': [stop],
                'departures': [1000.0], 'arrivals': [1000.0], 'alertIds': [], 'trainName': 'LPV 1824',
                'route': {'gtfsId': 'IJPP:sub-r', 'shortName': 'BUS 1824', 'agency': {'gtfsId': 'IJPP:sz'}}, **ends}

    def test_the_bus_to_opcine_leaves_sezana(self):
        from prestop_api import replacement
        plan = {'synthetic': [self.bus(goesTo='Opčine')]}
        rows = replacement.timetable_rows(plan, 'departure', {'IJPP:sez'}, 0, 2000, {}, merged=False)
        self.assertEqual([(r['routeName'], r['destination']) for r in rows], [('BUS 1824', 'Opčine')])
        self.assertEqual(replacement.timetable_rows(plan, 'arrival', {'IJPP:sez'}, 0, 2000, {}, merged=False), [])

    def test_the_bus_from_opcine_arrives_in_sezana(self):
        from prestop_api import replacement
        plan = {'synthetic': [self.bus(comesFrom='Opčine')]}
        rows = replacement.timetable_rows(plan, 'arrival', {'IJPP:sez'}, 0, 2000, {}, merged=False)
        self.assertEqual([r['destination'] for r in rows], ['Opčine'])
        self.assertEqual(replacement.timetable_rows(plan, 'departure', {'IJPP:sez'}, 0, 2000, {}, merged=False), [])


# Stations as the national feed has them: Slovenia's own ids, others by UIC country (81 Austria, 78 Croatia, ...).
S = {name: {'gtfsId': sid, 'name': name, 'lat': 46.0, 'lon': 15.0} for name, sid in {
    'München Hauptbahnhof': 'IJPP:INTL-8000261', 'Stuttgart Hauptbahnhof': 'IJPP:INTL-8000096', 'Villach Hauptbahnhof': 'IJPP:INTL-8100147',
    'Graz Hauptbahnhof': 'IJPP:INTL-8100173', 'Spielfeld-Straß': 'IJPP:INTL-8100999', 'Wien Hauptbahnhof': 'IJPP:INTL-8103000', 'Zürich HB': 'IJPP:INTL-8503000',
    'Zagreb Glavni kolodvor': 'IJPP:INTL-7800020', 'Zaprešić': 'IJPP:INTL-7800021', 'Rijeka': 'IJPP:INTL-7800013', 'Vinkovci': 'IJPP:INTL-7800050',
    'Budapest-Déli': 'IJPP:INTL-5500007', 'Szombathely': 'IJPP:INTL-5500028',
    'Jesenice': 'IJPP:1122836', 'Ljubljana': 'IJPP:1122804', 'Dobova': 'IJPP:1122782', 'Maribor': 'IJPP:1122913', 'Šentilj': 'IJPP:1122935',
    'Ilirska Bistrica': 'IJPP:1123053', 'Hodoš': 'IJPP:1122962',
}.items()}
DAY = 1_793_000_000  # a service day's midnight


def _leg(trip_id, name, *calls, delays=None):
    """A timetable trip (scheduled._trips_for): `calls` are (station, minutes after midnight)."""
    seconds = [DAY + at * 60 for _, at in calls]
    delays = delays or [None] * len(calls)
    live = [at + (d or 0) for at, d in zip(seconds, delays)]
    return {'id': trip_id, 'route': {'shortName': name, 'mode': 'RAIL', 'gtfsId': f'r-{name}'}, 'stops': [S[s] for s, _ in calls], 'serviceDay': DAY,
            'scheduledArrivals': seconds, 'scheduledDepartures': seconds, 'arrivals': live, 'departures': live, 'delays': delays}


# One train per family and direction, cut as the feed cuts it (leg names and categories as it gives them).
FAMILIES = {
    'RG out': ([_leg('IJPP:1', 'RG 678', ('Maribor', 1232), ('Šentilj', 1242)), _leg('IJPP:INTL-2', 'IR 678', ('Šentilj', 1243), ('Spielfeld-Straß', 1250), ('Graz Hauptbahnhof', 1293))],
               ['Maribor', 'Šentilj'], [], ['Spielfeld-Straß', 'Graz Hauptbahnhof'], None, 'Gradec / Graz'),
    'RG back': ([_leg('IJPP:INTL-1', 'IR 679', ('Graz Hauptbahnhof', 400), ('Spielfeld-Straß', 440), ('Šentilj', 450)), _leg('IJPP:2', 'RG 679', ('Šentilj', 451), ('Maribor', 461))],
                ['Šentilj', 'Maribor'], ['Graz Hauptbahnhof', 'Spielfeld-Straß'], [], 'Gradec / Graz', None),
    'EC out': ([_leg('IJPP:INTL-1', 'EC 115', ('München Hauptbahnhof', 616), ('Villach Hauptbahnhof', 880), ('Jesenice', 930)), _leg('IJPP:2', 'EC 115', ('Jesenice', 935), ('Ljubljana', 1000), ('Dobova', 1114)),
                _leg('IJPP:INTL-3', 'EC 115', ('Dobova', 1135), ('Zaprešić', 1150), ('Zagreb Glavni kolodvor', 1160))],
               ['Jesenice', 'Ljubljana', 'Dobova'], ['München Hauptbahnhof', 'Villach Hauptbahnhof'], ['Zaprešić', 'Zagreb Glavni kolodvor'], 'München', 'Zagreb'),
    'EC back': ([_leg('IJPP:INTL-1', 'EC 78', ('Zagreb Glavni kolodvor', 426), ('Zaprešić', 440), ('Dobova', 451)), _leg('IJPP:2', 'EC 78', ('Dobova', 466), ('Maribor', 615)),
                 _leg('IJPP:INTL-3', 'EC 78', ('Maribor', 624), ('Graz Hauptbahnhof', 700), ('Wien Hauptbahnhof', 847))],
                ['Dobova', 'Maribor'], ['Zagreb Glavni kolodvor', 'Zaprešić'], ['Graz Hauptbahnhof', 'Wien Hauptbahnhof'], 'Zagreb', 'Dunaj / Wien'),
    'EN out': ([_leg('IJPP:2', 'EN 40414', ('Ljubljana', 1100), ('Maribor', 1249)), _leg('IJPP:INTL-3', 'EN 40414', ('Maribor', 1258), ('Graz Hauptbahnhof', 1320), ('Stuttgart Hauptbahnhof', 1958))],
               ['Ljubljana', 'Maribor'], [], ['Graz Hauptbahnhof', 'Stuttgart Hauptbahnhof'], None, 'Stuttgart'),
    'EN back': ([_leg('IJPP:INTL-1', 'EN 40465', ('Stuttgart Hauptbahnhof', 100), ('Graz Hauptbahnhof', 500), ('Maribor', 539)), _leg('IJPP:2', 'EN 40465', ('Maribor', 545), ('Ljubljana', 700))],
                ['Maribor', 'Ljubljana'], ['Stuttgart Hauptbahnhof', 'Graz Hauptbahnhof'], [], 'Stuttgart', None),
    'MV in': ([_leg('IJPP:INTL-1', '480', ('Vinkovci', 900), ('Rijeka', 1146), ('Ilirska Bistrica', 1218)), _leg('IJPP:2', 'MV 480', ('Ilirska Bistrica', 1220), ('Ljubljana', 1324))],
              ['Ilirska Bistrica', 'Ljubljana'], ['Vinkovci', 'Rijeka'], [], 'Vinkovci', None),
    'MV out': ([_leg('IJPP:2', 'MV 481', ('Ljubljana', 500), ('Ilirska Bistrica', 604)), _leg('IJPP:INTL-1', '481', ('Ilirska Bistrica', 606), ('Rijeka', 650), ('Vinkovci', 900))],
               ['Ljubljana', 'Ilirska Bistrica'], [], ['Rijeka', 'Vinkovci'], None, 'Vinkovci'),
    'IC in': ([_leg('IJPP:INTL-1', 'IC 246', ('Budapest-Déli', 540), ('Szombathely', 700), ('Hodoš', 787)), _leg('IJPP:2', 'MV 246', ('Hodoš', 799), ('Ljubljana', 1004))],
              ['Hodoš', 'Ljubljana'], ['Budapest-Déli', 'Szombathely'], [], 'Budimpešta / Budapest', None),
    # One trip that runs on abroad itself: the feed's IC 351, no other leg.
    'IC one trip': ([_leg('IJPP:INTL-1', 'IC 351', ('Maribor', 300), ('Šentilj', 310), ('Graz Hauptbahnhof', 360), ('Szombathely', 480), ('Budapest-Déli', 640))],
                    ['Maribor', 'Šentilj'], [], [], None, 'Budimpešta / Budapest'),  # its stops abroad are the trip's own
}


class WholeRunTests(SimpleTestCase):
    def setUp(self):
        for table in (abroad._feed_ends, abroad._carriers):
            patcher = mock.patch.dict(table, clear=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_every_family_both_ways_reads_its_whole_route(self):
        for label, (legs, inside, before, after, comes, goes) in FAMILIES.items():
            with self.subTest(label):
                run = abroad.main_run(legs)
                self.assertEqual([s['name'] for s in run['stops'] if not abroad.is_abroad_stop(s['name'], s['gtfsId'])], inside)
                whole = abroad.whole_run(run, legs)
                self.assertEqual([r['name'] for r in whole['before']], before)
                self.assertEqual([r['name'] for r in whole['after']], after)
                self.assertEqual((whole['comes'], whole['goes']), (comes, goes))
                self.assertTrue(all(r['abroad'] for r in whole['before'] + whole['after']))

    def test_every_name_learns_its_ends_from_the_feed(self):
        for label, (legs, *_, comes, goes) in FAMILIES.items():
            with self.subTest(label):
                abroad.learn(legs)
                for leg in legs:
                    self.assertEqual(abroad.train_ends(leg['route']['shortName'], 'Maribor', 'Ljubljana'), (comes, goes))

    def test_through_coaches_ride_in_the_train_that_carries_them(self):
        # The feed of 2026-11-25: EN 40414 (Zagreb - Zürich coaches) has only its legs abroad, Zagreb - Dobova and
        # Jesenice - Villach; through Slovenia it rides in EN 414. EN 40465 comes back in EN 415.
        carrier = _leg('IJPP:453054', 'EN 414', ('Dobova', 1219), ('Ljubljana', 1300), ('Jesenice', 1326))
        own = [_leg('IJPP:INTL-1', 'EN 40414', ('Zagreb Glavni kolodvor', 1179), ('Zaprešić', 1191), ('Dobova', 1204)),
               _leg('IJPP:INTL-2', 'EN 40414', ('Jesenice', 1337), ('Villach Hauptbahnhof', 1373), ('Stuttgart Hauptbahnhof', 1900))]
        other = _leg('IJPP:9', 'LPV 2200', ('Dobova', 1210), ('Ljubljana', 1320))  # leaves Dobova too, never reaches Jesenice
        timetable = [carrier, other, *own, _leg('IJPP:INTL-3', 'EN 414', ('Jesenice', 1337), ('Villach Hauptbahnhof', 1373))]
        self.assertIs(abroad.carrier(own, timetable), carrier)
        legs = abroad.legs_of('EN 40414', timetable)
        run = abroad.main_run(legs)
        self.assertIs(run, carrier)
        whole = abroad.whole_run(run, legs)
        self.assertEqual([r['name'] for r in whole['before']], ['Zagreb Glavni kolodvor', 'Zaprešić'])
        self.assertEqual([r['name'] for r in whole['after']], ['Villach Hauptbahnhof', 'Stuttgart Hauptbahnhof'])
        abroad.learn(timetable)
        self.assertEqual(abroad.train_ends('EN 40414'), ('Zagreb', 'Stuttgart'))
        self.assertEqual(abroad._carriers, {'40414': '414'})
        self.assertEqual(abroad.legs_of('EN 414', timetable)[0]['id'], 'IJPP:453054')  # the carrier's own legs stay its own
        # A train that only reaches the border station (R 4437, Spielfeld - Šentilj) rides in nothing that leaves from there.
        onward = _leg('IJPP:5', 'RG 873', ('Šentilj', 1210), ('Maribor', 1220))
        self.assertEqual(abroad.legs_of('R 4437', [onward, _leg('IJPP:INTL-4', 'R 4437', ('Spielfeld-Straß', 1150), ('Šentilj', 1205))])[0]['id'], 'IJPP:INTL-4')
        self.assertEqual(len(abroad.legs_of('R 4437', [onward, _leg('IJPP:INTL-4', 'R 4437', ('Spielfeld-Straß', 1150), ('Šentilj', 1205))])), 1)

    def test_through_coaches_are_whole_on_every_night_in_memory(self):
        # KG4 T6: EN 40465 (Zürich - Zagreb coaches) rides each morning in that day's EN 415. With several days'
        # timetables loaded only one day's carrier was found, and the others read "Zürich – Jesenice".
        def night(n):
            at, morning = n * 1440, DAY + (n + 1) * 86400
            return [{**_leg(f'IJPP:INTL-z{n}', 'EN 40465', ('Zürich HB', at + 1240), ('Jesenice', at + 1842)), 'serviceDay': DAY + n * 86400},
                    {**_leg(f'IJPP:415-{n}', 'EN 415', ('Jesenice', at + 1853), ('Dobova', at + 2043)), 'serviceDay': morning},
                    {**_leg(f'IJPP:INTL-d{n}', 'EN 40465', ('Dobova', at + 2045), ('Zagreb Glavni kolodvor', at + 2070)), 'serviceDay': morning}]

        nights = [night(n) for n in (0, 1, 2)]
        legs = abroad.legs_of('EN 40465', [leg for legs in nights for leg in legs])
        for to_border, carrier, onward in nights:
            whole = abroad.whole_run(to_border, legs)
            self.assertEqual((whole['goes'], whole['after'][-1]['name']), ('Zagreb', 'Zagreb Glavni kolodvor'), to_border['id'])
            self.assertEqual(abroad.whole_run(onward, legs)['comes'], 'Zürich', onward['id'])

    def test_a_stop_abroad_is_text_only_by_the_timetable(self):
        legs = FAMILIES['EC out'][0]
        row = abroad.whole_run(legs[1], legs)['after'][-1]
        self.assertEqual(set(row), {'name', 'abroad', 'country', 'scheduledArrival', 'scheduledDeparture'})
        self.assertEqual(row['country'], 'HR')

    def test_a_stop_abroad_knows_its_country_from_the_feed(self):
        self.assertEqual(abroad.country_of('Villach Hauptbahnhof', 'IJPP:INTL-8100147'), 'AT')
        self.assertEqual(abroad.country_of('München Hauptbahnhof', 'IJPP:INTL-8000261'), 'DE')
        self.assertEqual(abroad.country_of('Szombathely', 'IJPP:INTL-5500028'), 'HU')
        self.assertEqual(abroad.country_of('Tarvisio autostazione (I)'), 'IT')
        self.assertEqual(abroad.country_of('Hodos Drzavna meja', 'IJPP:INTL-7943778'), None)  # 79: no country to name
        self.assertEqual(abroad.country_of('Nowhere', 'IJPP:INTL-9900001'), None)  # one we don't know: no mark, no guess

    def test_a_delay_abroad_only_where_the_feed_is_live(self):
        legs = [_leg('IJPP:2', 'EC 79', ('Ljubljana', 500), ('Dobova', 600)), _leg('IJPP:INTL-3', 'EC 79', ('Dobova', 620), ('Zaprešić', 635), ('Zagreb Glavni kolodvor', 650), delays=[None, 120, None])]
        rows = abroad.whole_run(legs[0], legs)['after']
        self.assertEqual(rows[0]['delaySeconds'], 120)
        self.assertEqual(rows[0]['effectiveDeparture'], mapping.iso(DAY + 635 * 60 + 120))
        self.assertNotIn('delaySeconds', rows[1])

    def test_a_live_zero_abroad_does_not_read_as_on_time(self):
        legs = [_leg('IJPP:2', 'EC 79', ('Ljubljana', 500), ('Dobova', 600)), _leg('IJPP:INTL-3', 'EC 79', ('Dobova', 620), ('Zaprešić', 635), delays=[None, 0])]
        row = abroad.whole_run(legs[0], legs)['after'][0]
        self.assertNotIn('delaySeconds', row)
        self.assertNotIn('effectiveDeparture', row)

    def test_a_leg_too_long_after_is_not_the_same_train(self):
        legs = [_leg('IJPP:2', 'EC 79', ('Ljubljana', 500), ('Dobova', 600)), _leg('IJPP:INTL-3', 'EC 79', ('Dobova', 600 + 61), ('Zagreb Glavni kolodvor', 700))]
        self.assertEqual(abroad.whole_run(legs[0], legs)['after'], [])

    def test_a_run_inside_the_foreign_leg_of_the_evening_before_has_its_stops_abroad(self):
        # RG 873: SŽ's 00:17 Šentilj – Maribor lies inside the Graz leg that left the service day before.
        run = _leg('IJPP:453112', 'RG 873', ('Šentilj', 17), ('Maribor', 27))
        graz = _leg('IJPP:INTL-d976', 'RG 873', ('Graz Hauptbahnhof', 23 - 60), ('Spielfeld-Straß', 12), ('Šentilj', 17), ('Maribor', 27))
        whole = abroad.whole_run(run, [run, graz])
        self.assertEqual([r['name'] for r in whole['before']], ['Graz Hauptbahnhof', 'Spielfeld-Straß'])
        self.assertTrue(all(r['abroad'] for r in whole['before']))
        self.assertEqual((whole['comes'], whole['goes'], whole['after']), ('Gradec / Graz', None, []))

    def test_a_day_alone_says_a_run_after_midnight_comes_from_abroad(self):
        # learn reads one service day: there the Graz leg leaves that evening, 24 hours after the run it holds.
        legs = [_leg('IJPP:453112', 'RG 8730', ('Šentilj', 17), ('Maribor', 27)),
                _leg('IJPP:INTL-d976', 'RG 8730', ('Graz Hauptbahnhof', 1408), ('Šentilj', 1457), ('Maribor', 1467))]
        abroad.learn(legs)
        self.addCleanup(abroad._feed_ends.pop, '8730', None)
        self.assertTrue(abroad.crosses('RG 8730'))
        self.assertEqual(abroad.train_ends('RG 8730'), ('Gradec / Graz', None))

    def test_a_longer_leg_at_another_time_is_not_the_same_run(self):
        run = _leg('IJPP:453112', 'RG 873', ('Šentilj', 17), ('Maribor', 27))
        tonight = _leg('IJPP:INTL-d976', 'RG 873', ('Graz Hauptbahnhof', 1400), ('Šentilj', 1457), ('Maribor', 1467))
        self.assertEqual(abroad.whole_run(run, [run, tonight])['before'], [])

    def test_a_leg_that_left_before_it_arrived_is_not_joined(self):
        legs = [_leg('IJPP:2', 'EC 79', ('Ljubljana', 500), ('Dobova', 600)), _leg('IJPP:INTL-3', 'EC 79', ('Dobova', 590), ('Zagreb Glavni kolodvor', 640))]
        self.assertEqual(abroad.whole_run(legs[0], legs)['goes'], None)

    def test_the_table_fills_an_end_the_feed_does_not_reach(self):
        self.assertEqual(abroad.train_ends('EC 115', 'Jesenice', 'Dobova'), ('München', 'Zagreb'))  # feed silent
        abroad.learn([_leg('IJPP:2', 'EC 115', ('Jesenice', 500), ('Dobova', 600)), _leg('IJPP:INTL-3', 'EC 115', ('Dobova', 610), ('Vinkovci', 900))])
        self.assertEqual(abroad.train_ends('EC 115', 'Jesenice', 'Dobova'), ('München', 'Vinkovci'))  # the feed wins, the table fills

    def test_a_replacement_bus_is_no_train_of_that_number(self):
        abroad.learn(FAMILIES['EN back'][0])
        self.assertFalse(abroad.crosses('BUS 40465'))
        self.assertEqual(abroad.train_ends('BUS 40465', 'Maribor', 'Ljubljana'), (None, None))

    def test_a_domestic_train_has_no_whole_run(self):
        legs = [_leg('IJPP:9', 'LPV 2400', ('Ljubljana', 500), ('Jesenice', 560))]
        abroad.learn(legs)
        self.assertFalse(abroad.crosses('LPV 2400'))
        self.assertEqual(abroad.whole_run(legs[0], legs), {'before': [], 'after': [], 'comes': None, 'goes': None})

    def test_stuttgart_reads_as_the_town(self):
        self.assertEqual(abroad.place('Stuttgart Hauptbahnhof'), 'Stuttgart')
        self.assertEqual(abroad.place('Zagreb Glavni kolodvor'), 'Zagreb')

    def test_the_train_page_takes_the_leg_in_slovenia(self):
        from prestop_api import trains
        legs = FAMILIES['EC out'][0]
        with mock.patch.object(trains, 'runs_on', return_value=legs):
            self.assertEqual(trains.find_run('115', None)['id'], 'IJPP:2')

    def test_the_trip_keeps_its_stops_in_slovenia_and_adds_the_rest_beside_them(self):
        legs = FAMILIES['MV in'][0]
        abroad.learn(legs)
        static = {'id': 'IJPP:2', 'routeName': 'MV 480', 'destination': 'Ljubljana', 'mode': 'rail'}
        stops = [{'name': 'Ilirska Bistrica'}, {'name': 'Ljubljana'}]
        with mock.patch('prestop_api.scheduled.loaded_trips', return_value=legs):
            out = trips._outside_slovenia(static, stops, datetime.fromtimestamp(DAY + 12 * 3600, ZoneInfo('Europe/Ljubljana')).date())
        self.assertEqual([r['name'] for r in out['stopsBefore']], ['Vinkovci', 'Rijeka'])
        self.assertNotIn('stopsAfter', out)
        self.assertEqual(out['comesFrom'], 'Vinkovci')
        self.assertEqual(out['longName'], 'Vinkovci – Ljubljana')

    def test_with_the_timetable_not_in_memory_the_table_still_names_the_route(self):
        abroad.learn(FAMILIES['MV in'][0])
        static = {'id': 'IJPP:2', 'routeName': 'MV 480', 'destination': 'Ljubljana', 'mode': 'rail', 'comesFrom': 'Reka / Rijeka'}
        with mock.patch('prestop_api.scheduled.loaded_trips', return_value=[]):
            out = trips._outside_slovenia(static, [{'name': 'Ilirska Bistrica'}, {'name': 'Ljubljana'}], None)
        self.assertEqual(out, {'longName': 'Reka / Rijeka – Ljubljana'})

    def test_a_domestic_trip_gets_nothing_new(self):
        static = {'id': 'IJPP:9', 'routeName': 'LPV 2400', 'destination': 'Jesenice', 'mode': 'rail'}
        self.assertEqual(trips._outside_slovenia(static, [{'name': 'Ljubljana'}, {'name': 'Jesenice'}], None), {})


class LineTests(SimpleTestCase):
    def test_a_line_to_zagreb_says_so_and_keeps_its_stops_in_slovenia(self):
        jes, dob = _stop('IJPP:jes', 'Jesenice', 46.43, 14.06), _stop('IJPP:dob', 'Dobova', 45.89, 15.65)
        route = {'gtfsId': 'IJPP:r', 'shortName': 'EC 115', 'mode': 'RAIL', 'agency': {'gtfsId': 'IJPP:a', 'name': 'SŽ'},
                 'patterns': [{'code': 'p', 'directionId': 0, 'headsign': 'Dobova', 'stops': [jes, dob], 'tripsForDate': [],
                               'shapeCoordinates': [[jes['lon'], jes['lat']], [dob['lon'], dob['lat']]]}]}
        with mock.patch.object(trips, '_corrected', side_effect=lambda stops, replacement=False: stops), \
                mock.patch.object(trips, 'road_shape', side_effect=lambda raw, *a, **k: (raw, True)), \
                mock.patch.object(trips.stopfix, 'renamed', side_effect=lambda sid, name: name), \
                mock.patch.object(trips.mapping, 'route_ends', return_value=('Jesenice', 'Dobova')):
            line, _ = trips.build_line(route, date(2026, 11, 3))
        pattern = line['patterns'][0]
        self.assertEqual(line['longName'], 'München – Zagreb')
        self.assertEqual(pattern['goesTo'], 'Zagreb')
        self.assertEqual([s['name'] for s in pattern['stops']], ['Jesenice', 'Dobova'])


class WholeLineTests(SimpleTestCase):
    """The line page of a train cut at the border (K1): the whole run, as its trip page."""

    def setUp(self):
        day = date(2027, 1, 4)
        self.day = day
        for table in (abroad._feed_ends, abroad._carriers, trips._whole._data):
            patcher = mock.patch.dict(table, clear=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        for target, value in (("prestop_api.scheduled.service_day", day), ("prestop_api.scheduled._service_date", day)):
            patcher = mock.patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def leg(self, trip_id, name, agency, *calls):
        leg = _leg(trip_id, name, *calls)
        leg["route"]["agency"] = {"gtfsId": agency}
        return leg

    def whole(self, legs, leg):
        abroad.learn(legs)
        stops = [{"stopId": s["gtfsId"], "name": s["name"], "latitude": s["lat"], "longitude": s["lon"], "distance": 0.0} for s in leg["stops"]]
        line = {"id": leg["route"]["gtfsId"], "name": leg["route"]["shortName"], "operatorName": "ÖBB", "origin": "from", "destination": "to", "longName": "from – to"}
        pattern = {"id": "p", "stops": stops, "geometry": [], "goesTo": "Šentilj", "headsign": "Šentilj", "departures": [{"tripId": leg["id"], "departure": "x"}]}
        before = json.dumps([line, pattern], default=str)
        with mock.patch("prestop_api.scheduled.loaded_trips", return_value=legs):
            out = trips.whole_line(line, [pattern], self.day)
        self.assertEqual(json.dumps([line, pattern], default=str), before)  # the cached line is not written into
        return line, pattern, out

    def test_the_times_to_pick_from_are_read_at_the_real_first_station(self):
        graz = self.leg("IJPP:INTL-9", "S 4099", "IJPP:INTL-OBB", ("Graz Hauptbahnhof", 5), ("Šentilj", 60))
        home = self.leg("IJPP:497158", "MV 4099", abroad.SZ_AGENCY, ("Šentilj", 61), ("Maribor", 71))
        # The stops under the pills begin in Graz, so the home leg's pill says when the train leaves Graz, not Šentilj.
        _, _, (_, [pattern]) = self.whole([graz, home], home)
        left = datetime.fromtimestamp(graz["scheduledDepartures"][0], trips.LJUBLJANA).isoformat()
        self.assertEqual(pattern["departures"], [{"tripId": home["id"], "departure": left}])
        # A run that begins where the line does keeps its time.
        _, _, (_, [pattern]) = self.whole([graz, home], graz)
        self.assertEqual(pattern["departures"], [{"tripId": graz["id"], "departure": "x"}])

    def test_a_leg_cut_at_the_border_runs_to_the_real_last_station(self):
        graz = self.leg("IJPP:INTL-9", "S 4099", "IJPP:INTL-OBB", ("Graz Hauptbahnhof", 5), ("Šentilj", 60))
        home = self.leg("IJPP:497158", "MV 4099", abroad.SZ_AGENCY, ("Šentilj", 61), ("Maribor", 71))
        for leg in (graz, home):
            _, _, (line, [pattern]) = self.whole([graz, home], leg)
            self.assertEqual([s["name"] for s in pattern["stops"]], ["Graz Hauptbahnhof", "Šentilj", "Maribor"])
            graz_stop, border, maribor = pattern["stops"]
            self.assertEqual((graz_stop["abroad"], graz_stop["country"], "abroad" in maribor), (True, "AT", False))
            self.assertEqual(border["numberChange"], {"from": "S 4099", "to": "MV 4099", "operator": "SŽ"})
            self.assertEqual((pattern["headsign"], "goesTo" in pattern), ("Maribor", False))
            self.assertEqual((line["origin"], line["destination"], line["longName"], line["operatorName"]),
                             ("Gradec / Graz", "Maribor", "Gradec / Graz – Maribor", "ÖBB · SŽ"))
            trips._whole._data.clear()

    def test_a_train_that_ends_at_the_border_keeps_its_line(self):
        short = self.leg("IJPP:INTL-7", "R 7352", "IJPP:INTL-HZPP", ("Zaprešić", 900), ("Ilirska Bistrica", 933))
        line, pattern, (out, [listed]) = self.whole([short], short)
        self.assertEqual((out, [t["name"] for t in listed["stops"]], listed["goesTo"]), (line, ["Zaprešić", "Ilirska Bistrica"], pattern["goesTo"]))
        self.assertEqual([t.get("country") for t in listed["stops"]], ["HR", None])  # a stop abroad says so either way

    def test_a_copys_variant_shows_the_calls_of_szs_train(self):
        """MV 246 from Budapest's board: the copy's line lists a halt SŽ's train passes."""
        piece = self.leg("IJPP:INTL-c", "MV 246", "IJPP:INTL-MAV", ("Budapest-Déli", 540), ("Hodoš", 787))
        home = self.leg("IJPP:2", "MV 246", abroad.SZ_AGENCY, ("Hodoš", 799), ("Ljubljana", 1004))
        abroad.learn([piece, home])
        halt = {"gtfsId": "IJPP:9", "name": "Mačkovci", "lat": 46.7, "lon": 16.2}
        stops = [{"stopId": s["gtfsId"], "name": s["name"], "latitude": s["lat"], "longitude": s["lon"], "distance": 0.0}
                 for s in (piece["stops"][0], piece["stops"][1], halt, home["stops"][1])]
        line = {"id": "r-MV 246", "name": "MV 246"}
        pattern = {"id": "p", "stops": stops, "departures": [{"tripId": piece["id"], "departure": "x"}]}
        with mock.patch("prestop_api.scheduled.loaded_trips", return_value=[piece, home]), \
                mock.patch("prestop_api.abroad.sz_trip", side_effect=lambda trip_id, day: "IJPP:2" if trip_id == piece["id"] else None):
            _, [shown] = trips.whole_line(line, [pattern], self.day)
        self.assertEqual([s["name"] for s in shown["stops"]], ["Budapest-Déli", "Hodoš", "Ljubljana"])

    def test_on_a_day_without_the_train_the_next_running_day_gives_the_stops(self):
        graz = self.leg("IJPP:INTL-9", "S 4099", "IJPP:INTL-OBB", ("Graz Hauptbahnhof", 5), ("Šentilj", 60))
        home = self.leg("IJPP:497158", "MV 4099", abroad.SZ_AGENCY, ("Šentilj", 61), ("Maribor", 71))
        abroad.learn([graz, home])
        stops = [{"stopId": s["gtfsId"], "name": s["name"], "latitude": s["lat"], "longitude": s["lon"], "distance": 0.0} for s in graz["stops"]]
        line = {"id": "r-S 4099", "name": "S 4099"}
        pattern = {"id": "p", "stops": stops, "departures": []}
        route = {"route": {"trips": [{"activeDates": ["20270103", "20270109", "20270106"]}]}}
        trips._run_days._data.clear()
        then = date(2027, 1, 6)
        with mock.patch("prestop_api.trips.otp") as otp, mock.patch("prestop_api.scheduled.day_timetable") as table, \
                mock.patch("prestop_api.scheduled._service_date", return_value=then), \
                mock.patch("prestop_api.scheduled.loaded_trips", side_effect=lambda d: [graz, home] if d == then else []):
            otp.return_value.query.return_value = route
            _, [shown] = trips.whole_line(line, [pattern], self.day)
        table.assert_any_call(then)
        self.assertEqual([s["name"] for s in shown["stops"]], ["Graz Hauptbahnhof", "Šentilj", "Maribor"])
        self.assertEqual(shown["departures"], [])

    def test_a_variant_takes_no_other_variants_copy(self):
        piece = self.leg("IJPP:INTL-c", "MV 246", "IJPP:INTL-MAV", ("Budapest-Déli", 540), ("Hodoš", 787))
        home = self.leg("IJPP:2", "MV 246", abroad.SZ_AGENCY, ("Hodoš", 799), ("Ljubljana", 1004))
        abroad.learn([piece, home])
        halt = {"gtfsId": "IJPP:9", "name": "Mačkovci", "lat": 46.7, "lon": 16.2}
        stops = [{"stopId": s["gtfsId"], "name": s["name"], "latitude": s["lat"], "longitude": s["lon"], "distance": 0.0}
                 for s in (piece["stops"][0], halt, home["stops"][1])]
        piece["route"]["gtfsId"] = "r-MV 246"
        pattern = {"id": "not running", "stops": stops, "departures": []}
        with mock.patch("prestop_api.scheduled.loaded_trips", return_value=[piece, home]), \
                mock.patch("prestop_api.abroad.sz_trip", side_effect=lambda trip_id, day: "IJPP:2" if trip_id == piece["id"] else None):
            _, [shown] = trips.whole_line({"id": "r-MV 246", "name": "MV 246"}, [pattern], self.day)
        self.assertEqual([s["name"] for s in shown["stops"]], ["Budapest-Déli", "Mačkovci", "Ljubljana"])

    def test_a_read_of_the_kept_run_does_not_keep_it_longer(self):
        graz = self.leg("IJPP:INTL-9", "S 4099", "IJPP:INTL-OBB", ("Graz Hauptbahnhof", 5), ("Šentilj", 60))
        home = self.leg("IJPP:497158", "MV 4099", abroad.SZ_AGENCY, ("Šentilj", 61), ("Maribor", 71))
        with mock.patch("prestop_api.trips.time.time", return_value=1000.0):
            self.whole([graz, home], graz)
        kept = dict(trips._whole._data)
        with mock.patch("prestop_api.trips.time.time", return_value=1100.0):
            self.whole([graz, home], graz)
        self.assertEqual({k: v[0] for k, v in trips._whole._data.items()}, {k: v[0] for k, v in kept.items()})

    def test_the_new_company_is_named_only_when_one_runs_every_part(self):
        def change(first, second):
            run = self.leg("IJPP:1", "EN 415", abroad.SZ_AGENCY, ("Jesenice", 413), ("Dobova", 603))
            parts = [self.leg("IJPP:INTL-y", "EN 40237", first, ("Dobova", 605), ("Zagreb Glavni kolodvor", 630)),
                     self.leg("IJPP:INTL-z", "EN 40465", second, ("Dobova", 605), ("Zagreb Glavni kolodvor", 630))]
            with mock.patch.dict(abroad._carriers, {"40237": "415", "40465": "415"}):
                return abroad.number_changes(run, [run, *parts])[S["Dobova"]["gtfsId"]].get("operator")
        self.assertEqual(change("IJPP:INTL-HZPP", "IJPP:INTL-HZPP"), "HŽ")
        self.assertIsNone(change("IJPP:INTL-HZPP", "IJPP:INTL-OBB"))
        self.assertEqual(change("IJPP:INTL-OEBB", "IJPP:INTL-OBB"), "ÖBB")  # our own added trains (data/gtfs/IJPP)

    def test_a_category_the_feed_leaves_out_is_no_change(self):
        run = _leg("IJPP:INTL-1", "480", ("Vinkovci", 900), ("Ilirska Bistrica", 1218))
        home = _leg("IJPP:2", "MV 480", ("Ilirska Bistrica", 1220), ("Ljubljana", 1324))
        self.assertEqual(abroad.number_changes(run, [run, home]), {})


class ForeignTrainCheckTests(SimpleTestCase):
    """The small version of `manage foreign_trains`: every family's line and train page against the timetable."""

    def setUp(self):
        for table in (abroad._feed_ends, abroad._carriers, trips._whole._data):
            patcher = mock.patch.dict(table, clear=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_where_two_legs_meet_abroad_the_train_leaves_at_the_later_time(self):
        """EN 415 at Dobova: a trip opened from a leg further back showed the arrival as the departure."""
        run = _leg("IJPP:INTL-1", "EN 415", ("München Hauptbahnhof", 130), ("Jesenice", 402))
        home = _leg("IJPP:2", "EN 415", ("Jesenice", 413), ("Dobova", 603))
        on = _leg("IJPP:INTL-3", "EN 415", ("Dobova", 605), ("Zagreb Glavni kolodvor", 630))
        stamp = lambda minutes: abroad.iso(DAY + minutes * 60)
        dobova = abroad.whole_run(run, [run, home, on])["after"][0]
        self.assertEqual((dobova["scheduledArrival"], dobova["scheduledDeparture"]), (stamp(603), stamp(605)))
        jesenice = abroad.whole_run(on, [run, home, on])["before"][1]
        self.assertEqual((jesenice["scheduledArrival"], jesenice["scheduledDeparture"]), (stamp(402), stamp(413)))

    def test_a_shared_stop_never_mixes_two_legs_live_times(self):
        run = _leg("IJPP:INTL-1", "EN 415", ("München Hauptbahnhof", 130), ("Jesenice", 402))
        home = _leg("IJPP:2", "EN 415", ("Jesenice", 413), ("Dobova", 603))
        stamp = lambda minutes: abroad.iso(DAY + minutes * 60)

        def dobova(home_late=None, on_late=None):
            on = _leg("IJPP:INTL-3", "EN 415", ("Dobova", 605), ("Zagreb Glavni kolodvor", 630), delays=[on_late, None])
            late = {**home, "delays": [None, home_late], "arrivals": [home["arrivals"][0], home["arrivals"][1] + (home_late or 0)]}
            row = abroad.whole_run(run, [run, late, on])["after"][0]
            return row.get("effectiveArrival"), row.get("effectiveDeparture")

        self.assertEqual(dobova(home_late=60), (stamp(604), None))  # in late within the stand: no live time out
        self.assertEqual(dobova(home_late=600), (stamp(613), stamp(613)))  # longer than the stand: not gone before it came
        self.assertEqual(dobova(on_late=300), (None, stamp(610)))

    def test_the_check_calls_a_missing_row_only_when_neither_board_has_it(self):
        day = date(2027, 1, 4)
        graz = _leg("IJPP:INTL-9", "S 4099", ("Graz Hauptbahnhof", 5), ("Spielfeld-Straß", 40), ("Šentilj", 60))
        home = _leg("IJPP:497158", "MV 4099", ("Šentilj", 61), ("Maribor", 71))
        for leg in (graz, home):
            leg["route"]["agency"] = {"gtfsId": abroad.SZ_AGENCY if leg is home else "IJPP:INTL-OBB"}
        abroad.learn([graz, home])
        [run] = foreign_trains.crossing_runs({day: [graz, home]}, [day])
        self.assertEqual([c["stop"]["name"] for c in run["calls"]], ["Graz Hauptbahnhof", "Spielfeld-Straß", "Šentilj", "Maribor"])
        spielfeld = run["calls"][1]["stop"]["gtfsId"]

        def problems(sides):
            def get(path):
                if "/board" in path and spielfeld.replace(":", "%3A") in path:
                    kind = "arrival" if "kind=arrival" in path else "departure"
                    end = "Gradec / Graz" if kind == "arrival" else "Maribor"
                    row = {"id": f"t@{DAY}/1", "tripId": "t", "routeName": "S 4099", "destination": end,
                           "scheduledAt": abroad.iso(DAY + 40 * 60)}
                    return {"items": [row] if kind in sides else []}
                return None
            check = foreign_trains.Check(get)
            check.run, check.ends, check.changes = run, ("Gradec / Graz", "Maribor"), {}
            check.board_rows()
            return tuple(len([p for p in found if "Spielfeld" in p[2]]) for found in (check.problems, check.notes))

        self.assertEqual(problems(("arrival",)), (0, 1))  # one board only: noted
        self.assertEqual(problems(()), (2, 0))


class OnTheMapTests(SimpleTestCase):
    """The map by the timetable: an international train is one vehicle; abroad it is drawn "scheduled" (KG2)."""

    def setUp(self):
        for table in (abroad._feed_ends, abroad._carriers):
            patcher = mock.patch.dict(table, clear=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    def vehicles(self, legs, minute, drops=None, reported=None):
        """`reported`: trip id -> the delays the feed reports for it (trainlive.of)."""
        from prestop_api import scheduled
        abroad.learn(legs)
        table = [{**t, 'pattern': t['id'], 'alertIds': [], 'headsign': ''} for t in legs]
        of = (lambda plan, trip, *a, **k: {'delays': reported[trip['id']], 'source': 'sz', 'reported': None}
              if trip['id'] in (reported or {}) else None)
        with mock.patch.object(scheduled.timetable, 'get', return_value=mock.Mock(value=table)), \
                mock.patch.object(scheduled.shapes, 'get', return_value=mock.Mock(value={})), \
                mock.patch.object(scheduled, '_derive', return_value={'sections': {}, 'synthetic': []}), \
                mock.patch.object(scheduled.closures, 'train_alert_ids', return_value=[]), \
                mock.patch.object(scheduled.trainlive, 'of', side_effect=of), \
                mock.patch.object(scheduled.zamudil, 'class_of', return_value=None), \
                mock.patch.object(scheduled.tracks.tracks, 'track', return_value=(None, False)):
            return scheduled.vehicles(now=DAY + minute * 60, live={}, updates={}, drops=drops)

    def test_a_train_from_muenchen_is_drawn_by_its_timetable_abroad_and_on_in_slovenia(self):
        legs = FAMILIES['EC out'][0]
        [abroad_now] = self.vehicles(legs, 700)  # between München and Villach
        self.assertEqual((abroad_now['tripId'], abroad_now['quality'], abroad_now['delaySeconds']), ('IJPP:INTL-1', 'scheduled', None))
        self.assertEqual([v['quality'] for v in self.vehicles(legs, 900)], ['scheduled'])  # Villach to Jesenice
        [train] = self.vehicles(legs, 960)
        self.assertEqual((train['tripId'], train['comesFrom'], train['destination']), ('IJPP:2', 'München', 'Zagreb'))

    def test_a_train_to_zagreb_goes_on_past_its_last_station_in_slovenia(self):
        legs = FAMILIES['EC out'][0]
        [standing] = self.vehicles(legs, 1134)  # the stand at Dobova, its last minutes
        self.assertEqual((standing['nextStop'], standing['stopped'], standing['destination']), ('Dobova', True, 'Zagreb'))
        [beyond] = self.vehicles(legs, 1140)  # on its way to Zaprešić: by its timetable
        self.assertEqual((beyond['tripId'], beyond['quality'], beyond['nextStop']), ('IJPP:INTL-3', 'scheduled', 'Zaprešić'))

    def test_abroad_it_carries_its_last_delay_in_slovenia_as_an_estimate(self):
        legs = FAMILIES['EC out'][0]
        [train] = self.vehicles(legs, 1143, reported={'IJPP:INTL-3': [300, 0, 0]})  # the feed's bulk 0 abroad is no delay
        self.assertEqual((train['quality'], train['delaySeconds'], train['delayKind']), ('scheduled', 300, 'predicted'))
        back = FAMILIES['EC back'][0]
        [coming] = self.vehicles(back, 430, reported={'IJPP:INTL-1': [0, 0, 0]})  # Slovenia still ahead: nothing known
        self.assertEqual((coming['quality'], coming['delaySeconds']), ('scheduled', None))

    def test_where_it_changes_legs_at_the_border_it_is_one_train(self):
        legs = FAMILIES['RG out'][0]  # arrives at Šentilj 1242 on one leg, leaves 1243 on the other
        drops = []
        [train] = self.vehicles(legs, 1242, drops)
        self.assertEqual(train['tripId'], 'IJPP:1')
        self.assertEqual(len(drops), 1)

    def test_it_is_one_vehicle_when_it_re_enters(self):
        legs = FAMILIES['RG back'][0]
        self.assertEqual([v['quality'] for v in self.vehicles(legs, 420)], ['scheduled'])  # Graz to Spielfeld
        self.assertEqual([v['tripId'] for v in self.vehicles(legs, 445)], ['IJPP:INTL-1'])  # Spielfeld to Šentilj
        [train] = self.vehicles(legs, 455)
        self.assertEqual((train['tripId'], train['comesFrom']), ('IJPP:2', 'Gradec / Graz'))

    def test_two_parts_of_one_number_both_in_slovenia_stay_two(self):
        """EN 415: a part from Jesenice and one from Maribor run at the same time under one number."""
        legs = [_leg('IJPP:1', 'EN 415', ('Jesenice', 414), ('Ljubljana', 480), ('Dobova', 593)), _leg('IJPP:INTL-2', 'EN 415', ('Maribor', 539), ('Ljubljana', 600), ('Dobova', 670))]
        self.assertEqual(len(self.vehicles(legs, 560)), 2)


class KeptDelayTests(TestCase):
    """Delays abroad outlive the feed's report of them (spec 2026-11-03 L3): the collector's TripDelay keeps them."""
    LEGS = [_leg('IJPP:1', 'RG 678', ('Maribor', 1232), ('Šentilj', 1242)), _leg('IJPP:INTL-2', 'IR 678', ('Šentilj', 1243), ('Spielfeld-Straß', 1250), ('Graz Hauptbahnhof', 1293))]
    SERVICE_DATE = datetime.fromtimestamp(DAY + 12 * 3600, ZoneInfo('Europe/Ljubljana')).date()

    def _keep(self, trip_id, delays, day=None):
        now = timezone.now()
        TripDelay.objects.create(service_date=day or self.SERVICE_DATE, trip_id=trip_id, route_id='r', operator_id='o', direction='0', stop_delays=delays, first_seen=now, last_seen=now)
        TripStops.objects.update_or_create(trip_id=trip_id, defaults={'route_id': 'r', 'mode': 'RAIL', 'seen': self.SERVICE_DATE, 'stops': [
            [i + 1, S[name]['gtfsId'], name, 0] for i, name in enumerate(('Šentilj', 'Spielfeld-Straß', 'Graz Hauptbahnhof'))]})

    def test_a_feed_that_stopped_reporting_keeps_the_delay(self):
        self._keep('IJPP:INTL-2', {'2': 240, '3': 300})
        after = abroad.whole_run(self.LEGS[0], self.LEGS, abroad.kept_delays(self.LEGS))['after']
        self.assertEqual([r.get('observedDelaySeconds') for r in after], [240, 300])
        self.assertTrue(all('delaySeconds' not in r for r in after))  # not live any more: only what was seen

    def test_a_kept_zero_is_no_measurement(self):
        self._keep('IJPP:INTL-2', {'2': 0, '3': 60})
        after = abroad.whole_run(self.LEGS[0], self.LEGS, abroad.kept_delays(self.LEGS))['after']
        self.assertNotIn('observedDelaySeconds', after[0])
        self.assertEqual(after[1]['observedDelaySeconds'], 60)

    def test_nothing_kept_says_nothing(self):
        after = abroad.whole_run(self.LEGS[0], self.LEGS, abroad.kept_delays(self.LEGS))['after']
        self.assertTrue(all('observedDelaySeconds' not in r for r in after))

    def test_another_days_run_is_not_this_run(self):
        self._keep('IJPP:INTL-2', {'2': 240}, day=self.SERVICE_DATE - timedelta(days=1))
        self.assertEqual(abroad.kept_delays(self.LEGS), {})

    def _next_day(self):
        """The timetable in memory holds several service days, so one trip id comes once per day (EC 115, 3 Nov)."""
        return [{**t, 'serviceDay': t['serviceDay'] + 86400, **{k: [x + 86400 for x in t[k]] for k in ('scheduledArrivals', 'scheduledDepartures', 'arrivals', 'departures')}} for t in self.LEGS]

    def test_the_same_trip_on_the_next_day_does_not_hide_todays_delays(self):
        self._keep('IJPP:INTL-2', {'3': 300})
        tomorrow = self._next_day()
        legs = self.LEGS + tomorrow
        kept = abroad.kept_delays(legs)
        self.assertEqual(abroad.whole_run(self.LEGS[0], legs, kept)['after'][-1]['observedDelaySeconds'], 300)
        self.assertNotIn('observedDelaySeconds', abroad.whole_run(tomorrow[0], legs, kept)['after'][-1])  # only that day's run

    def test_the_trip_takes_the_run_of_its_own_day(self):
        self._keep('IJPP:INTL-2', {'3': 300})
        static = {'id': 'IJPP:1', 'routeName': 'RG 678', 'destination': 'Šentilj'}
        with mock.patch.object(abroad, 'crosses', return_value=True), mock.patch('prestop_api.scheduled.loaded_trips', return_value=self._next_day() + self.LEGS):
            out = trips._outside_slovenia(static, [{'name': 'Maribor'}, {'name': 'Šentilj'}], self.SERVICE_DATE)
        self.assertEqual(out['stopsAfter'][-1]['observedDelaySeconds'], 300)
        self.assertEqual(out['stopsAfter'][-1]['scheduledArrival'], abroad.whole_run(self.LEGS[0], self.LEGS)['after'][-1]['scheduledArrival'])

    def test_the_trip_serves_them(self):
        self._keep('IJPP:INTL-2', {'3': 300})
        static = {'id': 'IJPP:1', 'routeName': 'RG 678', 'destination': 'Šentilj'}
        with mock.patch.object(abroad, 'crosses', return_value=True), mock.patch('prestop_api.scheduled.loaded_trips', return_value=self.LEGS):
            out = trips._outside_slovenia(static, [{'name': 'Maribor'}, {'name': 'Šentilj'}], self.SERVICE_DATE)
        self.assertEqual(out['stopsAfter'][-1]['observedDelaySeconds'], 300)


class CarriedAbroadTests(SimpleTestCase):
    """M5: stops abroad the train surely passed, with no delay of their own, show the nearest measured one as estimated."""

    @staticmethod
    def _trip(before, stops, after=()):
        row = lambda name, **kw: {'name': name, 'abroad': True, **kw}
        return {'stopsBefore': [row(n, **kw) for n, kw in before], 'stops': [{'name': n, 'observedDelaySeconds': d} for n, d in stops],
                **({'stopsAfter': [row(n, **kw) for n, kw in after]} if after else {})}

    def carried(self, trip, zone):
        from prestop_api.views import _with_carried_outside
        _with_carried_outside(trip)
        return [s.get('carriedDelaySeconds') for s in trip[zone]]

    def test_from_zagreb_the_first_measured_delay_goes_back_as_estimated(self):
        trip = self._trip([('Zagreb', {}), ('Zaprešić', {})], [('Dobova', 600), ('Brežice', 720), ('Krško', None)])
        self.assertEqual(self.carried(trip, 'stopsBefore'), [600, 600])
        self.assertNotIn('observedDelaySeconds', trip['stopsBefore'][0])  # never shown as measured
        self.assertNotIn('carriedDelaySeconds', trip['stops'][2])  # Slovenia untouched

    def test_between_measurements_abroad_the_last_one_before_is_carried(self):
        trip = self._trip([('Wien Hbf', {'observedDelaySeconds': 60}), ('Meidling', {}), ('Graz', {'observedDelaySeconds': 180}), ('Puntigam', {}), ('Spielfeld', {'delaySeconds': 240})], [('Maribor', None), ('Pragersko', 300)])
        self.assertEqual(self.carried(trip, 'stopsBefore'), [None, 60, None, 180, None])  # a stop with its own figure keeps it

    def test_never_a_zero_and_nothing_without_a_later_measurement(self):
        self.assertEqual(self.carried(self._trip([('Zagreb', {})], [('Dobova', 0), ('Brežice', 180)]), 'stopsBefore'), [None])
        self.assertEqual(self.carried(self._trip([('Zagreb', {})], [('Dobova', None), ('Brežice', None)]), 'stopsBefore'), [None])
        trip = self._trip([], [('Maribor', 300), ('Šentilj', None)], [('Spielfeld', {}), ('Graz', {})])
        self.assertEqual(self.carried(trip, 'stopsAfter'), [None, None])  # ahead of the last measurement: the live figure's job

    def test_after_slovenia_between_measured_stops(self):
        trip = self._trip([], [('Ljubljana', 0), ('Dobova', 420)], [('Savski Marof', {}), ('Zagreb', {'observedDelaySeconds': 540}), ('Dugo Selo', {})])
        self.assertEqual(self.carried(trip, 'stopsAfter'), [420, None, None])


class PlannerAcrossTheBorderTests(SimpleTestCase):
    """F3: the planner keeps a rider on a train the feed splits at the border, and asks the gateway for stops abroad by id."""

    def legs(self, first='EC 115', second='EC 115', stand=900, end=('IJPP:INTL-7800020', 'Zagreb Glavni kolodvor')):
        t0 = 1_800_000_000
        prev = {'mode': 'rail', 'routeName': first, 'operatorId': 'IJPP:1161', 'scheduledArrival': mapping.iso(t0),
                'origin': {'stopId': 'IJPP:1122804', 'name': 'Ljubljana'}, 'destination': {'stopId': 'IJPP:Dobova', 'name': 'Dobova'}}
        leg = {'mode': 'rail', 'routeName': second, 'operatorId': 'IJPP:1161', 'scheduledDeparture': mapping.iso(t0 + stand),
               'origin': {'stopId': 'IJPP:Dobova', 'name': 'Dobova'}, 'destination': {'stopId': end[0], 'name': end[1]}}
        return prev, leg

    def stay(self, *args, **kw):
        prev, leg = self.legs(*args, **kw)
        with mock.patch('prestop_api.sources.stop_group', return_value=[]):
            return predictions.stay_level(prev, {}, leg, {}, 0)

    def test_one_train_split_at_the_border_is_a_stay_on_the_train(self):
        self.assertEqual(self.stay(), 'sure')
        prev, leg = self.legs()
        self.assertEqual(predictions.ticket_note(prev, leg, None), 'none')  # both SŽ: a ticket is for the relation
        prev, leg = self.legs(second='RG 115')
        self.assertTrue(abroad.one_train_at_border(prev, leg, 900))  # whatever category each leg's operator gives it

    def test_coaches_that_change_their_number_at_the_border_stay_on_the_train_that_carries_them(self):
        with mock.patch.dict(abroad._carriers, {'40465': '415', '40414': '414'}, clear=True):
            self.assertEqual(self.stay(first='EN 415', second='EN 40465'), 'sure')  # EN 40465 rides in EN 415 across Slovenia
            self.assertEqual(self.stay(first='EN 40414', second='EN 414'), 'sure')  # either way round
            self.assertIsNone(self.stay(first='EN 414', second='EN 40465'))  # not each other's carrier

    def test_other_numbers_a_long_stand_or_a_domestic_pair_are_changes(self):
        self.assertIsNone(self.stay(second='EN 40465'))  # a number the timetable never showed riding in the other is another train
        self.assertIsNone(self.stay(stand=abroad.MAX_GAP + 60))
        self.assertIsNone(self.stay(end=('IJPP:Brezice', 'Brežice')))  # no end abroad: only what the vehicles were seen to do counts

    def test_a_stop_abroad_is_asked_for_by_id_never_by_coordinates(self):
        place = {'name': 'Bleiburg Bahnhof (A)', 'stopId': 'IJPP:1168537', 'latitude': 46.58, 'longitude': 14.79}
        with mock.patch.object(journeys, '_merged', return_value=True), mock.patch.object(journeys, 'site_stops', return_value={'IJPP:x'}):
            self.assertEqual(journeys._location(place)['location'], {'stopLocation': {'stopLocationId': 'IJPP:1168537'}})
            home = {**place, 'name': 'Kranj', 'stopId': 'IJPP:1121237'}
            self.assertIn('coordinate', journeys._location(home)['location'])  # a merged stop at home still starts from its position


def _a_day_after(legs):
    """The same legs as the next service day's timetable holds them."""
    return [{**abroad._a_day_later(leg), 'serviceDay': leg['serviceDay'] + 86400} for leg in legs]


class BoardEndTests(SimpleTestCase):
    """KG5 T1: a board abroad names where the train really ends, though the feed cuts it at the border."""

    def setUp(self):
        for table in (abroad._feed_ends, abroad._carriers, abroad._home, abroad._runs, abroad._station_countries):
            patcher = mock.patch.dict(table, clear=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch('prestop_api.stopfix.renamed', side_effect=lambda sid, name: name)
        patcher.start()
        self.addCleanup(patcher.stop)

    def row(self, leg, stop, kind='departure'):
        """The board row a station has of `leg`, as OTP lists its stoptime."""
        i = next(i for i, s in enumerate(leg['stops']) if s['name'] == stop)
        route = {**leg['route'], 'agency': {'gtfsId': 'IJPP:1161'}}
        ends = {name: {'stop': leg['stops'][k], 'scheduledDeparture': leg['scheduledDepartures'][k] - DAY, 'scheduledArrival': leg['scheduledArrivals'][k] - DAY}
                for name, k in (('departureStoptime', 0), ('arrivalStoptime', -1))}
        at = leg['scheduledDepartures'][i] - DAY
        st = {'stop': {'gtfsId': leg['stops'][i]['gtfsId']}, 'serviceDay': DAY, 'scheduledDeparture': at, 'realtimeDeparture': at,
              'scheduledArrival': at, 'realtimeArrival': at, 'stopPosition': i, 'trip': {'gtfsId': leg['id'], 'route': route, **ends}}
        with mock.patch('prestop_api.gps_habit.ghost_mode', return_value='off'):
            [row] = mapping.build_board(leg['stops'][i]['gtfsId'], [st], kind, [], foreign=abroad.is_abroad_stop(stop, leg['stops'][i]['gtfsId']))
        return row

    def test_graz_reads_maribor_and_maribor_reads_graz(self):
        # S 4099: ÖBB's leg ends at Šentilj, SŽ's goes on as MV 4099. Other letters are a change too (Julian).
        graz = _leg('IJPP:INTL-9', 'S 4099', ('Graz Hauptbahnhof', 5), ('Šentilj', 60))
        home = _leg('IJPP:497158', 'MV 4099', ('Šentilj', 61), ('Maribor', 71))
        abroad.learn([graz, home])
        row = self.row(graz, 'Graz Hauptbahnhof')
        self.assertEqual((row['destination'], row.get('destinationCountry'), row.get('numberChange')), ('Maribor', None, None))
        self.assertEqual(self.row(graz, 'Šentilj', 'arrival')['numberChange'], {'from': 'S 4099', 'to': 'MV 4099'})
        back = self.row(home, 'Maribor', 'arrival')
        self.assertEqual((back['destination'], back['destinationCountry']), ('Gradec / Graz', 'AT'))
        static = {'routeName': 'S 4099', 'id': graz['id'], 'destination': 'Šentilj'}
        with mock.patch('prestop_api.scheduled.loaded_trips', return_value=[graz, home]), mock.patch('prestop_api.scheduled._service_date', return_value=date(2027, 1, 4)):
            page = trips._outside_slovenia(static, [{'name': 'Šentilj'}], date(2027, 1, 4))
        self.assertEqual((page['destination'], page['longName']), ('Maribor', 'Gradec / Graz – Maribor'))

    def test_a_train_that_ends_at_the_border_stays(self):
        short = _leg('IJPP:INTL-7', 'R 7352', ('Zaprešić', 900), ('Ilirska Bistrica', 933))
        abroad.learn([short])
        self.assertEqual(self.row(short, 'Zaprešić')['destination'], 'Ilirska Bistrica')

    def test_one_days_timetable_joins_a_leg_that_runs_past_midnight(self):
        # MV 873: the Graz leg of this evening, and SŽ's few minutes after midnight filed as this service day's first.
        home = _leg('IJPP:496620', 'MV 873', ('Šentilj', 17), ('Maribor', 26))
        graz = _leg('IJPP:INTL-b', 'MV 873', ('Graz Hauptbahnhof', 1407), ('Šentilj', 1457))
        abroad.learn([home, graz])
        self.assertEqual(self.row(graz, 'Graz Hauptbahnhof')['destination'], 'Maribor')

    def test_a_train_cancelled_beyond_the_border_no_longer_goes_on(self):
        graz = _leg('IJPP:INTL-9', 'S 4099', ('Graz Hauptbahnhof', 5), ('Šentilj', 60))
        abroad.learn([graz, _leg('IJPP:497158', 'MV 4099', ('Šentilj', 61), ('Maribor', 71))])
        abroad.learn([graz])  # SŽ cancelled its part: the next reading has no such trip
        self.assertEqual(self.row(graz, 'Graz Hauptbahnhof')['destination'], 'Šentilj')

    def test_a_loaded_day_without_the_train_is_not_guessed_from_this_one(self):
        # Its last day of running: this morning's Šentilj - Maribor minutes say nothing of tonight's Graz leg.
        home = _leg('IJPP:496620', 'MV 873', ('Šentilj', 17), ('Maribor', 26))
        graz = _leg('IJPP:INTL-b', 'MV 873', ('Graz Hauptbahnhof', 1407), ('Šentilj', 1457))
        abroad.learn([home, graz], _a_day_after([_leg('IJPP:3', 'LP 1', ('Ljubljana', 600), ('Jesenice', 700))]))
        self.assertEqual(self.row(graz, 'Graz Hauptbahnhof')['destination'], 'Šentilj')

    def test_legs_filed_on_two_days_join_through_the_next_days_timetable(self):
        graz = _leg('IJPP:INTL-b', 'MV 873', ('Graz Hauptbahnhof', 1407), ('Šentilj', 1457))
        home = _leg('IJPP:496620', 'MV 873', ('Šentilj', 17), ('Maribor', 26))
        abroad.learn([graz], _a_day_after([home]))
        self.assertEqual(self.row(graz, 'Graz Hauptbahnhof')['destination'], 'Maribor')

    def test_a_full_table_of_runs_drops_the_days_furthest_from_now(self):
        stop = S['Maribor']
        far = {(f'IJPP:{n}', DAY - 400 * 86400): (None, stop, {}) for n in range(3)}
        abroad._runs.update(far)
        with mock.patch.object(abroad, 'RUNS_KEPT', 1), mock.patch('prestop_api.abroad.time.time', return_value=DAY):
            abroad.learn([_leg('IJPP:INTL-9', 'S 4099', ('Graz Hauptbahnhof', 5), ('Šentilj', 60)), _leg('IJPP:497158', 'MV 4099', ('Šentilj', 61), ('Maribor', 71))])
        self.assertEqual({day for _, day in abroad._runs}, {DAY})

    def test_two_pieces_of_one_trip_each_know_their_far_side(self):
        # A foreign copy cut to what SŽ's trip does not reach keeps its id on both pieces.
        first = _leg('IJPP:INTL-1', 'EC 115', ('München Hauptbahnhof', 616), ('Jesenice', 930))
        home = _leg('IJPP:2', 'EC 115', ('Jesenice', 935), ('Dobova', 1114))
        second = _leg('IJPP:INTL-1', 'EC 115', ('Dobova', 1135), ('Zagreb Glavni kolodvor', 1160))
        abroad.learn([first, home, second])
        self.assertEqual(self.row(first, 'München Hauptbahnhof')['destination'], 'Zagreb')
        self.assertEqual(self.row(second, 'Zagreb Glavni kolodvor', 'arrival')['destination'], 'München')

    def test_a_change_of_number_is_told_where_it_happens(self):
        en415 = [_leg('IJPP:INTL-a', 'EN 415', ('München Hauptbahnhof', 130), ('Jesenice', 402)),
                 _leg('IJPP:496514', 'EN 415', ('Jesenice', 413), ('Dobova', 603))]
        coaches = [_leg('IJPP:INTL-z', 'EN 40465', ('Dobova', 605), ('Zagreb Glavni kolodvor', 630)),
                   _leg('IJPP:INTL-y', 'EN 40237', ('Dobova', 605), ('Zagreb Glavni kolodvor', 630)),
                   _leg('IJPP:INTL-s', 'EN 40237', ('Stuttgart Hauptbahnhof', -200), ('Jesenice', 402)),
                   _leg('IJPP:INTL-u', 'EN 40465', ('Zürich HB', -190), ('Jesenice', 402))]
        en414 = [_leg('IJPP:INTL-4a', 'EN 414', ('Zagreb Glavni kolodvor', 1162), ('Dobova', 1187)),
                 _leg('IJPP:496513', 'EN 414', ('Dobova', 1202), ('Jesenice', 1394)),
                 _leg('IJPP:INTL-4b', 'EN 414', ('Jesenice', 1397), ('Stuttgart Hauptbahnhof', 1957)),
                 _leg('IJPP:INTL-4c', 'EN 40414', ('Zagreb Glavni kolodvor', 1162), ('Dobova', 1187)),
                 _leg('IJPP:INTL-4d', 'EN 40414', ('Jesenice', 1397), ('Zürich HB', 2000))]
        abroad.learn([*en415, *coaches, *en414])
        self.assertEqual(abroad.number_changes(en415[1], abroad.legs_of('EN 415', [*en415, *coaches])),
                         {'IJPP:1122782': {'from': 'EN 415', 'to': 'EN 40237 / EN 40465'}})
        # EN 414 itself goes on from Jesenice too, so only a part of it leaves as EN 40414.
        self.assertEqual(abroad.number_changes(en414[1], abroad.legs_of('EN 414', en414)), {'IJPP:1122836': {'from': 'EN 414', 'to': 'EN 40414', 'part': True}})
        self.assertEqual(self.row(en415[1], 'Jesenice').get('numberChange'), None)
        self.assertEqual(self.row(en415[1], 'Dobova', 'arrival')['numberChange'], {'from': 'EN 415', 'to': 'EN 40237 / EN 40465'})
        self.assertEqual(self.row(coaches[0], 'Dobova')['numberChange'], {'from': 'EN 415', 'to': 'EN 40465'})

    def test_coaches_coupled_from_halfway_do_not_give_their_end_to_the_train(self):
        # EN 415 from Salzburg and the Stuttgart coaches run as one train from there: 415 still comes from Salzburg.
        train = _leg('IJPP:INTL-a', 'EN 415', ('München Hauptbahnhof', 130), ('Villach Hauptbahnhof', 351), ('Jesenice', 402))
        longer = _leg('IJPP:INTL-s', 'EN 40237', ('Stuttgart Hauptbahnhof', -200), ('München Hauptbahnhof', 130), ('Villach Hauptbahnhof', 351), ('Jesenice', 402))
        home = _leg('IJPP:496514', 'EN 415', ('Jesenice', 413), ('Dobova', 603))
        onward = _leg('IJPP:INTL-z', 'EN 40237', ('Dobova', 605), ('Zagreb Glavni kolodvor', 630))
        abroad.learn([train, longer, home, onward])
        row = self.row(train, 'Villach Hauptbahnhof', 'arrival')
        self.assertEqual((row['destination'], row['destinationCountry']), ('München', 'DE'))

    def test_a_country_for_a_place_named_without_its_stop(self):
        self.assertEqual([abroad.country_of_place(name) for name in ('Opčine', 'Trst / Trieste', 'Gorizia Corso Italia (I)', 'Maribor', '', None)],
                         ['IT', 'IT', 'IT', None, None, None])
        abroad.learn([_leg('IJPP:INTL-1', 'EC 115', ('Szombathely', 100), ('Jesenice', 500))])
        self.assertEqual((abroad.country_of_place('Szombathely', rail=True), abroad.country_of_place('Szombathely')), ('HU', None))


class TrainTableTests(SimpleTestCase):
    """data/international_trains.csv names each train as the feed names its leg in Slovenia (KG5 T2)."""

    def test_the_rows_follow_the_feed_names(self):
        with mock.patch.dict(abroad._feed_ends, clear=True):
            self.assertEqual(abroad.train_ends('MV 873', 'Šentilj', 'Maribor'), ('Gradec / Graz', None))
            self.assertEqual(abroad.train_ends('MV 39', 'Jesenice', 'Ljubljana')[0], 'Beljak / Villach')
            self.assertEqual(abroad.train_ends('RG 430', 'Dobova', 'Ljubljana')[0], 'Zagreb')
            self.assertEqual(abroad.train_ends('EN 414', 'Dobova', 'Jesenice')[1], 'Stuttgart')
        self.assertEqual(abroad._PLACE_COUNTRY['Stuttgart'], 'DE')

    def test_every_row_is_a_train_the_feed_has_under_that_name(self):
        """Against every train route of 2026-12-29 (fixtures/train_routes.json), SŽ's own legs: a row under another
        name matches nothing. The five known to match none stay listed here."""
        routes = json.loads((Path(__file__).with_name('fixtures') / 'train_routes.json').read_text(encoding='utf-8'))
        own = {name.upper() for rid, agency, name, *_ in routes if agency == 'IJPP:1161' and 'INTL' not in rid}
        with open(abroad.TRAINS_CSV, encoding='utf-8') as f:
            listed = {row['train'].strip().upper() for row in csv.DictReader(line for line in f if not line.startswith('#'))}
        self.assertEqual(listed - own, {'EC 214', 'EN 1272', 'EN 1273', 'MV 1246', 'MV 1247'})


class NextRunTests(SimpleTestCase):
    """A line opened on a day without its train (K2): the next running day, asked for without holding the request."""

    def setUp(self):
        patcher = mock.patch.dict(trips._run_days._data, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def ask(self, answer, day=date(2027, 1, 4), today=date(2027, 1, 4)):
        from prestop_api import scheduled
        with mock.patch("prestop_api.trips.otp") as otp, mock.patch.object(scheduled, "day_timetable") as table, \
                mock.patch.object(scheduled, "timetable") as warm, mock.patch.object(scheduled, "service_day", return_value=today):
            otp.return_value.query.side_effect = [answer] if answer is not None else []
            found = trips._next_run("r", day)
        return found, otp.return_value.query, table, warm

    def test_a_silent_server_is_not_asked_again_at_once(self):
        found, query, _, _ = self.ask(trips.UpstreamError("no"))
        self.assertIsNone(found)
        self.assertEqual(query.call_args.kwargs["timeout"], (3, 5))
        found, query, _, _ = self.ask(None)
        self.assertEqual((found, query.call_count), (None, 0))

    def test_no_dates_at_all_is_kept_only_briefly(self):
        self.ask({"route": None})
        self.assertLess(trips._run_days._data[("r", date(2027, 1, 4))][0] - trips.time.time(), 60)
        trips._run_days._data.clear()
        self.ask({"route": {"trips": [{"activeDates": ["20270301"]}]}})
        self.assertGreater(trips._run_days._data[("r", date(2027, 1, 4))][0] - trips.time.time(), 600)

    def test_a_past_day_followed_by_today_reads_todays_timetable(self):
        route = {"route": {"trips": [{"activeDates": ["20270104"]}]}}
        found, _, table, warm = self.ask(route, day=date(2027, 1, 3))
        self.assertEqual((found, table.call_count, warm.wait.call_count), (date(2027, 1, 4), 0, 1))

    def test_a_siblings_departures_do_not_say_the_train_runs(self):
        line, pattern = {"id": "r", "name": "S 4099"}, {"id": "p", "stops": [], "departures": [{"routeId": "other", "tripId": "t"}]}
        with mock.patch.dict(abroad._feed_ends, {"4099": ("Gradec / Graz", None)}), \
                mock.patch("prestop_api.trips._next_run", return_value=None) as ask, \
                mock.patch("prestop_api.scheduled.loaded_trips", return_value=[]):
            trips.whole_line(line, [pattern], date(2027, 1, 4))
        ask.assert_called_once()

    def test_tonights_coaches_see_tomorrows_carrier_in_memory_only(self):
        coaches = _leg("IJPP:INTL-z", "EN 40465", ("Zürich HB", 1240), ("Jesenice", 1842))
        carrying = {**_leg("IJPP:2", "EN 415", ("Jesenice", 1853), ("Dobova", 2043)), "serviceDay": DAY + 86400}
        with mock.patch.dict(abroad._carriers, {"40465": "415"}, clear=True), mock.patch.dict(abroad._runs, clear=True), \
                mock.patch.dict(abroad._feed_ends, clear=True):
            abroad.learn([coaches], [carrying])
            change = abroad.number_change("IJPP:INTL-z", DAY, S["Jesenice"]["gtfsId"])
        self.assertEqual((change or {}).get("to"), "EN 415")

    def test_coaches_read_before_the_next_day_still_see_their_carrier(self):
        """EN 40465's arrival row at Jesenice said nothing when its evening was read first."""
        coaches = _leg("IJPP:INTL-z", "EN 40465", ("Zürich HB", 1240), ("Jesenice", 1842))
        onward = _leg("IJPP:INTL-d", "EN 40465", ("Dobova", 605), ("Zagreb Glavni kolodvor", 630))
        carrying = _leg("IJPP:2", "EN 415", ("Jesenice", 413), ("Dobova", 603))
        with mock.patch.dict(abroad._carriers, clear=True), mock.patch.dict(abroad._runs, clear=True), \
                mock.patch.dict(abroad._feed_ends, clear=True):
            abroad.learn([coaches, onward, carrying])
            change = abroad.number_change("IJPP:INTL-z", DAY, S["Jesenice"]["gtfsId"])
        self.assertEqual((change or {}).get("to"), "EN 415")

    def test_a_date_people_ask_for_never_pushes_out_the_warm_ones(self):
        from prestop_api import scheduled
        today = date(2027, 1, 4)
        with mock.patch.object(scheduled, "service_day", return_value=today), mock.patch.dict(scheduled._day_tables, clear=True):
            for ahead in (1, 2, *range(5, 20)):
                scheduled.day_timetable(today + timedelta(days=ahead))
            kept = list(scheduled._day_tables)
        self.assertEqual((len(kept), {"2027-01-05", "2027-01-06"} <= set(kept), kept[-1]), (scheduled.DAY_PLANS, True, "2027-01-23"))

    def test_two_asking_for_a_day_at_once_get_the_same_table(self):
        import threading
        import time

        from prestop_api import scheduled

        class Slow(dict):  # the other asks while the first has the table out of the dict
            def pop(self, *args):
                found = super().pop(*args)
                time.sleep(0.05)
                return found

        day = date(2027, 1, 5)
        with mock.patch.object(scheduled, "_day_tables", Slow()):
            first = scheduled.day_timetable(day)
            got = []
            threads = [threading.Thread(target=lambda: got.append(scheduled.day_timetable(day))) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual([g is first for g in got], [True, True])


class NightBeforeTests(SimpleTestCase):
    """A train starting in the small hours reads the day before's timetable for its legs abroad (MV 873 from Graz)."""

    def _asked(self, hour: float, day: date, today: date = date(2026, 12, 31), name: str = 'MV 873'):
        from prestop_api import scheduled
        run = {'scheduledDepartures': [abroad.service_day_of(day) + int(hour * 3600)], 'route': {'shortName': name, 'mode': 'RAIL'}}
        with mock.patch.object(scheduled, 'day_timetable') as table, mock.patch.object(scheduled, 'service_day', return_value=today):
            trips.night_before(run, day, wait=8)
        return [c.args[0] for c in table.call_args_list]

    def test_only_a_train_of_the_small_hours_on_another_day_loads_it(self):
        self.assertEqual(self._asked(0.3, date(2027, 1, 4)), [date(2027, 1, 3)])
        self.assertEqual(self._asked(10, date(2027, 1, 4)), [])
        # Today's and yesterday's are in today's timetable: never loaded again, never waited for.
        self.assertEqual(self._asked(0.3, date(2027, 1, 1)), [])
        self.assertEqual(self._asked(0.3, date(2026, 12, 31)), [])

    def test_a_train_with_through_coaches_reads_the_evening_before_at_any_hour(self):
        """/trains/40465 a week ahead on a fresh server said Dobova – Zagreb."""
        with mock.patch.dict(abroad._carriers, {'40465': '415'}):
            self.assertEqual(self._asked(6.9, date(2027, 1, 7), name='EN 415'), [date(2027, 1, 6)])
            self.assertEqual(self._asked(6.9, date(2027, 1, 7), name='MV 38'), [])


class RemovalRuleTests(SimpleTestCase):
    """A train goes only when neither its own railway nor the neighbour lists it for that date (KG5 T2). Nothing kept
    by hand takes a train away: a train the feed lists, which no file of ours knows, stays in the day's timetable."""

    def test_an_invented_train_only_the_feed_lists_stays(self):
        from prestop_api import scheduled
        day = date(2027, 1, 4)
        stops = [{'gtfsId': 'IJPP:1122804', 'name': 'Ljubljana', 'lat': 46.058, 'lon': 14.511},
                 {'gtfsId': 'IJPP:1122782', 'name': 'Dobova', 'lat': 45.9, 'lon': 15.66}]
        calls = [{'stop': stop, 'serviceDay': abroad.service_day_of(day), 'scheduledArrival': at, 'scheduledDeparture': at}
                 for stop, at in zip(stops, (36000, 39600))]
        route = {'gtfsId': 'IJPP:r9999', 'shortName': 'R 9999', 'mode': 'RAIL', 'agency': {'gtfsId': 'IJPP:1161'},
                 'patterns': [{'code': 'p', 'tripsForDate': [{'gtfsId': 'IJPP:t9999', 'stoptimesForDate': calls}]}]}
        feed = mock.Mock(query=mock.Mock(return_value={'routes': [route]}))
        with mock.patch.object(scheduled, 'otp', return_value=feed), \
                mock.patch.object(scheduled.replacement_ids, 'get', return_value=mock.Mock(value=[])), \
                mock.patch.object(scheduled, 'loaded_trips', return_value=[]), mock.patch.object(abroad, 'learn'):
            self.assertEqual([t['id'] for t in scheduled._trips_for(day)], ['IJPP:t9999'])
