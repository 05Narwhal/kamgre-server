"""One train stays one train across borders (abroad.same_train, journeys.through_trains, the rail-only filter).
Cases from the 29 December 2026 timetable."""
from datetime import datetime
from unittest import mock

from django.test import SimpleTestCase

from prestop_api import abroad, journeys, leg_alerts, pricing
from prestop_api.sources import routes
from prestop_api.upstream import Snapshot

JESENICE = ('Jesenice', 'IJPP:1122950')
DOBOVA = ('Dobova', 'IJPP:1122711')
MARIBOR = ('Maribor', 'IJPP:1122913')
LJUBLJANA = ('Ljubljana', 'IJPP:1122804')
SENTILJ = ('Šentilj', 'IJPP:1123109')
VILLA_OPICINA = ('Villa Opicina', 'IJPP:INTL-8300200')
SEZANA = ('Sežana', 'IJPP:1122995')
ZURICH = ('Zürich HB', 'IJPP:INTL-8503000')
ZAGREB = ('Zagreb Glavni kolodvor', 'IJPP:INTL-7800020')
WIEN = ('Wien Hbf', 'IJPP:INTL-8103000')


def _at(hhmm: str, day: int = 29) -> str:
    return datetime.fromisoformat(f'2026-12-{day:02d}T{hhmm}:00+01:00').isoformat()


def _leg(name: str, origin: tuple, destination: tuple, leaves: str, arrives: str, mode: str = 'rail', **more) -> dict:
    return {'id': f'{name}-{leaves}', 'mode': mode, 'routeName': name, 'tripId': f'IJPP:{name}-{origin[1]}', 'routeId': f'IJPP:r-{name}-{origin[1]}',
            'operatorId': 'IJPP:1161', 'headsign': destination[0], 'origin': {'name': origin[0], 'stopId': origin[1]},
            'destination': {'name': destination[0], 'stopId': destination[1]},
            'scheduledDeparture': _at(leaves), 'scheduledArrival': _at(arrives), 'effectiveDeparture': _at(leaves), 'effectiveArrival': _at(arrives),
            'geometry': [[14.0, 46.0], [14.5, 46.0]], 'stopCount': 3, 'canceled': False, 'alertIds': [], **more}


def _meta(*legs: dict) -> list[dict]:
    return [{'transit': leg['mode'] != 'walk', 'duration': 0, 'realtime': False, 'held': False} for leg in legs]


def _merge(*legs: dict) -> list[dict]:
    return journeys.through_trains(list(legs), _meta(*legs))[0]


