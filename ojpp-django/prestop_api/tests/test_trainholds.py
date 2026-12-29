"""Two trains are never drawn through each other on a single track (trainholds.py, KG4 T3): the map's vehicles of a
small line, sampled as the app asks for them, and what boards, the trip view and the planner say of a proven wait."""
from unittest import mock

from django.test import SimpleTestCase

from prestop_api import journeys, mapping, predictions, raillayout, scheduled, trainholds, trainlive
from prestop_api import trains as train_pages
from prestop_api.tests.test_insane import plan as otp_plan, request, ride
from prestop_api.tests.test_train_live import SZ, T0, board_row, plan_of, shape_for, update

# A - b - C - D, single track, 5 km each; b is a halt where nothing can pass.
LINE = raillayout.Layout({
    'points': [{'id': n, 'name': n, 'stops': [f'IJPP:{n}'], 'passing': n != 'b'} for n in ('A', 'b', 'C', 'D')],
    'stretches': [{'id': f'{a}-{b}', 'a': a, 'b': b, 'km': 5.0, 'tracks': 1} for a, b in (('A', 'b'), ('b', 'C'), ('C', 'D'))]})
KM = {'A': 0, 'b': 5, 'C': 10, 'D': 15}


def lat(point: str) -> float:
    return 46.0 + KM[point] * 0.009


def m(minutes: float) -> int:
    return round(minutes * 60)


def train(number, *calls):
    """A plan's run; calls: (point, arrival, departure) in minutes after T0."""
    arrivals, departures = [T0 + m(a) for _, a, _ in calls], [T0 + m(d) for _, _, d in calls]
    return {'id': f'IJPP:{number}', 'pattern': str(number), 'headsign': None, 'delays': [None] * len(calls),
            'route': {'gtfsId': f'IJPP:r-{number}', 'shortName': f'LP {number}', 'mode': 'RAIL', 'agency': SZ},
            'stops': [{'gtfsId': f'IJPP:{p}', 'name': p, 'lat': lat(p), 'lon': 14.3} for p, _, _ in calls],
            'arrivals': arrivals, 'departures': departures, 'scheduledArrivals': list(arrivals), 'scheduledDepartures': list(departures),
            'serviceDay': T0 - 36_000}


# X runs A - C (in at 10); Y waits for it at C and runs on to A.
X = train(1, ('A', 0, 0), ('C', 10, 10), ('D', 16, 16))
Y = train(2, ('D', 0, 0), ('C', 8, 11), ('A', 21, 21))
LATE = 8


def at_minute(minute, trains=(X, Y), updates=None, live=None, obstacles=None, remember=False, plan=None):
    """The map's trains at T0 + `minute`, by train number."""
    plan = plan or plan_of(list(trains))
    shapes = {t['pattern']: shape_for(t) for t in trains}
    with mock.patch.object(scheduled.timetable, 'get', return_value=mock.Mock(value=list(trains))), \
            mock.patch.object(scheduled.shapes, 'get', return_value=mock.Mock(value=shapes)), \
            mock.patch.object(scheduled, '_derive', return_value=plan), \
            mock.patch.object(raillayout, 'layout', return_value=LINE):
        shown = scheduled.vehicles(T0 + m(minute), live=live or {}, updates=updates or {}, obstacles=obstacles, remember=remember)
    return {v['tripId'].split(':')[1]: v for v in shown}


def km_of(v) -> float:
    return (v['latitude'] - 46.0) / 0.009


def late(minutes=LATE, t=X, at='A'):
    return update(t, at, m(minutes), stamp=T0)


class Clean(SimpleTestCase):
    def setUp(self):
        for memo in (scheduled._entered, scheduled._uses, trainlive._waits, trainlive._said):
            memo.clear()
        closed = mock.patch.object(trainlive, 'waits_open', return_value=False)
        closed.start()
        self.addCleanup(closed.stop)


