"""One train the gateway lists twice (abroad.own_runs): SŽ's own trip and the run of a foreign operator's feed."""
from datetime import datetime
from unittest import mock

from django.test import SimpleTestCase

from prestop_api import abroad, journeys, mapping, pricing, scheduled, sources, trainlive

DAY = 1_798_326_000  # 27 Dec 2026, local midnight
WHERE = {'Villach Hauptbahnhof': (46.61, 13.85), 'Jesenice': (46.43, 14.05), 'Ljubljana Šiška': (46.07, 14.48),
         'Ljubljana': (46.05, 14.51), 'Dobova': (45.89, 15.66), 'Zagreb': (45.80, 15.98)}


def _stop(name):
    lat, lon = WHERE.get(name, (46.0, 14.5))
    return {'gtfsId': f'IJPP:{name}', 'name': name, 'lat': lat, 'lon': lon}


def _run(trip_id, name, *calls, agency='IJPP:1161', day=DAY, canceled=False):
    """A timetable trip (scheduled._trips_for): `calls` are (station, 'HH:MM' after `day`'s midnight)."""
    at = [day + int(t[:2]) * 3600 + int(t[3:]) * 60 for _, t in calls]
    return {'id': trip_id, 'route': {'shortName': name, 'mode': 'RAIL', 'gtfsId': f'r-{trip_id}', 'agency': {'gtfsId': agency}},
            'stops': [_stop(s) for s, _ in calls], 'serviceDay': day, 'arrivals': at, 'departures': at, 'delays': [None] * len(at),
            'scheduledArrivals': at, 'scheduledDepartures': at, 'canceled': canceled}


def _sz():
    return _run('IJPP:496504', 'RG 18', ('Ljubljana', '19:35'), ('Ljubljana Šiška', '19:38'), ('Jesenice', '20:41'))


def _copy(*calls):
    return _run('IJPP:INTL-18', 'RG 18', *(calls or (('Ljubljana', '19:29'), ('Jesenice', '20:31'), ('Villach Hauptbahnhof', '21:22'))),
                agency='IJPP:INTL-OBB')


def _iso(t):
    return datetime.fromtimestamp(DAY + int(t[:2]) * 3600 + int(t[3:]) * 60, journeys.LOCAL).isoformat()


def _ride(trip_id, number, *calls):
    """OTP's connection riding a foreign copy: `calls` are (station, 'HH:MM'), its line drawn through them."""
    uic = {'Villach Hauptbahnhof': '81', 'Zagreb': '78'}  # the feed's international ids, their country first; 79: here
    places = [{'name': s, 'lat': WHERE[s][0], 'lon': WHERE[s][1], 'stop': {'gtfsId': f'IJPP:INTL-{uic.get(s, "79")}{len(s):05}'}} for s, _ in calls]
    first = int(calls[0][1][:2]) * 3600 + int(calls[0][1][3:]) * 60
    leg = {'mode': 'RAIL', 'transitLeg': True, 'route': {'gtfsId': 'r', 'shortName': number, 'mode': 'RAIL'},
           'trip': {'gtfsId': trip_id, 'departureStoptime': {'scheduledDeparture': first}},
           'from': places[0], 'to': places[-1], 'intermediatePlaces': places[1:-1],
           'start': {'scheduledTime': _iso(calls[0][1]), 'estimated': None}, 'end': {'scheduledTime': _iso(calls[-1][1]), 'estimated': None},
           'legGeometry': {'points': mapping.encode_polyline([[p['lon'], p['lat']] for p in places])}}
    return {'node': {'legs': [leg]}}


def _late(train, seconds):
    """`train` with live times `seconds` s off its timetable."""
    return {**train, 'arrivals': [t + seconds for t in train['arrivals']], 'departures': [t + seconds for t in train['departures']],
            'delays': [seconds] * len(train['delays'])}


