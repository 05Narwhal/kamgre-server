from datetime import datetime, timedelta, timezone
from unittest import mock

import requests
from django.core.cache.backends.locmem import LocMemCache
from django.test import SimpleTestCase, override_settings

from prestop_api import weather

NOW = datetime(2026, 12, 31, 1, 45, tzinfo=timezone.utc).timestamp()


def station(name='Ljubljana - Bežigrad', at='31 Dec 2026 01:40:00 +0000', **fields):
    values = {'domain_longTitle': name, 'domain_lat': '46.0655', 'domain_lon': '14.5124', 'domain_altitude': '299',
              'tsValid_issued_RFC822': at, 't': '6.3', **fields}
    return '<metData>' + ''.join(f'<{tag}>{value}</{tag}>' for tag, value in values.items()) + '</metData>'


def document(*stations):
    return ('<?xml version="1.0" encoding="UTF-8"?><data><language>sl</language>' + ''.join(stations) + '</data>').encode()


class ConditionTests(SimpleTestCase):
    def test_reads_arsos_codes(self):
        for code, combined, expected in (
            ('lightRA', 'overcast_lightRA', ('rain', 1)),
            ('modRASN', 'modRASN', ('sleet', 2)),
            ('heavySN', '', ('snow', 3)),
            ('lightTSRA', 'overcast_lightTSRA', ('storm', 1)),
            ('TS', '', ('storm', 2)),
            ('lightSHGR', '', ('sleet', 1)),
            ('modFZDZ', '', ('drizzle', 2)),
            ('', 'overcast_modDZ', ('drizzle', 2)),
            ('', 'lightFG', ('fog', 1)),
            ('', 'overcast', ('overcast', 0)),
            ('', 'prevCloudy', ('cloudy', 0)),
            ('', 'mostClear', ('clear', 0)),
        ):
            self.assertEqual(weather.condition(code, combined), expected, (code, combined))

    def test_an_unknown_code_is_none_not_a_guess(self):
        for code, combined in (('', ''), ('lightXY', 'overcast_lightXY'), ('', 'overcast_lightXY'), ('', 'purple'), ('mod', ''), ('lightraRA', '')):
            self.assertEqual(weather.condition(code, combined), ('none', 0), (code, combined))


class ParseTests(SimpleTestCase):
    def test_a_station_and_what_it_leaves_out(self):
        [full] = weather.parse(document(station(wwsyn_icon='modRA', snow='12', vis_val='4.7')))
        self.assertEqual(full, {'name': 'Ljubljana - Bežigrad', 'latitude': 46.0655, 'longitude': 14.5124, 'altitude': 299,
                                'kind': 'rain', 'strength': 2, 'temperature': 6.3, 'snow': 12.0, 'visibility': 4.7,
                                'at': NOW - 300})
        [bare] = weather.parse(document(station(t='', snow='', vis_val='', **{'nn_icon-wwsyn_icon': 'overcast'})))
        self.assertEqual((bare['kind'], bare['temperature'], bare['snow'], bare['visibility']), ('overcast', None, None, None))

    def test_leaves_out_stations_it_cannot_place_in_space_or_time(self):
        self.assertEqual(weather.parse(document(
            station(domain_lat=''), station(domain_lon='east'), station(domain_altitude='nan'),
            station(at=''), station(at='yesterday'), station(name=''),
            station(t='999'),  # neither a kind nor a temperature
        )), [])


@override_settings(PRESTOP_WEATHER_URL='https://arso.test/x.xml')
class StationsTests(SimpleTestCase):
    def setUp(self):
        # a cache of its own: the shared one is the other lanes' too
        self.cache = LocMemCache('weather', {})
        self.cache.clear()
        weather._kept, weather._asked = None, 0.0
        patched = mock.patch.object(weather, 'cache', self.cache)
        patched.start()
        self.addCleanup(patched.stop)
        patch = mock.patch.object(weather, '_download', return_value=document(station(wwsyn_icon='lightRA')))
        self.download = patch.start()
        self.addCleanup(patch.stop)

    def test_reads_arso_at_most_once_in_ten_minutes(self):
        self.assertEqual([s['kind'] for s in weather.stations(NOW)], ['rain'])
        weather.stations(NOW + 60)
        weather._kept = None  # another worker: the list comes from the cache
        self.assertEqual(len(weather.stations(NOW + 120)), 1)
        self.assertEqual(self.download.call_count, 1)

    def test_a_report_older_than_40_minutes_is_no_weather(self):
        self.assertEqual(len(weather.stations(NOW + 2000)), 1)  # reported 2300 s before
        self.assertEqual(weather.stations(NOW + 2200), [])

    def test_a_failure_keeps_the_last_list_and_is_not_asked_again(self):
        weather.stations(NOW)
        for broken in (requests.ConnectionError(), None):
            self.cache.delete(weather.ASKED)  # ten minutes later
            self.download.side_effect = broken
            self.download.return_value = b'<html>maintenance'
            self.assertEqual(len(weather.stations(NOW + 600)), 1)

    def test_nothing_before_arso_has_answered_and_nothing_when_turned_off(self):
        self.download.side_effect = requests.Timeout()
        self.assertEqual(weather.stations(NOW), [])
        self.assertEqual(weather.stations(NOW + 1), [])
        self.assertEqual(self.download.call_count, 1)
        self.cache.clear()
        with override_settings(PRESTOP_WEATHER_URL=''):
            self.assertEqual(weather.stations(NOW), [])
        self.assertEqual(self.download.call_count, 1)

    def test_get_weather(self):
        with mock.patch.object(weather.time, 'time', return_value=NOW):
            response = self.client.get('/api/v1/weather')
        body = response.json()
        self.assertEqual(response['Cache-Control'], 'public, max-age=300')
        self.assertEqual(body['meta']['status'], 'live')
        self.assertEqual([s['id'] for s in body['meta']['sources']], ['arso:weather'])
        [only] = body['data']
        self.assertEqual((only['kind'], only['strength'], only['temperature'], only['time']), ('rain', 1, 6.3, '2026-12-31T01:40:00Z'))
        self.assertNotIn('at', only)

    def test_an_empty_list_is_never_kept_by_a_browser_or_the_edge(self):
        with mock.patch.object(weather, 'stations', return_value=[]):
            response = self.client.get('/api/v1/weather')
        self.assertEqual((response.json()['data'], response['Cache-Control']), ([], 'no-store'))
