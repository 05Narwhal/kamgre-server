"""The test copy's own parts, without starting it:

    wsl -d kali-linux -- bash -c '~/.venvs/prestop-ojpp/bin/python -m unittest discover -s backend/local/testcopy -v'
"""
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import load
import replay
import testcopy_outbound

try:
    import supervisor  # needs pwd: Linux only
except ImportError:
    supervisor = None

UNITS = Path(__file__).resolve().parents[2] / 'deploy' / 'oracle' / 'systemd'


class Refusals(unittest.TestCase):
    def test_production_and_szs_site_are_never_asked(self):
        for url in ('https://api.kamgre.si/api/v1/health', 'https://www.kamgre.si/', 'https://kamgre.si/x',
                    'https://potniski.sz.si/feed/', 'http://potnik.sz.si/a.pdf'):
            self.assertFalse(replay.may_fetch('GET', url), url)

    def test_only_listed_hosts(self):
        self.assertTrue(replay.may_fetch('GET', 'https://api.zamudil.si/api/notices'))
        for url in ('https://example.com/', 'https://arriva.si.evil.example/', 'https://user@arriva.si/', 'file:///etc/passwd',
                    'http://169.254.169.254/latest/meta-data', 'http://127.0.0.1:6379/'):
            self.assertFalse(replay.may_fetch('GET', url), url)

    def test_reads_only(self):
        otp = 'http://otp1.ojpp-gateway.derp.si/otp/gtfs/v1'
        self.assertTrue(replay.may_fetch('POST', otp))
        self.assertFalse(replay.may_fetch('POST', 'https://arriva.si/wp-json/wp/v2/posts'))
        self.assertFalse(replay.may_fetch('DELETE', otp))
        self.assertFalse(replay.may_fetch('POST', 'https://fcm.googleapis.com/fcm/send/abc'))


class LoadOnlyInTheCopy(unittest.TestCase):
    ALONE = 'Inter-|   Receive\n face |bytes\n    lo: 0 0\n'

    def test_load_runs_nowhere_but_in_a_copy_that_is_cut_off(self):
        self.assertEqual(load.outside_reason('kamgre-testcopy', self.ALONE, 'run'), '')
        for hostname, devices, mode in (('kamgre', self.ALONE, 'run'),  # the server
                                        ('kamgre-testcopy', self.ALONE + '  eth0: 0 0\n', 'run'),  # a way out
                                        ('kamgre-testcopy', self.ALONE, 'record')):  # its recorder asks the real sources
            self.assertNotEqual(load.outside_reason(hostname, devices, mode), '', (hostname, devices, mode))


class Keys(unittest.TestCase):
    OTP = 'http://otp1.ojpp-gateway.derp.si/otp/gtfs/v1'

    def body(self, stop, day, start):
        return json.dumps({'query': 'query Board($id: String!) { stop(id: $id) { name } }',
                           'variables': {'id': stop, 'date': day, 'startTime': start}}).encode()

    def test_another_day_is_the_same_request(self):
        one = replay.keys('POST', self.OTP, self.body('SZ:42300', '2026-12-27', 1798300000))
        two = replay.keys('POST', self.OTP, self.body('SZ:42300', '2027-01-03', 1798900000))
        self.assertEqual(one, two)

    def test_another_stop_is_the_same_kind_only(self):
        one = replay.keys('POST', self.OTP, self.body('SZ:42300', '2026-12-27', 1798300000))
        two = replay.keys('POST', self.OTP, self.body('SZ:43400', '2026-12-27', 1798300000))
        self.assertEqual(one[0], two[0])
        self.assertNotEqual(one[1], two[1])

    def test_coordinates_stay_apart(self):
        one = replay.keys('GET', 'https://photon.komoot.io/api/?lat=46.0569&lon=14.5058&q=a', b'')
        two = replay.keys('GET', 'https://photon.komoot.io/api/?lat=46.5621&lon=15.6577&q=a', b'')
        self.assertNotEqual(one[1], two[1])


