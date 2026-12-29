"""A train's line (KG4 T4): the trains between the same two places, abroad too, both directions, however the feed cuts
them into routes. fixtures/train_routes.json is every train route of the country on 2026-12-29: [id, agency, name,
stops, first stop's id and name, last stop's id and name] of its longest pattern."""
import json
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

from prestop_api import abroad, variants

FIXTURE = Path(__file__).with_name('fixtures') / 'train_routes.json'


def country():
    routes, patterns, names = {}, [], {}
    for rid, agency, name, count, first, first_name, last, last_name in json.loads(FIXTURE.read_text(encoding='utf-8')):
        routes[rid] = {'gtfsId': rid, 'agencyId': agency, 'mode': 'RAIL', 'shortName': name}
        names[first], names[last] = first_name, last_name
        patterns.append({'routeId': rid, 'stops': [first, *(f'{rid}:{i}' for i in range(count - 2)), last]})
    return routes, patterns, names


INTERNATIONAL = Path(__file__).with_name('fixtures') / 'international_patterns.json'


def international():
    """Every route of every international train on 2026-12-29, all its patterns: (routes, patterns, names) as
    variants.train_runs reads them, and route id -> the patterns as trips.build_line gives them, one departure each.
    The fixture's rows: [id, agency, name, [[first stop's id and name, last stop's id and name, stops], ...]]."""
    routes, patterns, names, lines = {}, [], {}, {}
    for rid, agency, name, rows in json.loads(INTERNATIONAL.read_text(encoding='utf-8')):
        routes[rid] = {'gtfsId': rid, 'agencyId': agency, 'mode': 'RAIL', 'shortName': name}
        for n, (first, first_name, last, last_name, count) in enumerate(rows):
            names[first], names[last] = first_name, last_name
            between = [f'{rid}:{n}:{i}' for i in range(count - 2)]
            patterns.append({'routeId': rid, 'stops': [first, *between, last]})
            goes = abroad.end_text(last_name, last) or abroad.train_ends(name, first_name, last_name)[1]
            lines.setdefault(rid, []).append({
                'id': f'{rid}::{n}', 'tripCount': 1, **({'goesTo': goes} if goes else {}),
                'stops': [{'stopId': first, 'name': first_name}, *({'stopId': s, 'name': 'vmes'} for s in between), {'stopId': last, 'name': last_name}],
                'departures': [{'tripId': f'{rid}::{n}', 'departure': f'2026-12-29T{6 + n:02d}:00:00+01:00'}]})
    return routes, patterns, names, lines


