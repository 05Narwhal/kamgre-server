"""The trains' shapes pass after a deploy (shapepass.py): started once, in a process of its own, until it has been
through."""
from unittest import mock

from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase

from prestop_api import raillines, railtrack, shapepass
from prestop_api.management.commands import road_shapes
from prestop_api.upstream import Cached


class PollTests(SimpleTestCase):
    def setUp(self):
        shapepass._state.update(process=None, started=0.0, next=0.0, done=False)
        self.addCleanup(shapepass._state.update, process=None, next=0.0, done=False)
        patches = [mock.patch.object(shapepass.subprocess, 'Popen'), mock.patch.object(shapepass.railtrack, 'passed', return_value=False),
                   mock.patch.object(shapepass.railtrack, '_passed_key', return_value='pass:v1'), mock.patch.object(shapepass, '_available', return_value=8 * 1024**3),
                   mock.patch.object(shapepass, 'cache')]
        self.popen, self.passed, self.key, self.free, self.cache = (p.start() for p in patches)
        for p in patches:
            self.addCleanup(p.stop)
        self.held: set = set()
        self.cache.add.side_effect = lambda key, *_: not (key in self.held or self.held.add(key))

    def test_nothing_is_started_when_the_pass_has_been(self):
        self.passed.return_value = True
        self.assertIsNone(shapepass.poll(1000))
        self.assertIsNone(shapepass.poll(1000 + 2 * shapepass.AGAIN))
        self.popen.assert_not_called()
        self.assertEqual(self.passed.call_count, 1)  # not asked again by this process

    def test_one_pass_at_a_time_and_a_failed_one_again_later(self):
        process = self.popen.return_value
        process.poll.return_value = None
        self.assertEqual(shapepass.poll(1000), 'started')
        command = self.popen.call_args[0][0]
        self.assertIn('--rail', command)
        self.assertIn(f'--as={shapepass.MEMORY}', command)
        self.assertIsNone(shapepass.poll(1060))
        process.poll.return_value = 1
        self.assertEqual(shapepass.poll(1120), 'failed (1)')
        self.assertIsNone(shapepass.poll(1180))
        self.held.clear()  # the key has run out
        self.assertEqual(shapepass.poll(1000 + shapepass.AGAIN), 'started')

    def test_a_restarted_collector_waits_but_not_for_the_next_deploys_pass(self):
        self.held.add('shapepass:pass:v1')
        self.assertIsNone(shapepass.poll(1000))
        self.popen.assert_not_called()
        self.key.return_value = 'pass:v2'
        self.assertEqual(shapepass.poll(1000 + shapepass.LATER), 'started')

    def test_too_little_memory_starts_nothing_and_is_looked_at_again(self):
        self.free.return_value = 1024**3
        self.assertIsNone(shapepass.poll(1000))
        self.popen.assert_not_called()
        self.free.return_value = 8 * 1024**3
        self.assertIsNone(shapepass.poll(1001))
        self.assertEqual(shapepass.poll(1000 + shapepass.LATER), 'started')

    def test_a_pass_that_hangs_is_stopped(self):
        self.popen.return_value.poll.return_value = None
        shapepass.poll(1000)
        self.assertIn('stopped', shapepass.poll(1001 + shapepass.TIMEOUT))
        self.popen.return_value.kill.assert_called_once()


class MarkerTests(SimpleTestCase):
    def run_pass(self, loaded) -> mock.Mock:
        query = mock.Mock(query=mock.Mock(return_value={'routes': []}))
        with mock.patch.object(road_shapes, 'otp', return_value=query), mock.patch.object(raillines.feed_shapes, 'get'), \
                mock.patch.object(road_shapes.scheduled.shapes, 'get'), mock.patch.object(road_shapes.scheduled, 'timetable') as today, \
                mock.patch.object(road_shapes.scheduled, 'day_timetable'), mock.patch.object(road_shapes.railtrack, 'mark_passed') as mark:
            today.get.side_effect = loaded
            try:
                call_command('road_shapes', rail=True, stdout=mock.Mock(), stderr=mock.Mock())
            finally:
                self.marked = mark.called
        return mark

    def test_a_day_of_trains_not_worked_out_leaves_the_pass_undone(self):
        with self.assertRaises(CommandError):
            self.run_pass(RuntimeError('OTP is down'))
        self.assertFalse(self.marked)

    def test_running_out_of_memory_stops_the_pass_without_the_marker(self):
        with self.assertRaises(MemoryError):
            self.run_pass(MemoryError())
        self.assertFalse(self.marked)


class PaceTests(TestCase):
    def test_a_worker_reads_the_lines_again_soon_unless_the_pass_had_been_through(self):
        cached = Cached(lambda: 1, ttl=3600, max_stale=7200)
        self.assertFalse(railtrack.passed())
        railtrack.pace(cached, 3600, False)
        self.assertEqual(cached.ttl, railtrack.LOOK_AGAIN)
        railtrack.mark_passed()
        self.assertTrue(railtrack.passed())
        railtrack.pace(cached, 3600, True)
        self.assertEqual(cached.ttl, 3600)