class Times(unittest.TestCase):
    def test_a_recorded_board_has_departures_today(self):
        body = {'data': {'stop': {'stoptimes': [{'serviceDay': 1798326000, 'scheduledDeparture': 36000, 'date': '2026-12-27',
                                                 'start': '2026-12-27T10:00:00+01:00', 'id': 1798326000}]}}}
        row = replay.shift(body, 2, 2 * 86400)['data']['stop']['stoptimes'][0]
        self.assertEqual(row['serviceDay'], 1798326000 + 172800)
        self.assertEqual(row['date'], '2026-12-29')
        self.assertEqual(row['start'], '2026-12-29T10:00:00+01:00')
        self.assertEqual(row['scheduledDeparture'], 36000, 'seconds of the day stay')
        self.assertEqual(row['id'], 1798326000, 'a number that is no time stays')

    def test_gtfs_realtime_numbers_written_as_text(self):
        moved = replay.shift({'header': {'timestamp': '1798326000'}, 'trip': {'startDate': '20261227', 'tripId': '1798326000'}}, 1, 3600)
        self.assertEqual(moved, {'header': {'timestamp': '1798329600'}, 'trip': {'startDate': '20261228', 'tripId': '1798326000'}})

    def test_a_live_feed_moves_to_now(self):
        recorded = datetime(2026, 12, 27, 10, 0, tzinfo=replay.LOCAL).timestamp()
        meta = {'recorded_at': recorded, 'url': 'https://rt.gtfs.ijpp.prometko.si/combined/rt/vl', 'asked': None}
        moved = json.loads(replay.moved_body(b'{"timestamp": %d}' % recorded, meta, None, recorded + 500))
        self.assertEqual(moved['timestamp'], int(recorded) + 500)

    def test_a_timetable_moves_by_whole_days_to_the_day_asked(self):
        recorded = datetime(2026, 12, 27, 10, 0, tzinfo=replay.LOCAL).timestamp()
        meta = {'recorded_at': recorded, 'url': 'http://otp1.ojpp-gateway.derp.si/otp/gtfs/v1', 'asked': '2026-12-27'}
        moved = json.loads(replay.moved_body(b'{"date": "2026-12-27"}', meta, date(2026, 12, 30), recorded + 60))
        self.assertEqual(moved, {'date': '2026-12-30'})

    def test_text_that_is_not_json_is_left_alone(self):
        meta = {'recorded_at': 0, 'url': 'https://arriva.si/', 'asked': None}
        self.assertEqual(replay.moved_body(b'<rss>2026-12-27</rss>', meta, None, 10 ** 9), b'<rss>2026-12-27</rss>')


class OtherTrips(unittest.TestCase):
    def test_a_stand_in_recording_answers_with_the_trips_that_were_asked(self):
        asked = json.dumps({'query': '{ t0: trip(id: "IJPP:1") { gtfsId } t1: trip(id: "x") { gtfsId } t2: trip(id: "IJPP:3") { gtfsId } }'}).encode()
        recorded = b'{"data":{"t0":{"gtfsId":"IJPP:497256","stoptimes":[]},"t1":{"gtfsId":"IJPP:8"},"t2":null}}'
        self.assertEqual(json.loads(replay.under_asked_ids(recorded, asked)),
                         {'data': {'t0': {'gtfsId': 'IJPP:1', 'stoptimes': []}, 't1': {'gtfsId': 'x'}, 't2': None}})

    def test_other_requests_and_answers_are_left_alone(self):
        trips = json.dumps({'query': '{ t0: trip(id: "b") { gtfsId } }'}).encode()
        stop = json.dumps({'query': '{ stop(id: "b") { gtfsId } }'}).encode()
        for answer, request in ((b'{"data":{"t0":{"gtfsId":"a"}}}', b''), (b'<html>', trips), (b'{"testcopy":"failed"}', trips)):
            self.assertEqual(replay.under_asked_ids(answer, request), answer)
        self.assertEqual(json.loads(replay.under_asked_ids(b'{"data":{"stop":{"gtfsId":"a"}}}', stop)), {'data': {'stop': {'gtfsId': 'a'}}})


