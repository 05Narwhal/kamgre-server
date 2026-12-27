"""Rules of stop grouping (stopgroups): see tests/rules.py."""
import math

from django.test import SimpleTestCase
from hypothesis import given
from hypothesis import strategies as st

from prestop_api import stopgroups

from .rules import cases

LAT, LON = 46.05, 14.5
NAMES = ['Ljubljana Tivoli', 'Tivoli', 'Ljubljana Tivoli/Lj.', 'Tivoli smer Center', 'Kranj AP', 'AP Kranj', 'Kranj', 'Kranj ZD',
         'Brežice OB', 'Brežice Občina', 'Log', 'Logatec', 'Dol', 'Dolnja vas', 'Središka', 'Savsko naselje']
WAYS = [(0.0, 1.0), (0.0, -1.0), (1.0, 0.0), (-1.0, 0.0), (0.71, 0.71)]
FEEDS = ['IJPP', 'LPP', 'MOKranj']


def at(x: float, y: float) -> tuple[float, float]:
    """(latitude, longitude) of a point x metres east and y metres north."""
    return LAT + y / 110_574, LON + x / (111_320 * math.cos(math.radians(LAT)))


@st.composite
def towns(draw):
    """Stops close together as the feeds give them: namesakes, poles on one spot, both ways, a station now and then."""
    stops, ways = [], {}
    # Few names a town: namesakes chain along a road.
    names = draw(st.lists(st.sampled_from(NAMES), min_size=1, max_size=3, unique=True))
    for i in range(draw(st.integers(2, 9))):
        # A coarse grid, so that stops often share a spot or lie equally far from a third one.
        x, y = draw(st.integers(0, 12)) * draw(st.sampled_from([1, 5, 20, 40])), draw(st.integers(0, 4)) * draw(st.sampled_from([1, 5, 20]))
        lat, lon = at(x, y)
        sid = f'{draw(st.sampled_from(FEEDS))}:{i}'
        stops.append({'id': sid, 'name': draw(st.sampled_from(names)), 'latitude': lat, 'longitude': lon,
                      'modes': ['rail'] if draw(st.integers(0, 4)) == 0 else ['bus'], 'operatorIds': []})
        way = draw(st.sampled_from([None, 'one', 'one', 'one', 'both']))
        if way:
            first = draw(st.sampled_from(WAYS))
            ways[sid] = [first] if way == 'one' else [first, (-first[0], -first[1])]
    ends = {s['id'] for s in stops if draw(st.booleans())}
    return stops, ways, ends


@st.composite
def roads(draw):
    """Namesake bus stops of several feeds along one road, evenly spaced or nearly: chains, and ties in distance. Now and
    then a railway station stands at one end."""
    step = draw(st.sampled_from([30, 40, 70, 100, 140]))
    name = draw(st.sampled_from(NAMES))
    stops = []
    station = draw(st.booleans())
    for i in range(draw(st.integers(3, 6))):
        lat, lon = at(i * step, 0)
        stops.append({'id': f'{draw(st.sampled_from(FEEDS))}:{i}', 'name': name, 'latitude': lat, 'longitude': lon,
                      'modes': ['rail'] if station and i == 0 else ['bus'], 'operatorIds': []})
    ways = {s['id']: [draw(st.sampled_from(WAYS[:2]))] for s in stops} if draw(st.booleans()) else {}
    return stops, ways, set()


def grouped(stops, ways, ends):
    merged, index = stopgroups.merge(stops, ways=ways, ends=ends)
    return merged, {frozenset(ids) for ids in index.values()}


def pairs(group):
    members = sorted(group)
    return [(a, b) for i, a in enumerate(members) for b in members[i + 1:]]


