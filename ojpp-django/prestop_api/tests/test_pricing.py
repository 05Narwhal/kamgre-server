from datetime import datetime, timezone
from unittest import mock

from django.test import SimpleTestCase
from django.test.client import Client

from prestop_api import mapping, pricing, sharing

START = sharing._ts('2026-10-19T08:00:00+02:00')
KM = 1 / 77.3  # degrees of longitude per km at 46° N


def leg(feed, minute, km=5.0, mode='bus', name='1', route=None, minutes=20, **extra):
    """A ride east from 14.5° E: `km` long, leaving `minute` after 8:00."""
    at = lambda m: mapping.iso(START + m * 60)
    return {'id': f'leg:{feed}-{minute}', 'mode': mode, 'tripId': f'{feed}:t{minute}', 'routeId': route or f'{feed}:r', 'routeName': name,
            'geometry': [[14.5, 46.0], [14.5 + km * KM, 46.0]], 'effectiveDeparture': at(minute), 'effectiveArrival': at(minute + minutes),
            'scheduledDeparture': at(minute), 'scheduledArrival': at(minute + minutes), **extra}


def walk(minute):
    at = lambda m: mapping.iso(START + m * 60)
    return {'id': f'leg:w-{minute}', 'mode': 'walk', 'tripId': None, 'geometry': [], 'effectiveDeparture': at(minute), 'effectiveArrival': at(minute + 5)}


def price(*legs, cards=(), bikes=(), passes=(), language='en'):
    j = pricing.price_journey({'legs': list(legs)}, {'cards': list(cards), 'bikeMemberships': list(bikes), 'scooterPasses': list(passes)}, language)
    return [l.get('price', {}).get('amountCents', '-') for l in j['legs']], j['price']['totalCents'], j


class TariffTests(SimpleTestCase):
    """Worked examples from the price lists in data/tariffs.json."""

    def test_ijpp_1_50_up_to_5_km_then_50_cents_per_started_5_km_and_16_50_beyond_150(self):
        self.assertEqual([pricing.ijpp_cents(km) for km in (3, 5, 5.1, 25, 150, 151)], [150, 150, 200, 350, 1600, 1650])

    def test_sz_bands(self):
        # SŽ ST 700.04 (1. 7. 2026): up to 5 km 1.40, 45–50 km 5.50, 115–120 km 11.60, over 150 km 14.40.
        self.assertEqual([pricing.sz_cents(km) for km in (3, 50, 120, 156)], [140, 550, 1160, 1440])