class Fake(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        body = json.dumps({'asked': self.headers.get('X-Testcopy-Url'), 'path': self.path}).encode()
        self.send_response(200)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Served(unittest.TestCase):
    """The replay server over HTTP, and the hook that sends requests to it."""

    def serve(self, server):
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f'http://127.0.0.1:{server.server_address[1]}'

    def get(self, base, url):
        request = urllib.request.Request(base + '/', headers={'X-Testcopy-Url': url})
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=5) as response:
                return response.status, response.read(), response.headers['X-Testcopy']
        except urllib.error.HTTPError as error:
            return error.code, error.read(), error.headers['X-Testcopy']

    def test_recorded_fallback_missing_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            store = replay.Store(Path(folder, 'r'))
            url = 'https://api.zamudil.si/api/notices?station=1'
            kind, exact = replay.keys('GET', url, b'')
            store.save(kind, exact, {'url': url, 'status': 200, 'headers': {'Content-Type': 'application/json'},
                                     'recorded_at': datetime.now().timestamp(), 'asked': None}, b'{"n":1}')
            log = Path(folder, 'log')
            base = self.serve(replay.Replay(('127.0.0.1', 0), store, log))
            self.assertEqual(self.get(base, url), (200, b'{"n":1}', 'exact'))
            self.assertEqual(self.get(base, url.replace('=1', '=2')), (200, b'{"n":1}', 'fallback'))
            self.assertEqual(self.get(base, 'https://arriva.si/other')[0], 504)
            self.assertEqual(self.get(base, 'https://api.kamgre.si/api/v1/health')[0], 403)
            self.assertEqual([line.split('\t')[1] for line in log.read_text().splitlines()], ['exact', 'fallback', 'missing', 'refused'])

    def test_an_answer_takes_as_long_as_the_source_did(self):
        with tempfile.TemporaryDirectory() as folder:
            store = replay.Store(Path(folder, 'r'))
            url = 'https://api.zamudil.si/api/slow'
            kind, exact = replay.keys('GET', url, b'')
            store.save(kind, exact, {'url': url, 'status': 200, 'headers': {}, 'recorded_at': 0, 'asked': None, 'elapsed': 0.6}, b'x')
            base = self.serve(replay.Replay(('127.0.0.1', 0), store, Path(folder, 'log')))
            began = datetime.now()
            self.assertEqual(self.get(base, url)[0], 200)
            self.assertGreaterEqual((datetime.now() - began).total_seconds(), 0.55)

    def test_requests_and_urllib_keep_the_real_address(self):
        import requests
        from requests.adapters import HTTPAdapter
        send, opener = HTTPAdapter.send, urllib.request.OpenerDirector.open
        self.addCleanup(setattr, HTTPAdapter, 'send', send)
        self.addCleanup(setattr, urllib.request.OpenerDirector, 'open', opener)
        base = self.serve(ThreadingHTTPServer(('127.0.0.1', 0), Fake))
        testcopy_outbound.install(base)

        answer = requests.get('https://api.kamgre.si/api/v1/health?x=1', timeout=5)
        self.assertEqual(answer.json()['asked'], 'https://api.kamgre.si/api/v1/health?x=1')
        self.assertEqual(answer.url, 'https://api.kamgre.si/api/v1/health?x=1')
        with urllib.request.urlopen('https://arriva.si/wp-json', timeout=5) as response:
            self.assertEqual(json.loads(response.read())['asked'], 'https://arriva.si/wp-json')
            self.assertEqual(response.geturl(), 'https://arriva.si/wp-json')
        self.assertIsNone(requests.get(base + '/local', timeout=5).json()['asked'], 'a local address is not rerouted')


@unittest.skipUnless(supervisor, 'the supervisor runs on Linux')
class Leftovers(unittest.TestCase):
    def test_what_a_service_started_dies_with_it(self):
        with tempfile.TemporaryDirectory() as folder:
            child = Path(folder, 'child')
            service = supervisor.Service('x', ['sh', '-c', f'sleep 60 & echo $! > {child}; exit 3'])
            saved, supervisor.LOGS = supervisor.LOGS, Path(folder)
            as_is = supervisor.base_env
            supervisor.base_env = lambda user='root': {'PATH': '/usr/bin:/bin'}
            try:
                service.start()
                service.process.wait(10)
                pid = int(child.read_text())
                service.watch()
                for _ in range(50):
                    try:
                        if 'State:\tZ' in Path(f'/proc/{pid}/status').read_text():
                            break  # dead, waiting for pid 1
                    except (FileNotFoundError, ProcessLookupError):
                        break  # gone, also while it was being read
                    time.sleep(0.1)
                else:
                    self.fail('the child is still running')
            finally:
                supervisor.LOGS, supervisor.base_env = saved, as_is