class OnTheMap(Clean):
    def test_the_on_time_train_stands_until_the_late_one_is_in(self):
        v = at_minute(14, updates=late())
        self.assertAlmostEqual(km_of(v['2']), 10, places=2)  # at C, three minutes after it was due to leave
        self.assertTrue(v['2']['stopped'])
        held = v['2']['heldFor']
        self.assertEqual((held['train'], held['station'], held['until']), ('LP 1', 'C', mapping.iso(T0 + m(18))))
        self.assertAlmostEqual((held['latitude'] - 46.0) / 0.009, 10, places=2)
        self.assertNotIn('waitsFor', v['2'])   # the rule is not proven: no delay is said
        self.assertIsNone(v['2']['delaySeconds'])
        self.assertNotIn('heldFor', v['1'])

    def test_it_goes_on_from_there_without_a_jump(self):
        for remember in (False, True):  # as the server asks: what it drew before is kept
            scheduled._entered.clear()
            positions = [km_of(at_minute(t / 2, updates=late(), remember=remember)['2']) for t in range(16, 54)]
            self.assertEqual(positions, sorted(positions, reverse=True))  # towards A, never back
            self.assertLess(max(abs(a - b) for a, b in zip(positions, positions[1:])), 1.0, (remember, positions))
            self.assertAlmostEqual(km_of(at_minute(23, updates=late(), remember=remember)['2']), 5, places=1)  # 10 min of running from 18

    def test_never_two_trains_through_each_other(self):
        for delay in (2, 5, 8, 12, 20, 30):
            scheduled._entered.clear()
            for half in range(0, 100):
                v = at_minute(half / 2, updates=late(delay), remember=True)
                if '1' in v and '2' in v:
                    a, b = km_of(v['1']), km_of(v['2'])
                    both_between = any(lo + 0.01 < a < hi - 0.01 and lo + 0.01 < b < hi - 0.01 for lo, hi in ((0, 10), (10, 15)))
                    self.assertFalse(both_between, (delay, half / 2, a, b))

    def test_a_very_late_one_holds_nobody_the_other_can_clear_first(self):
        v = at_minute(16, updates=late(30))
        self.assertNotIn('heldFor', v['2'])
        self.assertLess(km_of(v['2']), 10)

    def test_a_late_report_after_it_has_left_never_puts_it_back(self):
        before = km_of(at_minute(13, remember=True)['2'])  # on time, both: Y has left C
        self.assertLess(before, 10)
        v = at_minute(14, updates=late(), remember=True)
        self.assertLess(km_of(v['2']), before)
        self.assertNotIn('heldFor', v['2'])

    def test_sz_naming_a_station_beyond_is_never_moved_back(self):
        report = {'delay': m(1), 'station': 'C', 'next': 'A', 'event': 'departure', 'at': T0 + m(12), 'kind': 'actual', 'coords': None}
        v = at_minute(14, updates=late(), live={'2': report})
        self.assertNotIn('heldFor', v['2'])
        self.assertLess(km_of(v['2']), 10)

    def test_a_report_at_the_passing_place_itself_keeps_it_there(self):
        v = at_minute(14, updates={**late(), **update(Y, 'C', m(1), stamp=T0 + m(12))})
        self.assertEqual(v['2']['heldFor']['train'], 'LP 1')
        self.assertAlmostEqual(km_of(v['2']), 10, places=2)

    def test_a_recorded_zero_is_no_proof_of_where_it_is(self):
        v = at_minute(14, updates={**late(), **update(Y, 'C', 0, stamp=T0 + m(12))})
        self.assertEqual(v['2']['heldFor']['train'], 'LP 1')

    def test_a_timetable_that_has_both_in_one_block_still_draws_one_waiting(self):
        wrong = train(3, ('D', 0, 0), ('C', 8, 8), ('A', 18, 18))  # in C - A from 8 while X is in it until 10
        for half in range(0, 60):
            v = at_minute(half / 2, trains=(X, wrong), remember=True)
            if '1' in v and '3' in v:
                a, b = km_of(v['1']), km_of(v['3'])
                self.assertFalse(0.01 < a < 9.99 and 0.01 < b < 9.99, (half / 2, a, b))
        scheduled._entered.clear()
        self.assertEqual(at_minute(9, trains=(X, wrong))['3']['heldFor']['train'], 'LP 1')

    def test_its_own_report_that_it_has_not_left_lets_it_be_held_again(self):
        at_minute(11.5, remember=True)  # drawn on time: Y is in C - A
        v = at_minute(12, updates={**late(), **late(1.5, Y, 'C')}, remember=True)  # both report: Y is still at C, X is late
        self.assertEqual(v['2']['heldFor']['train'], 'LP 1')

    def test_a_train_with_a_measured_position_is_told_no_waiting_point(self):
        report = {'delay': m(1), 'station': 'D', 'next': 'C', 'event': 'departure', 'at': T0 + m(2), 'kind': 'actual',
                  'coords': (lat('C') + 0.001, 14.3)}
        with mock.patch.object(trainlive, 'waits_open', return_value=True):
            v = at_minute(9, updates=late(), live={'2': report})
        self.assertEqual(v['2']['quality'], 'observed')
        self.assertNotIn('heldFor', v['2'])

    def test_a_train_placed_by_the_feed_is_never_moved_and_the_other_yields(self):
        # The feed has Y on the way to b while X's late timetable would have it in the block: X waits at A.
        v = at_minute(14, updates=late(12), obstacles={Y['id']: (lat('b') + 0.01, 14.3)})
        self.assertEqual(v['1']['heldFor']['train'], 'LP 2')
        self.assertLessEqual(km_of(v['1']), 0.01)

    def test_two_listings_of_one_train_do_not_wait_for_each_other(self):
        twin = {**Y, 'id': 'IJPP:22', 'pattern': '22'}
        twin['route'] = {**Y['route'], 'gtfsId': 'IJPP:r-22'}
        v = at_minute(9, trains=(Y, twin))
        self.assertEqual(list(v), ['2'])
        self.assertNotIn('heldFor', v['2'])

    def test_the_timetable_alone_holds_nobody(self):
        for half in range(0, 45):
            self.assertFalse([v for v in at_minute(half / 2).values() if 'heldFor' in v], half)

    def test_a_train_that_buses_replace_elsewhere_is_still_waited_for(self):
        # MV 246 on 29 Dec 2026: a bus ran another stretch of it, and the train was left out of the rule whole.
        plan = plan_of([X, Y])
        plan['sections'][X['id']] = [{'fromIndex': 1, 'toIndex': 2, 'start': X['departures'][1], 'end': X['arrivals'][2],
                                      'busTripId': 'IJPP:bus-1', 'busName': 'BUS 1'}]
        v = at_minute(14, updates=late(), plan=plan)
        self.assertEqual(v['2']['heldFor']['train'], 'LP 1')
        self.assertAlmostEqual(km_of(v['2']), 10, places=2)

    def test_a_stretch_buses_run_holds_nobody(self):
        plan = plan_of([X, Y])
        plan['sections'][X['id']] = [{'fromIndex': 0, 'toIndex': 1, 'start': X['departures'][0], 'end': X['arrivals'][1],
                                      'busTripId': 'IJPP:bus-1', 'busName': 'BUS 1'}]
        self.assertNotIn('heldFor', at_minute(14, updates=late(), plan=plan)['2'])

    def test_across_midnight_of_two_service_days(self):
        before = {**Y, 'serviceDay': Y['serviceDay'] - 86_400}
        v = at_minute(14, trains=(X, before), updates=late())
        self.assertEqual(v['2']['heldFor']['train'], 'LP 1')


