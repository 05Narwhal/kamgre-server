"""POST /api/v1/journeys/chain (chains.py, KG5 P3): a saved trip's rides, the next times they work in that order."""
import json
from datetime import datetime
from unittest import mock
from zoneinfo import ZoneInfo

from django.test import SimpleTestCase

from prestop_api import chains, journeys as planner, traffic
from prestop_api.upstream import UpstreamError

LJ = ZoneInfo('Europe/Ljubljana')
DAY = datetime(2027, 3, 1, tzinfo=LJ).timestamp()  # a Monday
NOW = DAY + 10 * 3600

STOPS = {'T:a': ('Alfa', 46.00), 'T:b': ('Beta', 46.10), 'T:c': ('Center', 46.20)}


def iso(t):
    return chains.mapping.iso(t)


def stop(stop_id):
    name, lat = STOPS[stop_id]
    return {'stopId': stop_id, 'name': name, 'latitude': lat, 'longitude': 14.5}


def ride(route, a, b, mode='bus'):
    return {'mode': mode, 'routeId': f'T:{route}', 'routeName': route, 'operatorId': 'T:op', 'from': stop(a), 'to': stop(b)}


class Timetable:
    """Runs as (trip id, route, [(stop, seconds after DAY), ...]), read the way chains reads boards and runs."""

    def __init__(self, *runs, canceled=(), delays=None, mode='bus'):
        self.runs = {trip: (route, calls) for trip, route, calls in runs}
        self.canceled, self.delays, self.mode, self.boards = set(canceled), delays or {}, mode, 0
        self.unknown = set()  # stops the feed does not know: no board

    def board(self, stop_id, kind, start, language, place=False):
        self.boards += 1
        if stop_id in self.unknown:
            return None
        until = chains.next_service_day(start)
        rows = []
        for trip, (route, calls) in self.runs.items():
            for n, (at, offset) in enumerate(calls) if kind == 'arrival' else enumerate(calls[:-1]):
                if kind == 'arrival' and n == 0:
                    continue
                when = DAY + offset
                delay = self.delays.get(trip)
                if at == stop_id and start <= when + (delay or 0) and when < until:
                    rows.append({'id': f'{trip}@{int(DAY)}/{n}', 'stopId': at, 'tripId': trip, 'routeId': f'T:{route}',
                                 'routeName': route, 'operatorId': 'T:op', 'mode': self.mode, 'destination': STOPS[calls[-1][0]][0],
                                 'scheduledAt': iso(when), 'effectiveAt': None if delay is None else iso(when + delay),
                                 'quality': None if delay is None else 'predicted', 'canceled': trip in self.canceled,
                                 'platform': None, 'alertIds': []})
        return sorted(rows, key=lambda r: r['scheduledAt'])

    def load_trips(self, ids, day=None):
        return {t: t for t in ids if t in self.runs}

    def build_trip(self, trip, typical, **kwargs):
        stops = [{**stop(s), 'distance': 0, 'scheduledArrival': iso(DAY + at), 'scheduledDeparture': iso(DAY + at),
                  'effectiveArrival': None, 'effectiveDeparture': None, 'canceled': False} for s, at in self.runs[trip][1]]
        return {'geometry': [], 'stops': stops}


