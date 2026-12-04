"""L5: estimated delays of vehicles whose feed gives none (delay_estimate.py)."""
from datetime import date
from unittest import mock

from django.test import SimpleTestCase, override_settings

from prestop_api import delay_estimate as est
from prestop_api import geometry

DAY = date(2026, 12, 7)
MIDNIGHT = 1796598000  # 2026-12-07 00:00 Europe/Ljubljana
COORDS = [[14.0, 46.0], [14.01, 46.0], [14.02, 46.0]]
CUM = geometry.cumulative(COORDS)
T0 = MIDNIGHT + 10 * 3600  # leaves A at 10:00, B 10:10 (waits a minute), C 10:20


def make_plan(**over):
    stops = [{'id': 'X:a', 'd': 0.0, 'arr': T0, 'dep': T0},
             {'id': 'X:b', 'd': CUM[1], 'arr': T0 + 600, 'dep': T0 + 660},
             {'id': 'X:c', 'd': CUM[2], 'arr': T0 + 1200, 'dep': T0 + 1200}]
    return {'coords': COORDS, 'cum': CUM, 'stops': stops, 'routeId': 'X:r', 'start': 10 * 3600, 'day': DAY, 'complete': True, **over}


def lon_at(distance):
    return 14.0 + distance / (geometry._kx(46.0))


def bus(**over):
    return {'id': 'X:bus1', 'tripId': 'X:t1', 'routeId': 'X:r', 'mode': 'bus', 'quality': 'observed', 'delaySeconds': None,
            'nextStopId': 'X:b', 'latitude': 46.0, 'longitude': lon_at(CUM[1] / 2), 'updatedAt': '2026-12-07T09:03:00Z', **over}  # 10:03 local


class GpsDelay(SimpleTestCase):
    def test_halfway_between_stops_compares_the_timetable_at_that_point(self):
        # the timetable is at the half way point at 10:05; the report is from 10:08 -> 3 min late
        self.assertEqual(est.gps_delay(make_plan(), 'X:b', 46.0, lon_at(CUM[1] / 2), T0 + 8 * 60), 180)

    def test_early_is_negative(self):
        self.assertEqual(est.gps_delay(make_plan(), 'X:b', 46.0, lon_at(CUM[1] / 2), T0 + 4 * 60), -60)

    def test_standing_at_a_stop_is_late_only_beyond_its_departure(self):
        plan = make_plan()
        self.assertEqual(est.gps_delay(plan, 'X:b', 46.0, lon_at(CUM[1]), T0 + 630), 0)    # inside [arrival, departure]
        self.assertEqual(est.gps_delay(plan, 'X:b', 46.0, lon_at(CUM[1]), T0 + 780), 120)  # 2 min after it should have left

    def test_waiting_at_the_first_stop_before_leaving_says_nothing(self):
        self.assertIsNone(est.gps_delay(make_plan(), 'X:b', 46.0, lon_at(5), T0 - 120))

    def test_off_the_shape_is_a_detour_not_a_delay(self):
        self.assertIsNone(est.gps_delay(make_plan(), 'X:b', 46.002, lon_at(CUM[1] / 2), T0 + 300))  # ~220 m north

    def test_a_stop_not_on_the_trip_or_an_unbelievable_gap_gives_nothing(self):
        plan = make_plan()
        self.assertIsNone(est.gps_delay(plan, 'X:zzz', 46.0, lon_at(CUM[1] / 2), T0 + 300))
        self.assertIsNone(est.gps_delay(plan, 'X:b', 46.0, lon_at(CUM[1] / 2), T0 + 5 * 3600))


