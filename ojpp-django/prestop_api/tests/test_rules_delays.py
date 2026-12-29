"""Rules of delays: estimated from a position, carried from the trip before, picked between sources (delay_estimate,
trainlive, predictions): see tests/rules.py."""
from unittest import mock

from django.test import SimpleTestCase
from hypothesis import given
from hypothesis import strategies as st

from prestop_api import delay_estimate, geometry, predictions, trainlive
from prestop_statistics import stays, train_stays

from .rules import cases

T0 = 1_798_530_000  # 29 December 2026, in the morning
KM = 1 / 77.3       # degrees of longitude per km at 46° N


@st.composite
def straight_trips(draw):
    """A trip due east: stops 300 m to 3 km apart, each with its arrival and departure."""
    stops, along, clock = [], 0.0, T0
    for i in range(draw(st.integers(2, 6))):
        arrival = clock
        clock += draw(st.integers(0, 120))
        stops.append({'id': f's{i}', 'd': along, 'arr': arrival, 'dep': clock})
        along += draw(st.integers(300, 3000))
        clock += draw(st.integers(30, 600))
    coords = [[14.0, 46.0], [14.0 + stops[-1]['d'] / 1000 * KM, 46.0]]
    cum = geometry.cumulative(coords)
    scale = cum[-1] / stops[-1]['d']
    return {'coords': coords, 'cum': cum, 'stops': [{**s, 'd': s['d'] * scale} for s in stops]}