class JourneyPriceTests(SimpleTestCase):
    def test_lpp_changes_are_free_within_90_minutes(self):
        cents, total, j = price(leg('LPP', 0), walk(20), leg('LPP', 40), leg('LPP', 120))
        self.assertEqual(cents, [150, '-', 0, 150])
        self.assertEqual(total, 300)
        self.assertEqual(j['legs'][0]['price']['ticket'], j['legs'][2]['price']['ticket'])
        self.assertEqual(j['legs'][0]['price']['checked'], '2026-10-18')

    def test_the_brt_test_line_is_free_and_leaves_lpps_ticket_alone(self):
        brt = leg('LPP', 0, route='LPP:f551f4ae-10d8-4873-9082-efb727d71229', name='BRT', operatorId='LPP:lpp')
        cents, total, j = price(brt, walk(20), leg('LPP', 40, operatorId='LPP:lpp'))
        self.assertEqual((cents, total), ([0, '-', 150], 150))  # the free ride opens no 90-minute window
        self.assertIn('QR', j['legs'][0]['price']['basis'])

    def test_lpp_lines_in_the_ijpp_feed_pay_lpp_zone_fares(self):
        city = leg('IJPP', 0, km=6, operatorId='IJPP:1118', name='6B')          # within Ljubljana: zone 1
        suburb = leg('IJPP', 30, km=14, operatorId='IJPP:1118', name='51')      # out to 14 km from the centre: two zones
        cents, total, j = price(city, suburb)
        self.assertEqual(cents, [150, 100])  # the change pays the difference to the 2-zone fare
        self.assertTrue(j['legs'][0]['price']['basis'].startswith('LPP'))

    def test_marprom_window_is_75_minutes(self):
        self.assertEqual(price(leg('MARPROM', 0), leg('MARPROM', 70), leg('MARPROM', 80))[0], [150, 0, 150])

    def test_bus_and_train_on_one_integrated_ticket_priced_by_their_length(self):
        cents, total, j = price(leg('IJPP', 0, km=12), walk(20), leg('IJPP', 30, km=20, mode='rail', name='RG 2410'))
        self.assertEqual(cents, [pricing.ijpp_cents(32), '-', 0])  # 32 km: 1.50 + 6 × 0.50 = 4.50
        self.assertEqual(total, 450)

    def test_train_only_uses_sz_tariff_plus_the_ics_supplement(self):
        cents, total, j = price(leg('IJPP', 0, km=98, mode='rail', name='ICS 20'))
        self.assertEqual(total, 990 + 200)
        self.assertIn('ICS', j['legs'][0]['price']['basis'])

    def test_free_card_covers_buses_and_trains_but_not_the_ics_supplement(self):
        cents, total, j = price(leg('IJPP', 0, km=30), leg('LPP', 40), leg('IJPP', 70, km=100, mode='rail', name='ICS 20'), cards=['slovenia-free'])
        self.assertEqual(cents, [0, 0, 200])
        self.assertEqual({l['price'].get('coveredBy') for l in j['legs']}, {'slovenia-free'})

    def test_urbana_monthly_covers_lpp_only(self):
        self.assertEqual(price(leg('LPP', 0), leg('IJPP', 30, km=8), cards=['urbana-monthly'])[0], [0, 200])

    def test_unknown_fares_make_the_total_unknown_never_zero(self):
        cents, total, j = price(leg('MOKoper', 0), leg('LPP', 30))
        self.assertEqual(cents, [None, 150])
        self.assertIsNone(total)
        self.assertEqual(j['legs'][0]['price']['basis'], 'Price unknown')

    def test_slovene_basis(self):
        self.assertIn('prestopi', price(leg('LPP', 0), language='sl')[2]['legs'][0]['price']['basis'])

    def test_a_bus_or_train_without_its_trip_says_price_unknown(self):
        cents, total, j = price({**leg('IJPP', 0), 'tripId': None}, {**leg('IJPP', 30, mode='rail'), 'tripId': None}, walk(50))
        self.assertEqual(cents, [None, None, '-'])
        self.assertIsNone(total)
        self.assertEqual(j['legs'][0]['price']['basis'], 'Price unknown')