@override_settings(PRESTOP_PREDICTIONS=True)
class Estimates(SimpleTestCase):
    def setUp(self):
        est._plans.clear(), est._last.clear(), est._asked.clear()
        self.plan = make_plan()
        est._plans['X:t1'] = (est.time.time() + 600, self.plan)
        self.now = T0 + 480
        patcher = mock.patch('prestop_api.predictions.departure', return_value=None)  # no learned stays unless a test says so
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_apply(self, *vehicles):
        with mock.patch.object(est, '_pool'):
            est.apply(list(vehicles), self.now)
        return vehicles

    def test_a_vehicle_with_a_feed_delay_is_live_and_untouched(self):
        [v] = self.run_apply(bus(delaySeconds=90))
        self.assertEqual((v['delayStatus'], v['delaySeconds']), ('live', 90))
        self.assertNotIn('estimatedDelaySeconds', v)

    def test_gps_estimate_goes_in_its_own_fields_never_delay_seconds(self):
        [v] = self.run_apply(bus(updatedAt='2026-12-07T09:08:00Z'))  # 10:08 local, half way: 3 min late
        self.assertEqual((v['delayStatus'], v['estimatedDelaySeconds'], v['delayEstimate']), ('estimated', 180, 'gps'))
        self.assertIsNone(v['delaySeconds'])

    def test_a_timetable_placed_vehicle_never_gets_a_gps_estimate(self):
        # its position is the timetable's: comparing it with the timetable would always say on time
        [v] = self.run_apply(bus(quality='scheduled'))
        self.assertEqual((v['delayStatus'], v['delayWhy']), ('none', 'timetable'))

    def test_own_last_reading_is_carried_on_the_same_trip_only(self):
        est._last['X:bus1'] = ('X:t1', 240, self.now - 60)
        [v] = self.run_apply(bus(nextStopId=None))
        self.assertEqual((v['estimatedDelaySeconds'], v['delayEstimate']), (240, 'carried'))
        est._last['X:bus1'] = ('X:other', 240, self.now - 60)
        [v] = self.run_apply(bus(nextStopId=None))
        self.assertEqual(v['delayStatus'], 'none')
        est._last['X:bus1'] = ('X:t1', 240, self.now - est.LAST_KEEP - 1)
        [v] = self.run_apply(bus(nextStopId=None))
        self.assertEqual(v['delayStatus'], 'none')

    def test_a_vehicle_that_had_a_live_delay_is_remembered(self):
        self.run_apply(bus(delaySeconds=150))
        [v] = self.run_apply(bus(nextStopId=None))
        self.assertEqual((v['estimatedDelaySeconds'], v['delayEstimate']), (150, 'carried'))

    def test_previous_trip_delay_less_the_layover_on_a_first_leg(self):
        learned = {'origin': 'continues', 'certainty': 'probably'}
        prev = {'delaySeconds': 420, 'slack': 120}
        with mock.patch('prestop_api.predictions.departure', return_value=learned), mock.patch('prestop_api.predictions._background', return_value=prev):
            [v] = self.run_apply(bus(nextStopId='X:b', quality='observed', latitude=46.5))  # off the shape: no gps
        self.assertEqual((v['estimatedDelaySeconds'], v['delayEstimate']), (300, 'previous-trip'))

    def test_an_uncalibrated_stay_or_a_later_leg_gives_no_previous_trip_estimate(self):
        prev = {'delaySeconds': 420, 'slack': 120}
        with mock.patch('prestop_api.predictions.departure', return_value={'origin': 'continues', 'certainty': ''}), \
                mock.patch('prestop_api.predictions._background', return_value=prev):
            [v] = self.run_apply(bus(latitude=46.5))
        self.assertEqual(v['delayStatus'], 'none')
        with mock.patch('prestop_api.predictions.departure', return_value={'origin': 'continues', 'certainty': 'sure'}), \
                mock.patch('prestop_api.predictions._background', return_value=prev):
            [v] = self.run_apply(bus(nextStopId='X:c', latitude=46.5))
        self.assertEqual(v['delayStatus'], 'none')

    def test_no_data_at_all_says_why(self):
        [v] = self.run_apply(bus(tripId=None, nextStopId=None))
        self.assertEqual((v['delayStatus'], v['delayWhy']), ('none', 'no-feed-delay'))

    def test_a_trips_missing_plan_is_asked_for_once_in_the_background(self):
        est._plans.clear()
        with mock.patch.object(est, '_pool') as pool:
            est.apply([bus()], self.now)
            est.apply([bus()], self.now)
        pool.submit.assert_called_once_with(est._fill, ['X:t1'])

    def test_a_carried_or_forecast_train_delay_stays_live_and_is_not_remembered_as_its_own(self):
        [v] = self.run_apply({**bus(delaySeconds=300), 'mode': 'rail', 'delayKind': 'predicted'})
        self.assertEqual(v['delayStatus'], 'live')
        self.assertIsNone(est.carried_delay('X:bus1', 'X:t1', self.now))


class PlanOfATrip(SimpleTestCase):
    def test_built_from_a_loaded_trip_by_stop_position(self):
        static = {'geometry': COORDS, 'routeId': 'X:r', 'complete': True,
                  'stops': [{'stopId': 'X:a', 'position': 1, 'distance': 0.0}, {'stopId': 'X:c', 'position': 3, 'distance': CUM[2]}]}
        times = [{'stopPosition': p, 'serviceDay': MIDNIGHT, 'scheduledArrival': a, 'scheduledDeparture': d}
                 for p, a, d in ((1, 36000, 36000), (2, 36600, 36660), (3, 37200, 37200))]
        plan = est.plan_of({'static': static, 'times': times, 'serviceDate': DAY})
        self.assertEqual([(s['id'], s['arr']) for s in plan['stops']], [('X:a', MIDNIGHT + 36000), ('X:c', MIDNIGHT + 37200)])
        self.assertEqual((plan['start'], plan['day']), (36000, DAY))