class ChainCase(SimpleTestCase):
    def setUp(self):
        chains._answers.clear()
        chains._next_days.clear()

    def serve(self, table):
        for target, value in (('sources.board', table.board), ('sources.stop_group', lambda s, **k: [s]),
                              ('sources.board_poles', lambda s, place=False: [s]), ('sources.alerts', lambda lang: []),
                              ('supplement.owns', lambda s: False), ('trips.load_trips', table.load_trips),
                              ('trips.build_trip', table.build_trip), ('predictions.stay_info', lambda *a: None),
                              ('next_call', lambda ride, after: None)):
            patcher = mock.patch(f'prestop_api.chains.{target}', value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch('prestop_api.pricing.price_journey', lambda journey, profile, language='en': journey)
        patcher.start()
        self.addCleanup(patcher.stop)

    def ask(self, chain, at=NOW, **body):
        req = chains.parse_request({'chain': chain, 'at': iso(at), **body}, NOW)
        return chains.answer(req, 'en')


def hhmm(hours, minutes=0):
    return hours * 3600 + minutes * 60


class ChainTests(ChainCase):
    def two_rides(self, **kwargs):
        return Timetable(
            ('one', '1', [('T:a', hhmm(10, 5)), ('T:b', hhmm(10, 20))]),
            ('late-one', '1', [('T:a', hhmm(11, 5)), ('T:b', hhmm(11, 20))]),
            ('soon', '2', [('T:b', hhmm(10, 21)), ('T:c', hhmm(10, 40))]),   # one minute to change: not caught
            ('next', '2', [('T:b', hhmm(10, 30)), ('T:c', hhmm(10, 50))]),
            ('after', '2', [('T:b', hhmm(11, 30)), ('T:c', hhmm(11, 50))]),
            **kwargs)

    def test_each_later_ride_is_the_first_that_can_still_be_caught(self):
        self.serve(self.two_rides())
        out = self.ask([ride('1', 'T:a', 'T:b'), ride('2', 'T:b', 'T:c')])
        first = out['data'][0]
        self.assertEqual([leg['tripId'] for leg in first['legs']], ['one', 'next'])
        self.assertEqual(first['effectiveArrival'], iso(DAY + hhmm(10, 50)))
        self.assertEqual(first['transferCount'], 1)
        self.assertEqual(first['transfers'][0]['availableSeconds'], 600)
        self.assertEqual(first['transfers'][0]['status'], 'safe')
        self.assertEqual([j['legs'][0]['tripId'] for j in out['data']], ['one', 'late-one'])
        self.assertNotIn('nextDay', out)

    def test_the_change_time_the_rider_asked_for_counts(self):
        self.serve(self.two_rides())
        out = self.ask([ride('1', 'T:a', 'T:b'), ride('2', 'T:b', 'T:c')], minTransferSeconds=900)
        self.assertEqual([leg['tripId'] for leg in out['data'][0]['legs']], ['one', 'after'])

    def test_a_live_delay_moves_the_change(self):
        table = self.two_rides(delays={'one': 600})
        del table.runs['late-one']  # it would arrive with the late first one and stand in its place
        self.serve(table)
        first = self.ask([ride('1', 'T:a', 'T:b'), ride('2', 'T:b', 'T:c')])['data'][0]
        self.assertEqual([leg['tripId'] for leg in first['legs']], ['one', 'after'])
        self.assertEqual(first['legs'][0]['delaySeconds'], 600)
        self.assertEqual(first['freshness'], 'live')

    def test_a_cancelled_run_and_one_going_the_other_way_are_not_offered(self):
        self.serve(Timetable(
            ('gone', '1', [('T:a', hhmm(10, 5)), ('T:b', hhmm(10, 20))]),
            ('short', '1', [('T:a', hhmm(10, 10)), ('T:c', hhmm(10, 40))]),   # never calls at Beta
            ('back', '1', [('T:b', hhmm(10, 0)), ('T:a', hhmm(10, 15)), ('T:c', hhmm(10, 45))]),  # Beta is before Alfa
            ('good', '1', [('T:a', hhmm(10, 30)), ('T:b', hhmm(10, 45))]),
            canceled=['gone']))
        out = self.ask([ride('1', 'T:a', 'T:b')])
        self.assertEqual([j['legs'][0]['tripId'] for j in out['data']], ['good'])

    def test_of_two_that_arrive_together_the_later_departure_stays(self):
        self.serve(Timetable(
            ('early', '1', [('T:a', hhmm(10, 5)), ('T:b', hhmm(10, 20))]),
            ('later', '1', [('T:a', hhmm(10, 15)), ('T:b', hhmm(10, 25))]),
            ('on', '2', [('T:b', hhmm(10, 40)), ('T:c', hhmm(11, 0))])))
        out = self.ask([ride('1', 'T:a', 'T:b'), ride('2', 'T:b', 'T:c')])
        self.assertEqual([[leg['tripId'] for leg in j['legs']] for j in out['data']], [['later', 'on']])

    def test_nothing_within_a_day_says_the_next_day_it_runs(self):
        self.serve(Timetable(('wednesday', '1', [('T:a', 2 * 86400 + hhmm(9)), ('T:b', 2 * 86400 + hhmm(10))])))
        out = self.ask([ride('1', 'T:a', 'T:b')])
        self.assertEqual(out['data'], [])
        self.assertEqual(out['nextDay'], '2027-03-03')

    def test_a_line_that_does_not_run_all_week_has_no_next_day(self):
        self.serve(Timetable())
        self.assertEqual(self.ask([ride('1', 'T:a', 'T:b')]), {'data': []})

    def test_a_search_cut_short_never_says_it_does_not_run(self):
        self.serve(Timetable(('one', '1', [('T:a', hhmm(10, 5)), ('T:b', hhmm(10, 20))])))
        with mock.patch.object(chains, 'SEARCH_SECONDS', -1), self.assertRaises(UpstreamError):
            self.ask([ride('1', 'T:a', 'T:b')])
        self.assertEqual(len(self.ask([ride('1', 'T:a', 'T:b')])['data']), 1)  # and nothing of it was kept

    def test_the_timetable_query_spares_the_boards_of_a_line_that_is_not_running(self):
        table = Timetable()
        self.serve(table)
        with mock.patch('prestop_api.chains.next_call', lambda ride, after: float('inf')):
            self.assertEqual(self.ask([ride('1', 'T:a', 'T:b')]), {'data': []})
        self.assertEqual(table.boards, 0)


class SearchTests(ChainCase):
    def test_a_frequent_first_bus_says_the_next_day_the_other_line_runs(self):
        often = [(f'a{n}', '1', [('T:a', hhmm(10, 1 + n)), ('T:b', hhmm(10, 11 + n))]) for n in range(40)]
        tomorrow = [('b', '1', [('T:a', 86400 + hhmm(9)), ('T:b', 86400 + hhmm(9, 10))]),
                    ('c', '2', [('T:b', 86400 + hhmm(9, 20)), ('T:c', 86400 + hhmm(9, 40))])]
        self.serve(Timetable(*often, *tomorrow))
        out = self.ask([ride('1', 'T:a', 'T:b'), ride('2', 'T:b', 'T:c')])
        self.assertEqual([leg['tripId'] for leg in out['data'][0]['legs']], ['b', 'c'])

    def test_a_train_saved_in_two_pieces_stays_one_ride_when_it_runs_through_again(self):
        self.serve(Timetable(('t', 'LP 1', [('T:a', hhmm(10, 5)), ('T:b', hhmm(10, 20)), ('T:c', hhmm(10, 40))]), mode='rail'))
        first = self.ask([ride('LP 1', 'T:a', 'T:b', mode='rail'), ride('LP 1', 'T:b', 'T:c', mode='rail')])['data'][0]
        self.assertEqual([leg['tripId'] for leg in first['legs']], ['t', 't'])
        self.assertEqual((first['transferCount'], first['transfers']), (0, []))

    def test_a_change_between_a_train_and_its_replacement_bus_is_held(self):
        train = {'mode': 'rail', 'routeName': 'LP 1', 'tripId': 't', 'destination': stop('T:b'), 'origin': stop('T:a'),
                 'scheduledArrival': iso(DAY + hhmm(10, 20)), 'effectiveArrival': iso(DAY + hhmm(10, 20))}
        bus = {'id': 'leg:bus', 'mode': 'bus', 'routeName': 'BUS 1', 'tripId': 'r', 'replacement': True, 'replacesTrain': 'LP 1',
               'origin': stop('T:b'), 'destination': stop('T:c'), 'effectiveDeparture': iso(DAY + hhmm(10, 21))}
        run = {'stops': [{'scheduledDeparture': iso(DAY + hhmm(10, 21))}]}
        with mock.patch('prestop_api.chains.predictions.stay_info', lambda *a: None):
            transfer, _ = chains._change(train, 0, dict(bus), run, 180)
            self.assertEqual((transfer['status'], transfer['held'], transfer['availableSeconds']), ('safe', True, 60))
            self.assertIsNone(chains._change(train, 0, {**bus, 'effectiveDeparture': iso(DAY + hhmm(10, 19))}, run, 180))
            # Another train's bus is an ordinary change, and one minute is not enough for it.
            self.assertIsNone(chains._change(train, 0, {**bus, 'replacesTrain': 'LP 2'}, run, 180))

    """Everything left unread is said as "could not look it up", never as "does not run"."""

    def test_a_first_ride_whose_next_one_is_gone_leads_on_to_tomorrow_morning(self):
        self.serve(Timetable(
            ('tonight', '1', [('T:a', hhmm(22, 5)), ('T:b', hhmm(22, 20))]),
            ('gone-already', '2', [('T:b', hhmm(21, 0)), ('T:c', hhmm(21, 20))]),
            ('morning', '1', [('T:a', 86400 + hhmm(7)), ('T:b', 86400 + hhmm(7, 15))]),
            ('morning-on', '2', [('T:b', 86400 + hhmm(7, 30)), ('T:c', 86400 + hhmm(7, 50))])))
        with mock.patch('prestop_api.chains.time.time', lambda: NOW):
            out = chains.answer(chains.parse_request({'chain': [ride('1', 'T:a', 'T:b'), ride('2', 'T:b', 'T:c')], 'at': iso(DAY + hhmm(22))}, NOW), 'en')
        self.assertEqual([[leg['tripId'] for leg in j['legs']] for j in out['data']], [['morning', 'morning-on']])
        self.assertNotIn('nextDay', out)

    def test_a_wait_of_five_hours_is_not_the_trip_but_a_later_first_ride_is(self):
        self.serve(Timetable(
            ('early', '1', [('T:a', hhmm(10, 5)), ('T:b', hhmm(10, 20))]),
            ('afternoon', '1', [('T:a', hhmm(15, 0)), ('T:b', hhmm(15, 15))]),
            ('on', '2', [('T:b', hhmm(15, 30)), ('T:c', hhmm(15, 50))])))
        out = self.ask([ride('1', 'T:a', 'T:b'), ride('2', 'T:b', 'T:c')])
        self.assertEqual([[leg['tripId'] for leg in j['legs']] for j in out['data']], [['afternoon', 'on']])

    def many_trains(self):
        others = [(f'other{n}', f'LP {n}', [('T:a', hhmm(10, 1 + n)), ('T:b', hhmm(11, n))]) for n in range(40)]
        return Timetable(*others, ('right', 'LP 99', [('T:a', hhmm(11, 0)), ('T:c', hhmm(11, 30))]), mode='rail')

    def test_a_busy_station_s_other_trains_do_not_hide_the_one_that_goes_there(self):
        self.serve(self.many_trains())
        out = self.ask([ride('LP 99', 'T:a', 'T:c', mode='rail')])
        self.assertEqual([j['legs'][0]['tripId'] for j in out['data']], ['right'])

    def test_more_runs_than_are_opened_is_not_does_not_run(self):
        self.serve(self.many_trains())
        with mock.patch.object(chains.Search, 'reaching', lambda *a: None), mock.patch.object(chains, 'FIRST_RUNS', 30), \
                self.assertRaises(UpstreamError):
            self.ask([ride('LP 99', 'T:a', 'T:c', mode='rail')])

    def test_boards_used_up_is_not_does_not_run(self):
        self.serve(Timetable(('later', '1', [('T:a', 2 * 86400 + hhmm(9)), ('T:b', 2 * 86400 + hhmm(10))])))
        with mock.patch.object(chains, 'BOARDS', 0), self.assertRaises(UpstreamError):
            self.ask([ride('1', 'T:a', 'T:b')])

    def test_a_stop_without_a_board_is_not_does_not_run(self):
        table = Timetable(('one', '1', [('T:a', hhmm(10, 5)), ('T:b', hhmm(10, 20))]))
        table.unknown.add('T:a')
        self.serve(table)
        with self.assertRaises(UpstreamError):
            self.ask([ride('1', 'T:a', 'T:b')])

    def test_a_next_day_search_cut_short_is_not_remembered(self):
        self.serve(Timetable(('wednesday', '1', [('T:a', 2 * 86400 + hhmm(9)), ('T:b', 2 * 86400 + hhmm(10))])))
        chain = chains.parse_request({'chain': [ride('1', 'T:a', 'T:b')]}, NOW)['chain']
        self.assertIsNone(chains.next_day(chain, NOW, 180, 'en', deadline=0))
        self.assertEqual(chains.next_day(chain, NOW, 180, 'en'), '2027-03-03')

    def test_old_answers_are_dropped_and_their_number_is_capped(self):
        store = {}
        with mock.patch('prestop_api.chains.time.monotonic', side_effect=[0, 100, 101, 102]):
            for key in 'abcd':
                chains._keep(store, key, key, ttl=30, most=2)
        self.assertEqual(list(store), ['d'])


class LineTests(SimpleTestCase):
    ROW = {'mode': 'bus', 'routeId': 'T:1', 'routeName': '1', 'operatorId': 'T:op'}

    def test_a_bus_is_its_route_or_its_name_and_operator(self):
        saved = {**ride('1', 'T:a', 'T:b'), 'vehicle': None}
        self.assertTrue(chains.same_line(self.ROW, saved))
        self.assertTrue(chains.same_line({**self.ROW, 'routeId': 'T:new-feed-id'}, saved))
        self.assertFalse(chains.same_line({**self.ROW, 'routeId': 'T:2', 'routeName': '2'}, saved))
        self.assertFalse(chains.same_line({**self.ROW, 'routeId': 'X:1', 'operatorId': 'X:op'}, {**saved, 'routeId': 'T:9'}))
        self.assertFalse(chains.same_line({**self.ROW, 'mode': 'rail'}, saved))
        self.assertFalse(chains.same_line({**self.ROW, 'replacement': True, 'replacesTrain': 'LP 1'}, saved))

    def test_a_train_is_any_train_of_the_railway_or_the_bus_running_for_one(self):
        saved = {**ride('LP 1', 'T:a', 'T:b', mode='rail'), 'vehicle': None}
        self.assertTrue(chains.same_line({'mode': 'rail', 'routeId': 'T:other', 'routeName': 'IC 5', 'operatorId': 'T:op'}, saved))
        self.assertTrue(chains.same_line({**self.ROW, 'operatorId': 'X:bus', 'replacement': True, 'replacesTrain': 'LP 1'}, saved))
        self.assertFalse(chains.same_line(self.ROW, saved))
        self.assertFalse(chains.same_line({'mode': 'rail', 'vehicle': 'carTrain', 'routeId': 'T:x', 'routeName': 'AV 1', 'operatorId': 'T:op'}, saved))


class NextCallTests(SimpleTestCase):
    def call(self, answer, saved=None):
        with mock.patch('prestop_api.chains.sources.stop_group', lambda s, **k: [s]), \
                mock.patch('prestop_api.chains.sources.board_poles', lambda s, place=False: [s]), \
                mock.patch('prestop_api.chains.supplement.owns', lambda s: False), \
                mock.patch('prestop_api.chains.otp') as otp:
            otp.return_value.query.side_effect = answer if isinstance(answer, Exception) else None
            otp.return_value.query.return_value = answer
            return chains.next_call({**(saved or ride('1', 'T:a', 'T:b')), 'vehicle': None}, NOW)

    def pattern(self, route, seconds):
        return {'pattern': {'route': {'gtfsId': f'T:{route}', 'shortName': route}},
                'stoptimes': [{'serviceDay': int(DAY), 'scheduledDeparture': seconds}]}

    def test_only_the_saved_line_counts(self):
        answer = {'s0': {'stoptimesForPatterns': [self.pattern('2', hhmm(10)), self.pattern('1', hhmm(12))]}}
        self.assertEqual(self.call(answer), DAY + hhmm(12))
        self.assertEqual(self.call({'s0': {'stoptimesForPatterns': [self.pattern('2', hhmm(10))]}}), float('inf'))

    def test_unknown_is_not_never(self):
        self.assertIsNone(self.call(UpstreamError('down')))
        self.assertIsNone(self.call({'s0': None}))
        self.assertIsNone(self.call({}, ride('LP 1', 'T:a', 'T:b', mode='rail')))


class RequestTests(SimpleTestCase):
    def test_bad_input_is_refused(self):
        good = ride('1', 'T:a', 'T:b')
        for body in (None, [], {}, {'chain': []}, {'chain': 'x'}, {'chain': [good] * 7}, {'chain': [1]},
                     {'chain': [{**good, 'mode': 'walk'}]}, {'chain': [{**good, 'mode': []}]}, {'chain': [{**good, 'vehicle': 'rocket'}]},
                     {'chain': [{**good, 'routeId': 'nocolon'}]}, {'chain': [{**good, 'routeName': 'x' * 201}]},
                     {'chain': [{**good, 'from': {**good['from'], 'stopId': None}}]},
                     {'chain': [{**good, 'to': {**good['to'], 'latitude': float('nan')}}]},
                     {'chain': [good], 'at': 'soon'}, {'chain': [good], 'at': '2027-03-01T10:00:00'},
                     {'chain': [good], 'at': '2027-06-01T10:00:00Z'}, {'chain': [good], 'minTransferSeconds': True},
                     {'chain': [good], 'minTransferSeconds': 7200}, {'chain': [good], 'priceProfile': 3}):
            with self.subTest(body=body), self.assertRaises(planner.RequestError):
                chains.parse_request(body, NOW)

    def test_the_chain_has_its_own_limit_so_cards_never_use_up_plans(self):
        group = next(group for prefix, group, *_ in traffic.ROUTE_LIMITS if '/api/v1/journeys/chain'.startswith(prefix))
        self.assertEqual(group, 'chain')


class ViewTests(ChainCase):
    def post(self, body):
        return self.client.post('/api/v1/journeys/chain', data=body if isinstance(body, str) else json.dumps(body), content_type='application/json')

    def test_answers_in_the_envelope_and_reads_the_boards_once_in_half_a_minute(self):
        table = Timetable(('one', '1', [('T:a', hhmm(10, 5)), ('T:b', hhmm(10, 20))]))
        self.serve(table)
        with mock.patch('prestop_api.chains.time.time', lambda: NOW), mock.patch('prestop_api.views.time.time', lambda: NOW):
            body = {'chain': [ride('1', 'T:a', 'T:b')], 'at': iso(NOW)}
            first = self.post(body)
            self.assertEqual(first.status_code, 200, first.content)
            read = table.boards
            second = self.post(body)
        self.assertEqual(table.boards, read)
        self.assertEqual(first.json()['data'], second.json()['data'])
        self.assertEqual(first.json()['data'][0]['legs'][0]['tripId'], 'one')

    def test_refuses_bad_bodies_and_reads(self):
        self.assertEqual(self.post('{').status_code, 422)
        self.assertEqual(self.post('[' * 5000).status_code, 422)
        self.assertEqual(self.post({'chain': []}).status_code, 422)
        self.assertEqual(self.client.get('/api/v1/journeys/chain').status_code, 405)
