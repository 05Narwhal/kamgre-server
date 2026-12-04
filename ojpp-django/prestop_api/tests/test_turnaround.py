"""L4: vehicles on another line's trip that go on as a trip of the line open on screen (turnaround.py)."""
from datetime import date, datetime, timezone
from unittest import mock

from django.test import TestCase

from prestop_api import predictions, turnaround
from prestop_statistics.aggregation import day_kind
from prestop_statistics.models import VehicleTrip

DAY = date(2026, 12, 7)
MIDNIGHT = datetime(2026, 12, 7, 0, 0, tzinfo=predictions.LOCAL).timestamp()
START_1, START_2 = 9 * 3600 + 40 * 60, 10 * 3600 + 22 * 60
NOW = MIDNIGHT + 9 * 3600 + 55 * 60


def stay(**overrides):
    return {'route_id': 'IJPP:r2', 'kind': day_kind(DAY), 'start': START_2, 'origin': 'continues', 'level': 'likely', 'certainty': 'probably',
            'prev_route_id': 'IJPP:r', 'prev_start': START_1, 'prev_end': 10 * 3600 + 20 * 60, 'absorb': 120, **overrides}


def bus(**overrides):
    return {'id': 'IJPP:v1', 'name': '12', 'mode': 'bus', 'routeId': 'IJPP:r', 'tripId': 'IJPP:t1', 'delaySeconds': 300, 'latitude': 46.0, 'longitude': 14.5,
            'operatorId': 'IJPP:1', 'routeName': '1', 'destination': 'B', 'nextStop': None, 'updatedAt': '2026-12-07T09:54:00Z', **overrides}


class BusTurnaroundTests(TestCase):
    def setUp(self):
        seen = datetime.fromtimestamp(NOW - 30, timezone.utc)
        VehicleTrip.objects.create(service_date=DAY, trip_id='IJPP:t1', vehicle_id='IJPP:v1', route_id='IJPP:r', start=START_1, end=10 * 3600 + 20 * 60,
                                   first_seen=seen, last_seen=seen)

    def found(self, row, live=None):
        with mock.patch.object(predictions, 'learned_table', return_value={('IJPP:r2', day_kind(DAY)): {START_2: row}}):
            return turnaround.buses_into('IJPP:r2', '2', DAY, NOW, live or {'IJPP:v1': bus()})

    def test_a_bus_on_the_previous_trip_is_listed_with_the_delay_it_would_carry(self):
        [v] = self.found(stay())
        self.assertEqual(v['id'], 'IJPP:v1')
        self.assertEqual(v['continuesInto'], {'routeId': 'IJPP:r2', 'name': '2', 'departure': '2026-12-07T09:22:00Z', 'certainty': 'probably', 'delaySeconds': 180})
        self.assertNotIn('continuesInto', bus())  # a copy: the cached row is untouched

    def test_a_bus_that_is_not_on_that_trip_now_is_left_out(self):
        self.assertEqual(self.found(stay(), {'IJPP:v1': bus(tripId='IJPP:t0')}), [])

    def test_an_uncalibrated_likely_stay_is_left_out_and_a_sure_one_kept(self):
        self.assertEqual(self.found(stay(certainty='')), [])
        self.assertEqual(self.found(stay(level='sure', certainty='sure'))[0]['continuesInto']['certainty'], 'sure')


class TrainTurnaroundTests(TestCase):
    def test_the_train_whose_set_goes_on_is_listed_when_the_stay_holds(self):
        found = {'kind': 'continues', 'level': 'sure', 'certainty': 'sure', 'from_number': '2606', 'to_number': '2607', 'departure': 11 * 3600}
        train = bus(id='IJPP:LPV 2606', mode='rail', trainNumber='2606', routeId='IJPP:a', delaySeconds=600)
        with mock.patch('prestop_statistics.train_stays.comes_from', return_value=found), mock.patch('prestop_statistics.train_stays.holds', return_value=True), \
                mock.patch('prestop_statistics.train_stays._runs', return_value={'2607': {'trip': 'SZ:t'}}), \
                mock.patch('prestop_api.trainlive.carried_for_trip', return_value={'delay': 420}):
            [v] = turnaround.trains_into('IJPP:b', 'LPV 2607', DAY, {train['id']: train})
            self.assertEqual(v['continuesInto']['delaySeconds'], 420)
        with mock.patch('prestop_statistics.train_stays.comes_from', return_value={**found, 'level': 'likely', 'certainty': ''}):
            self.assertEqual(turnaround.trains_into('IJPP:b', 'LPV 2607', DAY, {train['id']: train}), [])
