import time
from unittest import mock

from django.db import OperationalError
from django.test import TestCase, override_settings

from prestop_api import sources
from prestop_api.upstream import Cached, Snapshot, UpstreamError

STOP = {'id': 'IJPP:1122804', 'name': 'Ljubljana', 'latitude': 46.0585, 'longitude': 14.5129, 'modes': ['bus', 'rail'],
        'operatorId': 'IJPP:1161', 'parentId': None, 'platform': None}


def fixed(value, age=0.0):
    cache = Cached(lambda: value, ttl=60, max_stale=600)
    cache._snap = Snapshot(value, time.time() - age)
    return cache


def failing():
    def boom():
        raise UpstreamError('down')
    return Cached(boom, ttl=60, max_stale=600)


@override_settings(ROOT_URLCONF='ojpp_core.urls_prestop')
class FacadeTests(TestCase):
    def setUp(self):
        patches = {
            'stops': fixed({'list': [STOP] * 5001, 'routes': {'IJPP:1122804': {'IJPP:r1'}}}),
            'routes': fixed({'IJPP:r1': {'gtfsId': 'IJPP:r1', 'shortName': 'RG 310', 'mode': 'RAIL', 'agencyId': 'IJPP:1161',
                                         'agencyName': 'SŽ', 'patterns': []}}),
            'positions': fixed([]), 'trip_updates': fixed({}), 'vehicles': fixed([]), 'rentals': fixed([]),
            'alerts_raw': fixed([]),
        }
        for name, value in patches.items():
            p = mock.patch.object(sources, name, value)
            p.start()
            self.addCleanup(p.stop)

    def test_invalid_bbox_is_rejected(self):
        response = self.client.get('/api/v1/stops', {'bbox': '200,46,201,47'})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()['error']['code'], 'INVALID_BBOX')

    def test_stops_are_paged_with_a_cursor(self):
        first = self.client.get('/api/v1/stops', {'bbox': '13,45,17,47'}).json()
        self.assertEqual((len(first['data']['items']), first['data']['cursor'], first['meta']['status']), (4000, '4000', 'scheduled'))
        second = self.client.get('/api/v1/stops', {'bbox': '13,45,17,47', 'cursor': '4000'}).json()
        self.assertEqual((len(second['data']['items']), second['data']['cursor']), (1001, None))

    def test_upstream_outage_is_a_retryable_503(self):
        with mock.patch.object(sources, 'vehicles', failing()):
            response = self.client.get('/api/v1/vehicles', {'bbox': '13,45,17,47'})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['error'], {'code': 'UPSTREAM_UNAVAILABLE', 'message': mock.ANY, 'retryable': True})

    def test_old_snapshot_is_served_as_stale(self):
        with mock.patch.object(sources, 'positions', fixed([], age=600)):
            body = self.client.get('/api/v1/vehicles', {'bbox': '13,45,17,47'}).json()
        self.assertEqual(body['meta']['status'], 'stale')

    @override_settings(PRESTOP_INSANE_MODE=False)
    def test_capabilities_list_operators_and_gate_insane_mode(self):
        data = self.client.get('/api/v1/capabilities').json()['data']
        self.assertEqual(data['operators'], [{'id': 'IJPP:1161', 'name': 'SŽ', 'modes': ['rail'], 'sourceIds': ['IJPP:1161']}])
        self.assertEqual((data['journeyPlanning'], data['viaRouting'], data['insaneMode']), (True, True, False))
        statuses = {s['id']: s['status'] for s in data['sources']}
        self.assertEqual(statuses['prestop:statistics'], 'unavailable')

    def test_stop_alerts_include_alerts_for_routes_serving_the_stop(self):
        raw = [{'id': 'a', 'feed': 'IJPP', 'alertUrl': 'https://potniski.sz.si/', 'effectiveStartDate': time.time() - 10,
                'effectiveEndDate': None, 'alertHeaderTextTranslations': [{'language': 'en', 'text': 'Works'}],
                'alertDescriptionTextTranslations': [], 'agency': None,
                'entities': [{'__typename': 'Route', 'gtfsId': 'IJPP:r1', 'agency': {'gtfsId': 'IJPP:1161'}}]}]
        with mock.patch.object(sources, 'alerts_raw', fixed(raw)):
            items = self.client.get('/api/v1/alerts', {'stopId': 'IJPP:1122804'}).json()['data']
            other = self.client.get('/api/v1/alerts', {'stopId': 'IJPP:elsewhere'}).json()['data']
        self.assertEqual([a['id'] for a in items], ['alert:a'])
        self.assertEqual(other, [])
        self.assertEqual(set(items[0]), {'id', 'title', 'message', 'operatorId', 'stopIds', 'routeIds', 'validFrom', 'validTo', 'sourceUrl', 'kind', 'source', 'from', 'to'})

    @mock.patch('prestop_api.operator_notices.by_hand', lambda language: [])  # its own notices only
    def test_far_future_alerts_wait_until_they_are_near(self):
        """The whole list reaches weeks ahead, for planning; a line's only its next days."""
        now = time.time()
        raw = [{'id': name, 'feed': 'IJPP', 'alertUrl': None, 'effectiveStartDate': start, 'effectiveEndDate': None,
                'alertHeaderTextTranslations': [{'language': 'en', 'text': name}], 'alertDescriptionTextTranslations': [],
                'agency': None, 'entities': [{'__typename': 'Route', 'gtfsId': 'IJPP:r1', 'agency': {'gtfsId': 'IJPP:1161'}}]}
               for name, start in (('soon', now + 86400), ('weeks', now + 10 * 86400), ('months', now + 60 * 86400))]
        with mock.patch.object(sources, 'alerts_raw', fixed(raw)):
            listed = self.client.get('/api/v1/alerts').json()['data']
            line = self.client.get('/api/v1/alerts', {'routeId': 'IJPP:r1'}).json()['data']
        self.assertEqual([a['title'] for a in listed], ['soon', 'weeks'])
        self.assertEqual([a['title'] for a in line], ['soon'])

    def test_station_search_does_not_call_the_geocoder(self):
        with mock.patch.object(sources, 'geocode') as geocode:
            body = self.client.get('/api/v1/places', {'q': 'ljub', 'scope': 'stations', 'limit': 5}).json()
        geocode.assert_not_called()
        self.assertEqual(body['data'][0], {'id': 'IJPP:1122804', 'name': 'Ljubljana', 'kind': 'station', 'stopId': 'IJPP:1122804',
                                           'modes': ['bus', 'rail'], 'latitude': 46.0585, 'longitude': 14.5129})

    def test_journey_validation_errors_are_422(self):
        response = self.client.post('/api/v1/journeys', {'origin': {}}, content_type='application/json')
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()['error']['code'], 'INVALID_REQUEST')

    def test_a_database_that_is_gone_is_a_503_to_retry_not_a_500(self):
        with mock.patch.object(sources, 'alerts_raw') as alerts:
            alerts.get.side_effect = OperationalError('connection refused')
            response = self.client.get('/api/v1/alerts')
        self.assertEqual(response.status_code, 503)
        self.assertEqual((response.json()['error']['code'], response.json()['error']['retryable']), ('UNAVAILABLE', True))

    def test_a_body_of_endless_brackets_is_a_bad_request_not_a_server_error(self):
        for path in ('journeys', 'alerts/x/votes', 'hop/presence', 'push/subscriptions'):
            response = self.client.post(f'/api/v1/{path}', '[' * 100_000 if path != 'hop/presence' else '[' * 4000,
                                        content_type='application/json')
            self.assertEqual(response.status_code, 422, path)

    def test_journeys_return_paging_cursors(self):
        from prestop_api import views
        place = {'name': 'A', 'latitude': 46.05, 'longitude': 14.5, 'kind': 'address'}
        body = {'origin': place, 'destination': {**place, 'name': 'B'}, 'via': [], 'dateTime': '2026-10-10T10:00:00+02:00', 'timeMode': 'departAt',
                'minTransferSeconds': 180, 'modes': ['walk', 'rail'], 'searchScope': 'all', 'riskMode': 'normal', 'pageCursor': 'c1'}
        otp = mock.Mock()
        otp.query.return_value = {'planConnection': {'routingErrors': [], 'edges': [],
                                                     'pageInfo': {'startCursor': 's', 'endCursor': 'e', 'hasPreviousPage': True, 'hasNextPage': True}}}
        with mock.patch.object(views, 'otp', return_value=otp):
            response = self.client.post('/api/v1/journeys', body, content_type='application/json')
        self.assertEqual((response.status_code, response.json()['page']), (200, {'previous': 's', 'next': 'e'}))
        self.assertEqual(otp.query.call_args_list[0][0][1]['after'], 'c1')  # an empty page goes on through OTP's cursor

    def test_statistics_range_is_bounded(self):
        response = self.client.get('/api/v1/statistics/routes/IJPP:r1/daily',
                                   {'from': '2020-01-01', 'to': '2026-01-01', 'direction': 'all', 'quality': 'observed'})
        self.assertEqual(response.json()['error']['code'], 'INVALID_DATE_RANGE')

    def test_health_reports_database_readiness(self):
        response = self.client.get('/api/v1/health')
        self.assertEqual((response.status_code, response.json()['database']), (200, 'ready'))
        self.assertIsNone(response.json()['maintenance'])

    def test_health_carries_the_collectors_last_coverage_sample(self):
        from prestop_api import coverage
        with mock.patch.object(coverage, 'latest', return_value=None):
            self.assertIsNone(self.client.get('/api/v1/health').json()['coverage'])
        block = {'sampledAt': '2026-10-22T19:30:00Z', 'map': None, 'boards': None, 'unexplained': 0}
        with mock.patch.object(coverage, 'latest', return_value=block):
            self.assertEqual(self.client.get('/api/v1/health').json()['coverage'], block)

    def test_health_reports_the_maintenance_flag(self):
        import json
        import tempfile
        from datetime import datetime, timedelta, timezone
        with tempfile.TemporaryDirectory() as tmp:
            flag = f'{tmp}/maintenance.json'
            with override_settings(PRESTOP_MAINTENANCE_FILE=flag):
                self.assertIsNone(self.client.get('/api/v1/health').json()['maintenance'])  # no file
                until = (datetime.now(timezone.utc) + timedelta(minutes=3)).replace(microsecond=0)
                message = {'sl': 'Strežnik se posodablja.', 'en': 'The server is updating.'}
                with open(flag, 'w', encoding='utf-8') as f:
                    json.dump({'message': message, 'until': until.isoformat()}, f)
                self.assertEqual(self.client.get('/api/v1/health').json()['maintenance'], {'message': message, 'until': until.isoformat()})
                with open(flag, 'w', encoding='utf-8') as f:  # left behind by a failed deploy long ago
                    json.dump({'message': message, 'until': (until - timedelta(hours=1)).isoformat()}, f)
                self.assertIsNone(self.client.get('/api/v1/health').json()['maintenance'])
                with open(flag, 'w', encoding='utf-8') as f:
                    f.write('{broken')
                self.assertIsNone(self.client.get('/api/v1/health').json()['maintenance'])

    def test_pasted_coordinates_and_links_become_places(self):
        body = self.client.get('/api/v1/places', {'q': '46.0585, 14.5129'}).json()
        self.assertEqual(body['data'], [{'id': 'geo:46.058500,14.512900', 'name': '46.05850, 14.51290', 'latitude': 46.0585, 'longitude': 14.5129, 'kind': 'address'}])
        body = self.client.get('/api/v1/places', {'q': 'https://www.google.com/maps/place/Postaja/@46.0585,14.5129,17z', 'scope': 'stations'}).json()
        self.assertEqual(body['data'][0]['stopId'], 'IJPP:1122804')
