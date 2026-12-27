"""Rules of replacement timetables' days, operator names, map links, the vehicle count, live-data habits, and what traffic and usage
counting keep (sztimetables, operators, maplinks, mapping/coverage, gps_habit, traffic, analytics): see tests/rules.py."""
import tempfile
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from django.test import RequestFactory, SimpleTestCase, override_settings
from django.urls import get_resolver
from hypothesis import given
from hypothesis import strategies as st

from prestop_api import analytics, coverage, gps_habit, mapping, maplinks, operators, sztimetables, traffic

from .rules import breaking, cases

# Easter Sundays, from the church's tables: the server works them out itself.
EASTER = {2024: (3, 31), 2025: (4, 20), 2026: (4, 5), 2027: (3, 28), 2028: (4, 16), 2029: (4, 1), 2030: (4, 21), 2031: (4, 13),
          2032: (3, 28), 2033: (4, 17), 2034: (4, 9), 2035: (3, 25)}
# Slovenia's work-free days that stay on their date (zakon o praznikih in dela prostih dnevih).
FIXED = [(1, 1), (1, 2), (2, 8), (4, 27), (5, 1), (5, 2), (6, 25), (8, 15), (10, 31), (11, 1), (12, 25), (12, 26)]
DAYS = [date(y, 1, 1) + timedelta(days=i) for y in EASTER for i in range(366) if (date(y, 1, 1) + timedelta(days=i)).year == y]


def free(day: date) -> bool:
    easter = date(day.year, *EASTER[day.year])
    return (day.month, day.day) in FIXED or day in (easter, easter + timedelta(days=1), easter + timedelta(days=49))


# What each footnote of a replacement timetable says, as SŽ words it, and the days it then allows.
WORDINGS = {
    'ne vozi ob sobotah, nedeljah in praznikih': lambda d: d.weekday() < 5 and not free(d),
    'vozi le ob delovnikih': lambda d: d.weekday() < 5 and not free(d),
    'vozi ob sobotah, nedeljah in praznikih': lambda d: d.weekday() >= 5 or free(d),
    'ne vozi ob sobotah': lambda d: d.weekday() != 5,
    'vozi ob nedeljah': lambda d: d.weekday() == 6,
}


class TimetableDayRules(SimpleTestCase):
    # A timetable's bus runs on exactly the days its footnote names, holidays included: every day of twelve years.
    def test_a_footnote_names_exactly_its_days(self):
        from prestop_api.szpdf import texts
        data = {'valid': {'from': '2024-01-01', 'to': '2035-12-31'}}
        for wording, allows in WORDINGS.items():
            rule, _ = texts.footnote_rule(wording.capitalize() + '.', date(2024, 1, 1))
            data['footnotes'] = {'1': {'rule': rule}}
            col = {'footnotes': ['1']}
            self.assertEqual(breaking(DAYS, lambda d: sztimetables.runs_on(data, col, d) == allows(d)), [], wording)
        starred = {**data, 'footnotes': {}, 'notes': ['*Vozi le ob delovnikih.']}
        allows = WORDINGS['vozi le ob delovnikih']
        self.assertEqual(breaking(DAYS, lambda d: sztimetables.runs_on(starred, {'footnotes': [], 'mark': '*'}, d) == allows(d)), [])

    # A timetable runs only on the days it is valid: from the first to the last, or the listed ones.
    @cases(60)
    @given(st.integers(0, 700), st.integers(0, 60), st.lists(st.integers(0, 700), max_size=6))
    def test_a_timetable_runs_only_while_it_is_valid(self, start, length, listed):
        base = date(2026, 1, 1)
        first, last = base + timedelta(days=start), base + timedelta(days=start + length)
        named = {base + timedelta(days=n) for n in listed}
        for valid, days in (({'from': first.isoformat(), 'to': last.isoformat()}, {first + timedelta(days=i) for i in range(length + 1)}),
                            ({'from': min(named, default=first).isoformat(), 'to': max(named, default=last).isoformat(),
                              'dates': sorted(d.isoformat() for d in named) or None}, named or
                             {first + timedelta(days=i) for i in range(length + 1)})):
            data = {'valid': valid, 'footnotes': {}}
            around = [base + timedelta(days=i) for i in range(-1, 763)]
            self.assertEqual({d for d in around if sztimetables.runs_on(data, {'footnotes': []}, d)}, days)