class Reported(Clean):
    """Where a report puts a train, and what is sent for a short stand (review a12291412192d2)."""

    def test_sz_naming_the_next_station_leaves_the_blocks_between_free(self):
        express = train(4, ('D', 0, 0), ('A', 15, 15))  # passes C without calling
        report = {'delay': m(1), 'station': 'D', 'next': 'A', 'event': 'departure', 'at': T0 + m(2), 'kind': 'actual', 'coords': None}
        v = at_minute(6, trains=(X, express), updates=late(), live={'4': report})
        self.assertEqual(v['4']['heldFor']['train'], 'LP 1')

    def test_a_forecast_for_a_station_ahead_is_no_proof_it_got_there(self):
        ups = {**late(15), **update(Y, 'A', m(1), stamp=T0 + m(2))}
        v = at_minute(23, updates=ups)
        self.assertEqual(v['2']['heldFor']['train'], 'LP 1')
        self.assertAlmostEqual(km_of(v['2']), 10, places=2)

    def test_a_short_stand_is_sent_too_so_the_app_does_not_run_past(self):
        v = at_minute(11.2, updates=late(1.75))
        self.assertTrue(v['2']['heldFor']['brief'])
        self.assertNotIn('brief', at_minute(12, updates=late())['2']['heldFor'])


