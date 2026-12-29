"""Who waits for whom on single track (trainwaits.py, KG4 T2), on a small line, and the wait in the live answers
(trainlive.waiting), which is shown only once proven."""
from unittest import mock

from django.test import SimpleTestCase

from prestop_api import raillayout, trainlive, trainwaits, trips
from prestop_api.tests.test_train_live import T0, board_row, plan_of, trip, update

# A - b - C - D, single track; b is a halt where nothing can pass.
LINE = raillayout.Layout({
    'points': [{'id': n, 'name': n, 'stops': [f'IJPP:{n}'], 'passing': n != 'b'} for n in ('A', 'b', 'C', 'D')],
    'stretches': [{'id': f'{a}-{b}', 'a': a, 'b': b, 'km': 5.0, 'tracks': 1} for a, b in (('A', 'b'), ('b', 'C'), ('C', 'D'))]})


def m(minutes: float) -> int:
    return round(minutes * 60)


def train(key, *calls, reports=None):
    """calls: (point, arrival, departure) in minutes; reports: {call index: minutes late}."""
    return {'key': key, 'calls': [(f'IJPP:{p}', m(a), m(d)) for p, a, d in calls],
            'reports': {i: m(d) for i, d in (reports or {}).items()}}


def down(late=None):
    """X runs A - C (arrives 10)."""
    return train('X', ('A', 0, 0), ('C', 10, 10), reports={} if late is None else {0: late})


def up(late=None, dwell=0):
    """Y runs C - A, planned to leave C a minute after X is in."""
    return train('Y', ('D', 0 - dwell, 0), ('C', 8, 11 + dwell), ('A', 21 + dwell, 21 + dwell), reports={} if late is None else {0: late})


def waits(*trains):
    found, unclear = trainwaits.predict(LINE, None, list(trains))
    return found, unclear


class Rule(SimpleTestCase):
    def test_a_late_train_makes_the_one_it_crosses_wait(self):
        found, _ = waits(down(late=8), up())
        (wait,) = found['Y']
        self.assertEqual((wait['point'], wait['for'], wait['call'], wait['delay']), ('C', 'X', 1, m(8)))
        self.assertEqual(trainwaits.ahead(up(), found['Y'])[2][0], m(8))

    def test_on_time_trains_wait_for_nobody(self):
        self.assertEqual(waits(down(late=0), up()), ({}, {}))

    def test_very_late_and_the_other_goes_first(self):
        self.assertEqual(waits(down(late=30), up()), ({}, {}))  # Y is through before X can leave A

    def test_nearly_clear_says_nothing(self):
        # X can leave A at 20; Y is not quite out by then (21), and would have cost X 2 min: nobody can say
        found, unclear = waits(down(late=20), up())
        self.assertEqual(found, {})
        self.assertIn('Y', unclear)

    def test_a_report_past_the_passing_place_wins(self):
        found, _ = waits(down(late=8), up())
        seen = up()
        seen['reports'] = {2: m(1)}
        self.assertEqual(trainwaits.ahead(seen, found['Y']), {})
        seen['reports'] = {1: 0}  # in at C on time: it can still have to wait there
        self.assertEqual(trainwaits.ahead(seen, found['Y'])[2][0], m(8))

    def test_a_long_stop_takes_the_delay_up(self):
        slow = train('X', ('A', 0, 0), ('C', 10, 10), reports={0: 8})
        waiting = train('Y', ('C', 3, 11), ('A', 21, 21), reports={0: 6})  # 8 min at C: 7 of them can go
        self.assertEqual(waits(slow, waiting)[0]['Y'][0]['own'], 0)

    def test_the_wait_moves_on_but_never_in_a_circle(self):
        third = train('Z', ('A', 22, 22), ('C', 32, 32))  # leaves A a minute after Y is in
        found, _ = waits(down(late=8), up(), third)
        self.assertEqual((found['Z'][0]['for'], found['Z'][0]['delay'], found['Z'][0]['chain']), ('Y', m(8), {'X', 'Y'}))
        self.assertNotIn('X', found)

    def test_a_follower_cannot_get_out_first(self):
        # F is faster: planned into the block 6 min behind X and out 1 min after it
        follower = train('F', ('A', 6, 6), ('C', 11, 11))

        def behind(late):
            return waits(train('X', ('A', 0, 0), ('C', 10, 10), reports={0: late}), follower)

        self.assertEqual(behind(2)[0]['F'][0]['delay'], m(1))  # out when X is, at 12
        found, unclear = behind(4)  # X gets in only 2 min before F: it may be let go first
        self.assertEqual(found, {})
        self.assertIn('F', unclear)
        self.assertEqual(behind(7), ({}, {}))  # F is there first

    def test_a_train_on_its_way_with_no_report_is_unknown(self):
        plan = plan_of([])
        silent = run('1', 'AC', [-60, -50])
        self.assertIsNone(trainlive._waiting_train(plan, silent, {}, {}, T0))