COMPANY = ['Nomago', 'NOMAGO d.o.o.', 'Arriva', 'Arriva d.o.o.', 'LPP, d.o.o.', 'Lpp', 'AP Murska Sobota, d.d.', 'Marprom', '']
IDS = [f'{feed}:{n}' for feed in ('IJPP', 'LPP', 'Postojna') for n in range(4)]


class OperatorRules(SimpleTestCase):
    # Merging operators loses none of them, and merging what is merged changes nothing.
    @cases(200)
    @given(st.dictionaries(st.sampled_from(IDS), st.tuples(st.sampled_from(COMPANY), st.integers(0, 30)), max_size=9),
           st.dictionaries(st.sampled_from(IDS), st.tuples(st.sampled_from(IDS), st.sampled_from(['', 'Skupaj'])), max_size=4))
    def test_merging_loses_no_operator_and_is_done_once(self, known, aliases):
        aliases = {source: to for source, to in aliases.items() if source != to[0]}
        table = operators.build(known, aliases)
        canonical = table['canonical']
        self.assertLessEqual(set(known), set(canonical))
        for op in canonical.values():
            self.assertEqual(canonical[op], op)
        self.assertEqual(sorted(i for ids in table['sources'].values() for i in ids), sorted(canonical))
        rows = [{'id': i, 'name': known[i][0], 'modes': ['bus']} for i in known]
        with mock.patch.object(operators, 'table', return_value=table):
            data = {'operatorIds': list(known), 'routes': [{'operatorId': i, 'shape': [[14.5, 46.0]]} for i in known]}
            once = operators.rewrite(data)
            self.assertEqual(operators.rewrite(once), once)
            self.assertEqual(len(once['routes']), len(known))
            merged = operators.merge_rows(rows)
            self.assertLessEqual(set(known), {i for row in merged for i in row['sourceIds']})
            self.assertEqual(len({row['id'] for row in merged}), len(merged))
            self.assertEqual([(r['id'], r['name']) for r in operators.merge_rows(merged)], [(r['id'], r['name']) for r in merged])


def written(lat: float, lon: float) -> dict:
    """One point every way it can be pasted: {form: text}."""
    def dms(value, plus, minus):
        total = round(abs(value) * 360000)  # hundredths of a second
        return f'{total // 360000}°{total // 6000 % 60:02d}\'{(total % 6000) / 100:05.2f}"{plus if value >= 0 else minus}'
    a, b = f'{lat:.6f}', f'{lon:.6f}'
    return {
        'comma': f'{a}, {b}', 'space': f'{a} {b}', 'semicolon': f'{a};{b}', 'brackets': f'({a}, {b})',
        'dms': f'{dms(lat, "N", "S")} {dms(lon, "E", "W")}',
        'geo': f'geo:{a},{b}', 'geo-query': f'geo:{a},{b}?z=15',
        'q': f'https://maps.google.com/?q={a},{b}', 'query': f'https://www.google.com/maps/search/?api=1&query={a}%2C{b}',
        'll': f'https://maps.google.si/maps?ll={a},{b}', 'at': f'https://www.google.com/maps/@{a},{b},15z',
        'place': f'https://www.google.com/maps/place/Kranj/@45.0,13.0,12z/data=!3m1!4b1!3d{a}!4d{b}',
        'bare': f'www.google.com/maps/@{a},{b},15z',
    }


