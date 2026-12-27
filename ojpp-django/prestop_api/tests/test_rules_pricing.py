"""Rules of the price estimates (pricing, driving, parking, sharing): see tests/rules.py."""
import math
from datetime import date
from unittest import mock

from django.test import SimpleTestCase
from hypothesis import given
from hypothesis import strategies as st

from prestop_api import driving, mapping, pricing, sharing

from .rules import breaking, cases

START = sharing._ts('2026-10-19T06:00:00+02:00')
KM = 1 / 77.3  # degrees of longitude per km at 46° N
TARIFFS = pricing.tariffs()
NETWORKS = sharing.rules()
CARDS = [c['id'] for c in TARIFFS['transit']['cards']]
PASSES = [p['id'] for rule in NETWORKS.values() for p in rule.get('passes') or []]
MEMBERSHIPS = [name for name, rule in NETWORKS.items() if rule.get('membership')]
FUEL = {'petrol': 1.7, 'diesel': 1.9, 'valid': 'od 20. 10. do 26. 10. 2026', 'from': '2026-10-20', 'to': '2026-10-26', 'checked': '2026-10-19'}
LINE = TARIFFS['transit']['lines']['ArrivaKoperTrst:A22']


def ride(kind: str, km: float) -> dict:
    """One ride of a kind the engine tells apart, `km` long."""
    feed, mode, extra = {
        'ijpp bus': ('IJPP', 'bus', {}),
        'train': ('IJPP', 'rail', {'routeName': 'LP 2112'}),
        'fast train': ('IJPP', 'rail', {'routeName': 'ICS 20'}),
        'replacement bus': ('IJPP', 'bus', {'replacement': True, 'replacesTrain': 'LP 2112'}),
        'train abroad': ('IJPP', 'rail', {'routeName': 'EC 150', 'destination': {'name': 'Villach Hbf (A)'}}),
        'Ljubljana bus': ('LPP', 'bus', {}),
        'Ljubljana bus in IJPP': ('IJPP', 'bus', {'operatorId': 'IJPP:1118'}),
        'Maribor bus': ('MARPROM', 'bus', {}),
        'Kranj bus': ('MOKranj', 'bus', {}),
        'Jesenice bus': ('Jesenice', 'bus', {}),
        'Skofja Loka bus': ('IJPP', 'bus', {'routeName': 'A6206'}),
        'Postojna bus': ('Postojna', 'bus', {}),
        'bus without a price list': ('MOKoper', 'bus', {}),
        'bus to Trieste': ('ArrivaKoperTrst', 'bus', {'origin': {'stopId': 'ArrivaKoperTrst:1121103'}, 'destination': {'stopId': LINE['to']}}),
        'bus from Trieste': ('ArrivaKoperTrst', 'bus', {'origin': {'stopId': LINE['to']}, 'destination': {'stopId': 'ArrivaKoperTrst:1121103'}}),
        'ride without a trip': ('IJPP', 'bus', {'tripId': None}),
    }[kind]
    route = 'ArrivaKoperTrst:A22' if feed == 'ArrivaKoperTrst' else f'{feed}:r'
    return {'mode': mode, 'tripId': f'{feed}:t', 'routeId': route, 'routeName': '1', 'geometry': [[14.5, 46.0], [14.5 + km * KM, 46.0]], **extra}


RIDES = ['ijpp bus', 'train', 'fast train', 'replacement bus', 'train abroad', 'Ljubljana bus', 'Ljubljana bus in IJPP', 'Maribor bus', 'Kranj bus',
         'Jesenice bus', 'Skofja Loka bus', 'Postojna bus', 'bus without a price list', 'bus to Trieste', 'bus from Trieste', 'ride without a trip']
# A price list the engine knows none of, whatever the rider holds.
NEVER_PRICED = {'train abroad', 'bus without a price list', 'bus from Trieste', 'ride without a trip'}

rides = st.builds(ride, st.sampled_from(RIDES), st.floats(0, 320))
rentals = st.builds(lambda network, mode: {'mode': mode, 'tripId': None, 'geometry': [],
                                          'rental': {'network': network, 'operator': 'X', 'formFactor': 'scooter' if mode == 'scooter' else 'bicycle'}},
                    st.sampled_from([*NETWORKS, 'unlisted']), st.sampled_from(['bike', 'scooter']))