def _bus_plan(train, a, b, late=0, source=None):
    """A day's plan where a bus runs SŽ's `train` from its stop `a` to `b`, arriving `late` s after the train would.
    `source` 'timetable': a bus of SŽ's replacement timetable, else one guessed from a notice (the train's live times)."""
    leaves, arrives = train['departures'][a:b + 1], [t + late for t in train['arrivals'][a:b + 1]]
    timed = [t + late for t in train['scheduledArrivals'][a:b + 1]]
    bus = {'id': 'IJPP:sub-bus', 'route': {'shortName': 'BUS 1', 'mode': 'BUS', 'gtfsId': 'IJPP:r-bus', 'agency': {'gtfsId': 'IJPP:1161'}},
           'stops': train['stops'][a:b + 1], 'departures': leaves, 'arrivals': arrives,
           'scheduledDepartures': train['scheduledDepartures'][a:b + 1], 'scheduledArrivals': timed,
           'delays': [None] * len(leaves), 'synthetic': True, 'source': source, 'serviceDate': '20261227'}
    section = {'start': leaves[0], 'end': arrives[-1], 'fromIndex': a, 'toIndex': b, 'busTripId': bus['id']}
    return {'sections': {train['id']: [section]}, 'by_id': {bus['id']: bus}, 'trips': {train['id']: [train]}, 'synthetic': [bus],
            'suppressed': {}, 'decided': {}}


def _calls(trip):
    return [(s['name'], datetime.fromtimestamp(t, journeys.LOCAL).strftime('%H:%M')) for s, t in zip(trip['stops'], trip['scheduledDepartures'])]


