"""Rules of the timetables read here (supplement, scheduled): see rules.py."""
import io
import zipfile
from datetime import date, datetime, time, timedelta
from unittest import mock

from django.test import SimpleTestCase
from hypothesis import given
from hypothesis import strategies as st

from prestop_api import gps_habit, journeys, mapping, scheduled, supplement, turnaround, views
from prestop_api.tests.rules import cases

LOCAL = supplement.LOCAL
# Any day of three years, the mornings the clock changes among them more often than by chance.
CHANGES = [date(2026, 3, 29), date(2026, 10, 25), date(2027, 3, 28), date(2027, 10, 31)]
days = st.one_of(st.sampled_from(CHANGES), st.sampled_from(CHANGES).map(lambda d: d - timedelta(1)), st.dates(date(2026, 1, 1), date(2028, 12, 31)))


def clock_changes(day: date) -> bool:
    return datetime.combine(day, time(0), LOCAL).utcoffset() != datetime.combine(day, time(12), LOCAL).utcoffset()


def stamped(day: date) -> int:
    """A service day as OTP stamps it: noon less 12 h."""
    return int(datetime.combine(day, time(12), LOCAL).timestamp()) - 43200


def gtfs(seconds: int) -> str:
    return f'{seconds // 3600:02}:{seconds % 3600 // 60:02}:{seconds % 60:02}'


def feed_of(day: date, times: list[int]) -> dict:
    """A feed with one run on `day`, calling at a stop at each of `times`, read as a GTFS zip is."""
    files = {
        'stops.txt': 'stop_id,stop_name,stop_lat,stop_lon\n' + ''.join(f's{i},S{i},46.0,14.{i}\n' for i in range(len(times))),
        'routes.txt': 'route_id,route_short_name,route_long_name\nr,1,A - B\n',
        'trips.txt': 'route_id,service_id,trip_id\nr,d,t\n',
        'stop_times.txt': 'trip_id,arrival_time,departure_time,stop_id,stop_sequence\n'
                          + ''.join(f't,{gtfs(at)},{gtfs(at)},s{i},{i + 1}\n' for i, at in enumerate(times)),
        'calendar_dates.txt': f'service_id,date,exception_type\nd,{day:%Y%m%d},1\n',
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        for name, text in files.items():
            z.writestr(name, text)
    return supplement.parse('T', buf.getvalue())


class TimetableRules(SimpleTestCase):
    # A time past 24:00 stays on its service day, comes after the times before it, and reads on the clock as the
    # timetable says it, on the mornings the clock changes too.
    @cases(80)
    @given(days, st.integers(3 * 60, 30 * 60), st.lists(st.integers(1, 90), min_size=1, max_size=4))
    def test_a_call_keeps_its_day_and_its_clock_time(self, day, first, gaps):
        times = [(first + sum(gaps[:i])) * 60 for i in range(len(gaps) + 1)]
        feed = feed_of(day, times)
        self.assertEqual([s['departure'] for s in feed['trips']['T:t']['stops']], times)
        instants = []
        with mock.patch.object(supplement, '_feed_of', return_value=feed):
            for i, at in enumerate(times):
                clock = datetime.combine(day + timedelta(at // 86400), time(at // 3600 % 24, at % 3600 // 60), LOCAL)
                [call] = supplement.stoptimes(f'T:s{i}', stamped(day) + at - 60, 120, 10, {})
                instants.append(call['serviceDay'] + call['scheduledDeparture'])
                self.assertEqual(datetime.fromtimestamp(call['serviceDay'] + 43200, LOCAL).date(), day)
                # The timetable standard itself cannot say the hours a clock change skips or repeats.
                if not (clock_changes(clock.date()) and (clock.date() != day or clock.hour < 3)):
                    self.assertEqual(datetime.fromtimestamp(instants[-1], LOCAL), clock)
        self.assertEqual(instants, sorted(set(instants)))

    # A correction takes a run off the board for its own service day: the day is read from the stamp, the mornings the
    # clock changes too.
    @cases()
    @given(days, st.integers(0, 30 * 3600))
    def test_a_replaced_run_is_judged_by_its_own_day(self, day, at):
        calls = [{'serviceDay': stamped(day), 'scheduledDeparture': at, 'trip': {'route': {'gtfsId': 'F:r'}}}]
        with mock.patch.object(supplement, '_correction', return_value={'byStop': {}}), \
                mock.patch.object(supplement, 'replaced', side_effect=lambda route, of: of == day):
            self.assertEqual(supplement.corrected_board('F:s', calls, stamped(day), 86400, {}), [])

    # Whatever reads a ride's day and start back from its clock time reads what the timetable said, on the mornings the
    # clock changes too: the rarely-running trips (line page, journey, direct link), live times, the next line's vehicle.
    @cases()
    @given(days, st.integers(3 * 60, 27 * 60), st.integers(0, 600))
    def test_a_ride_is_read_back_on_its_own_day(self, day, first, riding):
        start = first * 60
        leaves = datetime.fromtimestamp(stamped(day) + start, LOCAL).isoformat()
        boards = datetime.fromtimestamp(stamped(day) + start + riding * 60, LOCAL).isoformat()
        asked, updated = [], []
        verdict = lambda operator, line, direction, start, day, live: asked.append((start, day))
        with mock.patch.object(gps_habit, 'ghost_mode', return_value='on'), mock.patch.object(gps_habit, 'trip_verdict', side_effect=verdict), \
                mock.patch.object(mapping, 'update_day', side_effect=lambda update, begin, end, day: updated.append((begin, day)) or 1):
            trip = {'mode': 'bus', 'serviceDate': day.isoformat(), 'stops': [{'scheduledDeparture': leaves}]}
            views._is_ghost(trip)
            views.without_ghosts({'mode': 'bus', 'serviceDate': day.isoformat(), 'patterns': [{'departures': [{'tripId': 't', 'departure': leaves}]}]}, {})
            leg = {'trip': {'gtfsId': 't', 'departureStoptime': {'scheduledDeparture': start}}, 'start': {'scheduledTime': boards}, 'end': {'scheduledTime': boards}}
            journeys._ghost_verdict(leg, {}, False)
            journeys._placed_leg(leg, {'t': {'updates': []}})
        self.assertEqual(asked, [(start, day)] * 3)
        if riding == 0:
            self.assertEqual(updated, [(stamped(day) + start, stamped(day))])
        self.assertEqual(turnaround._day_start(day), stamped(day))

    # The day read back from a timetable run is the day it was stamped with, past midnight too.
    @cases()
    @given(days, st.lists(st.integers(0, 40 * 3600), min_size=2, max_size=6).map(sorted))
    def test_a_run_keeps_its_service_day(self, day, times):
        run = {'serviceDay': stamped(day), 'departures': [stamped(day) + t for t in times]}
        self.assertEqual(scheduled._service_date(run), day)
