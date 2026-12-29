"""A change the arriving ride's usual delay is likely to break is marked risky (U2): marked only, never missed, moved
or hidden."""
from unittest import mock

from django.test import SimpleTestCase, override_settings

from prestop_api import journeys, predictions
from prestop_api.tests.test_insane import plan, request, ride

NOON = 1791532800  # 2026-10-09 12:00, after every ride here


def change(trip='IJPP:t2', start='10:25:00', end='10:50:00', first_end='10:20:00', first_estimate=None, second_estimate=None):
    """One journey: a train from 09:40 at its first stop, arriving 10:20 at b, and the one boarded there."""
    first = ride('10:00:00', first_end, 'IJPP:t1')
    first['trip']['departureStoptime'] = {'scheduledDeparture': 9 * 3600 + 40 * 60}
    second = ride(start, end, trip, frm='IJPP:b', to='IJPP:c')
    for raw, key, value in ((first, 'end', first_estimate), (second, 'start', second_estimate)):
        if value:
            raw[key]['estimated'] = {'time': f'2026-10-09T{value}+02:00'}
    return [first, second]


@override_settings(PRESTOP_PREDICTIONS=True)
class RiskyChangeTests(SimpleTestCase):
    def build(self, *nodes, usual=None, req=None, learned=None, carried=None):
        nodes = nodes or (change(),)
        usual = {'09:40': 360.0} if usual is None else usual
        with mock.patch.object(predictions, 'usual', return_value=usual), \
                mock.patch.object(predictions, 'departure', side_effect=lambda r, start, d: learned if start == 9 * 3600 + 40 * 60 else None), \
                mock.patch.object(predictions, 'previous_trip', side_effect=lambda r, start, d: (carried or {}).get(start)), \
                mock.patch('prestop_api.predictions.time.time', return_value=NOON):
            return journeys.build_journeys(plan(*nodes), req or request(insane=False, slack=60), [])

    def test_a_usual_delay_longer_than_the_time_there_is_marks_the_change_and_nothing_else(self):
        for insane in (False, True):
            [j] = self.build(req=request(insane=insane, slack=60))
            [t] = j['transfers']
            self.assertEqual((t['status'], t['availableSeconds'], t['risk']), ('safe', 300, {'usualDelaySeconds': 360}), insane)
            self.assertEqual(j['legs'][0]['predictedDelaySeconds'], 360)

    def test_no_mark_where_the_same_vehicle_probably_goes_on(self):
        # A late bus delays its own next departure: "usually the same bus" and "risky" cannot both be said.
        with mock.patch.object(predictions, 'stay_info', return_value=('likely', '')):
            [j] = self.build(req=request(insane=False, slack=60))
        self.assertEqual(j['legs'][1]['stayLevel'], 'likely')
        self.assertEqual((j['transfers'][0]['status'], 'risk' in j['transfers'][0]), ('safe', False))

    def test_no_mark_while_the_time_still_holds_the_walk_or_the_delay_is_under_a_minute(self):
        self.assertNotIn('risk', self.build(usual={'09:40': 300.0})[0]['transfers'][0])  # exactly enough
        [j] = self.build(change(start='10:20:30'), usual={'09:40': 45.0}, req=request(insane=False, slack=0))
        self.assertNotIn('risk', j['transfers'][0])

    def test_a_depot_start_delay_learned_from_three_trips_marks_nothing_and_five_trips_do(self):
        depot = {'origin': 'depot', 'depot_delay': 600, 'level': None}
        [j] = self.build(usual={}, learned=depot)
        self.assertEqual((j['legs'][0]['predictedDelaySeconds'], j['legs'][0]['predictionBasis']), (600, 'history'))
        self.assertNotIn('risk', j['transfers'][0])
        [j] = self.build(learned=depot)
        # The ride then says the number the change is marked with.
        self.assertEqual((j['transfers'][0]['risk']['usualDelaySeconds'], j['legs'][0]['predictedDelaySeconds']), (360, 360))

    def test_a_live_or_carried_delay_keeps_its_status_and_gets_no_mark(self):
        [live] = self.build(change(first_estimate='10:26:00'))
        self.assertEqual((live['transfers'][0]['status'], 'risk' in live['transfers'][0]), ('missed', False))
        [on_time] = self.build(change(first_estimate='10:20:00'))
        self.assertNotIn('risk', on_time['transfers'][0])
        with mock.patch('prestop_api.predictions.time.time', return_value=NOON - 7200):
            [carried] = self.build(req=request(slack=0), carried={9 * 3600 + 40 * 60: {'delaySeconds': 600, 'slack': 0}})
        self.assertNotIn('risk', carried['transfers'][0])

    def test_a_next_ride_running_late_now_gives_the_time_back(self):
        nodes = change()
        nodes[1]['trip']['departureStoptime'] = {'scheduledDeparture': 10 * 3600 + 25 * 60}
        for req in (request(insane=False, slack=60), request(slack=0)):
            with mock.patch.object(predictions, 'predict_leg', side_effect=lambda leg, raw, now=None:
                                   (360, 'history') if leg['tripId'] == 'IJPP:t1' else (240, 'previous-trip')):
                [j] = self.build(nodes, req=req)
            self.assertNotIn('risk', j['transfers'][0])

    def test_a_cancelled_ride_is_unknown_not_risky(self):
        nodes = change()
        nodes[1]['realtimeState'] = 'CANCELED'
        [j] = self.build(nodes)
        self.assertEqual((j['transfers'][0]['status'], 'risk' in j['transfers'][0]), ('unknown', False))

    def test_the_next_connection_is_the_first_one_still_caught_after_the_delay(self):
        soon = change(trip='IJPP:t3', start='10:26:00', end='10:51:00')     # 6 min late is 10:26: caught, just
        later = change(trip='IJPP:t4', start='10:40:00', end='11:05:00')
        early = change(trip='IJPP:t5', start='10:23:00', end='10:48:00')    # gone before the rider is there
        out = self.build(change(), early, later, soon)
        risks = [j['transfers'][0].get('risk') for j in out]
        self.assertEqual(risks[0]['next'], {'routeName': out[3]['legs'][1]['routeName'], 'departure': out[3]['legs'][1]['effectiveDeparture']})
        self.assertIsNone(risks[2])  # 20 min to change: nothing to warn about
        # The order is the one the search gave, and every journey is there.
        self.assertEqual([j['legs'][1]['tripId'] for j in out], ['IJPP:t2', 'IJPP:t5', 'IJPP:t4', 'IJPP:t3'])

    def test_no_next_connection_is_named_when_the_answer_holds_none(self):
        [j] = self.build()
        self.assertNotIn('next', j['transfers'][0]['risk'])

    def test_a_change_sz_holds_is_never_risky(self):
        first, second = change()
        with mock.patch.object(journeys, 'held_at_cuts', side_effect=lambda legs, meta: [{**m, 'held': True} for m in meta]):
            [j] = self.build([first, second])
        self.assertEqual((j['transfers'][0]['held'], 'risk' in j['transfers'][0]), (True, False))
