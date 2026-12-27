"""With every OTP server failing, /health says the timetables are unavailable (spec KG3 O4)."""
from unittest import mock

import requests
from django.test import SimpleTestCase, override_settings

from prestop_api import upstream, views

MEMORY = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache', 'LOCATION': 'otp-outage'}}


class Answer:
    status_code, url = 200, 'http://otp'

    def __init__(self, body: bytes):
        self.body = body

    def iter_content(self, size):
        yield self.body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


@override_settings(CACHES=MEMORY)
class OtpOutageTests(SimpleTestCase):
    def setUp(self):
        upstream.otp_outage.answered()
        self.now = upstream.time.time()
        self.addCleanup(upstream.otp_outage.answered)
        self.otp = upstream.Otp(['http://a', 'http://b'])
        self.session = mock.Mock()
        patcher = mock.patch.object(upstream, 'session', return_value=self.session)
        patcher.start()
        self.addCleanup(patcher.stop)

    def ask(self, at: float):
        """One query `at` seconds from now (the past: the in-memory cache of these tests expires by the same clock)."""
        with mock.patch.object(upstream.time, 'time', return_value=self.now + at):
            try:
                return self.otp.query('{ x }')
            except upstream.UpstreamError:
                return None

    def down(self, at: float) -> bool:
        return upstream.otp_outage.down(self.now + at)

    def test_down_only_after_a_minute_of_nothing_but_failures(self):
        self.session.post.side_effect = requests.ConnectionError('refused')
        for at in (-100, -99, -98):
            self.ask(at)
        self.assertFalse(self.down(-98))  # three at once are one bad moment
        self.assertFalse(self.down(-30))  # and nothing says it lasted
        self.ask(-35)
        self.assertTrue(self.down(-35))
        self.assertFalse(self.down(-35 + 16 * 60))  # nobody asked since: nothing is known

    def test_one_answer_ends_it_also_one_that_refuses_the_query(self):
        for answer in (Answer(b'{"data": {"x": 1}}'), Answer(b'{"errors": [{"message": "bad query"}]}')):
            self.session.post.side_effect = requests.ConnectionError('refused')
            for at in (-80, -40, 0):
                self.ask(at)
            self.assertTrue(self.down(0))
            self.session.post.side_effect = None
            self.session.post.return_value = answer
            self.ask(1)
            self.assertFalse(self.down(1))

    def test_health_says_unavailable_with_old_data_still_at_hand(self):
        stale = upstream.Snapshot({}, upstream.time.time() - 3 * 3600, error='refused')
        with mock.patch.object(views.sources.routes, '_snap', stale):
            self.assertEqual(views._timetables_source()['status'], 'stale')
            now = upstream.time.time()
            for at in (now - 90, now - 45, now):
                upstream.otp_outage.failed(at)
            source = views._timetables_source()
        self.assertEqual(source['status'], 'unavailable')
        self.assertIsNotNone(source['updatedAt'])

    def test_an_unreachable_cache_is_no_failure_of_its_own(self):
        with mock.patch.object(upstream.cache, 'get', side_effect=OSError), mock.patch.object(upstream.cache, 'set', side_effect=OSError), \
                mock.patch.object(upstream.cache, 'delete', side_effect=OSError):
            upstream.otp_outage.answered()
            for at in (-80, -40, 0):
                upstream.otp_outage.failed(self.now + at)
            self.assertTrue(self.down(0))  # this process still knows