def run(number, stops, times):
    out = trip(number, f'LP {number}', ['Kranj'], [T0])  # the shape of a plan's run, on this line's own stops
    out['stops'] = [{**out['stops'][0], 'gtfsId': f'IJPP:{name}', 'name': name} for name in stops]
    out['delays'] = [None] * len(times)
    for key in ('arrivals', 'departures', 'scheduledArrivals', 'scheduledDepartures'):
        out[key] = [T0 + m(t) for t in times]
    return out


X = run('1', 'AC', [0, 10])
Y = run('2', 'DCA', [-8, 11, 21])
Y['arrivals'][1] = Y['scheduledArrivals'][1] = T0 + m(8)


class Shown(SimpleTestCase):
    """The live answers, with the rule proven or not."""

    def setUp(self):
        self.plan = plan_of([X, Y])
        self.updates = {**update(X, 'A', m(8)), **update(Y, 'D', 0)}  # Y left D on time
        patches = [mock.patch.object(raillayout, 'layout', return_value=LINE), mock.patch.object(trainlive.time, 'time', return_value=T0 + m(11)),  # Y is due to leave C
                   mock.patch('prestop_api.scheduled.plan_at', return_value=self.plan),
                   mock.patch.object(trainlive, 'trip_updates', return_value=self.updates), mock.patch.object(trainlive.sz, 'reports', return_value={}),
                   mock.patch.object(trainlive, 'may_carry', return_value=False)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        trainlive._waits.clear()
        trainlive._said.clear()

    def proven(self, yes=True):
        patch = mock.patch.object(trainlive, 'waits_open', return_value=yes)
        patch.start()
        self.addCleanup(patch.stop)

    def test_nothing_until_proven(self):
        self.proven(False)
        got = trainlive.of(self.plan, Y, self.updates, {})
        self.assertEqual((got['delays'], got['kind']), ([0, 0, 0], 'actual'))  # only what was reported, carried on
        row = board_row(Y, 1)
        self.assertIs(trainlive.carried_rows([row])[0], row)

    def test_map_and_board_show_the_wait_from_the_stop_after_it(self):
        self.proven()
        got = trainlive.of(self.plan, Y, self.updates, {})
        self.assertEqual((got['delays'], got['kind']), ([0, 0, m(8)], 'predicted'))
        applied = trainlive.applied(Y, got)
        self.assertEqual(applied['arrivals'][2] - Y['arrivals'][2], m(8))
        self.assertEqual(applied['arrivals'][0], Y['arrivals'][0])
        came = trainlive.expected(self.plan, Y, self.updates, {})
        self.assertEqual((came['delay'], came['wait']['for'], came['wait']['point']), (None, 'LP 1', 'C'))
        self.assertIsNone(trainlive.carried_for_trip(Y['id'], T0))  # journeys and the train page: carried delays only

    def test_not_said_before_the_moment_the_proof_asks_at(self):
        self.proven()
        self.assertEqual(trainlive.waits(self.plan, trainlive._service_date(Y), self.updates, {}, T0 + m(10)), {})

    def test_a_stop_that_takes_the_wait_up_ends_it_on_the_map_as_on_the_board(self):
        self.proven()
        longer = run('2', 'DCAE', [-8, 11, 21, 40])
        longer['arrivals'][1] = longer['scheduledArrivals'][1] = T0 + m(8)
        longer['departures'][2] = longer['scheduledDepartures'][2] = T0 + m(31)  # 10 min at A
        plan = plan_of([X, longer])
        with mock.patch('prestop_api.scheduled.plan_at', return_value=plan):
            got = trainlive.of(plan, longer, self.updates, {})
            row = trainlive.carried_rows([board_row(longer, 2)])[0]
        self.assertEqual((got['delays'], got['kind']), ([0, 0, 0, 0], 'actual'))
        self.assertEqual(trainlive.stop_index(longer, longer['departures'][2]), 2)
        self.assertEqual(row, board_row(longer, 2))  # 8 min late into a 10 min stop: it leaves on time

    def test_a_larger_report_of_its_own_stays(self):
        self.proven()
        got = trainlive.of(self.plan, Y, {**self.updates, **update(Y, 'A', m(12))}, {})
        self.assertEqual(got['delays'][2], m(12))

    def test_the_trip_view_shows_it_at_the_stops_after_the_wait(self):
        self.proven()
        times = [{'serviceDay': 0, 'scheduledDeparture': d, 'realtime': False} for d in Y['departures']]
        out = {Y['id']: {'static': {'mode': 'rail', 'routeName': 'LP 2'}, 'times': times}}
        trips._carried_live(out)
        self.assertEqual([t.get('predictedDelay') for t in out[Y['id']]['times']], [None, None, m(8)])
