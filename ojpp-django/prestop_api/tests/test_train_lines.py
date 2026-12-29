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
