"""Rules of journeys, transfers and trains across a border (journeys, journey_legs, transfer_walk): see tests/rules.py."""
from datetime import datetime, timedelta, timezone
from unittest import mock

from django.test import SimpleTestCase
from hypothesis import given
from hypothesis import strategies as st

from prestop_api import abroad, journey_legs, journeys, roads, sz, tracks, trainlive, transfer_walk

from .rules import breaking, cases
from .test_insane import request

LJUBLJANA = ('Ljubljana', 'IJPP:1122804')
SEZANA = ('Sežana', 'IJPP:1122995')
DOBOVA = ('Dobova', 'IJPP:1122711')
VILLA_OPICINA = ('Villa Opicina', 'IJPP:INTL-8300200')
ZAGREB = ('Zagreb Glavni kolodvor', 'IJPP:INTL-7800020')
STOPS = [LJUBLJANA, SEZANA, DOBOVA, VILLA_OPICINA, ZAGREB]
CET = timezone(timedelta(hours=1))
ASKED = datetime(2026, 12, 29, 8, 0, tzinfo=CET)
STATUS_ORDER = ['missed', 'tight', 'safe']


def at(minute: float) -> str:
    return (ASKED + timedelta(minutes=minute)).isoformat()


def ts(stamp: str) -> float:
    return datetime.fromisoformat(stamp).timestamp()


def place(stop: tuple) -> dict:
    return {'name': stop[0], 'lat': 46.0, 'lon': 14.0 + STOPS.index(stop) / 100, 'stop': {'gtfsId': stop[1], 'platformCode': None}}


def raw_ride(start: int, end: int, frm: tuple, to: tuple, name: str = 'RG 1', mode: str = 'RAIL', trip: str = 'IJPP:t', late: int = 0,
             calls: int = 1) -> dict:
    """A ride as OTP answers it; times in minutes from the time asked, `late` minutes of live delay."""
    estimated = lambda m: {'time': at(m + late)} if late else None
    return {'mode': mode, 'transitLeg': True, 'interlineWithPreviousLeg': False, 'realtimeState': 'SCHEDULED', 'duration': (end - start) * 60,
            'start': {'scheduledTime': at(start), 'estimated': estimated(start)}, 'end': {'scheduledTime': at(end), 'estimated': estimated(end)},
            'from': place(frm), 'to': place(to), 'route': {'gtfsId': f'IJPP:r-{name}', 'shortName': name, 'mode': mode, 'agency': {'gtfsId': 'IJPP:1161'}},
            'headsign': to[0], 'trip': {'gtfsId': trip, 'tripHeadsign': to[0], 'departureStoptime': {'scheduledDeparture': 8 * 3600}},
            'intermediatePlaces': [{'name': 'M', 'lat': 46.0, 'lon': 14.2}] * calls, 'legGeometry': {'points': ''}, 'alerts': []}


def raw_walk(start: int, end: int, frm: tuple, to: tuple) -> dict:
    return {'mode': 'WALK', 'transitLeg': False, 'interlineWithPreviousLeg': False, 'realtimeState': None, 'duration': (end - start) * 60,
            'start': {'scheduledTime': at(start), 'estimated': None}, 'end': {'scheduledTime': at(end), 'estimated': None},
            'from': {**place(frm), 'stop': None}, 'to': {**place(to), 'stop': None}, 'route': None, 'headsign': None, 'trip': None,
            'intermediatePlaces': None, 'legGeometry': {'points': ''}, 'alerts': []}


def answer(*connections) -> dict:
    return {'planConnection': {'edges': [{'node': {'walkTime': 0, 'legs': list(legs)}} for legs in connections]}}


@st.composite
def connections(draw, late=False):
    """A connection as OTP gives one: walks and rides one after the other in time, each starting where the last ended."""
    legs, clock, where = [], draw(st.integers(0, 600)), draw(st.sampled_from(STOPS))
    for i in range(draw(st.integers(1, 4))):
        walked = draw(st.integers(0, 10))
        if walked or draw(st.booleans()):
            legs.append(raw_walk(clock, clock + walked, where, where))
            clock += walked
        clock += draw(st.integers(0, 70))
        then = draw(st.sampled_from([s for s in STOPS if s != where]))
        mode = draw(st.sampled_from(['RAIL', 'BUS']))
        minutes = draw(st.integers(1, 180))
        legs.append(raw_ride(clock, clock + minutes, where, then, draw(st.sampled_from(['RG 1', 'EC 115', 'LP 2112'])), mode, f'IJPP:t{i}',
                             draw(st.integers(-3, 20)) if late else 0, draw(st.integers(0, 3))))
        clock, where = clock + minutes, then
    if draw(st.booleans()):
        legs.append(raw_walk(clock, clock + draw(st.integers(0, 10)), where, where))
    return legs