class FullPriceTests(SimpleTestCase):
    """K9: every leg says what it costs; the card and total keep the one ticket."""

    def test_bus_train_and_city_bus_with_no_profile_each_have_a_price(self):
        legs = [leg('IJPP', 0, km=12), walk(20), leg('IJPP', 30, km=19, mode='rail', name='RG 2410'), leg('LPP', 60)]
        j = pricing.price_journey({'legs': legs}, None)
        bus, _, train, city = j['legs']
        self.assertEqual((bus['price']['singleCents'], train['price']['singleCents']), (pricing.ijpp_cents(12), pricing.sz_cents(19)))
        self.assertEqual((bus['price']['amountCents'], train['price']['amountCents']), (450, 0))
        self.assertEqual(train['price']['ticket'], bus['price']['ticket'])
        self.assertEqual(city['price']['amountCents'], 150)
        self.assertEqual(j['price']['totalCents'], 600)
        self.assertNotIn('coveredBy', bus['price'])

    def test_one_ride_on_its_ticket_has_no_separate_price(self):
        self.assertNotIn('singleCents', price(leg('IJPP', 0, km=12))[2]['legs'][0]['price'])

    def test_one_ticket_tip_says_what_separate_tickets_would_cost(self):
        tip = price(leg('IJPP', 0, km=12), walk(20), leg('IJPP', 30, km=19, mode='rail', name='RG 2410'))[2]['price']['tips'][0]
        self.assertEqual((tip['kind'], tip['amountCents'], tip['savedCents']), ('through', 450, 80))
        self.assertIn('5,30 €', tip['text'])

    def test_a_short_trip_has_no_day_ticket_tip(self):
        # Twice 2.50 is what the day ticket costs: nothing saved.
        self.assertNotIn('tips', price(leg('IJPP', 0, km=12))[2]['price'])

    def test_a_long_trip_coming_back_saves_with_the_capped_day_ticket(self):
        tip = price(leg('IJPP', 0, km=99))[2]['price']['tips'][0]  # Monday; 11 € each way
        self.assertEqual((tip['kind'], tip['amountCents'], tip['savedCents']), ('day', 1800, 400))

    def test_a_train_only_trip_counts_the_supplement_on_both_rides(self):
        tip = price(leg('IJPP', 0, km=160, mode='rail', name='ICS 20'))[2]['price']['tips'][0]  # 14.40 + 2 each way
        self.assertEqual((tip['amountCents'], tip['savedCents']), (1800 + 400, 2 * (1440 + 200) - 2200))

    def test_weekend_ticket_replaces_the_day_ticket_over_75_km(self):
        saturday = 5 * 24 * 60
        tip = price(leg('IJPP', saturday, km=99))[2]['price']['tips'][0]
        self.assertEqual((tip['amountCents'], tip['savedCents']), (1340, 2200 - 1340))
        self.assertIsNone(pricing.weekend_ticket_cents(75, START + saturday * 60))

    def test_a_holiday_counts_as_a_weekend(self):
        # A plain Monday, then Christmas on a Friday.
        self.assertIsNone(pricing.weekend_ticket_cents(100, sharing._ts('2026-10-26T08:00:00+01:00')))
        self.assertEqual(pricing.weekend_ticket_cents(100, sharing._ts('2026-12-25T08:00:00+01:00')), 1340)  # a Friday

    def test_a_card_covering_the_ride_gets_no_tips_and_no_separate_prices(self):
        cents, total, j = price(leg('IJPP', 0, km=100), walk(100), leg('IJPP', 110, km=60), cards=['slovenia-free'])
        self.assertEqual(cents, [0, '-', 0])
        self.assertNotIn('tips', j['price'])
        self.assertNotIn('singleCents', j['legs'][0]['price'])

    def test_tips_in_slovene(self):
        tip = price(leg('IJPP', 0, km=99), language='sl')[2]['price']['tips'][0]
        self.assertIn('Se danes vračaš', tip['text'])