class TrainCopies(SimpleTestCase):
    def setUp(self):
        patch = mock.patch.dict(abroad._copies, clear=True)
        patch.start()
        self.addCleanup(patch.stop)

    def test_the_copy_keeps_only_the_run_abroad_from_szs_border_station(self):
        out = abroad.own_runs([_copy(), _sz()])
        self.assertEqual([t['id'] for t in out], ['IJPP:INTL-18', 'IJPP:496504'])
        self.assertEqual(_calls(out[0]), [('Jesenice', '20:41'), ('Villach Hauptbahnhof', '21:22')])
        whole = abroad.whole_run(out[1], abroad.legs_of('RG 18', out))  # SŽ's train still runs on to Villach
        self.assertEqual([r['name'] for r in whole['after']], ['Villach Hauptbahnhof'])

    def test_a_copy_without_the_border_station_still_joins_there(self):
        out = abroad.own_runs([_copy(('Ljubljana', '19:29'), ('Ljubljana Šiška', '19:33'), ('Villach Hauptbahnhof', '21:22')), _sz()])
        self.assertEqual(_calls(out[0]), [('Jesenice', '20:41'), ('Villach Hauptbahnhof', '21:22')])

    def test_the_part_coming_in_still_goes_where_szs_train_goes(self):
        sz = _run('IJPP:496499', 'RG 313', ('Jesenice', '11:00'), ('Ljubljana', '12:00'))
        copy = _copy(('Villach Hauptbahnhof', '10:10'), ('Jesenice', '10:55'), ('Ljubljana', '12:05'))
        copy = {**copy, 'route': {**copy['route'], 'shortName': 'RG 313'}}
        out = abroad.own_runs([copy, sz])
        self.assertEqual((_calls(out[0]), out[0]['to']), ([('Villach Hauptbahnhof', '10:10'), ('Jesenice', '11:00')], 'Ljubljana'))

    def test_minutes_after_midnight_that_sz_files_under_the_next_day(self):
        sz = _run('IJPP:496514', 'EN 415', ('Dobova', '00:05'), ('Zidani Most', '00:40'), ('Ljubljana', '01:30'))
        copy = _run('IJPP:INTL-415', 'EN 415', ('Zagreb', '23:30'), ('Dobova', '23:58'), ('Zidani Most', '24:35'), ('Ljubljana', '25:25'),
                    agency='IJPP:1161')  # SŽ's agency does not make an INTL run its own
        out = abroad.own_runs([sz, copy])
        self.assertEqual(out[0], sz)
        self.assertEqual(_calls(out[1]), [('Zagreb', '23:30'), ('Dobova', '00:05')])

    def test_a_cancelled_sz_train_does_not_live_on_as_its_copy(self):
        out = scheduled._one_each([_copy(), {**_sz(), 'canceled': True}])
        self.assertEqual([[s['name'] for s in t['stops']] for t in out], [['Jesenice', 'Villach Hauptbahnhof']])

    def test_other_runs_of_the_number_stay(self):
        reused = _copy(('Maribor', '07:00'), ('Pragersko', '07:20'), ('Graz Hauptbahnhof', '09:00'))  # the number, another train
        later = _copy(('Ljubljana', '21:29'), ('Jesenice', '22:31'), ('Villach Hauptbahnhof', '23:22'))
        onward = _copy(('Jesenice', '20:45'), ('Villach Hauptbahnhof', '21:22'))  # goes on from the border: one shared station
        second = _run('IJPP:2', 'RG 18', ('Ljubljana', '19:40'), ('Jesenice', '20:50'))  # a second real train, SŽ's own
        for other in (reused, later, onward, second):
            self.assertEqual(abroad.own_runs([_sz(), other]), [_sz(), other])

    def test_a_copy_whose_times_would_run_backwards_is_left_whole(self):
        copy = _copy(('Ljubljana', '19:29'), ('Jesenice', '20:11'), ('Villach Hauptbahnhof', '20:30'))  # leaves before SŽ arrives
        with self.assertLogs('prestop_api.abroad', 'WARNING'):
            self.assertEqual(abroad.own_runs([_sz(), copy]), [_sz(), copy])

    def test_boards_list_szs_row_and_the_onward_departure_where_it_ends(self):
        abroad.own_runs([_copy(), _sz()])

        def rows(stop):
            return [{'id': f'IJPP:INTL-18@{DAY}/0', 'tripId': 'IJPP:INTL-18', 'mode': 'rail', 'stopId': stop,
                     'scheduledAt': mapping.iso(DAY + 20 * 3600 + 31 * 60), 'effectiveAt': None}]

        names = {'lj': 'Ljubljana', 'je': 'Jesenice', 'vi': 'Villach Hauptbahnhof'}
        with mock.patch.object(sources, 'stop_names', return_value=names):
            self.assertEqual(sources._without_copies(rows('lj'), 'departure', None), [])
            self.assertEqual(sources._without_copies(rows('je'), 'arrival', None), [])
            onward = sources._without_copies(rows('je'), 'departure', None)
            self.assertEqual([r['scheduledAt'] for r in onward], [mapping.iso(DAY + 20 * 3600 + 41 * 60)])  # SŽ's time there
            self.assertEqual(sources._without_copies(rows('vi'), 'arrival', None), rows('vi'))

    def test_a_board_loads_the_day_of_a_foreign_leg_before_its_rows(self):
        with mock.patch.object(scheduled, 'plan_at') as load:
            sources._load_copy_days([{'serviceDay': DAY, 'trip': {'gtfsId': 'IJPP:496504'}}, {'trip': None}])
            load.assert_not_called()  # SŽ's own trains need no other day
            sources._load_copy_days([{'serviceDay': DAY, 'trip': {'gtfsId': 'IJPP:INTL-18'}}])
        self.assertEqual(datetime.fromtimestamp(load.call_args.args[0], journeys.LOCAL).date().isoformat(), '2026-12-27')

    def test_a_day_sz_does_not_run_the_train_keeps_the_copys_row(self):
        abroad.own_runs([_copy(), _sz()])
        alone = _run('IJPP:INTL-18', 'RG 18', ('Ljubljana', '19:29'), ('Jesenice', '20:31'), agency='IJPP:INTL-OBB', day=DAY + 86400)
        self.assertEqual(abroad.own_runs([alone]), [alone])
        self.assertFalse(abroad.listed_by_sz('IJPP:INTL-18', DAY + 86400, 'Ljubljana', 'departure'))
        abroad.own_runs([_copy()])  # the same day read again without SŽ's trip
        self.assertFalse(abroad.listed_by_sz('IJPP:INTL-18', DAY, 'Ljubljana', 'departure'))

    def _planned(self, to='Jesenice', day=DAY, end='20:31'):
        """OTP's connection riding the copy from Ljubljana."""
        iso = lambda t: datetime.fromtimestamp(day + int(t[:2]) * 3600 + int(t[3:]) * 60, journeys.LOCAL).isoformat()  # noqa: E731
        return {'node': {'legs': [{'mode': 'RAIL', 'transitLeg': True, 'route': {'gtfsId': 'r'},
                                   'trip': {'gtfsId': 'IJPP:INTL-18', 'departureStoptime': {'scheduledDeparture': 19 * 3600 + 29 * 60}},
                                   'from': {'name': 'Ljubljana', 'stop': {'gtfsId': 'x'}}, 'to': {'name': to, 'stop': {'gtfsId': 'y'}},
                                   'start': {'scheduledTime': iso('19:29'), 'estimated': None}, 'end': {'scheduledTime': iso(end), 'estimated': None}}]}}

    def test_the_planner_gives_szs_trip_times_and_stops_once(self):
        abroad.own_runs([_copy(), _sz()])
        ride = journeys.sz_times([self._planned()])[0]['node']['legs'][0]
        at = lambda stamp: datetime.fromisoformat(stamp).astimezone(journeys.LOCAL).strftime('%H:%M')  # noqa: E731
        self.assertEqual((ride['trip']['gtfsId'], at(ride['start']['scheduledTime']), at(ride['end']['scheduledTime'])),
                         ('IJPP:496504', '19:35', '20:41'))
        self.assertEqual(([p['name'] for p in ride['intermediatePlaces']], len(ride['trip']['stoptimes']), ride['to']['stop']['gtfsId']),
                         (['Ljubljana Šiška'], 3, 'IJPP:Jesenice'))
        own = {'node': {'legs': [ride]}}
        self.assertEqual(journeys.sz_times([self._planned(), own]), [own])  # SŽ's listing of it is already there
        bus = {'transitLeg': True, 'mode': 'BUS', 'trip': {'gtfsId': 'IJPP:bus'}, 'from': {'name': 'Jesenice'}, 'to': {'name': 'Bled'},
               'start': {'scheduledTime': datetime.fromtimestamp(DAY + 20 * 3600 + 35 * 60, journeys.LOCAL).isoformat()},
               'end': {'scheduledTime': datetime.fromtimestamp(DAY + 20 * 3600 + 50 * 60, journeys.LOCAL).isoformat()}}
        missed = self._planned()
        missed['node']['legs'].append(bus)
        self.assertEqual(journeys.sz_times([missed]), [])  # the bus the copy's time made has left

    def test_a_run_sz_files_as_two_trains_is_ridden_from_abroad(self):
        inland = _run('IJPP:2', 'RG 18', ('Jesenice', '20:41'), ('Ljubljana', '21:40'))
        onward = _run('IJPP:3', 'RG 18', ('Ljubljana', '21:45'), ('Ljubljana Šiška', '21:50'), ('Zidani Most', '22:40'))
        copy = _copy(('Villach Hauptbahnhof', '19:40'), ('Jesenice', '20:31'), ('Ljubljana', '21:40'), ('Zidani Most', '22:40'))
        abroad.own_runs([copy, inland, onward])
        ride = abroad.sz_ride(_ride('IJPP:INTL-18', 'RG 18', ('Villach Hauptbahnhof', '19:40'), ('Ljubljana', '21:40'))['node']['legs'][0])
        self.assertEqual((ride['from'], ride['to']), ('Jesenice', 'Ljubljana'))  # Jesenice is on SŽ's shorter trip only

    def test_each_day_has_szs_times_of_that_day(self):
        later = _run('IJPP:999', 'RG 18', ('Ljubljana', '19:45'), ('Jesenice', '20:55'), day=DAY + 86400)
        copy = _run('IJPP:INTL-18', 'RG 18', ('Ljubljana', '19:29'), ('Jesenice', '20:31'), agency='IJPP:INTL-OBB', day=DAY + 86400)
        abroad.own_runs([_copy(), _sz()])
        abroad.own_runs([copy, later])
        trip = lambda edge: journeys.sz_times([edge])[0]['node']['legs'][0]['trip']['gtfsId']  # noqa: E731
        self.assertEqual((trip(self._planned()), trip(self._planned(day=DAY + 86400))), ('IJPP:496504', 'IJPP:999'))

    def test_no_journey_on_a_copy_of_a_cancelled_train(self):
        abroad.own_runs([_copy(), {**_sz(), 'canceled': True}])
        self.assertEqual(journeys.sz_times([self._planned()]), [])

    def test_no_journey_abroad_on_the_copy_over_a_stretch_szs_train_does_by_bus(self):
        abroad.own_runs([_copy(), _sz()])
        edge = self._planned(to='Villach Hauptbahnhof', end='21:22')
        asked = []

        def replaced(leg, m, plan_for):
            asked.append((leg['tripId'], leg['origin']['name'], leg['destination']['name'], m['tripStart']))
            return plan_for == 'bus'

        with mock.patch.object(journeys.journey_legs, 'replaced', replaced):
            self.assertEqual(journeys.sz_times([edge], 'bus'), [])
            self.assertEqual(len(journeys.sz_times([edge], 'train')), 1)
        self.assertEqual(asked[0], ('IJPP:496504', 'Ljubljana', 'Jesenice', 19 * 3600 + 35 * 60))

    def test_coaches_of_a_night_train_are_paired_across_service_days(self):
        def run(trip_id, name, calls, day=DAY):
            trip = _run(trip_id, name, *calls, day=day)
            for stop in trip['stops']:
                if stop['name'] in ('Zürich HB', 'Zagreb'):
                    stop['gtfsId'] = f'IJPP:INTL-8100{len(stop["name"]):03}'
            return trip

        trips = [run('IJPP:INTL-1', 'EN 40465', [('Zürich HB', '20:40'), ('Jesenice', '30:42')], day=DAY - 86400),
                 run('IJPP:496514', 'EN 415', [('Jesenice', '06:53'), ('Dobova', '10:03')]),
                 run('IJPP:INTL-2', 'EN 40465', [('Dobova', '10:05'), ('Zagreb', '10:30')])]
        with mock.patch.dict(abroad._carriers, clear=True), mock.patch.dict(abroad._feed_ends, clear=True):
            abroad.learn(trips)
            self.assertEqual(abroad._carriers, {'40465': '415'})