class MapLinkRules(SimpleTestCase):
    # A point written in any accepted form is read back as the same point.
    @cases(200)
    @given(st.floats(-89.9, 89.9), st.floats(-179.9, 179.9))
    def test_a_point_is_read_back_from_every_form(self, lat, lon):
        for form, text in written(lat, lon).items():
            if form in ('comma', 'space', 'semicolon', 'brackets', 'dms'):
                got = maplinks.parse_coordinates(text)
            else:
                self.assertTrue(maplinks.looks_like_link(text), text)
                got = (maplinks.parse_link(text) or {}).get('coords')
            self.assertIsNotNone(got, (form, text))
            self.assertLess(max(abs(got[0] - lat), abs(got[1] - lon)), 3e-6, (form, text, got))


    # No pasted text makes the server fail, whatever it looks like.
    @cases(400)
    @given(st.sampled_from(['https://www.google.com/maps', 'google.si/maps', 'geo:', 'https://', '']),
           st.lists(st.sampled_from(['/place/', '/@', '?q=', '&ll=', '!3d', '!4d', '%', '%E0%A4', '#', '+', ' ', ':', '[', ']', ',', '.', '-', '1', '46',
                                     '999', '°', 'N', 'E', "'", '"', 'ž', '/', '=', '@', '?',
                                     # Whole pieces of a link, some of them out of range.
                                     '!3d46.1!4d14.5', '!3d99!4d200', '@46.1,14.5', '@91,181', '?q=46,14', '?q=99,200', '99°N 200°E']), max_size=9).map(''.join))
    def test_no_pasted_text_is_an_error(self, start, rest):
        text = start + rest
        found = maplinks.parse_coordinates(text)
        if maplinks.looks_like_link(text):
            found = (maplinks.parse_link(text) or {}).get('coords') or found
        if found:
            self.assertTrue(-90 <= found[0] <= 90 and -180 <= found[1] <= 180)


NOW = 1_790_000_000.0
TRIPS = {'IJPP:a': {'routeId': 'IJPP:r'}, 'LPP:b': {'routeId': 'LPP:r'}}
ROUTES = {r: {'shortName': '1', 'mode': 'BUS', 'agencyId': 'IJPP:1'} for r in ('IJPP:r', 'LPP:r')}


@st.composite
def reports(draw):
    """One entity of a vehicle positions feed, as whole or broken as the feeds send them."""
    trip = draw(st.sampled_from([None, 'IJPP:a', 'LPP:b', 'IJPP:unknown', 'MARPROM:']))
    position = draw(st.sampled_from([{}, {'latitude': 46.0, 'longitude': 14.5}, {'latitude': 46.0, 'longitude': 14.5, 'bearing': 400, 'speed': -1},
                                     {'latitude': 146.0, 'longitude': 14.5}, {'latitude': float('nan'), 'longitude': 14.5}]))
    vehicle = {'position': position, 'timestamp': draw(st.sampled_from([0, int(NOW) - 30, int(NOW) - 3600, str(int(NOW) - 10)])),
               'stopId': draw(st.sampled_from([None, 'IJPP:1', 'IJPP:INTL-1', '']))}
    if trip:
        vehicle['trip'] = {'tripId': trip, **({'routeId': 'IJPP:r'} if draw(st.booleans()) else {})}
    if number := draw(st.sampled_from([None, 'v1', 'v2', 'IJPP:v3'])):
        vehicle['vehicle'] = {'id': number}
    return {'id': draw(st.sampled_from(['e1', 'e2', '', None])), 'vehicle': vehicle}


class VehicleCountRules(SimpleTestCase):
    # Every report of a vehicle is either drawn or counted under one reason, and no vehicle is drawn twice.
    @cases(400)
    @given(st.lists(reports(), max_size=6))
    def test_every_report_is_drawn_or_counted_once(self, entities):
        drops: list = []
        out = mapping.build_vehicles(entities, {}, TRIPS, ROUTES, {'IJPP:INTL-1': 'Villach Hbf'}, NOW, drops=drops)
        self.assertEqual(len(out) + len(drops), len(entities))
        self.assertEqual(len({id(d['item']) for d in drops}), len(drops))
        self.assertEqual(len({v['id'] for v in out}), len(out))
        rows = coverage.map_rows(entities, drops, {v['id'] for v in out}, None, mapping.entity_vehicle_id)
        self.assertEqual(len(rows), len(entities))
        self.assertNotIn('other', [r['status'] for r in rows])
        by_status, _, _ = coverage.tally(rows)
        self.assertEqual(sum(by_status.values()), len(entities))