class TownBusPriceTests(SimpleTestCase):
    """E12: Jesenice and Škofja Loka (E9's price lists), Postojna free."""

    def test_jesenice_charges_each_ride_unless_a_pass_covers_it(self):
        cents, total, j = price(leg('Jesenice', 0, km=3, name='1A'), walk(20), leg('Jesenice', 30, km=2, name='2A'))
        self.assertEqual((cents, total), ([150, '-', 150], 300))  # Arriva's single is for one ride: no free change
        self.assertNotEqual(j['legs'][0]['price']['ticket'], j['legs'][2]['price']['ticket'])
        self.assertEqual(j['legs'][0]['price']['basis'], 'Jesenice city buses: single ticket')
        self.assertIn('ARR-C-09', j['legs'][0]['price']['source'])
        self.assertEqual(price(leg('Jesenice', 0), language='sl')[2]['legs'][0]['price']['basis'], 'Mestni promet Jesenice: vozovnica za eno vožnjo')
        cents, total, j = price(leg('Jesenice', 0), cards=['jesenice-monthly'])
        self.assertEqual((cents, total, j['legs'][0]['price']['coveredBy']), ([0], 0, 'jesenice-monthly'))
        self.assertEqual(j['legs'][0]['price']['basis'], 'Covered by your Jesenice city buses, monthly')
        self.assertEqual(price(leg('Jesenice', 0), cards=['slovenia-free'])[0], [0])  # gov.si lists Jesenice
        self.assertEqual(price(leg('Jesenice', 0), cards=['kranj-monthly'])[0], [150])

    def test_skofja_loka_line_1_in_the_ijpp_feed_pays_the_town_fare(self):
        town = leg('IJPP', 30, km=4, name='A6206', operatorId='IJPP:1123')
        train = leg('IJPP', 0, km=20, mode='rail', name='LP 2112')
        cents, total, j = price(train, town)
        self.assertEqual(cents, [pricing.sz_cents(pricing._km(train)), 50])  # not one 24 km IJPP ticket
        self.assertEqual(j['legs'][1]['price']['basis'], 'Škofja Loka city bus: single ticket')
        self.assertEqual(price(leg('IJPP', 0, km=4, name='A6207'))[0], [150])  # another Arriva line stays IJPP
        self.assertEqual(price(town, cards=['skofjaloka-annual'])[0], [0])
        # Every IJPP ticket is valid on the line: a route pass if it is for this route, the town's own pass for sure.
        self.assertEqual(price(town, cards=['ijpp-pass'])[2]['legs'][0]['price']['basis'], 'Covered by your pass, if it is for this route')
        self.assertEqual(price(town, cards=['ijpp-pass', 'skofjaloka-monthly'])[2]['legs'][0]['price']['coveredBy'], 'skofjaloka-monthly')
        self.assertEqual(price(town, cards=['slovenia-free'])[0], [0])

    def test_a_free_card_is_preferred_over_a_route_pass_on_intercity_legs(self):
        j = price(leg('IJPP', 0, km=30), cards=['ijpp-pass', 'slovenia-free'])[2]
        self.assertEqual(j['legs'][0]['price']['coveredBy'], 'slovenia-free')

    def test_postojna_is_free_and_known(self):
        cents, total, j = price(leg('Postojna', 0), leg('LPP', 60))
        self.assertEqual((cents, total), ([0, 150], 150))
        self.assertEqual(j['legs'][0]['price']['basis'], 'Postojna city buses: free')
        self.assertNotIn('coveredBy', j['legs'][0]['price'])

    def test_balanced_puts_a_paid_town_bus_behind_walking_unless_the_rider_has_the_pass(self):
        at = lambda m: mapping.iso(START + m * 60)
        req = {'costPreset': 'balanced', 'dateTime': datetime.fromtimestamp(START, timezone.utc), 'timeMode': 'departAt', 'modes': {'walk', 'bus'}}

        def ranked(cards):
            bus = {'id': 'bus', 'legs': [leg('Jesenice', 0, minutes=10)], 'effectiveDeparture': at(0), 'effectiveArrival': at(10)}
            on_foot = {'id': 'walk', 'legs': [walk(0)], 'effectiveDeparture': at(0), 'effectiveArrival': at(16)}
            for j in (bus, on_foot):
                pricing.price_journey(j, {'cards': cards}, 'en')
            return [j['id'] for j in pricing.rank([bus, on_foot], req)]
        self.assertEqual(ranked([]), ['walk', 'bus'])  # 1.50 € is worth 10 min in Balanced; the bus saves 6
        self.assertEqual(ranked(['jesenice-monthly']), ['bus', 'walk'])


