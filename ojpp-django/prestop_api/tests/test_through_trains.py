"""One train stays one train across borders (abroad.same_train, journeys.through_trains, the rail-only filter).
Cases from the 29 December 2026 timetable."""
from datetime import date, datetime
from unittest import mock

from django.test import SimpleTestCase

from prestop_api import abroad, journeys, leg_alerts, pricing, scheduled, trips
from prestop_push import watcher
from prestop_api.sources import routes
from prestop_api.upstream import Snapshot

JESENICE = ('Jesenice', 'IJPP:1122950')
DOBOVA = ('Dobova', 'IJPP:1122711')
MARIBOR = ('Maribor', 'IJPP:1122913')
LJUBLJANA = ('Ljubljana', 'IJPP:1122804')
SENTILJ = ('Šentilj', 'IJPP:1123109')
VILLA_OPICINA = ('Villa Opicina', 'IJPP:INTL-8300200')
SEZANA = ('Sežana', 'IJPP:1122995')
ZURICH = ('Zürich HB', 'IJPP:INTL-8503000')
ZAGREB = ('Zagreb Glavni kolodvor', 'IJPP:INTL-7800020')
WIEN = ('Wien Hbf', 'IJPP:INTL-8103000')


def _at(hhmm: str, day: int = 29) -> str:
    return datetime.fromisoformat(f'2026-12-{day:02d}T{hhmm}:00+01:00').isoformat()


def _leg(name: str, origin: tuple, destination: tuple, leaves: str, arrives: str, mode: str = 'rail', **more) -> dict:
    return {'id': f'{name}-{leaves}', 'mode': mode, 'routeName': name, 'tripId': f'IJPP:{name}-{origin[1]}', 'routeId': f'IJPP:r-{name}-{origin[1]}',
            'operatorId': 'IJPP:1161', 'headsign': destination[0], 'origin': {'name': origin[0], 'stopId': origin[1]},
            'destination': {'name': destination[0], 'stopId': destination[1]},
            'scheduledDeparture': _at(leaves), 'scheduledArrival': _at(arrives), 'effectiveDeparture': _at(leaves), 'effectiveArrival': _at(arrives),
            'geometry': [[14.0, 46.0], [14.5, 46.0]], 'stopCount': 3, 'canceled': False, 'alertIds': [], **more}


def _meta(*legs: dict) -> list[dict]:
    return [{'transit': leg['mode'] != 'walk', 'duration': 0, 'realtime': False, 'held': False} for leg in legs]


def _merge(*legs: dict) -> list[dict]:
    return journeys.through_trains(list(legs), _meta(*legs))[0]


