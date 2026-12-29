"""L4: vehicles on another line's trip that go on as a trip of the line open on screen (turnaround.py).
KG4 R1: the vehicle coming to run one trip of it (`coming_for`)."""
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
            'prev_route_id': 'IJPP:r', 'prev_start': START_1, 'prev_end': 10 * 3600 + 20 * 60, 'absorb': 120, 'pattern': 'P2', 'prev_pattern': 'P1', 'across': False, **overrides}


def bus(**overrides):
    return {'id': 'IJPP:v1', 'name': '12', 'mode': 'bus', 'routeId': 'IJPP:r', 'tripId': 'IJPP:t1', 'delaySeconds': 300, 'latitude': 46.0, 'longitude': 14.5,
            'operatorId': 'IJPP:1', 'routeName': '1', 'destination': 'B', 'nextStop': None, 'updatedAt': '2026-12-07T09:54:00Z', **overrides}


class BusTurnaroundTests(TestCase):
    def setUp(self):
        seen = datetime.fromtimestamp(NOW - 30, timezone.utc)
        VehicleTrip.objects.create(service_date=DAY, trip_id='IJPP:t1', vehicle_id='IJPP:v1', route_id='IJPP:r', start=START_1, end=10 * 3600 + 20 * 60,
                                   first_seen=seen, last_seen=seen)

    def found(self, row, live=None, patterns=None):
        line = {'patterns': [{'departures': [{'tripId': 'IJPP:t2', 'departure': '2026-12-07T10:22:00+01:00'}]}]}
        with mock.patch.object(predictions, 'learned_table', return_value={('IJPP:r2', day_kind(DAY)): {START_2: row}}),                 mock.patch('prestop_api.trips.load_line', return_value=line),                 mock.patch.object(predictions, 'trip_patterns', return_value=patterns or {'IJPP:t2': 'P2', 'IJPP:t1': 'P1'}):
            return turnaround.buses_into('IJPP:r2', '2', DAY, NOW, live or {'IJPP:v1': bus()})

    def test_a_bus_on_the_previous_trip_is_listed_with_the_delay_it_would_carry(self):
        [v] = self.found(stay())
        self.assertEqual(v['id'], 'IJPP:v1')
        self.assertEqual(v['continuesInto'], {'routeId': 'IJPP:r2', 'name': '2', 'departure': '2026-12-07T09:22:00Z', 'certainty': 'probably', 'delaySeconds': 180})
        self.assertNotIn('continuesInto', bus())  # a copy: the cached row is untouched

    def test_a_bus_that_is_not_on_that_trip_now_is_left_out(self):
        self.assertEqual(self.found(stay(), {'IJPP:v1': bus(tripId='IJPP:t0')}), [])

    def test_a_stay_the_boards_would_refuse_on_a_changed_stop_pattern_is_left_out_unless_it_holds_across_patterns(self):
        changed = {'IJPP:t2': 'P9', 'IJPP:t1': 'P1'}
        self.assertEqual(self.found(stay(), patterns=changed), [])
        self.assertEqual(self.found(stay(across=True), patterns=changed)[0]['continuesInto']['certainty'], 'probably')
        self.assertEqual(self.found(stay(), patterns={'IJPP:t2': None, 'IJPP:t1': 'P1'}), [])  # not known (yet): not shown

    def test_the_list_through_vehicles_into_sorts_by_departure_and_asks_buses_for_a_bus_line(self):
        turnaround._memo.clear()
        route = {'mode': 'BUS', 'shortName': '2'}
        with mock.patch('prestop_api.sources.routes') as routes, mock.patch.object(turnaround, '_live', return_value={}),                 mock.patch.object(turnaround, 'buses_into', return_value=[bus(continuesInto={'departure': 'b'}), bus(id='IJPP:v2', continuesInto={'departure': 'a'})]) as buses,                 mock.patch.object(turnaround, 'trains_into') as trains:
            routes.get.return_value.value = {'IJPP:r2': route}
            out = turnaround.vehicles_into('IJPP:r2', NOW)
        self.assertEqual([v['id'] for v in out], ['IJPP:v2', 'IJPP:v1'])
        self.assertTrue(buses.called and not trains.called)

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