class RentalPriceTests(SimpleTestCase):
    def rental(self, network, minutes, mode='bike', form=None):
        form = form or ('scooter' if mode == 'scooter' else 'bicycle')
        r = leg('x', 0, mode=mode, minutes=minutes, rental={'network': network, 'operator': 'X', 'formFactor': form})
        r['tripId'] = None
        return r

    def test_bicikelj_member_rides_free_for_an_hour_others_pay_the_weekly_membership(self):
        self.assertEqual(price(self.rental('jcdecaux_ljubljana', 30), bikes=['jcdecaux_ljubljana'])[0], [0])
        self.assertEqual(price(self.rental('jcdecaux_ljubljana', 90), bikes=['jcdecaux_ljubljana'])[0], [100])
        self.assertEqual(price(self.rental('jcdecaux_ljubljana', 30))[0], [100])  # 1 € week

    def test_nomago_starter_pack_covers_a_ride_up_to_200_minutes(self):
        self.assertEqual(price(self.rental('nextbike_cn', 40))[0], [500])
        self.assertEqual(price(self.rental('nextbike_cn', 40), bikes=['nextbike_cn'])[0], [50])  # member: 30 free, then 0.50

    def test_scooter_without_a_published_unlock_fee_has_no_price(self):
        self.assertEqual(price(self.rental('bolt_359', 10, mode='scooter'))[1], None)

    def test_bolt_unlimited_unlocks_pass_prices_the_ride_by_its_minutes(self):
        # Bolt: "Od 0,15 € na minuto" plus an unpublished unlock fee; the pass waives the unlock: 12 min × 0.15 = 1.80.
        cents, total, j = price(self.rental('bolt_359', 12, mode='scooter'), passes=['bolt-unlimited-unlocks'])
        self.assertEqual((cents, total), ([180], 180))
        basis = j['legs'][0]['price']
        self.assertEqual(basis['basis'], 'X with your Bolt unlimited unlocks: 12 min × 0,15 € (lowest rate)')
        self.assertNotIn('coveredBy', basis)
        self.assertIn('najnižja cena', price(self.rental('bolt_359', 12, mode='scooter'), passes=['bolt-unlimited-unlocks'], language='sl')[2]['legs'][0]['price']['basis'])

    def test_bolt_e_bikes_and_kvik_have_no_published_price(self):
        self.assertEqual(price(self.rental('bolt_359', 12, form='bicycle'), passes=['bolt-unlimited-unlocks'])[:2], ([None], None))
        self.assertEqual(price(self.rental('kvik', 12, mode='scooter'))[:2], ([None], None))

    def test_scooter_unlock_plus_every_started_minute_and_a_cheaper_pass(self):
        rule = {'name': 'Demo', 'unlockCents': 100, 'perMinuteCents': 20, 'source': 'Demo list', 'formFactors': ['scooter'],
                'passes': [{'id': 'demo-day', 'name': {'en': 'Demo day', 'sl': 'Demo dan'}, 'cents': 500, 'period': 'day', 'freeUnlocks': True, 'perMinuteCents': 15}]}
        self.assertEqual(sharing.ride_cents(rule, 9.5 * 60), 100 + 20 * 10)
        with mock.patch.object(sharing, 'rules', return_value={'demo': rule}):
            cents, _, j = price(self.rental('demo', 10, mode='scooter'))
            self.assertEqual((cents, j['legs'][0]['price']['basis']), ([300], 'X: unlock 1 € + 10 min × 0,20 €'))
            self.assertEqual(price(self.rental('demo', 10, mode='scooter'), passes=['demo-day'])[0], [150])
            # A pass that would cost more than paying as you go is not used.
            rule['passes'][0].update(freeUnlocks=False, perMinuteCents=30)
            self.assertEqual(price(self.rental('demo', 10, mode='scooter'), passes=['demo-day'])[0], [300])