class Ranked(SimpleTestCase):
    def test_in_normal_mode_a_wait_takes_its_time_from_the_change(self):
        def waits(leg, now=None):
            if leg.get('tripId', '').endswith('t1'):
                leg.update(predictedDelaySeconds=480, predictionBasis='train-wait', waitLate=(0, 480))
        legs = [ride('10:00:00', '10:20:00', 'IJPP:t1'), ride('10:25:00', '10:50:00', 'IJPP:t2', frm='IJPP:b', to='IJPP:c')]
        with mock.patch.object(predictions, '_train_wait', side_effect=waits):
            [j] = journeys.build_journeys(otp_plan(legs), request(insane=False, slack=0), [])
        self.assertEqual(j['transfers'][0]['status'], 'missed')
        self.assertNotIn('waitLate', j['legs'][0])


class Followers(SimpleTestCase):
    def test_one_behind_another_never_comes_out_ahead(self):
        slow = trainholds.Path([(0, 0), (m(20), m(20))])
        fast = trainholds.Path([(m(5), m(5)), (m(15), m(15))])
        # by the timetable the fast one followed well behind; a delay of the slow one now has them there together
        def one(key, path, plan):
            return trainholds.Train(key, trainholds.Path(plan), path, [
                {'id': 'b', 'from': 'A', 'x': 0.0, 'exit_x': 1.0, 'latest_enter': 0, 'earliest_exit': 0}])
        a, b = one('slow', slow, [(0, 0), (m(4), m(4))]), one('fast', fast, [(m(5), m(5)), (m(9), m(9))])
        trainholds.hold([a, b])
        self.assertEqual((b.path.leave(0), b.path.reach(1)), (m(10), m(20)))  # in later, out no sooner than the slow one


