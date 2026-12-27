"""What was learned about a train number before SŽ's timetable changed is not said of the train that has it now."""
import io
import json
import tempfile
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase

from prestop_api import sz, tracks, trains
from prestop_api.management.commands import sz_tracks
from prestop_statistics.models import TrainDay


class TimetableStartTests(SimpleTestCase):
    def test_the_sunday_after_the_second_saturday_of_december(self):
        self.assertEqual(sz.timetable_start(date(2026, 12, 13)), date(2026, 12, 13))
        self.assertEqual(sz.timetable_start(date(2026, 12, 12)), date(2025, 12, 14))
        self.assertEqual(sz.timetable_start(date(2030, 12, 20)), date(2030, 12, 15))  # not the second Sunday


class _Today(date):
    @classmethod
    def today(cls):
        return date(2026, 12, 27)


class UsualTrackTests(SimpleTestCase):
    def test_the_build_asks_for_no_day_of_the_timetable_before(self):
        asked = []

        def get(url, params, **kwargs):
            asked.append(params['date'])
            rows = [{'train_id': '610', 'ijpp_id': 'IJPP:1', 'platform': '13-A'}]
            return mock.Mock(json=lambda: {'trains': rows})

        with tempfile.TemporaryDirectory() as d, self.settings(PRESTOP_SZ_USUAL_TRACKS_FILE=str(Path(d) / 't.json')), \
                mock.patch.object(sz_tracks, 'date', _Today), mock.patch.object(sz_tracks.requests, 'get', get):
            call_command('sz_tracks', '--url', 'https://scraper.example/train_data', '--days', '60', stdout=io.StringIO())
            written = json.loads(tracks.usual_file().read_text(encoding='utf-8'))
        self.assertEqual((min(asked), max(asked), written['from']), ('2026-12-13', '2026-12-26', '2026-12-13'))

    def test_a_file_built_from_the_timetable_before_is_not_read(self):
        with tempfile.TemporaryDirectory() as d:
            old, new = Path(d) / 'server.json', Path(d) / 'app.json'
            old.write_text(json.dumps({'from': '2026-10-01', 'trains': {'610': {'IJPP:1': '2-A'}}}), encoding='utf-8')
            new.write_text(json.dumps({'from': '2026-12-13', 'trains': {'610': {'IJPP:1': '13-A'}}}), encoding='utf-8')
            with self.settings(PRESTOP_SZ_USUAL_TRACKS_FILE=str(old)), mock.patch.object(tracks, 'USUAL', new), \
                    mock.patch.object(tracks, 'timetable_start', return_value=date(2026, 12, 13)):
                self.assertEqual(tracks.Tracks().usual(), {'610': {'IJPP:1': '13-A'}})
                with mock.patch.object(tracks, 'timetable_start', return_value=date(2027, 12, 12)):
                    self.assertEqual(tracks.Tracks().usual(), {})  # both are old: no track rather than last year's


class HistoryTests(TestCase):
    TODAY = date(2026, 12, 27)

    def _row(self, number, days_ago, origin, departure, delay):
        TrainDay.objects.create(service_date=self.TODAY - timedelta(days=days_ago), number=number, category='LP', route_id='r', trip_id='t',
                                origin=origin, destination='Ljubljana', departure=departure, avg_delay=delay, max_delay=delay, final_delay=delay)

    def test_a_number_given_to_another_train_starts_again(self):
        for days_ago, origin, departure, delay in ((20, 'Kamnik Graben', 20000, 900), (18, 'Kamnik Graben', 20000, 900), (2, 'Jesenice', 50000, 60)):
            self._row('3200', days_ago, origin, departure, delay)
        for days_ago, departure, delay in ((20, 30000, 120), (2, 30600, 60)):  # ten minutes later: the same train
            self._row('2200', days_ago, 'Jesenice', departure, delay)
        self.assertEqual([d['avgDelaySeconds'] for d in trains.history('3200', 30, self.TODAY)['days']], [60])
        self.assertEqual(len(trains.history('2200', 30, self.TODAY)['days']), 2)

    def test_a_number_not_run_since_the_change_keeps_its_history(self):
        self._row('1246', 20, 'Hodoš', 20000, 60)
        self.assertEqual(len(trains.history('1246', 30, self.TODAY)['days']), 1)

    def test_the_worst_trains_leave_out_the_train_that_had_the_number(self):
        for days_ago in (20, 19, 18):
            self._row('3200', days_ago, 'Kamnik Graben', 20000, 3000)
        for days_ago in (3, 2, 1):
            self._row('3200', days_ago, 'Jesenice', 50000, 60)
        self.assertEqual([(w['number'], w['avgDelaySeconds'], w['runs']) for w in trains.trends(30, self.TODAY)['worstTrains']], [('3200', 60, 3)])