class CopyAroundABus(SimpleTestCase):
    """A ride that stays on a foreign copy across a stretch SŽ does by bus (abroad.sz_parts)."""

    def setUp(self):
        for patch in (mock.patch.dict(abroad._copies, clear=True), mock.patch.object(trainlive, 'trip_updates', return_value={}),
                      mock.patch.object(trainlive, 'live_bus', return_value=None),
                      mock.patch.object(scheduled, 'road_shape_of', return_value=None),
                      mock.patch.object(journeys.predictions, 'annotate'), mock.patch.object(journeys.predictions, 'note_pattern'),
                      mock.patch.object(journeys.predictions, 'stay_info', return_value=None)):
            patch.start()
            self.addCleanup(patch.stop)

    def journeys(self, edge, plan, plan_for=None):
        leg = edge['node']['legs'][0]
        ends = [{'name': p['name'], 'latitude': p['lat'], 'longitude': p['lon']} for p in (leg['from'], leg['to'])]
        req = journeys.parse_request({'origin': ends[0], 'destination': ends[1], 'dateTime': _iso('08:00'), 'timeMode': 'departAt',
                                      'modes': ['walk', 'rail']}, False)
        return journeys.build_journeys({'planConnection': {'edges': [edge]}}, req, [], plan_for=plan_for or (lambda when: plan))

    def assert_rides(self, journey, *expected):
        at = lambda stamp: datetime.fromisoformat(stamp).astimezone(journeys.LOCAL).strftime('%H:%M')  # noqa: E731
        self.assertEqual([(l['mode'], l['origin']['name'], at(l['scheduledDeparture']), l['destination']['name'], at(l['scheduledArrival']))
                          for l in journey['legs'] if l['mode'] != 'walk'], list(expected))
        self.assertEqual((journey['transferCount'], [t.get('held') for t in journey['transfers']]), (0, [True] * (len(expected) - 1)))

    def test_boarding_in_slovenia_the_bus_goes_in_and_the_train_runs_on_abroad_as_one_ride(self):
        sz = _sz()
        abroad.own_runs([_copy(), sz])
        edge = _ride('IJPP:INTL-18', 'RG 18', ('Ljubljana', '19:29'), ('Ljubljana Šiška', '19:33'), ('Jesenice', '20:31'),
                     ('Villach Hauptbahnhof', '21:22'))
        [journey] = self.journeys(edge, _bus_plan(sz, 0, 1))
        self.assert_rides(journey, ('bus', 'Ljubljana', '19:35', 'Ljubljana Šiška', '19:38'),
                          ('rail', 'Ljubljana Šiška', '19:38', 'Villach Hauptbahnhof', '21:22'))
        train = journey['legs'][-1]
        self.assertEqual((train['tripId'], *([round(v, 3) for v in train['geometry'][i]] for i in (0, -1))),
                         ('IJPP:496504', [14.48, 46.07], [13.85, 46.61]))

    def test_boarding_abroad_the_bus_takes_over_at_the_end(self):
        sz = _run('IJPP:496499', 'RG 313', ('Jesenice', '11:00'), ('Ljubljana Šiška', '11:57'), ('Ljubljana', '12:00'))
        calls = (('Villach Hauptbahnhof', '10:10'), ('Jesenice', '10:55'), ('Ljubljana Šiška', '11:55'), ('Ljubljana', '12:05'))
        copy = _copy(*calls)
        abroad.own_runs([{**copy, 'route': {**copy['route'], 'shortName': 'RG 313'}}, sz])
        [journey] = self.journeys(_ride('IJPP:INTL-18', 'RG 313', *calls), _bus_plan(sz, 1, 2))
        self.assert_rides(journey, ('rail', 'Villach Hauptbahnhof', '10:10', 'Ljubljana Šiška', '11:57'),
                          ('bus', 'Ljubljana Šiška', '11:57', 'Ljubljana', '12:00'))

    def test_across_slovenia_from_abroad_to_abroad(self):
        sz = _run('IJPP:7', 'RG 18', ('Jesenice', '10:00'), ('Ljubljana Šiška', '11:00'), ('Dobova', '12:30'))
        calls = (('Villach Hauptbahnhof', '09:00'), ('Jesenice', '09:55'), ('Ljubljana Šiška', '10:55'), ('Dobova', '12:25'), ('Zagreb', '13:10'))
        abroad.own_runs([_copy(*calls), sz])
        [journey] = self.journeys(_ride('IJPP:INTL-18', 'RG 18', *calls), _bus_plan(sz, 0, 1))
        self.assert_rides(journey, ('rail', 'Villach Hauptbahnhof', '09:00', 'Jesenice', '10:00'),
                          ('bus', 'Jesenice', '10:00', 'Ljubljana Šiška', '11:00'), ('rail', 'Ljubljana Šiška', '11:00', 'Zagreb', '13:10'))

    def test_a_bus_up_to_the_border_is_a_change_to_the_train_there(self):
        sz = _sz()
        abroad.own_runs([_copy(), sz])
        edge = _ride('IJPP:INTL-18', 'RG 18', ('Ljubljana', '19:29'), ('Ljubljana Šiška', '19:33'), ('Jesenice', '20:31'),
                     ('Villach Hauptbahnhof', '21:22'))
        [journey] = self.journeys(edge, _bus_plan(sz, 1, 2))
        self.assert_rides(journey, ('rail', 'Ljubljana', '19:35', 'Ljubljana Šiška', '19:38'),
                          ('bus', 'Ljubljana Šiška', '19:38', 'Jesenice', '20:41'), ('rail', 'Jesenice', '20:41', 'Villach Hauptbahnhof', '21:22'))

    def test_no_journey_when_it_cannot_be_cut_or_the_bus_misses_the_train(self):
        sz = _sz()
        abroad.own_runs([_copy(), sz])
        calls = (('Ljubljana', '19:29'), ('Ljubljana Šiška', '19:33'), ('Villach Hauptbahnhof', '21:22'))  # no border station
        self.assertEqual(self.journeys(_ride('IJPP:INTL-18', 'RG 18', *calls), _bus_plan(sz, 0, 1)), [])
        calls = (*calls[:2], ('Jesenice', '20:31'), calls[2])
        self.assertEqual(self.journeys(_ride('IJPP:INTL-18', 'RG 18', *calls), _bus_plan(sz, 1, 2, late=600)), [])

    def test_the_parts_keep_no_estimate_of_another_station(self):
        abroad.own_runs([_copy(), _sz()])
        leg = _ride('IJPP:INTL-18', 'RG 18', ('Ljubljana', '19:29'), ('Jesenice', '20:31'), ('Villach Hauptbahnhof', '21:22'))['node']['legs'][0]
        leg['start']['estimated'], leg['end']['estimated'] = {'time': _iso('19:33')}, {'time': _iso('21:27')}
        home, out = abroad.sz_parts(leg)
        self.assertEqual((home['end']['estimated'], out['start']['estimated'], out['end']['estimated']), (None, None, {'time': _iso('21:27')}))
        self.assertEqual((home['duration'], out['duration']), (66 * 60, 41 * 60))

    def test_a_late_or_early_train_is_still_itself_across_the_cut(self):
        calls = (('Ljubljana', '19:29'), ('Ljubljana Šiška', '19:33'), ('Jesenice', '20:31'), ('Villach Hauptbahnhof', '21:22'))
        abroad.own_runs([_copy(), _sz()])
        for source in (None, 'timetable'):  # a bus guessed from a notice, and one of SŽ's replacement timetable
            with self.subTest(source=source):
                [journey] = self.journeys(_ride('IJPP:INTL-18', 'RG 18', *calls), _bus_plan(_late(_sz(), 300), 0, 1, source=source))
                self.assertEqual([l['mode'] for l in journey['legs'] if l['mode'] != 'walk'], ['bus', 'rail'])
        sz = _run('IJPP:496499', 'RG 313', ('Jesenice', '11:00'), ('Ljubljana Šiška', '11:57'), ('Ljubljana', '12:00'))
        calls = (('Villach Hauptbahnhof', '10:10'), ('Jesenice', '10:55'), ('Ljubljana Šiška', '11:55'), ('Ljubljana', '12:05'))
        copy = _copy(*calls)
        abroad.own_runs([{**copy, 'route': {**copy['route'], 'shortName': 'RG 313'}}, sz])
        for source in (None, 'timetable'):
            with self.subTest(source=source, coming=True):
                [journey] = self.journeys(_ride('IJPP:INTL-18', 'RG 313', *calls), _bus_plan(_late(sz, -60), 1, 2, source=source))
                self.assertEqual([l['mode'] for l in journey['legs'] if l['mode'] != 'walk'], ['rail', 'bus'])

    def test_boarded_abroad_hours_before_szs_train_starts_the_bus_is_that_days(self):
        sz = _run('IJPP:496499', 'RG 313', ('Jesenice', '16:00'), ('Ljubljana Šiška', '16:57'), ('Ljubljana', '17:00'))
        calls = (('Villach Hauptbahnhof', '08:20'), ('Jesenice', '15:55'), ('Ljubljana Šiška', '16:55'), ('Ljubljana', '17:05'))
        copy = _copy(*calls)
        abroad.own_runs([{**copy, 'route': {**copy['route'], 'shortName': 'RG 313'}}, sz])
        plan = _bus_plan(sz, 1, 2)
        today = lambda when: plan if datetime.fromtimestamp(when, journeys.LOCAL).day == 27 else {}  # noqa: E731
        [journey] = self.journeys(_ride('IJPP:INTL-18', 'RG 313', *calls), plan, today)
        self.assertEqual([l['mode'] for l in journey['legs'] if l['mode'] != 'walk'], ['rail', 'bus'])

    def test_the_bus_of_a_train_to_abroad_has_no_domestic_price_of_its_own(self):
        sz = _sz()
        abroad.own_runs([_copy(), sz])
        edge = _ride('IJPP:INTL-18', 'RG 18', ('Ljubljana', '19:29'), ('Ljubljana Šiška', '19:33'), ('Jesenice', '20:31'),
                     ('Villach Hauptbahnhof', '21:22'))
        for a, b in ((0, 1), (1, 2)):  # the bus first; a domestic train and then the bus to the border
            [journey] = self.journeys(edge, _bus_plan(sz, a, b))
            priced = pricing.price_journey(journey, None)
            self.assertEqual({l['price']['amountCents'] for l in priced['legs'] if l['mode'] != 'walk'}, {None})
            self.assertNotIn('tips', priced['price'])

    def test_no_leg_after_the_bus_shows_the_track_of_the_station_before_it(self):
        sz = _sz()
        abroad.own_runs([_copy(), sz])
        edge = _ride('IJPP:INTL-18', 'RG 18', ('Ljubljana', '19:29'), ('Ljubljana Šiška', '19:33'), ('Jesenice', '20:31'),
                     ('Villach Hauptbahnhof', '21:22'))
        edge['node']['legs'][0]['from']['stop']['platformCode'] = '7'
        [journey] = self.journeys(edge, _bus_plan(sz, 0, 1))
        self.assertEqual([l.get('platform') for l in journey['legs'] if l['mode'] == 'rail'], [None])