@unittest.skipUnless(supervisor, 'the supervisor runs on Linux')
class Units(unittest.TestCase):
    """The copy starts what the server's unit files say."""

    def test_web_server_as_on_the_server(self):
        unit = supervisor.parse_unit((UNITS / 'prestop-web.service').read_text())
        command = supervisor.expand(unit['ExecStart'], {'GUNICORN_WORKERS': '2', 'GUNICORN_THREADS': '4'})
        self.assertEqual(command[:2], ['/opt/prestop/venv/bin/gunicorn', 'ojpp_core.wsgi:application'])
        self.assertEqual(command[command.index('--workers') + 1], '2')
        self.assertEqual(command[command.index('--threads') + 1], '4')
        self.assertEqual((unit['User'], unit['Restart'], unit['RestartSec']), ('prestop', 'always', '5'))

    def test_every_long_running_unit_parses(self):
        for name in supervisor.LONG_RUNNING:
            unit = supervisor.parse_unit((UNITS / f'{name}.service').read_text())
            self.assertIn('ExecStart', unit, name)
            self.assertEqual(unit['User'], 'prestop', name)

    def test_services_run_without_privileges(self):
        command = supervisor.as_user('nobody', ['true'])
        self.assertIn('--no-new-privs', command)
        self.assertIn('--bounding-set=-all', command)


class DropIns(unittest.TestCase):
    """The copy applies what update.sh installs over the package units; both name the same files."""

    @unittest.skipUnless(supervisor, 'the supervisor runs on Linux')
    def test_every_drop_in_the_copy_applies_is_installed_by_a_deploy(self):
        update = (UNITS.parent / 'server' / 'update.sh').read_text()
        for name, files in supervisor.DROPINS.items():
            for file in files:
                self.assertTrue((UNITS / file).exists(), file)
                self.assertIn(f'$DEPLOY/systemd/{file}', update, f'{name}: {file}')

    @unittest.skipUnless(supervisor, 'the supervisor runs on Linux')
    def test_a_crashed_proxy_comes_back_but_not_while_the_egress_guard_has_tripped(self):
        saved, supervisor.DEPLOY = supervisor.DEPLOY, UNITS.parent
        try:
            self.assertEqual(supervisor.dropin('caddy').get('Restart'), 'on-failure')
            condition = supervisor.dropin('caddy', 'Unit').get('ConditionPathExists')
            self.assertEqual(condition, '!/var/lib/prestop/egress-tripped')
        finally:
            supervisor.DEPLOY = saved
        with tempfile.TemporaryDirectory() as folder:
            flag = Path(folder, 'egress-tripped')
            self.assertTrue(supervisor.condition_met(f'!{flag}'))
            flag.touch()
            self.assertFalse(supervisor.condition_met(f'!{flag}'))
            service = supervisor.Service('x', ['true'], condition=f'!{flag}')
            service.start()
            self.assertFalse(service.wanted or service.active)

    @unittest.skipUnless(supervisor, 'the supervisor runs on Linux')
    def test_timers_stop_and_start_as_a_restore_needs(self):
        saved, supervisor.DEPLOY = supervisor.DEPLOY, UNITS.parent
        try:
            copy = supervisor.Supervisor(Path('/nowhere'), 'replay')
            self.assertEqual(copy.systemctl(['is-active', '-q', 'prestop-watchdog.timer']), (0, ''))
            self.assertEqual(copy.systemctl(['stop', 'prestop-watchdog.timer'])[0], 0)
            self.assertEqual(copy.systemctl(['is-active', '-q', 'prestop-watchdog.timer'])[0], 3)
            self.assertEqual(copy.systemctl(['stop', 'prestop-nightly.service'])[0], 0)  # not running: nothing to do
            self.assertEqual(copy.systemctl(['start', 'prestop-watchdog.timer'])[0], 0)
            self.assertEqual(copy.systemctl(['is-active', 'prestop-watchdog.timer']), (0, 'active'))
            self.assertEqual(copy.systemctl(['stop', 'no-such.timer'])[0], 5)
        finally:
            supervisor.DEPLOY = saved


if __name__ == '__main__':
    unittest.main()
