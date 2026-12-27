"""One train the gateway lists twice (abroad.own_runs): SŽ's own trip and the run of a foreign operator's feed."""
from datetime import datetime
from unittest import mock

from django.test import SimpleTestCase

from prestop_api import abroad, journeys, mapping, scheduled, sources

DAY = 1_798_326_000  # 27 Dec 2026, local midnight


def _stop(name):
    return {'gtfsId': f'IJPP:{name}', 'name': name, 'lat': 46.0, 'lon': 14.5}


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
        with mock.patch.object(sources, 'stop_names', return_value=names), mock.patch.object(scheduled, 'plan_at') as load:
            self.assertEqual(sources._without_copies(rows('lj'), 'departure', None), [])
            self.assertEqual(sources._without_copies(rows('je'), 'arrival', None), [])
            onward = sources._without_copies(rows('je'), 'departure', None)
            self.assertEqual([r['scheduledAt'] for r in onward], [mapping.iso(DAY + 20 * 3600 + 41 * 60)])  # SŽ's time there
            self.assertEqual(sources._without_copies(rows('vi'), 'arrival', None), rows('vi'))
        self.assertEqual(datetime.fromtimestamp(load.call_args.args[0], journeys.LOCAL).date().isoformat(), '2026-12-27')  # that day's first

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