class OneTrainTests(SimpleTestCase):
    def test_a_train_split_at_the_border_is_one_ride(self):
        first = _leg('EC 115', LJUBLJANA, DOBOVA, '16:00', '18:43', alertIds=['a'])
        abroad_part = _leg('EC 115', DOBOVA, ZAGREB, '18:43', '19:25', operatorId='IJPP:INTL-HZPP', alertIds=['a', 'b'], geometry=[[14.5, 46.0], [15.9, 45.8]])
        [ride] = _merge(first, abroad_part)
        self.assertEqual((ride['origin']['name'], ride['destination']['name']), ('Ljubljana', 'Zagreb Glavni kolodvor'))
        self.assertEqual((ride['scheduledDeparture'], ride['scheduledArrival']), (_at('16:00'), _at('19:25')))
        self.assertEqual(ride['tripId'], first['tripId'])  # SŽ's trip, with its live times
        self.assertEqual((ride['stopCount'], ride['alertIds']), (6, ['a', 'b']))
        self.assertEqual(ride['geometry'], [[14.0, 46.0], [14.5, 46.0], [15.9, 45.8]])

    def test_the_saved_trip_is_slovenias_even_when_the_ride_starts_abroad(self):
        abroad_part = _leg('EC 79', WIEN, MARIBOR, '15:53', '19:30')
        home = _leg('EC 79', MARIBOR, DOBOVA, '19:35', '21:54')
        [ride] = _merge(abroad_part, home)
        self.assertEqual((ride['tripId'], ride['routeId'], ride['origin']['name']), (home['tripId'], home['routeId'], 'Wien Hbf'))

    def test_a_minutes_stand_at_a_station_of_two_platforms(self):
        step = _leg('', SEZANA, SEZANA, '07:41', '07:42', mode='walk')
        [ride] = _merge(_leg('RG 1824', LJUBLJANA, SEZANA, '05:38', '07:41'), step, _leg('R 1824', SEZANA, VILLA_OPICINA, '07:42', '07:52'))
        self.assertEqual(ride['destination']['name'], 'Villa Opicina')

    def test_a_split_between_two_stations_at_home_needs_a_train_that_runs_abroad(self):
        legs = (_leg('EC 70', LJUBLJANA, MARIBOR, '15:50', '18:13'), _leg('EC 70', MARIBOR, SENTILJ, '18:30', '18:45'))
        self.assertEqual(len(_merge(*legs)), 2)
        with mock.patch.dict(abroad._feed_ends, {'70': (None, 'Dunaj / Wien')}):
            self.assertEqual(len(_merge(*legs)), 1)

    def test_a_real_change_stays_a_change(self):
        first = _leg('LPV 2680', LJUBLJANA, SEZANA, '16:08', '18:18')
        for then in (_leg('R 1804', SEZANA, VILLA_OPICINA, '19:28', '19:37'),  # another train
                     _leg('LPV 2680', SEZANA, VILLA_OPICINA, '19:28', '19:37'),  # over an hour later
                     _leg('LPV 2680', DOBOVA, ZAGREB, '18:30', '19:00'),  # another station
                     _leg('LPV 2680', SEZANA, VILLA_OPICINA, '18:20', '18:30', canceled=True),
                     _leg('LPV 2680', SEZANA, VILLA_OPICINA, '18:20', '18:30', mode='bus', replacement=True)):
            self.assertEqual(len(_merge(first, then)), 2, then['routeName'])

    def test_through_coaches_stay_one_ride_and_say_which_train_carries_them(self):
        legs = (_leg('EN 40465', ZURICH, JESENICE, '01:00', '06:42'), _leg('EN 415', JESENICE, DOBOVA, '06:53', '09:53'),
                _leg('EN 40237', DOBOVA, ZAGREB, '10:05', '10:30'))
        with mock.patch.dict(abroad._carriers, {'40465': '415', '40237': '415'}):
            [ride] = _merge(*legs)
        self.assertEqual((ride['routeName'], ride['destination']['name'], ride['coachTrain']), ('EN 40465', 'Zagreb Glavni kolodvor', 'EN 415'))
        self.assertEqual(ride['tripId'], legs[1]['tripId'])
        [journey] = leg_alerts.add_notices([{'legs': [ride]}], [], 'en')
        self.assertEqual(journey['legs'][0]['notices'], [{'kind': 'other', 'text': 'Stay in your coach: across Slovenia it runs as EN 415'}])
        self.assertNotIn('coachTrain', journey['legs'][0])

    def test_the_train_itself_has_no_coach_notice(self):
        with mock.patch.dict(abroad._carriers, {'40237': '415'}):
            [ride] = _merge(_leg('EN 415', LJUBLJANA, DOBOVA, '08:10', '09:53'), _leg('EN 40237', DOBOVA, ZAGREB, '10:05', '10:30'))
        self.assertNotIn('coachTrain', ride)

    def test_a_train_abroad_has_no_domestic_price(self):
        self.assertEqual(pricing.system_of(_leg('EC 115', LJUBLJANA, ZAGREB, '16:00', '19:25')), 'unknown')
        self.assertEqual(pricing.system_of(_leg('LPV 2680', LJUBLJANA, SEZANA, '16:08', '18:18')), 'ijpp')


class ForeignOperatorTests(SimpleTestCase):
    ROUTES = {'IJPP:1': {'agencyId': 'IJPP:1161', 'mode': 'RAIL'}, 'IJPP:2': {'agencyId': 'IJPP:INTL-OBB', 'mode': 'RAIL'},
              'IJPP:3': {'agencyId': 'IJPP:INTL-HZPP', 'mode': 'RAIL'}, 'LPP:6': {'agencyId': 'LPP:1', 'mode': 'BUS'}}

    def _agencies(self, modes: list[str], operators: list[str]) -> list[str]:
        req = journeys.parse_request({'origin': {'name': 'Ljubljana', 'latitude': 46.06, 'longitude': 14.51},
                                      'destination': {'name': 'Villach', 'latitude': 46.62, 'longitude': 13.85},
                                      'dateTime': _at('06:00'), 'timeMode': 'departAt', 'modes': modes, 'operators': operators}, False)
        with mock.patch.object(routes, '_snap', Snapshot(self.ROUTES, 0)):
            filters = journeys.otp_variables(req)['preferences']['transit'].get('filters')
        return filters[0]['include'][0]['agencies'] if filters else []

    def test_rail_only_takes_every_operators_train(self):
        self.assertEqual(self._agencies(['rail'], []), ['IJPP:1161', 'IJPP:INTL-HZPP', 'IJPP:INTL-OBB'])

    def test_choosing_sz_keeps_its_trains_abroad(self):
        self.assertEqual(self._agencies(['rail'], ['IJPP:1161']), ['IJPP:1161', 'IJPP:INTL-HZPP', 'IJPP:INTL-OBB'])
        self.assertEqual(self._agencies(['rail', 'bus'], ['IJPP:1161']), ['IJPP:1161', 'IJPP:INTL-HZPP', 'IJPP:INTL-OBB'])

    def test_another_choice_is_left_as_it_is(self):
        self.assertEqual(self._agencies(['rail', 'bus'], ['LPP:1']), ['LPP:1'])
        self.assertEqual(self._agencies(['rail', 'bus'], []), [])