class Proven(Clean):
    """The same wait once train_waits.py has found the rule right often enough: said, and later at its own stop."""

    def reported(self):
        return {**late(), **update(Y, 'D', 0, stamp=T0)}  # the rule says nothing about a due train with no report at all

    def setUp(self):
        super().setUp()
        for p in (mock.patch.object(trainlive, 'waits_open', return_value=True), mock.patch.object(raillayout, 'layout', return_value=LINE),
                  mock.patch.object(trainlive.time, 'time', return_value=T0 + m(12))):
            p.start()
            self.addCleanup(p.stop)

    def test_the_map_says_why_and_leaves_the_station_later(self):
        v = at_minute(12, updates=self.reported())['2']
        self.assertEqual(v['waitsFor'], {'train': 'LP 1', 'station': 'C', 'delaySeconds': v['waitsFor']['delaySeconds']})
        self.assertGreater(v['waitsFor']['delaySeconds'], 360)
        self.assertAlmostEqual(km_of(v), 10, places=2)
        self.assertEqual((v['heldFor']['train'], v['heldFor']['station']), ('LP 1', 'C'))
        self.assertGreaterEqual(v['heldFor']['until'], mapping.iso(T0 + m(18)))

    def test_the_board_delays_the_departure_there_and_not_the_arrival(self):
        plan = plan_of([X, Y])
        with mock.patch.object(scheduled, 'plan_at', return_value=plan), mock.patch.object(trainlive, 'trip_updates', return_value=self.reported()), \
                mock.patch.object(trainlive.sz, 'reports', return_value={}):
            row = {**board_row(Y, 1), 'scheduledAt': mapping.iso(Y['departures'][1])}
            [departure] = trainlive.carried_rows([row], 'departure')
            [arrival] = trainlive.carried_rows([{**row, 'scheduledAt': mapping.iso(Y['arrivals'][1])}], 'arrival')
        self.assertEqual(departure['waitsFor']['train'], 'LP 1')
        self.assertGreaterEqual(departure['effectiveAt'], mapping.iso(T0 + m(18)))
        self.assertEqual((departure['quality'], departure['delayKind']), ('predicted', 'predicted'))
        self.assertIsNone(arrival['effectiveAt'])
        self.assertNotIn('waitsFor', arrival)

    def test_the_planner_counts_it_and_a_change_after_it(self):
        leg = {'mode': 'rail', 'tripId': Y['id'], 'scheduledDeparture': mapping.iso(Y['departures'][1]),
               'scheduledArrival': mapping.iso(Y['arrivals'][2]), 'effectiveDeparture': mapping.iso(Y['departures'][1]),
               'effectiveArrival': mapping.iso(Y['arrivals'][2]), 'delaySeconds': None, 'predictedDelaySeconds': None, 'predictionBasis': None}
        with mock.patch.object(scheduled, 'plan_at', return_value=plan_of([X, Y])), \
                mock.patch.object(trainlive, 'trip_updates', return_value=self.reported()), mock.patch.object(trainlive.sz, 'reports', return_value={}):
            predictions._train_wait(leg, T0 + m(9))
        self.assertEqual((leg['predictionBasis'], leg['waitsFor']['station']), ('train-wait', 'C'))
        self.assertGreater(leg['predictedDelaySeconds'], 360)
        self.assertGreater(predictions.late_leaving(leg), 360)
        self.assertGreater(predictions.late_arriving(leg), 0)
        other = {'predictionBasis': None, 'predictedDelaySeconds': None}
        self.assertEqual(predictions.transfer_shift(leg, other), -predictions.late_arriving(leg))
        self.assertEqual(predictions.transfer_shift(other, leg), predictions.late_leaving(leg))

    def test_a_wait_over_a_usual_delay_shows_the_wait_and_keeps_the_warning(self):
        leg = {'mode': 'rail', 'routeId': 'IJPP:r-2', 'tripId': Y['id'], 'scheduledDeparture': mapping.iso(Y['departures'][1]),
               'scheduledArrival': mapping.iso(Y['arrivals'][2]), 'effectiveDeparture': mapping.iso(Y['departures'][1]),
               'effectiveArrival': mapping.iso(Y['arrivals'][2]), 'delaySeconds': None, 'predictedDelaySeconds': 1800, 'predictionBasis': 'history'}
        with mock.patch.object(scheduled, 'plan_at', return_value=plan_of([X, Y])), \
                mock.patch.object(trainlive, 'trip_updates', return_value=self.reported()), mock.patch.object(trainlive.sz, 'reports', return_value={}):
            predictions._train_wait(leg, T0 + m(9))
        self.assertEqual(leg['predictionBasis'], 'train-wait')
        self.assertLess(leg['predictedDelaySeconds'], 1800)
        with mock.patch.object(predictions, 'usual', return_value={'09:00': 1800.0}):
            self.assertEqual(predictions.usual_arrival(leg, 9 * 3600), 1800)

    def test_a_train_that_has_arrived_says_no_wait(self):
        said = {'train': 'LP 1', 'station': 'C', 'delaySeconds': m(8)}
        run = train(2, ('D', 0, 0), ('C', 8, 11), ('A', 21, 21))
        with mock.patch.object(trainlive, 'wait_for_trip', return_value=said):
            with mock.patch('time.time', return_value=T0 + m(20)):
                self.assertEqual(train_pages.waiting_of(run), {'waitsFor': said})
            with mock.patch('time.time', return_value=T0 + m(30)):
                self.assertEqual(train_pages.waiting_of(run), {})
