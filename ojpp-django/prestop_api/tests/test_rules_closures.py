"""Rules of closures and replacement buses (closures, replacement, put together as scheduled._derive_into does): see
tests/rules.py. The inputs are one line of stations, trains along it, the feed's own buses, SŽ's notices and their
replacement timetables."""
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase
from hypothesis import given
from hypothesis import strategies as st

from prestop_api import closures, replacement, scheduled, sz, sztimetables

from .rules import cases
from .test_closures import DAY, LINE, SZ, notice

STATIONS = LINE[:6]
T0 = DAY + 8 * 3600


def stop(name):
    return {'id': f'IJPP:{name}', 'name': name, 'latitude': 46.05 + STATIONS.index(name) * 0.03, 'longitude': 14.5 - STATIONS.index(name) * 0.03,
            'modes': ['rail', 'bus']}


def call(name):
    return {'gtfsId': f'IJPP:{name}', 'name': name, 'lat': stop(name)['latitude'], 'lon': stop(name)['longitude']}


def run(trip_id, name, stations, times, mode='RAIL'):
    return {'id': f'IJPP:{trip_id}', 'pattern': f'p-{trip_id}', 'headsign': None, 'delays': [None] * len(stations), 'serviceDay': DAY,
            'route': {'gtfsId': f'IJPP:r-{trip_id}', 'shortName': name, 'mode': mode, 'agency': SZ},
            'stops': [call(s) for s in stations], 'arrivals': list(times), 'departures': list(times)}


def clock(epoch) -> str:
    seconds = int(epoch - DAY)
    return f'{seconds // 3600:02d}:{seconds % 3600 // 60:02d}'


@st.composite
def stretch(draw, length):
    """(first, last) indices of at least two stops."""
    a = draw(st.integers(0, length - 2))
    return a, draw(st.integers(a + 1, length - 1))


@st.composite
def railways(draw, timetables=True):
    """(trips: trains and the feed's buses, alerts, {notice number: timetable}, train by number)."""
    trips, trains = [], {}
    for n in range(draw(st.integers(1, 3))):
        a, b = draw(stretch(len(STATIONS)))
        along = STATIONS[a:b + 1]
        if draw(st.booleans()):
            along = along[::-1]
        start = T0 + draw(st.integers(0, 6)) * 600
        number = str(2400 + n)
        trains[number] = run(f't{number}', f'LPV {number}', along, [start + i * 600 for i in range(len(along))])
        trips.append(trains[number])
    # The feed's own buses: a stretch of a train, numbered after it, at its times.
    for number in draw(st.lists(st.sampled_from(sorted(trains)), max_size=2, unique=True)):
        train = trains[number]
        a, b = draw(stretch(len(train['stops'])))
        trips.append(run(f'b{number}', f'BUS {number}9', [s['name'] for s in train['stops'][a:b + 1]], train['departures'][a:b + 1], 'BUS'))
    alerts, files = [], {}
    for k in range(draw(st.integers(0, 3))):
        number = str(11000 + k)
        a, b = draw(stretch(len(STATIONS)))
        named = draw(st.lists(st.sampled_from(sorted(trains)), max_size=3, unique=True))
        over = draw(st.integers(0, 5)) == 0  # a notice that ended before the day
        alerts.append(notice(f'Vozni red nadomestnega prevoza: {STATIONS[a]} - {STATIONS[b]} in obratno',
                             [trains[n]['route']['gtfsId'] for n in named], end=DAY - 3600 if over else DAY + 86400, number=number))
        if not timetables or draw(st.booleans()):
            continue
        columns = []
        for train_number in draw(st.lists(st.sampled_from(sorted(trains)), max_size=3, unique=True)):
            train = trains[train_number]
            i, j = draw(stretch(len(train['stops'])))
            columns.append({'label': train_number, 'train': train_number, 'footnotes': [],
                            'calls': [{'station': train['stops'][m]['name'], 'dep': clock(train['departures'][m])} for m in range(i, j + 1)]})
        files[number] = {'status': draw(st.sampled_from(['ok', 'ok', 'unsure', 'failed'])), 'sha256': number, 'parser': '1',
                         'valid': {'from': '2026-10-01', 'to': '2026-10-31'}, 'footnotes': {}, 'notes': [], 'stops': [], 'stationNotes': [],
                         'tables': [{'stations': STATIONS, 'columns': columns}]}
    return trips, alerts, files, trains


def derive(trips, alerts, files):
    """The day's plan, put together as the server does."""
    tables = SimpleNamespace(files=files, files_for=lambda n: [files[n]] if n in files else []) if files else None
    index = {'list': [stop(n) for n in STATIONS], 'all': [stop(n) for n in STATIONS]}
    stations = sztimetables.Stations(index['all'], [], {})
    with mock.patch.object(closures, 'inputs', return_value=(None, [], {}, index)), \
            mock.patch.object(closures, 'notices_fingerprint', return_value=0), \
            mock.patch.object(closures, 'build', lambda trips, real, loaded, t: closures.plan(trips, real, alerts, [], {}, index, t)), \
            mock.patch.object(closures, 'stations_of', return_value=stations), \
            mock.patch.object(closures, '_warn_once'), mock.patch.object(closures, '_tell_once'), \
            mock.patch.object(sztimetables, 'current', return_value=tables), \
            mock.patch('prestop_api.stopfix.replacement_stops', return_value=[]):
        return scheduled._derive_into({'key': None}, trips)