class OneTrainTests(SimpleTestCase):
    def setUp(self):
        for table in (abroad._feed_ends, abroad._carriers):
            patcher = mock.patch.dict(table, clear=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_train_split_at_the_border_is_one_ride(self):
        first = _leg('EC 115', LJUBLJANA, DOBOVA, '16:00', '18:43', alertIds=['a'])
        abroad_part = _leg('EC 115', DOBOVA, ZAGREB, '18:43', '19:25', operatorId='IJPP:INTL-HZPP', alertIds=['a', 'b'], geometry=[[14.5, 46.0], [15.9, 45.8]])
        [ride] = _merge(first, abroad_part)
        self.assertEqual((ride['origin']['name'], ride['destination']['name']), ('Ljubljana', 'Zagreb Glavni kolodvor'))
        self.assertEqual((ride['scheduledDeparture'], ride['scheduledArrival']), (_at('16:00'), _at('19:25')))
        self.assertEqual(ride['tripId'], first['tripId'])  # SŽ's trip, with its live times
        self.assertEqual((ride['stopCount'], ride['alertIds']), (6, ['a', 'b']))
        self.assertEqual(ride['geometry'], [[14.0, 46.0], [14.5, 46.0], [15.9, 45.8]])

    def test_the_saved_trip_is_slovenias_even_when_the_ride_starts_abroad(self):
        abroad_part = _leg('EC 79', WIEN, MARIBOR, '15:53', '19:30')
        home = _leg('EC 79', MARIBOR, DOBOVA, '19:35', '21:54')
        [ride] = _merge(abroad_part, home)
        self.assertEqual((ride['tripId'], ride['routeId'], ride['origin']['name']), (home['tripId'], home['routeId'], 'Wien Hbf'))

    def test_a_minutes_stand_at_a_station_of_two_platforms(self):
        step = _leg('', SEZANA, SEZANA, '07:41', '07:42', mode='walk')
        [ride] = _merge(_leg('RG 1824', LJUBLJANA, SEZANA, '05:38', '07:41'), step, _leg('R 1824', SEZANA, VILLA_OPICINA, '07:42', '07:52'))
        self.assertEqual(ride['destination']['name'], 'Villa Opicina')

    def test_a_split_between_two_stations_at_home_needs_a_train_that_runs_abroad(self):
        legs = (_leg('EC 70', LJUBLJANA, MARIBOR, '15:50', '18:13'), _leg('EC 70', MARIBOR, SENTILJ, '18:30', '18:45'))
        self.assertEqual(len(_merge(*legs)), 2)
        with mock.patch.dict(abroad._feed_ends, {'70': (None, 'Dunaj / Wien')}):
            self.assertEqual(len(_merge(*legs)), 1)

    def test_a_real_change_stays_a_change(self):
        first = _leg('LPV 2680', LJUBLJANA, SEZANA, '16:08', '18:18')
        for then in (_leg('R 1804', SEZANA, VILLA_OPICINA, '19:28', '19:37'),  # another train
                     _leg('LPV 2680', SEZANA, VILLA_OPICINA, '19:28', '19:37'),  # over an hour later
                     _leg('LPV 2680', DOBOVA, ZAGREB, '18:30', '19:00'),  # another station
                     _leg('LPV 2680', SEZANA, VILLA_OPICINA, '18:20', '18:30', canceled=True),
                     _leg('LPV 2680', SEZANA, VILLA_OPICINA, '18:20', '18:30', mode='bus', replacement=True)):
            self.assertEqual(len(_merge(first, then)), 2, then['routeName'])

    def test_through_coaches_stay_one_ride_and_say_which_train_carries_them(self):
        legs = (_leg('EN 40465', ZURICH, JESENICE, '01:00', '06:42'), _leg('EN 415', JESENICE, DOBOVA, '06:53', '09:53'),
                _leg('EN 40237', DOBOVA, ZAGREB, '10:05', '10:30'))
        with mock.patch.dict(abroad._carriers, {'40465': '415', '40237': '415'}):
            [ride] = _merge(*legs)
        self.assertEqual((ride['routeName'], ride['destination']['name'], ride['coachTrain']), ('EN 40465', 'Zagreb Glavni kolodvor', 'EN 415'))
        self.assertEqual(ride['tripId'], legs[1]['tripId'])
        [journey] = leg_alerts.add_notices([{'legs': [ride]}], [], 'en')
        self.assertEqual(journey['legs'][0]['notices'], [{'kind': 'other', 'text': 'Stay in your coach: across Slovenia it runs as EN 415'}])
        self.assertNotIn('coachTrain', journey['legs'][0])

    def test_the_train_itself_has_no_coach_notice(self):
        with mock.patch.dict(abroad._carriers, {'40237': '415'}):
            [ride] = _merge(_leg('EN 415', LJUBLJANA, DOBOVA, '08:10', '09:53'), _leg('EN 40237', DOBOVA, ZAGREB, '10:05', '10:30'))
        self.assertNotIn('coachTrain', ride)

    def test_a_train_abroad_has_no_domestic_price(self):
        self.assertEqual(pricing.system_of(_leg('EC 115', LJUBLJANA, ZAGREB, '16:00', '19:25')), 'unknown')
        self.assertEqual(pricing.system_of(_leg('LPV 2680', LJUBLJANA, SEZANA, '16:08', '18:18')), 'ijpp')


class ForeignOperatorTests(SimpleTestCase):
    ROUTES = {'IJPP:1': {'agencyId': 'IJPP:1161', 'mode': 'RAIL'}, 'IJPP:2': {'agencyId': 'IJPP:INTL-OBB', 'mode': 'RAIL'},
              'IJPP:3': {'agencyId': 'IJPP:INTL-HZPP', 'mode': 'RAIL'}, 'LPP:6': {'agencyId': 'LPP:1', 'mode': 'BUS'}}

    def _agencies(self, modes: list[str], operators: list[str]) -> list[str]:
        req = journeys.parse_request({'origin': {'name': 'Ljubljana', 'latitude': 46.06, 'longitude': 14.51},
                                      'destination': {'name': 'Villach', 'latitude': 46.62, 'longitude': 13.85},
                                      'dateTime': _at('06:00'), 'timeMode': 'departAt', 'modes': modes, 'operators': operators}, False)
        with mock.patch.object(routes, '_snap', Snapshot(self.ROUTES, 0)):
            filters = journeys.otp_variables(req)['preferences']['transit'].get('filters')
        return filters[0]['include'][0]['agencies'] if filters else []

    def test_rail_only_takes_every_operators_train(self):
        self.assertEqual(self._agencies(['rail'], []), ['IJPP:1161', 'IJPP:INTL-HZPP', 'IJPP:INTL-OBB'])

    def test_choosing_sz_keeps_its_trains_abroad(self):
        self.assertEqual(self._agencies(['rail'], ['IJPP:1161']), ['IJPP:1161', 'IJPP:INTL-HZPP', 'IJPP:INTL-OBB'])
        self.assertEqual(self._agencies(['rail', 'bus'], ['IJPP:1161']), ['IJPP:1161', 'IJPP:INTL-HZPP', 'IJPP:INTL-OBB'])

    def test_another_choice_is_left_as_it_is(self):
        self.assertEqual(self._agencies(['rail', 'bus'], ['LPP:1']), ['LPP:1'])
        self.assertEqual(self._agencies(['rail', 'bus'], []), [])


def _stop(stop: tuple, lon: float) -> dict:
    return {'name': stop[0], 'gtfsId': stop[1], 'lat': 46.0, 'lon': lon}


def _run(trip_id: str, name: str, day: int, *calls: tuple) -> dict:
    """A timetable trip (scheduled._trips_for) of service day `day` December: `calls` are (stop, longitude, 'HH:MM')."""
    start = abroad.service_day_of(date(2026, 12, day))
    at = [start + int(t[:2]) * 3600 + int(t[3:]) * 60 for _, _, t in calls]
    return {'id': trip_id, 'pattern': None, 'route': {'shortName': name, 'mode': 'RAIL', 'gtfsId': f'r-{trip_id}', 'agency': {'gtfsId': 'IJPP:1161'}},
            'stops': [_stop(s, lon) for s, lon, _ in calls], 'serviceDay': start, 'arrivals': at, 'departures': at, 'delays': [None] * len(at),
            'scheduledArrivals': at, 'scheduledDepartures': at}


MUNICH = ('München Hbf', 'IJPP:INTL-8000261')
SALZBURG = ('Salzburg Hbf', 'IJPP:INTL-8100002')
STUTTGART = ('Stuttgart Hbf', 'IJPP:INTL-8000096')
SEVNICA = ('Sevnica', 'IJPP:1123000')


class WholeRunTests(SimpleTestCase):
    def setUp(self):
        for table in (abroad._feed_ends, abroad._carriers, abroad._copies):
            patcher = mock.patch.dict(table, clear=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(trips, 'road_shape', side_effect=lambda raw, stops, *a, **k: ([[s['lon'], s['lat']] for s in stops], True))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _ec115(self, day: int = 29) -> list[dict]:
        # The gateway's copy of EC 115, cut: both pieces keep its id (abroad.own_runs).
        return [{**_run('IJPP:INTL-115', 'EC 115', day, (MUNICH, 11.5, '10:16'), (JESENICE, 14.06, '15:30')), 'cut': True},
                _run('IJPP:496510', 'EC 115', day, (JESENICE, 14.06, '15:35'), (SEVNICA, 15.3, '18:00'), (DOBOVA, 15.66, '18:43')),
                {**_run('IJPP:INTL-115', 'EC 115', day, (DOBOVA, 15.66, '18:50'), (ZAGREB, 15.98, '19:25')), 'cut': True}]

    def _page(self, run: dict, legs: list[dict], **more) -> dict:
        """The trip build_trip gives for `run`, before whole_trip: its own stops, the other legs as rows."""
        whole = abroad.whole_run(run, legs)
        stops = [{'stopId': s['gtfsId'], 'name': s['name'], 'latitude': s['lat'], 'longitude': s['lon'], 'distance': i * 1000.0,
                  'scheduledArrival': trips.mapping.iso(at), 'scheduledDeparture': trips.mapping.iso(at), 'effectiveArrival': None,
                  'effectiveDeparture': None, 'canceled': False} for i, (s, at) in enumerate(zip(run['stops'], run['scheduledArrivals']))]
        return {'id': run['id'], 'routeName': run['route']['shortName'], 'serviceDate': '2026-12-29', 'stops': stops,
                'stopsBefore': whole['before'], 'stopsAfter': whole['after'], 'length': (len(stops) - 1) * 1000.0,
                'geometry': [[s['lon'], s['lat']] for s in run['stops']], **more}

    def _whole(self, page: dict, days: dict[int, list], **kwargs) -> dict:
        with mock.patch.object(scheduled, 'loaded_trips', side_effect=lambda d: days.get(d.day, [])):
            return trips.whole_trip(page, **kwargs)

    def test_a_cut_copys_two_pieces_both_stay(self):
        legs = self._ec115()
        whole = abroad.whole_run(legs[1], legs)
        self.assertEqual(([r['name'] for r in whole['before']], [r['name'] for r in whole['after']]), (['München Hbf'], ['Zagreb Glavni kolodvor']))

    def test_the_train_page_is_the_whole_run_and_its_whole_route(self):
        legs = self._ec115()
        with mock.patch.dict(abroad._feed_ends, {'115': ('München', 'Zagreb')}):
            page = self._page(legs[1], legs, longName='München – Zagreb', replacedSections=[{'fromIndex': 0, 'toIndex': 1, 'busTripId': 'b'}])
            trip = self._whole(page, {29: legs})
        self.assertEqual([s['name'] for s in trip['stops']], ['München Hbf', 'Jesenice', 'Sevnica', 'Dobova', 'Zagreb Glavni kolodvor'])
        self.assertNotIn('stopsBefore', trip)
        self.assertNotIn('stopsAfter', trip)
        self.assertEqual([p[0] for p in trip['geometry']], [11.5, 14.06, 15.3, 15.66, 15.98])
        distances = [s['distance'] for s in trip['stops']]
        self.assertEqual(distances, sorted(distances))
        self.assertLessEqual(distances[-1], trip['length'] + 1)
        self.assertEqual([(s.get('abroad', False), s.get('country')) for s in trip['stops']][::4], [(True, 'DE'), (True, 'HR')])
        self.assertEqual(trip['replacedSections'], [{'fromIndex': 1, 'toIndex': 2, 'busTripId': 'b'}])
        # The border station: in by the leg before, out by the leg after.
        jesenice, dobova = trip['stops'][1], trip['stops'][3]
        self.assertEqual((jesenice['scheduledArrival'], jesenice['scheduledDeparture']), (_utc('15:30'), _utc('15:35')))
        self.assertEqual((dobova['scheduledArrival'], dobova['scheduledDeparture']), (_utc('18:43'), _utc('18:50')))

    def test_a_trip_sent_without_its_line_has_the_distances_of_the_line_it_is_drawn_on(self):
        legs = self._ec115()
        track = [[11.5, 48.1], [13.0, 47.0], [14.06, 46.4], [15.3, 46.0], [15.66, 45.9], [15.98, 45.8]]
        with mock.patch.dict(abroad._feed_ends, {'115': ('München', 'Zagreb')}), \
                mock.patch.object(trips, '_one_run', return_value=track):
            drawn = self._whole(self._page(legs[1], legs), {29: legs})
            page = self._page(legs[1], legs)
            line, page['geometry'] = page['geometry'], []
            bare = self._whole(page, {29: legs}, line=line)
        self.assertEqual(bare['geometry'], [])
        self.assertEqual([s['distance'] for s in bare['stops']], [s['distance'] for s in drawn['stops']])
        self.assertEqual(bare['length'], drawn['length'])

    def test_through_coaches_with_two_days_of_trains_in_memory(self):
        # The carrier found may be yesterday's run of the train: today's run must still get its whole way.
        def day(d):
            return [_run('IJPP:INTL-z', 'EN 40414', d, (ZAGREB, 15.98, '19:22'), (DOBOVA, 15.66, '19:47')),
                    _run('IJPP:496513', 'EN 414', d, (DOBOVA, 15.66, '20:02'), (JESENICE, 14.06, '23:14')),
                    _run('IJPP:INTL-v', 'EN 40414', d, (JESENICE, 14.06, '23:17'), (ZURICH, 8.54, '33:20'))]
        days = {28: day(28), 29: day(29)}
        with mock.patch.dict(abroad._feed_ends, {'40414': ('Zagreb', 'Zürich')}), mock.patch.dict(abroad._carriers, {'40414': '414'}):
            page = self._page(days[29][1], [days[29][0], days[29][1], days[29][2]])
            trip = self._whole(page, days, route_name='EN 40414')
        self.assertEqual([s['name'] for s in trip['stops']], ['Zagreb Glavni kolodvor', 'Dobova', 'Jesenice', 'Zürich HB'])
        self.assertEqual(trip['stops'][0]['scheduledDeparture'], _utc('19:22'))

    def test_a_train_that_stays_at_home_is_left_alone(self):
        page = {'id': 'IJPP:1', 'routeName': 'LPV 2680', 'stops': []}
        self.assertEqual(trips.whole_trip(dict(page)), page)

    def test_a_border_station_takes_no_live_time_from_the_other_leg(self):
        legs = self._ec115()
        page = self._page(legs[1], legs, realtime=True)
        for stop in page['stops']:
            stop['effectiveArrival'] = stop['effectiveDeparture'] = stop['scheduledArrival']  # SŽ's leg live, on time
        dobova = self._whole(page, {29: legs})['stops'][3]
        self.assertEqual((dobova['effectiveArrival'], dobova['effectiveDeparture']), (_utc('18:43'), None))  # not 7 min early

    def test_a_late_train_has_not_left_its_border_station_before_it_came(self):
        legs = self._ec115()
        page = self._page(legs[1], legs, realtime=True)
        for stop in page['stops']:
            stop['effectiveArrival'] = stop['effectiveDeparture'] = trips.mapping.iso(
                trips.datetime.fromisoformat(stop['scheduledArrival']).timestamp() + 2400)
        dobova = self._whole(page, {29: legs})['stops'][3]
        self.assertEqual((dobova['effectiveArrival'], dobova['effectiveDeparture']), (_utc('19:23'), _utc('19:23')))

    def test_live_times_on_another_leg_make_the_trip_live(self):
        legs = self._ec115()
        legs[0] = {**legs[0], 'delays': [300, 300], 'arrivals': [t + 300 for t in legs[0]['scheduledArrivals']],
                   'departures': [t + 300 for t in legs[0]['scheduledDepartures']]}
        self.assertTrue(self._whole(self._page(legs[1], legs, realtime=False), {29: legs})['realtime'])

    def test_a_copys_id_on_a_later_day_waits_for_that_days_timetable(self):
        with mock.patch.object(scheduled, 'service_day', return_value=date(2026, 12, 27)), \
                mock.patch.object(scheduled.timetable, 'wait') as today, mock.patch.object(scheduled, 'day_timetable') as other:
            trips.leg_ids(['IJPP:INTL-115'], date(2026, 12, 31))
        today.assert_not_called()
        other.assert_called_once_with(date(2026, 12, 31))

    def test_a_night_trains_copy_filed_under_another_day_keeps_its_own_id(self):
        abroad._copies[('IJPP:INTL-415', abroad.service_day_of(date(2026, 12, 29)))] = {'sz': 'IJPP:496514', 'shift': 86400}
        self.assertIsNone(abroad.sz_trip('IJPP:INTL-415', date(2026, 12, 29)))

    def test_push_never_names_another_country_for_a_stop_it_cannot_find(self):
        watch = mock.Mock(trip_ids=['t'], stop_id='IJPP:gone')
        stop = {'stopId': 'IJPP:INTL-8000261', 'name': 'München Hbf', 'abroad': True, 'scheduledDeparture': _at('10:16')}
        self.assertIsNone(watcher.trip_state(watch, {'t': {'stops': [stop]}}))

    def test_push_loads_the_timetable_before_it_builds_a_train(self):
        found = {'IJPP:496510': {'static': {'mode': 'rail'}}}
        with mock.patch.object(trips, 'load_trips', return_value=found), mock.patch.object(trips, 'build_trip', return_value={'stops': []}), \
                mock.patch.object(scheduled.timetable, 'wait') as wait:
            watcher.load_trips(['IJPP:496510'])
        wait.assert_called_once()

    def test_a_copys_id_loads_szs_run(self):
        abroad._copies[('IJPP:INTL-115', abroad.service_day_of(date(2026, 12, 29)))] = {'sz': 'IJPP:496510'}
        with mock.patch.object(scheduled.timetable, 'wait'), mock.patch.object(scheduled, 'day_timetable'):
            found = trips.leg_ids(['IJPP:INTL-115', 'IJPP:496510', 'IJPP:INTL-4'], date(2026, 12, 29))
        self.assertEqual(found, {'IJPP:INTL-115': 'IJPP:496510', 'IJPP:496510': 'IJPP:496510', 'IJPP:INTL-4': 'IJPP:INTL-4'})


def _utc(hhmm: str) -> str:
    return trips.mapping.iso(datetime.fromisoformat(_at(hhmm)).timestamp())


class FollowedTrainTests(SimpleTestCase):
    def setUp(self):
        for table in (abroad._feed_ends, abroad._carriers, abroad._home):
            patcher = mock.patch.dict(table, clear=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _vehicle(self, trip_id: str, mode: str = 'rail') -> dict:
        feed, local = trip_id.split(':', 1)
        return {'id': f'{feed}:scheduled-{local}', 'tripId': trip_id, 'routeId': f'r-{trip_id}', 'mode': mode}

    def test_a_train_abroad_keeps_the_id_it_had_at_home(self):
        legs = [_run('IJPP:496504', 'RG 18', 29, (LJUBLJANA, 14.5, '19:35'), (JESENICE, 14.06, '20:41')),
                _run('IJPP:INTL-18', 'RG 18', 29, (JESENICE, 14.06, '20:41'), (('Villach Hbf', 'IJPP:INTL-8100147'), 13.85, '21:22'))]
        abroad.learn(legs)
        [there] = abroad.as_one_train([self._vehicle('IJPP:INTL-18')])
        self.assertEqual((there['id'], there['tripId'], there['routeId']), ('IJPP:scheduled-496504', 'IJPP:496504', 'r-IJPP:496504'))
        # Another day's run of it still abroad while this one is here: two vehicles, two ids.
        here, other = abroad.as_one_train([self._vehicle('IJPP:496504'), self._vehicle('IJPP:INTL-18')])
        self.assertNotEqual(here['id'], other['id'])

    def test_through_coaches_and_buses_keep_their_own(self):
        with mock.patch.dict(abroad._home, {'IJPP:INTL-18': ('IJPP:496504', 'r', 'RG 18')}):
            bus = self._vehicle('IJPP:INTL-18', mode='bus')
            self.assertEqual(abroad.as_one_train([bus]), [bus])
        legs = [_run('IJPP:INTL-z', 'EN 40414', 29, (ZAGREB, 15.98, '19:22'), (DOBOVA, 15.66, '19:47')),
                _run('IJPP:496513', 'EN 414', 29, (DOBOVA, 15.66, '20:02'), (JESENICE, 14.06, '23:14')),
                _run('IJPP:INTL-v', 'EN 40414', 29, (JESENICE, 14.06, '23:17'), (ZURICH, 8.54, '33:20')),
                _run('IJPP:INTL-own-z', 'EN 414', 29, (ZAGREB, 15.98, '19:22'), (DOBOVA, 15.66, '19:47')),
                _run('IJPP:INTL-own-s', 'EN 414', 29, (JESENICE, 14.06, '23:17'), (STUTTGART, 9.18, '32:37'))]
        abroad.learn(legs)
        self.assertEqual(set(abroad._home), {'IJPP:INTL-own-z', 'IJPP:INTL-own-s'})  # not the coaches to Zürich

    def test_last_evenings_leg_of_a_night_train_keeps_its_own_id(self):
        # RG 873: Graz - Šentilj filed this evening, Šentilj - Maribor by SŽ as tomorrow's first minutes.
        sentilj = ('Šentilj', 'IJPP:1123109')
        maribor = ('Maribor', 'IJPP:1122913')
        legs = [_run('IJPP:INTL-873', 'RG 873', 29, (('Graz Hbf', 'IJPP:INTL-8100173'), 15.42, '23:10'), (sentilj, 15.65, '24:15')),
                _run('IJPP:873', 'RG 873', 30, (sentilj, 15.65, '00:17'), (maribor, 15.66, '00:27'))]
        abroad.learn(legs)
        self.assertEqual(abroad._home, {})

    def test_a_train_goes_on_as_its_through_coaches_where_it_has_no_leg_of_its_own(self):
        # EN 415: SŽ's run ends at Dobova, and the Croatian side files the way on to Zagreb as the coaches' train.
        legs = [_run('IJPP:INTL-a', 'EN 415', 29, (SALZBURG, 13.04, '02:10'), (JESENICE, 14.06, '06:42')),
                _run('IJPP:INTL-c', 'EN 40237', 29, (STUTTGART, 9.18, '00:30'), (JESENICE, 14.06, '06:42')),
                _run('IJPP:496514', 'EN 415', 29, (JESENICE, 14.06, '06:53'), (DOBOVA, 15.66, '10:03')),
                _run('IJPP:INTL-z', 'EN 40237', 29, (DOBOVA, 15.66, '10:05'), (ZAGREB, 15.98, '10:30'))]
        abroad.learn(legs)
        self.assertEqual(abroad._carriers, {'40237': '415'})
        run = legs[2]
        whole = abroad.whole_run(run, abroad.legs_of('EN 415', legs))
        # Beyond Jesenice it has its own leg; beyond Dobova only the coaches'.
        self.assertEqual([row['name'] for row in whole['before']], ['Salzburg Hbf'])
        self.assertEqual([row['name'] for row in whole['after']], ['Zagreb Glavni kolodvor'])
        self.assertEqual((whole['comes'], whole['goes']), ('Salzburg', 'Zagreb'))
        [there] = abroad.as_one_train([{**self._vehicle('IJPP:INTL-z'), 'name': 'EN 40237', 'trainNumber': '40237'}])
        self.assertEqual((there['tripId'], there['name'], there['routeName'], there['trainNumber']), ('IJPP:496514', 'EN 415', 'EN 415', '415'))