cars = st.builds(lambda metres, motorway, park: {'mode': 'car', 'tripId': None, 'geometry': [], 'car': {
                     'distanceMeters': metres, 'fuelLitres': None, 'fuelCents': None, 'motorway': motorway,
                     **({'parking': {'name': park, 'feeCents': None, 'fee': 'unknown', 'parkAndRide': False, 'lat': None, 'lon': None}} if park else {})}},
                 st.integers(0, 400_000), st.booleans(), st.sampled_from([None, 'P+R Dolgi most', 'P+R Ježica', 'Parkirišče brez cenika']))
walks = st.just({'mode': 'walk', 'tripId': None, 'geometry': []})


@st.composite
def journeys(draw, leg=st.one_of(rides, rides, rentals, cars, walks), most=6):
    """A journey's legs, one after the other in time."""
    legs, at = [], START + draw(st.integers(0, 14 * 24 * 60)) * 60
    for i, spec in enumerate(draw(st.lists(leg, min_size=1, max_size=most))):
        at += draw(st.integers(0, 100)) * 60
        end = at + draw(st.integers(1, 130)) * 60
        legs.append({'id': f'leg:{i}', **spec, 'scheduledDeparture': mapping.iso(at), 'effectiveDeparture': mapping.iso(at),
                     'scheduledArrival': mapping.iso(end), 'effectiveArrival': mapping.iso(end)})
        at = end
    return legs


# Rides with a price list only, for rules that compare totals: one ride without would leave nothing to compare.
priced_journeys = journeys(leg=st.one_of(st.builds(ride, st.sampled_from([r for r in RIDES if r not in NEVER_PRICED]), st.floats(0, 320)), rentals, walks), most=4)
fuels = st.sampled_from(['petrol', 'diesel', 'lpg', 'electric'])
profiles = st.fixed_dictionaries({
    'cards': st.lists(st.sampled_from(CARDS), unique=True, max_size=3),
    'bikeMemberships': st.lists(st.sampled_from(MEMBERSHIPS), unique=True, max_size=3),
    'scooterPasses': st.lists(st.sampled_from(PASSES), unique=True),
    'car': st.one_of(st.none(), st.fixed_dictionaries({'fuel': fuels, 'litresPer100km': st.floats(0.5, 40), 'vignette': st.booleans()}))})
NOBODY = {'cards': [], 'bikeMemberships': [], 'scooterPasses': [], 'car': None}


def priced(legs: list, profile: dict) -> dict:
    return pricing.price_journey({'legs': [dict(leg) for leg in legs]}, profile)


def total(legs: list, profile: dict):
    return priced(legs, profile)['price']['totalCents']


def costs_something(leg: dict) -> bool:
    return leg['mode'] in ('bus', 'rail', 'car') or 'rental' in leg


def seconds(leg: dict) -> float:
    return sharing._ts(leg['effectiveArrival']) - sharing._ts(leg['effectiveDeparture'])