class ComingBusTests(TestCase):
    """R1: the trip `IJPP:t3` of line r2 at 10:22 continues r's 09:40 (`IJPP:t2`), which itself continues q's 09:00."""
    START_0 = 9 * 3600

    def setUp(self):
        turnaround._memo.clear()
        self.addCleanup(turnaround._memo.clear)
        self.twins, self.asked_twins = [], []

    def run_of(self, trip, route, start, vehicle='IJPP:v1', ago=30):
        seen = datetime.fromtimestamp(NOW - ago, timezone.utc)
        VehicleTrip.objects.create(service_date=DAY, trip_id=trip, vehicle_id=vehicle, route_id=route, start=start, end=start + 2400,
                                   first_seen=seen, last_seen=seen)

    def line(self, route_id, day):
        at = lambda trip, start: {'tripId': trip, 'departure': datetime.fromtimestamp(MIDNIGHT + start, timezone.utc).isoformat()}
        lines = {'IJPP:r2': [at('IJPP:t3', START_2), *self.asked_twins], 'IJPP:r': [at('IJPP:t2', START_1), *self.twins], 'IJPP:q': [at('IJPP:t1', self.START_0)]}
        return {'patterns': [{'departures': lines.get(route_id, [])}]}

    def coming(self, live, rows=None, twins=(), patterns=None, now=NOW, trip='IJPP:t3', asked_twins=()):
        self.twins, self.asked_twins = list(twins), list(asked_twins)
        rows = rows or [stay(level='sure', certainty='sure'),
                        stay(route_id='IJPP:r', start=START_1, prev_route_id='IJPP:q', prev_start=self.START_0, prev_end=START_1 - 600,
                             absorb=60, pattern='P1', prev_pattern='P0', level='sure', certainty='sure')]
        table = {(r['route_id'], r['kind']): {r['start']: r} for r in rows}
        route = {'mode': 'BUS', 'shortName': '2'}
        with mock.patch.object(predictions, 'learned_table', return_value=table), mock.patch('prestop_api.trips.load_line', side_effect=self.line), \
                mock.patch.object(predictions, 'trip_patterns', return_value=patterns or {'IJPP:t3': 'P2', 'IJPP:t2': 'P1', 'IJPP:t1': 'P0'}), \
                mock.patch.object(predictions, '_service_day', return_value=DAY), mock.patch.object(turnaround, '_day_start', return_value=MIDNIGHT), \
                mock.patch('prestop_api.sources.routes') as routes, mock.patch.object(turnaround, '_live', return_value=live), \
                mock.patch.object(turnaround.mapping, 'fits_contract', return_value=True):
            routes.get.return_value.value = {'IJPP:r2': route}
            turnaround._memo.clear()
            return turnaround.coming_for('IJPP:r2', trip, now)

    def on_previous(self, **overrides):
        return {'IJPP:v1': bus(tripId='IJPP:t2', **overrides)}

    def test_the_bus_on_the_previous_trip_is_the_one_coming_from_another_line(self):
        self.run_of('IJPP:t2', 'IJPP:r', START_1)
        [v] = self.coming(self.on_previous())
        self.assertEqual((v['id'], v['routeId'], v['tripId']), ('IJPP:v1', 'IJPP:r', 'IJPP:t2'))  # still itself
        self.assertEqual(v['continuesInto'], {'routeId': 'IJPP:r2', 'name': '2', 'departure': '2026-12-07T09:22:00Z', 'certainty': 'sure',
                                              'delaySeconds': 180, 'tripId': 'IJPP:t3'})

    def test_the_same_line_the_other_direction_counts(self):
        self.run_of('IJPP:t2', 'IJPP:r2', START_1)
        rows = [stay(level='sure', certainty='sure', prev_route_id='IJPP:r2')]
        self.twins = []
        line = self.line
        self.line = lambda route, day: {'patterns': [{'departures': line('IJPP:r2', day)['patterns'][0]['departures'] + line('IJPP:r', day)['patterns'][0]['departures']}]}
        [v] = self.coming(self.on_previous(routeId='IJPP:r2'), rows=rows)
        self.assertEqual(v['routeId'], 'IJPP:r2')

    def test_a_probable_stay_is_probably(self):
        self.run_of('IJPP:t2', 'IJPP:r', START_1)
        [v] = self.coming(self.on_previous(), rows=[stay()])
        self.assertEqual(v['continuesInto']['certainty'], 'probably')

    def test_followed_back_two_trips_while_every_link_is_sure_each_layover_taking_up_its_share(self):
        self.run_of('IJPP:t1', 'IJPP:q', self.START_0)
        [v] = self.coming({'IJPP:v1': bus(tripId='IJPP:t1', routeId='IJPP:q', delaySeconds=300)})
        self.assertEqual((v['tripId'], v['continuesInto']['certainty'], v['continuesInto']['delaySeconds']), ('IJPP:t1', 'sure', 120))  # 300 - 60 - 120

    def test_a_probable_link_is_not_followed_past(self):
        self.run_of('IJPP:t1', 'IJPP:q', self.START_0)
        live = {'IJPP:v1': bus(tripId='IJPP:t1', routeId='IJPP:q')}
        deeper = stay(route_id='IJPP:r', start=START_1, prev_route_id='IJPP:q', prev_start=self.START_0, pattern='P1', prev_pattern='P0', level='sure', certainty='sure')
        self.assertEqual(self.coming(live, rows=[stay(), deeper]), [])
        self.assertEqual(self.coming(live, rows=[stay(level='sure', certainty='sure'), {**deeper, 'level': 'likely', 'certainty': 'probably'}]), [])

    def test_none_known(self):
        self.run_of('IJPP:t2', 'IJPP:r', START_1)
        self.assertEqual(self.coming(self.on_previous(), rows=[stay(origin='depot')]), [])
        self.assertEqual(self.coming(self.on_previous(), rows=[stay(certainty='')]), [])  # an uncalibrated likely
        self.assertEqual(self.coming(self.on_previous(), trip='IJPP:other'), [])  # not today's trip
        self.assertEqual(self.coming(self.on_previous(), patterns={'IJPP:t3': 'P9', 'IJPP:t2': 'P1'}), [])  # other stops than learned

    def test_a_bus_that_has_moved_elsewhere_or_is_not_heard_of_is_not_named(self):
        self.run_of('IJPP:t2', 'IJPP:r', START_1)
        self.assertEqual(self.coming({'IJPP:v1': bus(tripId='IJPP:t9')}), [])
        self.assertEqual(self.coming({}), [])
        VehicleTrip.objects.update(last_seen=datetime.fromtimestamp(NOW - 3600, timezone.utc))
        self.assertEqual(self.coming(self.on_previous()), [])

    def also_at(self, trip, start):
        return {'tripId': trip, 'departure': datetime.fromtimestamp(MIDNIGHT + start, timezone.utc).isoformat()}

    def test_two_buses_of_one_pattern_at_one_time_name_neither(self):
        self.run_of('IJPP:t2', 'IJPP:r', START_1)
        known = {'IJPP:t3': 'P2', 'IJPP:t3b': 'P2', 'IJPP:t2': 'P1', 'IJPP:t2b': 'P1'}
        self.assertEqual(self.coming(self.on_previous(), twins=[self.also_at('IJPP:t2b', START_1)], patterns=known), [])  # before
        self.assertEqual(self.coming(self.on_previous(), asked_twins=[self.also_at('IJPP:t3b', START_2)], patterns=known), [])  # asked
        unknown = {'IJPP:t3': 'P2', 'IJPP:t2': 'P1'}
        self.assertEqual(self.coming(self.on_previous(), twins=[self.also_at('IJPP:t2b', START_1)], patterns=unknown), [])

    def test_a_line_leaving_both_ends_at_once_names_the_learned_directions_bus(self):
        self.run_of('IJPP:t2', 'IJPP:r', START_1)
        self.run_of('IJPP:t2b', 'IJPP:r', START_1, vehicle='IJPP:v7', ago=1)  # the other end, heard of later
        known = {'IJPP:t3': 'P2', 'IJPP:t3b': 'P8', 'IJPP:t2': 'P1', 'IJPP:t2b': 'P7'}
        live = {**self.on_previous(), 'IJPP:v7': bus(id='IJPP:v7', tripId='IJPP:t2b')}
        twins = dict(twins=[self.also_at('IJPP:t2b', START_1)], asked_twins=[self.also_at('IJPP:t3b', START_2)], patterns=known)
        [v] = self.coming(live, **twins)
        self.assertEqual(v['id'], 'IJPP:v1')
        self.assertEqual(self.coming(live, trip='IJPP:t3b', **twins), [])  # the other end's departure: nothing learned

    def test_a_trip_a_vehicle_already_runs_or_named_early_shows_only_as_that_vehicle(self):
        self.run_of('IJPP:t2', 'IJPP:r', START_1)
        self.assertEqual(self.coming({**self.on_previous(), 'IJPP:v2': bus(id='IJPP:v2', tripId='IJPP:t3', routeId='IJPP:r2')}), [])

    def test_only_from_three_hours_before_to_an_hour_after_its_time(self):
        self.run_of('IJPP:t2', 'IJPP:r', START_1)
        for offset, expected in ((-3 * 3600 - 60, 0), (-3 * 3600 + 60, 1), (3540, 1), (3660, 0)):
            now = MIDNIGHT + START_2 + offset
            VehicleTrip.objects.update(last_seen=datetime.fromtimestamp(now - 30, timezone.utc))
            self.assertEqual(len(self.coming(self.on_previous(), now=now)), expected, offset)

    def test_the_vehicles_endpoint_answers_only_the_coming_one(self):
        with mock.patch.object(turnaround, 'coming_for', return_value=[]) as asked, mock.patch('prestop_api.sources.vehicles') as vehicles, \
                mock.patch('prestop_api.sources.positions') as positions:
            vehicles.get.return_value.value = [bus(routeId='IJPP:r2')]
            positions.get.return_value.failed = False
            with mock.patch('prestop_api.views.snapshot_status', return_value='live'):
                got = self.client.get('/api/v1/vehicles', {'routeId': 'IJPP:r2', 'incoming': 'IJPP:t3'})
        self.assertEqual(got.json()['data'], [])
        asked.assert_called_once_with('IJPP:r2', 'IJPP:t3')