def legs(stretches) -> set:
    return {i for a, b, _ in stretches for i in range(a, b)}


def ends(alert) -> list:
    return alert['title'].split(': ')[1].split(' in ')[0].split(' - ')


def closed(alert, train) -> set:
    """Legs of a train on a notice's section, by the notice's own two names."""
    a, b = (STATIONS.index(n) for n in ends(alert))
    lo, hi = min(a, b), max(a, b)
    at = [STATIONS.index(s['name']) for s in train['stops']]
    return {i for i in range(len(at) - 1) if lo <= min(at[i], at[i + 1]) and max(at[i], at[i + 1]) <= hi}


class ClosureRules(SimpleTestCase):
    # Where a bus stands in for a train, the train is left out: on the map, on the board and in journeys alike, and
    # no train is both running and replaced on one section.
    @cases(150)
    @given(railways())
    def test_a_replaced_stretch_is_left_out_everywhere(self, railway):
        trips, alerts, files, trains = railway
        plan = derive(trips, alerts, files)
        for train in trains.values():
            found = replacement.crossed(plan, train)
            keys = [sz.station_key(s['name']) for s in train['stops']]
            for i in range(len(keys) - 1):
                gone = i in legs(found)
                self.assertEqual(replacement.replaced_at(plan['sections'].get(train['id']), keys[i], keys, train['departures'][i]), gone)
                self.assertEqual(replacement.waits(plan, train, i + 1, False, train['departures'][i + 1], train['departures'][i]) is False, gone)
        # Every bus of the plan that replaces a train leaves that train out all the way it runs for it.
        for bus in plan['synthetic']:
            for r in bus.get('replaces') or ([{'trainTripId': bus['trainTripId'], **bus}] if bus.get('trainTripId') else []):
                train = next(t for t in trains.values() if t['id'] == r['trainTripId'])
                self.assertLessEqual(set(range(r['fromIndex'], r['toIndex'])), legs(replacement.crossed(plan, train)), bus['id'])

    # A stretch said to be replaced has its bus: one of the plan's own, or the feed's where no timetable runs instead.
    @cases(150)
    @given(railways())
    def test_every_replaced_stretch_has_a_bus(self, railway):
        trips, alerts, files, trains = railway
        plan = derive(trips, alerts, files)
        feed = {t['id'] for t in trips if t['route']['mode'] == 'BUS'} - set(plan['suppressed'])
        for train in trains.values():
            for _, _, section in replacement.crossed(plan, train):
                self.assertIn(section['busTripId'], {*plan['by_id'], *feed})

    # A closed section has no train on it: every train the notice covers is left out there and has a bus (a train the
    # feed already runs a bus for on that very section keeps the feed's).
    @cases(300)
    @given(railways(timetables=False))
    def test_no_train_runs_on_a_closed_section(self, railway):
        trips, alerts, files, trains = railway
        plan = derive(trips, alerts, files)
        real = replacement.sections(trips)
        for alert in alerts:
            if alert['_to'] < T0:
                continue
            for train in trains.values():
                if alert['routeIds'] and train['route']['gtfsId'] not in alert['routeIds']:
                    continue
                on = closed(alert, train)
                if not any(set(ends(alert)) <= {s['name'] for s in t['stops']} for t in trains.values()):
                    continue  # no train of the day passes both ends: which stations lie between them is not known
                if any(on & set(range(s['fromIndex'], s['toIndex'])) for s in real.get(train['id'], [])):
                    continue
                self.assertLessEqual(on, legs(replacement.crossed(plan, train)), (alert['title'], train['route']['shortName']))

    # The buses guessed from the notices never take a stretch of a train that a bus already has, the feed's or a guessed one.
    @cases(150)
    @given(railways(timetables=False))
    def test_no_stretch_is_guessed_twice(self, railway):
        trips, alerts, files, trains = railway
        plan = derive(trips, alerts, files)
        real = replacement.sections(trips)
        for train in trains.values():
            seen = {i for s in real.get(train['id'], []) for i in range(s['fromIndex'], s['toIndex'])}
            for bus in (b for b in plan['synthetic'] if b['trainTripId'] == train['id']):
                own = set(range(bus['fromIndex'], bus['toIndex']))
                self.assertFalse(seen & own, bus['id'])
                seen |= own

    # LPV 2752 on 27 Dec 2026: the feed's bus beyond Divača must not keep the train on the closed Ljubljana - Logatec.
    def test_a_feed_bus_elsewhere_does_not_keep_a_train_on_a_closed_section(self):
        train = run('t2752', 'LPV 2752', STATIONS[:4], [T0 + i * 600 for i in range(4)])
        onward = run('b2752', 'BUS 27521', STATIONS[3:5], [T0 + 2000, T0 + 2600], 'BUS')
        closure = notice(f'Vozni red nadomestnega prevoza: {STATIONS[0]} - {STATIONS[2]} in obratno', [train['route']['gtfsId']])
        plan = derive([train, onward], [closure], {})
        self.assertEqual([(a, b) for a, b, _ in replacement.crossed(plan, train)], [(0, 2)])