class PriceRules(SimpleTestCase):
    def setUp(self):
        """No outside source: fixed fuel prices."""
        for name, value in (('fuel', dict(FUEL)), ('lpg', {'lpg': 1.0, 'stations': 40, 'checked': '2026-10-19'})):
            patch = mock.patch.object(driving, name, side_effect=lambda *a, value=value: dict(value))
            patch.start()
            self.addCleanup(patch.stop)

    # A price, a saving and a total are never below zero.
    @cases(100)
    @given(journeys(), profiles)
    def test_no_price_is_below_zero(self, legs, profile):
        journey = priced(legs, profile)
        amounts = [leg['price'][key] for leg in journey['legs'] if 'price' in leg for key in ('amountCents', 'singleCents') if key in leg['price']]
        self.assertTrue(all(a is None or a >= 0 for a in amounts), amounts)
        self.assertTrue((journey['price']['totalCents'] or 0) >= 0)
        for tip in journey['price'].get('tips', []):
            self.assertGreater(tip['amountCents'], 0)
            self.assertGreater(tip['savedCents'], 0)

    # Every ride, drive and rental says what it costs, and the journey costs what its legs cost: unknown when one is.
    @cases(100)
    @given(journeys(), profiles)
    def test_a_journeys_price_is_the_sum_of_its_parts(self, legs, profile):
        journey = priced(legs, profile)
        for before, leg in zip(legs, journey['legs']):
            self.assertEqual('price' in leg, costs_something(before), before)
        amounts = [leg['price']['amountCents'] for leg in journey['legs'] if 'price' in leg]
        self.assertEqual(journey['price']['totalCents'], None if None in amounts else sum(amounts))

    # A ride no price list covers is "unknown", never 0, whatever cards the rider holds.
    @cases()
    @given(st.sampled_from(sorted(NEVER_PRICED)), st.floats(0, 320), profiles, journeys(most=3))
    def test_an_unknown_price_is_never_shown_as_zero(self, kind, km, profile, others):
        legs = journeys_with(others, ride(kind, km))
        journey = priced(legs, profile)
        self.assertIsNone(journey['legs'][-1]['price']['amountCents'])
        self.assertIsNone(journey['price']['totalCents'])

    # A card or a scooter pass never makes a journey dearer, and never makes a known price unknown.
    @cases(100)
    @given(st.one_of(journeys(), priced_journeys), profiles, st.sampled_from([('cards', c) for c in CARDS] + [('scooterPasses', p) for p in PASSES]))
    def test_a_reduction_never_raises_a_price(self, legs, profile, held):
        key, card = held
        without = total(legs, {**profile, key: [c for c in profile[key] if c != card]})
        with_it = total(legs, {**profile, key: sorted({*profile[key], card})})
        if without is not None:
            self.assertIsNotNone(with_it)
            self.assertLessEqual(with_it, without)

    # A bike network member never pays more than someone who still has to join. One exception is in the price lists:
    # Nomago's 5 € pack of 200 minutes belongs to the basic tariff, and past two hours it beats a yearly member's time.
    @cases()
    @given(st.sampled_from(MEMBERSHIPS), st.lists(st.integers(1, 200), min_size=1, max_size=3))
    def test_a_membership_never_raises_a_price(self, network, minutes):
        legs = bike_rides(network, minutes)
        member, other = total(legs, {**NOBODY, 'bikeMemberships': [network]}), total(legs, NOBODY)
        pack = next((m['cents'] for m in NETWORKS[network]['membership'] if m.get('includesMinutes')), None)
        if member is None:
            self.assertIsNone(other)
        elif other is not None and (pack is None or member <= pack):
            self.assertLessEqual(member, other)

    # The way into a bike network is bought once: rides on it cost a non-member at most one joining more than a member.
    @cases()
    @given(st.sampled_from(MEMBERSHIPS), st.lists(st.integers(1, 90), min_size=1, max_size=4))
    def test_a_network_is_joined_once_for_a_journey(self, network, minutes):
        legs = bike_rides(network, minutes)
        member, other = total(legs, {**NOBODY, 'bikeMemberships': [network]}), total(legs, NOBODY)
        if member is None:
            return
        self.assertIsNotNone(other)
        self.assertLessEqual(other, member + min(m['cents'] for m in NETWORKS[network]['membership']))

    # A scooter walked past a road it may not ride on is still one rental: unlocked once, paid for the whole time.
    @cases()
    @given(st.integers(3, 60), st.lists(st.floats(0.02, 0.98), min_size=2, max_size=6, unique=True), st.sampled_from(['demo', 'bolt_359']),
           st.booleans())
    def test_walking_a_scooter_does_not_change_what_the_rental_costs(self, minutes, cuts, network, after_a_ride):
        demo = {'name': 'Demo', 'unlockCents': 100, 'perMinuteCents': 20, 'source': 'Demo list'}
        length = 3000.0
        points = sorted(cuts)[:len(cuts) // 2 * 2]
        stretches = [(a * length, b * length) for a, b in zip(points[::2], points[1::2])]
        legs = [{**ride('ijpp bus', 5), 'id': 'bus'}] if after_a_ride else []
        legs.append({'id': 'leg:scooter', 'mode': 'scooter', 'tripId': None, 'geometry': [[14.5, 46.0], [14.5 + 3 * KM, 46.0]],
                     'rental': {'network': network, 'operator': 'X', 'formFactor': 'scooter'}})
        at = START
        for leg in legs:
            end = at + minutes * 60
            leg.update({k: mapping.iso(at) for k in ('scheduledDeparture', 'effectiveDeparture')},
                       **{k: mapping.iso(end) for k in ('scheduledArrival', 'effectiveArrival')})
            at = end
        journey = {'legs': [dict(leg) for leg in legs], 'scheduledArrival': mapping.iso(at), 'effectiveArrival': mapping.iso(at)}
        with mock.patch.object(sharing, 'rules', return_value={**NETWORKS, 'demo': demo}):
            with mock.patch.object(sharing, '_closed_stretches', return_value=stretches):
                split = sharing.scooter_rules(journey)
            parts = [leg for leg in split['legs'] if leg['id'] != 'bus']
            whole = {**legs[-1], **{k: parts[-1][k] for k in ('scheduledArrival', 'effectiveArrival')}}
            profile = {**NOBODY, 'scooterPasses': ['bolt-unlimited-unlocks']}
            self.assertEqual(total(split['legs'], profile), total([*legs[:-1], whole], profile))
        self.assertFalse(any('rentedAs' in leg for leg in priced(split['legs'], profile)['legs']))

    # Within one tariff a longer ride never costs less, and past the last known price it stays unknown (all inputs).
    def test_a_longer_ride_never_costs_less(self):
        def never_falls(price, inputs):
            last = [0]

            def holds(x):
                cents = price(x)
                if cents is None:
                    last[0] = math.inf
                    return True
                ok = cents >= last[0]
                last[0] = cents
                return ok
            return breaking(inputs, holds)

        km = [n / 100 for n in range(40_001)]  # every 10 m up to 400 km
        for name, price in (('IJPP', pricing.ijpp_cents), ('SŽ', pricing.sz_cents), ('IJPP day ticket', pricing.day_ticket_cents)):
            self.assertEqual(never_falls(price, km), [], name)
        for name, city in TARIFFS['transit']['city'].items():
            far = lambda x, city=city: pricing.city_fare(city, {'geometry': [city.get('zones', {}).get('center', [14.5, 46.0]),
                                                                            [city.get('zones', {}).get('center', [14.5, 46.0])[0] + x * KM, 46.0]]})
            self.assertEqual(never_falls(far, [n / 10 for n in range(1001)]), [], name)
        halves = [n * 30 for n in range(1, 2 * 1500)]  # every half minute up to 25 hours
        for network, rule in NETWORKS.items():
            for held in (None, *(rule.get('passes') or [])):
                self.assertEqual(never_falls(lambda s: sharing.ride_cents(rule, s, held), halves), [], (network, held and held['id']))
        for network in MEMBERSHIPS:
            joined = lambda m: total(bike_rides(network, [m]), NOBODY)
            self.assertEqual(never_falls(joined, range(1, 1500)), [], network)

    # A longer drive never costs less.
    @cases()
    @given(st.integers(0, 500_000), st.integers(0, 500_000), fuels, st.floats(0.5, 40), st.booleans())
    def test_a_longer_drive_never_costs_less(self, a, b, fuel, per_100km, vignette):
        cost = lambda metres: driving.cost({'distanceMeters': metres}, {'fuel': fuel, 'litresPer100km': per_100km}, TARIFFS['driving'], vignette,
                                           {**FUEL, 'lpg': 1.0})[0]
        self.assertLessEqual(cost(min(a, b)), cost(max(a, b)))


def bike_rides(network: str, minutes: list) -> list:
    """Rides on one bike network, a quarter of an hour apart."""
    legs, at = [], START
    for i, m in enumerate(minutes):
        legs.append({'id': f'leg:{i}', 'mode': 'bike', 'tripId': None, 'geometry': [],
                     'rental': {'network': network, 'operator': 'X', 'formFactor': 'bicycle'},
                     'scheduledDeparture': mapping.iso(at), 'effectiveDeparture': mapping.iso(at),
                     'scheduledArrival': mapping.iso(at + m * 60), 'effectiveArrival': mapping.iso(at + m * 60)})
        at += (m + 15) * 60
    return legs


def journeys_with(legs: list, extra: dict) -> list:
    """`legs` and then one more ride an hour after them."""
    at = sharing._ts(legs[-1]['effectiveArrival']) + 3600
    times = {k: mapping.iso(at) for k in ('scheduledDeparture', 'effectiveDeparture')}
    return [*legs, {'id': 'leg:extra', **extra, **times, 'scheduledArrival': mapping.iso(at + 600), 'effectiveArrival': mapping.iso(at + 600)}]