class InternationalLineTests(SimpleTestCase):
    """KG4 T6: an international train's line is one line. No leg of it is a way to choose, and none a second train."""

    def setUp(self):
        patch = mock.patch.dict(abroad._feed_ends, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.routes, patterns, names, self.lines = international()
        self.runs = variants.train_runs(self.routes, patterns, names)

    def shown(self, rid, patterns=None):
        return variants.one_way(self.runs[rid], patterns or self.lines[rid])

    def origin_stretches(self, rid):
        origin = variants.stopgroups.normalize(self.runs[rid]['from'])
        return {p['id'] for p in self.lines[rid]
                if variants.stopgroups.normalize(abroad.end_text(p['stops'][0]['name'], p['stops'][0]['stopId']) or p['stops'][0]['name']) == origin}

    def timed(self, rid, first, later):
        """The route's patterns, the stretch from the train's origin leaving at `first`, every other at `later`."""
        origin = self.origin_stretches(rid)
        return [{**p, 'departures': [{'tripId': p['id'], 'departure': f'2026-12-29T{first if p["id"] in origin else later}:00+01:00'}]}
                for p in self.lines[rid]]

    def test_every_route_of_every_international_train_shows_one_way(self):
        self.assertGreater(len(self.lines), 200)
        cut = 0
        for rid, run in self.runs.items():
            every = {p['id'] for p in self.lines[rid]}
            # By day: the origin's stretch leaves first, the others are the same train. By night: they left yesterday.
            for first, later, picks in (('07:00', '09:00', self.origin_stretches(rid) or every), ('20:00', '10:00', every)):
                shown = self.shown(rid, self.timed(rid, first, later))
                self.assertEqual(len(shown), 1, (self.routes[rid]['shortName'], rid, run['from'], run['to']))
                departures = shown[0]['departures']
                self.assertEqual({d['tripId'] for d in departures}, every, rid)  # none lost: a rider may come from any
                picked = {d['tripId'] for d in departures if not d.get('continued')}
                self.assertEqual(picked, picks, (self.routes[rid]['shortName'], rid, first))
                self.assertEqual(shown[0]['tripCount'], len(picked))
            cut += len(self.lines[rid]) > 1
        self.assertGreaterEqual(cut, 8)

    def test_zurich_zagreb_is_one_line_from_zurich(self):
        [rid] = [r for r, v in self.routes.items() if v['shortName'] == 'EN 40465']
        ends = [(p['stops'][0]['name'], p['stops'][-1]['name']) for p in self.lines[rid]]
        self.assertIn(('Dobova', 'Zagreb Glavni kolodvor'), ends)  # the feed's cut: this was a chip of its own
        # Tonight's from Zürich and, this morning, last night's on its way from Dobova: two trains, one way to choose.
        [line] = self.shown(rid, self.timed(rid, '20:40', '10:05'))
        self.assertEqual((line['stops'][0]['name'], line['goesTo']), ('Zürich HB', 'Zagreb'))
        self.assertEqual((line['tripCount'], [d.get('continued') for d in line['departures']]), (len(self.lines[rid]), [None] * len(self.lines[rid])))
        # The same stretch after the one from Zürich is the same train.
        [line] = self.shown(rid, self.timed(rid, '05:00', '10:05'))
        self.assertIn(f'{rid}::{ends.index(("Dobova", "Zagreb Glavni kolodvor"))}', [d['tripId'] for d in line['departures'] if d.get('continued')])

    def test_a_later_stretch_alone_is_the_train_and_a_domestic_line_keeps_its_patterns(self):
        [rid] = [r for r, v in self.routes.items() if v['shortName'] == 'EN 40465']
        later = [p for p in self.lines[rid] if p['stops'][0]['name'] == 'Dobova']
        none_first = [p if p in later else {**p, 'tripCount': 0, 'departures': []} for p in self.lines[rid]]
        [line] = variants.one_way(self.runs[rid], none_first)
        self.assertEqual([d.get('continued') for d in line['departures']], [None])
        home = [{'id': f'p{i}', 'tripCount': 1, 'departures': [], 'stops': [{'stopId': 'IJPP:1', 'name': a}, {'stopId': 'IJPP:2', 'name': b}]}
                for i, (a, b) in enumerate((('Ljubljana', 'Celje'), ('Ljubljana', 'Maribor')))]
        self.assertEqual(variants.one_way({'from': 'Ljubljana', 'to': 'Maribor'}, home), home)


class TrainLineTests(SimpleTestCase):
    def setUp(self):
        # What a timetable read earlier in the run learned must not decide this.
        patch = mock.patch.dict(abroad._feed_ends, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.routes, self.patterns, self.names = country()
        self.runs = variants.train_runs(self.routes, self.patterns, self.names)
        self.table = variants.build(self.routes, self.patterns, self.names, runs=self.runs)
        self.lines = {}
        for rid, run in self.runs.items():
            if run['head'] == rid:
                self.lines.setdefault(self.table[rid]['groupId'], []).append(rid)
        self.stack = [mock.patch.object(variants, 'table', return_value=self.table), mock.patch.object(variants, 'runs', return_value=self.runs)]
        for p in self.stack:
            p.start()
            self.addCleanup(p.stop)

    def named(self, *numbers, agency=abroad.SZ_AGENCY):
        return [r for r, v in self.routes.items() if v['shortName'] in numbers and v['agencyId'] == agency and 'INTL' not in r]

    def line_of(self, name):
        [rid] = self.named(name)
        return sorted(self.routes[r]['shortName'] for r in self.lines[self.table[rid]['groupId']])

    def test_every_line_of_the_country_holds_only_trains_between_its_two_places(self):
        # Where each train number's routes start and end, abroad ones by their place: the feed's own word, not variants'.
        ends = {}
        for r, p in zip(self.routes, self.patterns):
            stops = (p['stops'][0], p['stops'][-1])
            ends.setdefault(abroad._number(self.routes[r]['shortName']), set()).update(
                variants.stopgroups.normalize(abroad.end_text(self.names[s], s) or self.names[s]) for s in stops)
        self.assertGreater(len(self.lines), 100)
        for members in self.lines.values():
            ways = {tuple(sorted(variants.stopgroups.normalize(self.runs[r][e]) for e in ('from', 'to'))) for r in members}
            self.assertEqual(len(ways), 1, [self.routes[r]['shortName'] for r in members])
            [way] = ways
            for r in members:
                number = abroad._number(self.routes[r]['shortName'])
                # A place abroad may come from abroad.train_ends, where the feed has no leg to it.
                learned = {variants.stopgroups.normalize(e) for e in abroad.train_ends(self.routes[r]['shortName']) if e}
                self.assertLessEqual(set(way), ends[number] | learned, (self.routes[r]['shortName'], way))
            self.assertEqual({self.table[r]['via'] for r in members}, {None})
        # A foreign feed's leg is in its train's line, never a line of its own.
        for rid, run in self.runs.items():
            self.assertEqual(self.table[rid]['groupId'], self.table[run['head']]['groupId'], self.routes[rid]['shortName'])

    def test_ljubljana_budapest_holds_its_four_trains_and_no_maribor_one(self):
        self.assertEqual(self.line_of('MV 247'), ['IC 350', 'IC 351', 'MV 246', 'MV 247'])
        maribor = self.line_of('LPV 2002')
        self.assertNotIn('IC 351', maribor)
        self.assertIn('LPV 2001', maribor)  # both directions are one line

    def test_a_train_cut_at_maribor_runs_to_budapest_and_back(self):
        [own] = self.named('IC 351')
        self.assertEqual((self.runs[own]['from'], self.runs[own]['to']), ('Ljubljana', 'Budimpešta / Budapest'))
        self.assertEqual([self.routes[r]['shortName'] for r in variants.same_way(own)], ['MV 247'])
        back = variants.way_back(own)
        self.assertEqual(back['destination'], 'Ljubljana')
        self.assertIn(self.routes[back['routeId']]['shortName'], ('IC 350', 'MV 246'))
        # An old link to the foreign feed's stretch: the same line, its own train not listed twice.
        [leg] = [r for r in self.routes if self.runs[r]['head'] == own and r != own]
        self.assertEqual(self.table[leg], self.table[own])
        self.assertEqual([self.routes[r]['shortName'] for r in variants.same_way(leg)], ['MV 247'])

    def test_learning_the_same_days_again_changes_nothing_and_a_thinner_day_takes_no_end_back(self):
        def trip(number, trip_id, day, hour, *stops):
            times = [day * 86400 + 3600 * (hour + i) for i in range(len(stops))]
            return {'id': trip_id, 'serviceDay': day * 86400, 'route': {'gtfsId': f'IJPP:{trip_id}', 'mode': 'RAIL', 'shortName': number, 'agency': {'gtfsId': abroad.SZ_AGENCY}},
                    'stops': [{'gtfsId': 'IJPP:INTL-8100173' if s == 'Graz Hbf' else s, 'name': s} for s in stops], 'scheduledArrivals': times, 'scheduledDepartures': times,
                    'delays': [None] * len(stops)}
        whole = [trip('MV 7', 'sz-1', 1, 6, 'Ljubljana', 'Maribor'), trip('MV 7', 'INTL-1', 1, 8, 'Maribor', 'Graz Hbf')]
        thin = [trip('MV 7', 'sz-2', 2, 6, 'Ljubljana', 'Maribor')]
        abroad.learn([*whole, *thin])
        known = abroad.learned()
        self.assertEqual(abroad.train_ends('MV 7')[1], 'Gradec / Graz')
        for trips in (thin, [*whole, *thin], thin):
            abroad.learn(trips)
            self.assertEqual(abroad.learned(), known)

    def test_one_train_is_a_line_of_one_and_an_unknown_route_has_none(self):
        [own] = self.named('RG 1641')
        self.assertEqual(variants.same_way(own), [])
        self.assertIsNone(variants.way_back(own))
        self.assertEqual(variants.same_way('IJPP:no-such'), [])
        self.assertIsNone(variants.way_back('IJPP:no-such'))

    def test_a_route_without_a_number_or_a_pattern_stays_on_its_own(self):
        routes = {'IJPP:a': {'agencyId': abroad.SZ_AGENCY, 'mode': 'RAIL', 'shortName': 'Muzejski'},
                  'IJPP:b': {'agencyId': abroad.SZ_AGENCY, 'mode': 'RAIL', 'shortName': 'LP 1'}}
        table = variants.build(routes, [{'routeId': 'IJPP:a', 'stops': ['x', 'y']}], {'x': 'Celje', 'y': 'Velenje'})
        self.assertNotEqual(table['IJPP:a']['groupId'], table['IJPP:b']['groupId'])