LINE_IDS = [f'{feed}{n}' for feed in ('IJPP:', 'IJPP:LPP-', 'LPP:', 'Ptuj:') for n in range(2)]
JAN = date(2027, 1, 1)


class LiveHabitRules(SimpleTestCase):
    # Every line seen sending live data is steady, partial or rarely live: exactly one, whatever order it was read in.
    @cases(200)
    @given(st.lists(st.tuples(st.sampled_from(LINE_IDS[:3]), st.integers(0, 6), st.sampled_from([6, 7, 15])), max_size=30),
           st.lists(st.sampled_from(LINE_IDS), max_size=3), st.randoms(use_true_random=False))
    def test_every_line_has_one_habit(self, rows, ever, random):
        trips = [(line, JAN + timedelta(days=day), hour * 3600) for line, day, hour in rows]
        operator_of = {line: line.split(':')[0] for line in LINE_IDS}
        habit = gps_habit.learn(trips, operator_of, set(ever), min_days=3)
        groups = [habit['steady'], habit['partial'], habit['rare']]
        self.assertEqual(sum(map(len, groups)), len(frozenset().union(*groups)))
        self.assertEqual(frozenset().union(*groups), {line for line, _, _ in trips} | set(ever))
        random.shuffle(trips)
        self.assertEqual(gps_habit.learn(trips, operator_of, set(ever), min_days=3), habit)

    # A replacement bus, LPP's copy and a feed that sends no live data are never judged; no trip ran more days than counted.
    @cases(200)
    @given(st.lists(st.tuples(st.sampled_from(LINE_IDS), st.sampled_from(['IJPP:1161', 'IJPP:2']), st.sampled_from(['1', 'BUS 2']),
                              st.sets(st.integers(0, 13), max_size=8), st.sets(st.integers(0, 13), max_size=8)), min_size=1, max_size=6))
    def test_only_lines_that_may_be_judged_are(self, rows):
        listed, seen, live = [], {}, {}
        for line, operator, name, days, ran in rows:
            listed.append({'route': line, 'operator': operator, 'name': name, 'direction': 0, 'start': 3600,
                           'dates': {JAN + timedelta(days=d) for d in days}})
            for day in ran:
                seen[(line, JAN + timedelta(days=day))] = [3600]
        for t in listed:
            for day in t['dates']:
                live[(t['operator'], day)] = [3600, 3601, 3602, 3603, 3604, 3605, 3606]
        counts = {(t['operator'], day): [20, 20] for t in listed for day in t['dates']}
        slots = gps_habit.learn_slots(listed, seen, live, {'IJPP:1161', 'IJPP:2'}, {(t['operator'], t['name']) for t in listed},
                                      JAN, JAN + timedelta(days=13), counts=counts)
        for (operator, name, _, _), found in slots.items():
            self.assertTrue(any(gps_habit.judgeable(t['route'], operator, name) for t in listed
                                if (t['operator'], t['name']) == (operator, name)))
            self.assertNotEqual(operator, 'IJPP:1161')
            self.assertFalse(name.startswith('BUS '))
            for _, runs, days in found:
                self.assertLessEqual(runs, days)
        self.assertEqual(bool(slots), any(t['operator'] != 'IJPP:1161' and not t['name'].startswith('BUS ') and t['dates']
                                          and t['route'].startswith(('IJPP:', 'LPP:')) and not t['route'].startswith('IJPP:LPP-')
                                          for t in listed))