class StopRules(SimpleTestCase):
    # Whether two names are alike does not depend on which is said first.
    @cases(300)
    @given(st.sampled_from(NAMES), st.sampled_from(NAMES))
    def test_alike_names_are_alike_both_ways(self, a, b):
        self.assertEqual(stopgroups.similar(a, b), stopgroups.similar(b, a))

    # The stops, the places and the sites are the same whatever order the feeds give the stops in.
    @cases(400)
    @given(st.one_of(towns(), roads()), st.randoms(use_true_random=False))
    def test_the_groups_do_not_depend_on_the_order_of_the_stops(self, town, random):
        stops, ways, ends = town
        other = stops[:]
        random.shuffle(other)
        merged, groups = grouped(stops, ways, ends)
        # The other way round as well: the order that turns every tie in distance over.
        self.assertEqual(groups, grouped(stops[::-1], ways, ends)[1])
        again, groups_again = grouped(other, ways, ends)
        self.assertEqual(groups, groups_again)
        by_id = lambda markers: {m['id']: m for m in markers}
        self.assertEqual(by_id(merged), by_id(again))
        self.assertEqual(stopgroups.places(merged), stopgroups.places(again))
        self.assertEqual(stopgroups.sites(merged), stopgroups.sites(again))
        sides, sides_again = list(merged), list(again)
        stopgroups.place_sides(sides, stops, ways)
        stopgroups.place_sides(sides_again, other, ways)
        self.assertEqual(by_id(sides), by_id(sides_again))

    # Which markers make one place or one site does not depend on their order either, ties in distance included.
    @cases(200)
    @given(st.lists(st.tuples(st.integers(-4, 4), st.sampled_from(['Tivoli', 'Ljubljana Tivoli'])), min_size=3, max_size=7),
           st.sampled_from([20, 40, 80]), st.randoms(use_true_random=False))
    def test_places_do_not_depend_on_the_order_of_the_markers(self, spots, step, random):
        markers = [{'id': f'IJPP:{i}', 'name': name, 'latitude': at(x * step, 0)[0], 'longitude': at(x * step, 0)[1], 'modes': ['bus']}
                   for i, (x, name) in enumerate(spots)]
        other = markers[:]
        random.shuffle(other)
        self.assertEqual(stopgroups.places(markers), stopgroups.places(other))
        self.assertEqual(stopgroups.sites(markers), stopgroups.sites(other))

    # Two bus stops that each face one way, and opposite ones, are never one stop (two feeds' namesake bus stations and
    # exact copies of one pole aside): that is the two sides of a road.
    @cases(400)
    @given(towns())
    def test_two_sides_of_a_road_are_never_one_stop(self, town):
        stops, ways, ends = town
        by_id = {s['id']: s for s in stops}
        for group in grouped(stops, ways, ends)[1]:
            if any('rail' in by_id[i]['modes'] for i in group):
                continue  # a railway station and the bus stops named after it are one place, whichever way
            for a, b in pairs(group):
                wa, wb = ways.get(a), ways.get(b)
                if not (wa and wb) or len(wa) > 1 or len(wb) > 1 or wa[0][0] * wb[0][0] + wa[0][1] * wb[0][1] > -0.5:
                    continue
                x, y = by_id[a], by_id[b]
                station = 'AP' in (x['name'] + ' ' + y['name']).split() and stopgroups.normalize(x['name']) == stopgroups.normalize(y['name'])
                self.assertTrue(station or stopgroups.meters(x, y) <= stopgroups.SAME_POLE_METERS,
                                (a, x['name'], b, y['name'], stopgroups.meters(x, y)))

    # No stop is wider than it may be: two of its members lie at most MERGE_METERS apart, and beside a railway station
    # every member lies that near one of its stations, or at the same spot as one that does.
    @cases(400)
    @given(st.one_of(towns(), roads()))
    def test_no_stop_is_wider_than_its_limit(self, town):
        stops, ways, ends = town
        by_id = {s['id']: s for s in stops}
        for group in grouped(stops, ways, ends)[1]:
            members = [by_id[i] for i in group]
            stations = [s for s in members if 'rail' in s['modes']]
            if not stations:
                widest, limit = max(stopgroups.meters(a, b) for a in members for b in members), stopgroups.MERGE_METERS
            else:
                widest = max(min(stopgroups.meters(s, station) for station in stations) for s in members)
                limit = stopgroups.MERGE_METERS + stopgroups.SAME_SPOT_METERS
            self.assertLessEqual(widest, limit, [(s['id'], s['name'], s['modes']) for s in members])

    # A place on the zoomed-out map and a site in search are no wider than their limits, and hold no railway station.
    @cases(200)
    @given(towns())
    def test_places_and_sites_keep_their_limits(self, town):
        stops, ways, ends = town
        merged = grouped(stops, ways, ends)[0]
        by_id = {m['id']: m for m in merged}
        for found, limit in ((stopgroups.places(merged), stopgroups.PLACE_METERS), (stopgroups.sites(merged), stopgroups.SITE_METERS)):
            for marker, key in found.items():
                self.assertNotIn('rail', by_id[marker]['modes'])
                for other in (m for m, k in found.items() if k == key):
                    self.assertLessEqual(stopgroups.meters(by_id[marker], by_id[other]), limit)

    # Two feeds' poles at one spot are one stop, even where only one of them is within the station's reach.
    def test_one_pole_is_not_split_at_a_station_s_reach(self):
        stops = [{'id': f'{feed}:{i}', 'name': 'Tivoli', 'latitude': at(x, 0)[0], 'longitude': at(x, 0)[1], 'modes': [mode],
                  'operatorIds': []} for i, (feed, x, mode) in enumerate([('IJPP', 0, 'rail'), ('IJPP', 147, 'bus'), ('LPP', 154, 'bus')])]
        ways = {'IJPP:1': [WAYS[0]], 'LPP:2': [WAYS[0]]}
        self.assertEqual(grouped(stops, ways, set())[1], {frozenset(('IJPP:0', 'IJPP:1', 'LPP:2'))})

    # A chain of namesakes along a road ends where the station's reach does: 150 m from a station, the rest is its own stop.
    def test_a_chain_of_namesakes_is_not_drawn_into_a_station(self):
        stops = [{'id': f'{feed}:{i}', 'name': 'Tivoli', 'latitude': at(x, 0)[0], 'longitude': at(x, 0)[1], 'modes': [mode],
                  'operatorIds': []} for i, (feed, x, mode) in enumerate([('IJPP', 0, 'rail'), ('LPP', 140, 'bus'), ('IJPP', 260, 'bus')])]
        merged, index = stopgroups.merge(stops)
        self.assertEqual({frozenset(ids) for ids in index.values()}, {frozenset(('IJPP:0', 'LPP:1'))})
        self.assertEqual({m['id'] for m in merged}, {'IJPP:0', 'IJPP:2'})