class EstimateRules(SimpleTestCase):
    # A delay estimated from a position stays within the timetable it was made from: the report's time less the times
    # of the two stops it is between, never more than two hours, and nothing when the report is off the road.
    @cases(120)
    @given(straight_trips(), st.data(), st.floats(0, 1), st.floats(-500, 500), st.integers(-9000, 9000))
    def test_a_delay_from_a_position_stays_within_its_timetable(self, plan, data, fraction, north, offset):
        i = data.draw(st.integers(1, len(plan['stops']) - 1))
        a, b = plan['stops'][i - 1], plan['stops'][i]
        along = a['d'] + fraction * (b['d'] - a['d'])
        lon = 14.0 + along / plan['cum'][-1] * (plan['coords'][1][0] - 14.0)
        at = a['arr'] + offset
        delay = delay_estimate.gps_delay(plan, b['id'], 46.0 + north / 111_320, lon, at)
        if abs(north) > delay_estimate.OFF_SHAPE_M + 5:
            self.assertIsNone(delay)
        if delay is None:
            return
        self.assertLessEqual(abs(delay), delay_estimate.MAX_ESTIMATE)
        self.assertGreaterEqual(delay, at - b['dep'] - 1)
        self.assertLessEqual(delay, at - a['arr'] + 1)
        if a['dep'] <= at <= b['arr'] and abs(at - (a['dep'] + fraction * (b['arr'] - a['dep']))) < 1 and 0.2 < fraction < 0.8:
            self.assertLessEqual(abs(delay), 3 + (b['arr'] - a['dep']) // 20)  # on time where the timetable has it

    # The feed's own delay is never touched, an estimate is added only where the feed says none, and a vehicle's own
    # delay is carried only on the same trip and for ten minutes.
    @cases()
    @given(st.integers(-600, 3600), st.integers(0, 1800), st.booleans(), st.sampled_from([None, 'predicted']))
    def test_an_estimate_never_replaces_the_feeds_delay(self, delay, later, same_trip, kind):
        with mock.patch.dict(delay_estimate._last, clear=True), mock.patch.object(delay_estimate, '_plan', return_value=None):
            seen = {'id': 'v', 'tripId': 't1', 'delaySeconds': delay, **({'delayKind': kind} if kind else {})}
            delay_estimate.apply([seen], T0)
            self.assertEqual((seen['delaySeconds'], seen['delayStatus'], 'estimatedDelaySeconds' in seen), (delay, 'live', False))
            silent = {'id': 'v', 'tripId': 't1' if same_trip else 't2', 'delaySeconds': None}
            delay_estimate.apply([silent], T0 + later)
            self.assertIsNone(silent['delaySeconds'])
            # A delay carried from another train or forecast is not this vehicle's own reading.
            carried = same_trip and later <= delay_estimate.LAST_KEEP and kind is None
            self.assertEqual((silent['delayStatus'], silent.get('estimatedDelaySeconds')), ('estimated', delay) if carried else ('none', None))


reports = st.lists(st.fixed_dictionaries({'name': st.sampled_from(trainlive.ORDER), 'at': st.one_of(st.none(), st.integers(0, 2000)),
                                          'kind': st.sampled_from(['actual', 'predicted'])}), max_size=6)


class SourceRules(SimpleTestCase):
    # The freshest measured report wins, a forecast only when nothing is measured; reports a minute apart or less
    # count as equally fresh, and then the better source wins.
    @cases(200)
    @given(reports)
    def test_the_freshest_measured_report_wins(self, found):
        best = trainlive.pick(found)
        if not found:
            self.assertIsNone(best)
            return
        pool = [c for c in found if c['kind'] == 'actual'] or found
        newest = max(c['at'] or 0 for c in pool)
        self.assertEqual(best['kind'], pool[0]['kind'])
        self.assertGreaterEqual(best['at'] or 0, newest - trainlive.TIE)
        fresh = [c['name'] for c in pool if (c['at'] or 0) >= newest - trainlive.TIE]
        self.assertEqual(best['name'], min(fresh, key=trainlive.ORDER.index))
        self.assertEqual(trainlive.pick(found[::-1])['name'], best['name'])


delays = st.one_of(st.none(), st.integers(-300, 3600))


@st.composite
def train_and_bus(draw):
    """A train of four stations, a bus on from its third, what is reported of the train at each station, and the delay
    carried into it from the train before."""
    times = [T0 + i * 900 for i in range(4)]
    train = {'id': 'train', 'route': {'gtfsId': 'IJPP:r', 'shortName': 'RG 1', 'agency': {'gtfsId': 'IJPP:1161'}}, 'stops': [{'name': n} for n in 'ABCD'],
             'arrivals': times, 'departures': times}
    later = draw(st.integers(-600, 900))  # the bus's own timetable against the train's
    bus = {'id': 'bus', 'stops': [{'name': 'C'}, {'name': 'D'}], 'arrivals': [t + later for t in times[2:]], 'departures': [t + later for t in times[2:]]}
    return train, bus, draw(st.lists(delays, min_size=4, max_size=4))


class CarriedRules(SimpleTestCase):
    # A carried delay never makes a vehicle leave before its timetable: not the bus that waits for a train running
    # early, and not a train whose set comes from one that is early.
    @cases(120)
    @given(train_and_bus())
    def test_a_bus_never_leaves_early_for_its_train(self, case):
        train, bus, found = case
        parts = [(train, [(0, 0), (1, 1), (2, 2)], True), (bus, [(0, 2), (1, 3)], True)]
        with mock.patch.object(trainlive, 'station_delays', return_value=(found, 'sz' if any(d is not None for d in found) else None, T0, 'actual')), \
                mock.patch.object(trainlive, 'expected', return_value=None), mock.patch.object(trainlive, 'parts', return_value=parts):
            out = trainlive.run_delays({}, train, {}, {})
        for delay in (out.get('bus') or {}).get('delays', []):
            self.assertTrue(delay is None or delay >= 0, out)

    @cases(120)
    @given(st.one_of(st.integers(-1800, 7200), st.none()), st.integers(0, 3600), st.one_of(st.none(), st.integers(0, 7200)), st.integers(-60, 900))
    def test_a_train_waiting_for_its_set_never_leaves_early(self, arrives_late, slack, held, after):
        def run(id_, start):
            times = [start, start + 1800]
            return {'id': id_, 'serviceDay': T0, 'arrivals': times, 'departures': times, 'stops': [{'name': 'A'}, {'name': 'B'}],
                    'route': {'gtfsId': 'IJPP:r', 'shortName': id_, 'agency': {'gtfsId': 'IJPP:1161'}}}
        before, own = run('LP 2001', T0), run('LP 2002', T0 + 3600)
        link = {'from_number': '2001', 'arrival': 1800, 'slack': slack, 'level': 'sure'}
        seen = (([None, arrives_late], 'sz', T0, 'actual') if arrives_late is not None else ([None, None], None, None, 'actual'))
        with mock.patch.object(train_stays, 'sure_link_to', side_effect=lambda number, day: link if number == '2002' else None), \
                mock.patch.object(trainlive, '_by_number', return_value={'2001': [before]}), mock.patch.object(trainlive, 'station_delays', return_value=seen), \
                mock.patch.object(trainlive, 'replaced', return_value=False), \
                mock.patch.object(trainlive, 'held_delay', return_value=None if held is None else (held, T0)):
            came = trainlive.carried_delay({'trips': {}}, own, {}, {}, now=own['departures'][0] + after)
        end = arrives_late if arrives_late is not None else held if after <= trainlive.HOLD_AFTER else None
        if end is None:
            self.assertIsNone(came)
        else:
            self.assertEqual(came['delay'], max(0, end - slack))  # what the turn's slack does not take up, never below 0

    # A train's own delay as a forecast gives way only to a larger carried one; SŽ's measured report of it always stays.
    @cases(120)
    @given(st.lists(delays, min_size=3, max_size=3), st.sampled_from([None, 'gtfs-rt', 'sz']), st.integers(0, 3600),
           st.integers(-3600, 1800), st.booleans())
    def test_a_carried_delay_is_shown_only_over_a_smaller_forecast(self, own, source, came, now, measured):
        run = {'id': 'train', 'arrivals': [T0, T0 + 900, T0 + 1800], 'departures': [T0, T0 + 900, T0 + 1800]}
        own = own if source else [None] * 3
        found = [{'source': 'sz', 'kind': 'actual'}] if measured else []
        with mock.patch.object(trainlive, 'carried_delay', return_value={'delay': came, 'source': 'gtfs-rt', 'at': T0, 'from': '1'}), \
                mock.patch.object(trainlive, 'candidates', return_value=found):
            shown = trainlive.expected({}, run, {}, {}, now=T0 + now, own=(own, source))
        if shown is None:
            return
        self.assertEqual(shown['delay'], came)
        self.assertGreater(shown['delay'], 0)
        mine = next((d for d in own if d is not None), None)
        self.assertTrue(source is None or mine is None or shown['delay'] > mine)
        self.assertFalse(source is not None and measured)

    # Live times are the timetable plus the delay last reported; where nothing was reported before, the first one holds.
    @cases(120)
    @given(st.lists(delays, min_size=1, max_size=6))
    def test_live_times_are_the_timetable_plus_the_delay(self, found):
        times = [T0 + i * 600 for i in range(len(found))]
        vehicle = {'arrivals': times, 'departures': times}
        live = trainlive.applied(vehicle, {'delays': found, 'source': 'sz'})
        last, shift = next((d for d in found if d is not None), 0), []
        for d in found:
            last = last if d is None else d
            shift.append(last)
        self.assertEqual(live['departures'], [t + d for t, d in zip(times, shift)])
        self.assertEqual(live['scheduledDepartures'], times)
        self.assertEqual(trainlive.applied(live, {'delays': found, 'source': 'sz'})['departures'], live['departures'])  # never added twice

    # What the trip before carries into the next is never below zero and never more than it had.
    @cases(120)
    @given(st.one_of(st.none(), st.integers(-900, 3600)), st.one_of(st.none(), st.integers(-900, 1800)), st.booleans())
    def test_a_previous_trips_delay_only_shrinks(self, delay, slack, through_an_earlier_one):
        chain = {('r', 200): {'origin': 'continues', 'level': 'sure', 'certainty': 'sure', 'prev_route_id': 'r', 'prev_start': 100,
                              'prev_end': 150, 'absorb': slack}}
        if through_an_earlier_one:
            chain[('r', 100)] = {'origin': 'continues', 'level': 'sure', 'certainty': 'sure', 'prev_route_id': 'r', 'prev_start': 50,
                                 'prev_end': 90, 'absorb': slack}
        running = 50 if through_an_earlier_one else 100
        today = lambda route, start, day, *_: {'tripId': 't', 'vehicleId': 'v', 'routeId': route, 'delaySeconds': delay} if start == running else None
        with mock.patch.object(predictions, 'departure', side_effect=lambda route, start, day: chain.get((route, start))), \
                mock.patch.object(stays, 'run_today', side_effect=today), mock.patch.object(predictions, '_background', side_effect=lambda key, load, ttl=0: load()), \
                self.settings(PRESTOP_PREDICTIONS=True):
            found = delay_estimate.previous_trip_delay({'routeId': 'r', 'start': 200, 'day': '2026-12-29'}, 0)
        if delay is None:
            self.assertIsNone(found)
        else:
            self.assertGreaterEqual(found, 0)
            self.assertLessEqual(found, max(0, delay))