class Redis:
    """What the counting middleware asks of Redis, keeping every word it was given."""

    def __init__(self):
        self.said: list = []
        self.values: dict = {}

    def pipeline(self, transaction=False):
        return self

    def set(self, key, value, **_):
        self.said += [key, value]
        return self.values.setdefault(key, str(value).encode()) == str(value).encode()

    def get(self, key):
        return self.values.get(key)

    def __getattr__(self, name):
        def keep(*args):
            self.said.extend(args)
            return self
        return keep


class CountingRules(SimpleTestCase):
    # What is counted about a request holds no address and nothing the request named: no id, no search text.
    @cases(100)
    @given(st.ip_addresses(), st.sampled_from(['journeys', 'stops/search', 'trips/{}', 'stops/{}/board', 'lines/{}', 'nothing/{}']),
           st.text('abcdefghijklmnopqrstuvwxyz', min_size=12, max_size=20),
           st.sampled_from(['Mozilla/5.0 (iPhone) Safari', 'curl/8', 'Mozilla/5.0 (Windows NT 10.0) Edg/130', '']))
    def test_a_count_holds_no_address_and_no_id(self, address, path, secret, agent):
        ip, secret = str(address), f'IJPP:{secret}'
        redis = Redis()
        with override_settings(PRESTOP_ANALYTICS=True, PRESTOP_CLIENT_IP_HEADER='CF-Connecting-IP'), \
                mock.patch.object(analytics, '_redis', return_value=redis):
            from django.http import HttpResponse
            from django.urls import Resolver404, resolve
            request = RequestFactory().get(f'/api/v1/{path.format(secret)}', {'q': secret},
                                           headers={'CF-Connecting-IP': ip, 'User-Agent': agent})
            try:
                request.resolver_match = resolve(request.path)
            except Resolver404:
                request.resolver_match = None
            analytics.AnalyticsMiddleware(lambda r: HttpResponse('ok'))(request)
        said = ' '.join(map(str, redis.said))
        self.assertIn('analytics:h:', said)
        for private in (ip, secret, secret.split(':')[1]):
            self.assertNotIn(private, said)

    # Every address a visitor has in one IPv6 network counts as that one visitor; an IPv4 address is its own.
    @cases(200)
    @given(st.ip_addresses(v=6), st.integers(0, 2 ** 64 - 1), st.ip_addresses(v=4))
    def test_one_network_is_one_visitor(self, address, host, v4):
        import ipaddress
        neighbour = ipaddress.IPv6Address((int(address) >> 64 << 64) + host)
        if not address.ipv4_mapped and not neighbour.ipv4_mapped:
            self.assertEqual(traffic.network(str(address)), traffic.network(str(neighbour)))
        self.assertEqual(traffic.network(str(v4)), str(v4))
        self.assertEqual(traffic.network(f'::ffff:{v4}'), str(v4))

    # Once the month's outbound data is used up, no request from outside is worked on.
    @cases(40)
    @given(st.sampled_from(['/api/v1/journeys', '/api/v1/vehicles', '/api/v1/health', '/api/v1/push/subscribe', '/api/v1/x']),
           st.ip_addresses(), st.booleans())
    def test_a_stopped_server_answers_nobody(self, path, address, admitted):
        from django.http import HttpResponse
        worked = []
        with tempfile.TemporaryDirectory() as state:
            (Path(state) / 'stopped').touch()
            with override_settings(PRESTOP_TRAFFIC_GUARD=True, PRESTOP_CLIENT_IP_HEADER='CF-Connecting-IP',
                                   PRESTOP_TRAFFIC_STATE_DIR=state):
                guard = traffic.TrafficGuardMiddleware(lambda r: worked.append(r) or HttpResponse('ok'))
                request = RequestFactory().get(path, headers={'CF-Connecting-IP': str(address)})
                if admitted:
                    request.COOKIES[traffic.COOKIE] = 'anything'
                response = guard(request)
        self.assertEqual((response.status_code, worked), (503, []))