class CatalogTests(SimpleTestCase):
    def test_catalog_lists_cards_and_bike_memberships_by_region(self):
        response = Client().get('/api/v1/pricing/catalog')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'public, max-age=86400')
        data = response.json()['data']
        by_id = {c['id']: c for c in data['cards']}
        self.assertEqual(by_id['urbana-monthly']['regions'], ['ljubljana'])
        self.assertEqual((by_id['jcdecaux_ljubljana']['kind'], by_id['jcdecaux_ljubljana']['priceCents']), ('bike', 300))
        self.assertIn('ljubljana', {r['id'] for r in data['regions']})
        # One onboarding question per ticket system; who may buy each card.
        self.assertEqual({c['system'] for c in data['cards'] if c['kind'] == 'transit'}, {'ijpp', 'urbana', 'marprom', 'kranj', 'jesenice', 'skofjaloka'})
        # Town passes are asked only of riders who pick that town, not of all Gorenjska.
        self.assertEqual((by_id['jesenice-monthly']['regions'], by_id['skofjaloka-annual']['regions']), (['jesenice'], ['skofjaloka']))
        self.assertTrue({'jesenice', 'skofjaloka'} <= {r['id'] for r in data['regions']})
        self.assertEqual((by_id['ijpp-pupil-student']['system'], by_id['ijpp-pupil-student']['subsidy']), ('ijpp', 'student'))
        self.assertEqual((by_id['urbana-monthly']['subsidy'], by_id['slovenia-free']['subsidy']), ('none', 'senior'))
        self.assertEqual((by_id['jcdecaux_ljubljana']['system'], by_id['jcdecaux_ljubljana']['subsidy']), ('jcdecaux_ljubljana', 'none'))
        bolt = by_id['bolt-unlimited-unlocks']
        self.assertEqual((bolt['kind'], bolt['system'], bolt['networks'], bolt['period'], bolt['priceCents'], bolt['regions']),
                         ('scooter', 'bolt_359', ['bolt_359'], 'month', 99, ['ljubljana']))


class KoperTriesteFareTests(SimpleTestCase):
    """S5: Arriva's published single fares (price list from 1. 6. 2023), to Trieste only."""

    def bus(self, origin, destination, minute=60, **extra):
        stop = lambda s: {'stopId': f'ArrivaKoperTrst:{s}'}
        return leg('ArrivaKoperTrst', minute, km=15, route='ArrivaKoperTrst:A22', name='A22', origin=stop(origin), destination=stop(destination), **extra)

    def test_the_fare_goes_by_the_boarding_stop_and_adds_to_a_longer_journey(self):
        cents, total, j = price(leg('IJPP', 0, km=12), walk(20), self.bus('1121103', 'osm36146012'))
        self.assertEqual((cents, total), ([pricing.ijpp_cents(12), '-', 440], pricing.ijpp_cents(12) + 440))
        fare = j['legs'][2]['price']
        self.assertEqual(fare['checked'], '2026-12-27')
        self.assertTrue(fare['source'].startswith('Arriva') and fare['sourceUrl'].endswith('.pdf'))
        self.assertEqual([price(self.bus(s, 'osm36146012'))[1] for s in ('1123279', '1123098', '1129974', 'osmw36418545')], [360, 320, 290, 260])

    def test_a_ride_without_a_published_fare_is_unknown_not_guessed(self):
        for origin, destination in (('osm36146012', '1121103'), ('1121103', '1129974'), ('osmw36418409', 'osm36146012')):
            cents, total, j = price(self.bus(origin, destination), language='sl')
            self.assertEqual((cents, total), ([None], None), (origin, destination))
            self.assertIn('objavlja cene le', j['legs'][0]['price']['basis'])

    def test_every_fare_names_a_stop_the_line_serves(self):
        from prestop_api import supplement
        feed = supplement.parse('ArrivaKoperTrst', supplement._local_zip(str(supplement.LOCAL_GTFS / 'ArrivaKoperTrst')))
        line = pricing.tariffs()['transit']['lines']['ArrivaKoperTrst:A22']
        served = {s['stopId'] for t in feed['trips'].values() if t['stops'][-1]['stopId'] == line['to'] for s in t['stops']}
        self.assertLessEqual(set(line['fromCents']), served)