modes = st.sampled_from([(False, 0), (False, 180), (False, 900), (True, 0), (True, -60)])  # (insane, the rider's buffer)


def rides_of(journey: dict) -> list:
    return [leg for leg in journey['legs'] if leg['mode'] != 'walk']


class JourneyRules(SimpleTestCase):
    def setUp(self):
        for patcher in (mock.patch.object(trainlive, 'trip_updates', return_value={}), mock.patch.object(tracks.tracks, 'track', return_value=(None, False)),
                        mock.patch.object(roads, 'repair_in_bays', side_effect=lambda shape, *a, **k: (shape, None)),
                        mock.patch.dict(abroad._copies, clear=True), mock.patch.dict(abroad._carriers, clear=True),
                        mock.patch.dict(abroad._feed_ends, clear=True)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def build(self, raw: dict, insane=False, slack=180, **req) -> list:
        return journeys.build_journeys(raw, request(insane=insane, slack=slack, **req), [])

    # Times in a journey never run backwards: every leg ends after it starts, and starts after the one before it ended.
    @cases(80)
    @given(connections(), modes)
    def test_times_never_run_backwards(self, legs, mode):
        [journey] = self.build(answer(legs), *mode)
        times = [ts(leg[key]) for leg in journey['legs'] for key in ('scheduledDeparture', 'scheduledArrival')]
        self.assertEqual(times, sorted(times))
        self.assertEqual((journey['scheduledDeparture'], journey['scheduledArrival']),
                         (journey['legs'][0]['scheduledDeparture'], journey['legs'][-1]['scheduledArrival']))
        for leg in journey['legs']:
            self.assertLessEqual(ts(leg['effectiveDeparture']), ts(leg['effectiveArrival']))

    # Joining the two legs a feed makes of one train loses no stop and no time: every ride of OTP's is inside a ride of
    # the journey, with every one of its calls.
    @cases(80)
    @given(connections(), modes)
    def test_joining_loses_no_stop_and_no_time(self, legs, mode):
        [journey] = self.build(answer(legs), *mode)
        raw = [leg for leg in legs if leg['transitLeg']]
        out = rides_of(journey)
        for leg in raw:
            self.assertTrue(any(ts(o['scheduledDeparture']) <= ts(leg['start']['scheduledTime']) and
                                ts(leg['end']['scheduledTime']) <= ts(o['scheduledArrival']) for o in out), leg['route']['shortName'])
        self.assertEqual(sum(o['stopCount'] for o in out), sum(len(leg['intermediatePlaces']) + 1 for leg in raw))
        self.assertEqual((out[0]['origin']['stopId'], out[-1]['destination']['stopId']),
                         (raw[0]['from']['stop']['gtfsId'], raw[-1]['to']['stop']['gtfsId']))

    # One train is never a change to itself: the two legs a border makes of it are one ride, with no transfer.
    @cases()
    @given(st.sampled_from([(LJUBLJANA, DOBOVA, ZAGREB), (ZAGREB, DOBOVA, LJUBLJANA), (LJUBLJANA, SEZANA, VILLA_OPICINA),
                            (VILLA_OPICINA, SEZANA, LJUBLJANA)]),
           st.integers(1, 9999), st.integers(0, 600), st.integers(1, 200), st.integers(0, 60), st.integers(1, 200), st.booleans(), modes)
    def test_one_train_is_never_a_change_to_itself(self, way, number, start, first, stand, second, step, mode):
        frm, border, to = way
        join = start + first
        legs = [raw_ride(start, join, frm, border, f'EC {number}', trip='IJPP:a')]
        if step and stand:  # the gateway's walk from one of the station's platforms to the next
            legs.append(raw_walk(join, join + 1, border, border))
        legs.append(raw_ride(join + stand, join + stand + second, border, to, f'R {number}', trip='IJPP:b'))
        [journey] = self.build(answer(legs), *mode)
        self.assertEqual((len(journey['legs']), journey['transfers'], journey['transferCount']), (1, [], 0))

    # A change of vehicle is rated once, on the leg it boards, and never needs less time than the walk OTP gives.
    @cases(80)
    @given(connections(late=True), modes)
    def test_every_change_is_rated_and_counts_the_walk(self, legs, mode):
        [journey] = self.build(answer(legs), *mode)
        out = rides_of(journey)
        self.assertEqual([t['legId'] for t in journey['transfers']], [leg['id'] for leg in out[1:]])
        walks, walked = [], 0
        for leg in legs:
            if leg['transitLeg']:
                walks.append(walked)
                walked = 0
            else:
                walked += leg['duration']
        insane, buffer = mode
        for transfer, before, after in zip(journey['transfers'], out, out[1:]):
            available = ts(after['effectiveDeparture']) - ts(before['effectiveArrival'])
            self.assertGreaterEqual(transfer['requiredSeconds'], walks[out.index(after)] if len(out) == len(walks) else 0)
            if not insane:
                self.assertEqual(transfer['availableSeconds'], round(available))
            if transfer['status'] == 'safe':  # comfortable: the walk and the rider's buffer fit
                self.assertGreaterEqual(transfer['availableSeconds'], transfer['requiredSeconds'] + min(buffer, 0 if insane else buffer))

    # More time for the same change never rates it worse.
    @cases(60)
    @given(st.integers(0, 90), st.integers(0, 90), st.integers(0, 10), modes)
    def test_more_time_never_rates_a_change_worse(self, a, b, walked, mode):
        def status(gap):
            legs = [raw_ride(0, 20, LJUBLJANA, SEZANA, mode='BUS', trip='IJPP:a'), raw_walk(20, 20 + walked, SEZANA, SEZANA),
                    raw_ride(20 + walked + gap, 200, SEZANA, DOBOVA, mode='BUS', trip='IJPP:b')]
            [journey] = self.build(answer(legs), *mode)
            return STATUS_ORDER.index(journey['transfers'][0]['status'])
        self.assertLessEqual(status(min(a, b)), status(max(a, b)))

    # A change is never called comfortable when it is shorter than the walk and the asked buffer, and more time never
    # rates it worse (all inputs, in steps of five seconds).
    def test_a_change_is_comfortable_only_with_the_walk_and_the_buffer(self):
        for walk in range(0, 901, 15):
            for buffer in range(0, 1801, 60):
                statuses = [transfer_walk.rate(available, walk, buffer) for available in range(-120, 2821, 5)]
                order = [STATUS_ORDER.index(s) for s, _, _ in statuses]
                self.assertEqual(order, sorted(order), (walk, buffer))
                bad = breaking(zip(range(-120, 2821, 5), statuses),
                               lambda x: (x[1][0] == 'safe') == (x[0] >= walk + buffer) and (x[1][0] == 'missed') == (x[0] < walk)
                               and x[1][1] == (x[0] >= walk + buffer) and (x[1][2] == 'comfortable') == (x[1][0] == 'safe'))
                self.assertEqual(bad, [], (walk, buffer))

    # A journey never leaves before the time asked, or arrives after it, also where SŽ's times are put on a foreign
    # feed's copy of its train (a minute of OTP's own rounding aside).
    @cases()
    @given(st.integers(0, 40), st.integers(-30, 30), st.integers(5, 120), st.sampled_from(['departAt', 'arriveBy']))
    def test_a_journey_keeps_to_the_time_asked(self, wait, moved, minutes, mode):
        start = wait if mode == 'departAt' else -wait - minutes
        legs = [raw_ride(start, start + minutes, LJUBLJANA, SEZANA, 'EC 115', trip='IJPP:copy')]
        day = int(ASKED.replace(hour=12).timestamp()) - 43200
        first = int(ts(at(start))) - day  # the train's departure from its first stop, after its service day began
        legs[0]['trip']['departureStoptime'] = {'scheduledDeparture': first}
        own = {'sz': 'IJPP:own', 'route': legs[0]['route'], 'first': first, 'cancelled': False, 'ends': (sz.station_key('Ljubljana'), sz.station_key('Sežana')),
               'stops': [{'name': s[0], 'gtfsId': s[1], 'lat': 46.0, 'lon': 14.0} for s in (LJUBLJANA, SEZANA)],
               'stations': {sz.station_key(s[0]): (ts(at(m + moved)) - day,) * 2 for s, m in ((LJUBLJANA, start), (SEZANA, start + minutes))}}
        with mock.patch.dict(abroad._copies, {('IJPP:copy', day): own}):
            req = request(insane=False, slack=180, timeMode=mode, dateTime=ASKED.isoformat())
            found = journeys.within_time(journeys.build_journeys(answer(legs), req, []), req)
        for journey in found:
            if mode == 'departAt':
                self.assertGreaterEqual(ts(journey['effectiveDeparture']), ASKED.timestamp() - journeys.TIME_SLACK)
            else:
                self.assertLessEqual(ts(journey['effectiveArrival']), ASKED.timestamp() + journeys.TIME_SLACK)
        # ...and one that keeps to it is not lost.
        kept = start + moved >= -1 if mode == 'departAt' else start + minutes + moved <= 1
        self.assertEqual(len(found), int(kept))


class RoundTripRules(SimpleTestCase):
    # A round trip is planned in two parts and joined: no leg is lost, and the way back starts after the way out ended
    # and the rider's buffer.
    @cases()
    @given(st.lists(st.integers(0, 300), min_size=1, max_size=4), st.lists(st.integers(0, 600), min_size=1, max_size=6),
           st.integers(0, 900), st.sampled_from(['departAt', 'arriveBy']))
    def test_a_round_trip_joins_its_two_parts(self, outs, backs, slack, mode):
        home = {'name': 'Home', 'latitude': 46.0, 'longitude': 14.0, 'kind': 'address'}
        turn = {**home, 'name': 'Turn', 'latitude': 46.3}
        out_legs = [[raw_ride(m, m + 30, LJUBLJANA, SEZANA, trip=f'IJPP:o{m}')] for m in outs]
        back_legs = [[raw_ride(m, m + 30, SEZANA, LJUBLJANA, trip=f'IJPP:b{m}')] for m in backs]
        req = request(insane=False, slack=slack, origin=home, destination=home, via=[turn], timeMode=mode, dateTime=ASKED.isoformat())
        first, second = (back_legs, out_legs) if mode == 'arriveBy' else (out_legs, back_legs)
        script = [answer(*first), answer(*second)]
        with mock.patch.object(journeys, 'search', side_effect=lambda *a: script.pop(0)):
            data = journeys._plan(req, lambda *a: script.pop(0))
        for edge in data['planConnection']['edges']:
            legs = edge['node']['legs']
            self.assertEqual(len(legs), 2)
            self.assertIn([legs[0]], out_legs)
            self.assertIn([legs[1]], back_legs)
            self.assertGreaterEqual(ts(legs[1]['start']['scheduledTime']), ts(legs[0]['end']['scheduledTime']) + slack)


@st.composite
def bus_days(draw):
    """A train's six stations, the hops a bus runs instead, and the day's buses (station by station, each its times)."""
    names = ['A', 'B', 'C', 'D', 'E', 'F']
    calls = lambda stations, start: [start + sum(steps[:i + 1]) - steps[0] for i, steps in ((j, gaps) for j in range(len(stations)))
                                     for gaps in [draw_steps(len(stations))]]

    def draw_steps(n):
        return draw(st.lists(st.integers(1, 30), min_size=n, max_size=n))

    def run(stations):
        clock, times = draw(st.integers(0, 90)), []
        for _ in stations:
            times.append(clock * 60)
            clock += draw(st.integers(1, 30))
        return {'stops': [{'name': n} for n in stations], 'departures': times, 'arrivals': times}
    train = run(names)
    buses = [run([names[i] for i in sorted(draw(st.sets(st.integers(0, 5), min_size=2, max_size=4)))]) for _ in range(draw(st.integers(0, 3)))]
    replaced = draw(st.sets(st.integers(0, 4)))
    return train, buses, replaced


class BusRideRules(SimpleTestCase):
    """journey_legs._fastest: the ride that takes a train's stretch where buses run instead of some of it."""

    def every_way(self, train, buses, replaced, start, end, ready, deadline):
        """Every way from `start` to `end` there is, of at most MAX_PIECES pieces: (arrival, -departure, pieces)."""
        keys = [s['name'] for s in train['stops']]
        found = []

        def go(where, clock, left, pieces, seen):
            if where == keys[end]:
                if deadline is None or clock <= deadline:
                    found.append((clock, -left, pieces))
                return
            if pieces >= journey_legs.MAX_PIECES:
                return
            for run in [train, *buses]:
                names = [s['name'] for s in run['stops']]
                if where not in names:
                    continue
                i = names.index(where)
                if clock is not None and run['departures'][i] < clock:
                    continue
                for j in range(i + 1, len(names)):
                    if run is train and set(range(i, j)) & replaced:
                        break
                    if names[j] in seen or names[j] not in keys[start:end + 1]:
                        continue
                    go(names[j], run['arrivals'][j], run['departures'][i] if left is None else left, pieces + 1, seen | {names[j]})
        go(keys[start], ready, None, 0, {keys[start]})
        return found

    # The ride on the train and the day's buses is one unbroken way in order of time, never on the train where a bus
    # runs instead, and no other way arrives earlier.
    @cases(100)
    @given(bus_days(), st.sampled_from([(0, 5), (0, 3), (1, 4), (2, 5)]), st.one_of(st.none(), st.integers(0, 6000)),
           st.one_of(st.none(), st.integers(0, 12000)))
    def test_a_ride_with_buses_is_unbroken_and_the_first_to_arrive(self, day, ends, ready, deadline):
        train, buses, replaced = day
        start, end = ends
        path = journey_legs._fastest(train, start, end, buses, replaced, ready, deadline)
        ways = self.every_way(train, buses, replaced, start, end, ready, deadline)
        if not path:
            self.assertEqual(ways, [])
            return
        where, clock = train['stops'][start]['name'], ready
        for kind, *what in path:
            run, i, j = (train, *what) if kind == 'train' else what
            self.assertEqual(run['stops'][i]['name'], where)
            self.assertTrue(clock is None or run['departures'][i] >= clock)
            if kind == 'train':
                self.assertFalse(set(range(i, j)) & replaced)
            where, clock = run['stops'][j]['name'], run['arrivals'][j]
        self.assertEqual(where, train['stops'][end]['name'])
        self.assertTrue(deadline is None or clock <= deadline)
        self.assertEqual(clock, min(arrival for arrival, _, _ in ways))


DAY = datetime(2099, 12, 7).date()  # a Monday far ahead: no day of it has gone by


class PagingRules(SimpleTestCase):
    """OTP stands in as a table of pages per service day; `_plan` answers from it."""

    def walk(self, days: dict, direction: str) -> list:
        """Every (day, page) shown by following `direction` from the first answer, until a week is left behind."""
        def answer_for(day: int, page: int) -> dict:
            count = days.get(day, 0)
            edges = [{'node': {'legs': [day], 'at': (day, page)}}] if 0 <= page < count else []
            info = {'startCursor': f'c{day}.{page}', 'endCursor': f'c{day}.{page}', 'hasPreviousPage': 0 < page < count,
                    'hasNextPage': page + 1 < count} if edges else {}
            return {'planConnection': {'edges': edges, 'pageInfo': info}}

        def plan(req, query):
            if req['pageCursor']:
                day, page = map(int, req['pageCursor'][1:].split('.'))
                return answer_for(day, page + (1 if req['pageDirection'] == 'later' else -1))
            arriving = req['timeMode'] == 'arriveBy'
            day = (journeys.service_day(req['dateTime']) - DAY).days - (1 if arriving else 0)
            return answer_for(day, days.get(day, 0) - 1 if arriving else 0)

        req = request(insane=False, slack=180, dateTime=datetime(2099, 12, 7, 10, tzinfo=CET).isoformat())
        with mock.patch.object(journeys, '_plan', side_effect=plan):
            data = plan({**req, 'pageCursor': None}, None)
            shown = [edge['node']['at'] for edge in data['planConnection']['edges']]
            key = 'next' if direction == 'later' else 'previous'
            for _ in range(200):
                cursor = journeys.page_info(data, req)[key]
                if cursor is None:
                    return shown
                data = journeys._paged({**req, 'pageCursor': cursor, 'pageDirection': direction}, None)
                shown += [edge['node']['at'] for edge in data['planConnection']['edges']]
        self.fail('paging does not end')

    # Paging later or earlier shows every page of every service day once, in order: none repeated, none skipped.
    @cases()
    @given(st.lists(st.integers(0, 3), min_size=1, max_size=17), st.sampled_from(['later', 'earlier']))
    def test_paging_never_repeats_and_never_skips_a_day(self, counts, direction):
        first = 0 if direction == 'later' else -journeys.MAX_PAGE_DAYS
        days = {first + i: count for i, count in enumerate(counts)}
        if direction == 'earlier':
            days[0] = max(1, days.get(0, 1))
        with mock.patch.object(journeys.time, 'time', return_value=datetime(2099, 11, 1, tzinfo=CET).timestamp()):
            shown = self.walk(days, direction)
        reach = range(0, journeys.MAX_PAGE_DAYS + 1) if direction == 'later' else range(-journeys.MAX_PAGE_DAYS, 1)
        start = [(0, 0)] if days.get(0) else []
        every = [(day, page) for day in reach for page in range(days.get(day, 0))]
        expected = every if direction == 'later' else start + [p for p in reversed(every) if p[0] < 0]  # day 0's other pages are later ones
        self.assertEqual(shown, expected)
