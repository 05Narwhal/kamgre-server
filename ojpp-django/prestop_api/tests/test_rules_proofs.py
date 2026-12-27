"""Rules proved for every number, not only the tried ones (proofs.py): the rating of a change, the price steps, and what
a clock time around midnight belongs to."""
import math

from django.test import SimpleTestCase

from prestop_api import abroad, mapping, pricing, sharing, transfer_walk

from .proofs import both, disproved, either, never, real, same, whole

ORDER = {'missed': 0, 'tight': 1, 'safe': 2}
DAY = 86_400


class TransferProofs(SimpleTestCase):
    # A change is missed exactly when the time is shorter than the walk, comfortable exactly when it holds the walk and
    # the asked buffer: any times, to the fraction of a second.
    def test_a_change_is_rated_by_the_walk_and_the_buffer(self):
        available, walk, buffer = real('available'), real('walk'), real('buffer')
        missed = available < walk
        meets = available >= walk + buffer
        self.assertIsNone(disproved(
            [walk >= 0, buffer >= 0], lambda: transfer_walk.rate(available, walk, buffer),
            lambda r: both(same(r[0] == 'missed', missed), same(r[1], meets), same(r[2] == 'comfortable', meets))))

    # More time for the same change never rates it worse.
    def test_more_time_never_rates_a_change_worse(self):
        a, b, walk, buffer = real('a'), real('b'), real('walk'), real('buffer')
        self.assertIsNone(disproved(
            [walk >= 0, buffer >= 0, a <= b],
            lambda: (transfer_walk.rate(a, walk, buffer)[0], transfer_walk.rate(b, walk, buffer)[0]),
            lambda r: ORDER[r[0]] <= ORDER[r[1]]))


class PriceStepProofs(SimpleTestCase):
    # A longer ride within one tariff never costs less, and no ride is free: IJPP and SŽ, every distance.
    def test_a_longer_ride_never_costs_less(self):
        near, far = real('near'), real('far')
        for fare in (pricing.ijpp_cents, pricing.sz_cents):
            with self.subTest(fare.__name__):
                self.assertIsNone(disproved([near >= 0, near <= far], lambda: (fare(near), fare(far)),
                                            lambda r: both(r[0] > 0, r[0] <= r[1])))

    # A day ticket for a route costs at least one ride on it and never more than the cap: every distance.
    def test_a_day_ticket_is_between_a_single_ride_and_the_cap(self):
        km = real('km')
        cap = pricing.tariffs()['transit']['ijpp']['dayTicket']['capCents']
        self.assertIsNone(disproved([km >= 0], lambda: (pricing.ijpp_cents(km), pricing.day_ticket_cents(km)),
                                    lambda r: both(r[0] <= r[1], r[1] <= cap)))

    # A longer bike or scooter rental never costs less, a price is never below zero or above the list's cap: every
    # network of the price list, with every pass, every length in seconds.
    def test_a_longer_rental_never_costs_less(self):
        short, long = real('short'), real('long')
        seen = 0
        for network, rule in sharing.rules().items():
            for held in [None, *(rule.get('passes') or [])]:
                with self.subTest(network=network, held=(held or {}).get('id')):
                    def prices():
                        return sharing.ride_cents(rule, short, held), sharing.ride_cents(rule, long, held)

                    def claim(r):
                        first, second = r
                        cap = rule.get('capCents') if 'perMinuteCents' not in rule else None
                        ok = [True] if first is None or second is None else [first <= second]
                        for price in (first, second):
                            if price is not None:
                                ok += [price >= 0, price <= (cap or math.inf)]
                        return both(*ok)

                    self.assertIsNone(disproved([short >= 0, short <= long], prices, claim))
                    seen += 1
        self.assertGreater(seen, 3)


class MidnightProofs(SimpleTestCase):
    # A live update that names no day is taken for yesterday's run only when it was sent while that run was out, for
    # today's only while this one is out and yesterday's is not, else for neither: every time of day, every run of up
    # to 18 hours.
    def test_an_update_without_a_date_belongs_to_at_most_one_run(self):
        begin, end, sent = whole('begin'), whole('end'), whole('sent')
        around = mapping.UPDATE_AROUND

        def claim(found):
            yesterday = both(sent >= begin - DAY - around, sent <= end - DAY + around)
            today = both(sent >= begin - around, sent <= end + around)
            if found == -1:
                return yesterday
            if found == 0:
                return both(today, never(yesterday))
            return both(never(yesterday), never(today))

        self.assertIsNone(disproved([begin >= DAY, begin <= end, end <= begin + 18 * 3600, sent > 0],
                                    lambda: mapping.update_day({'timestamp': sent}, begin, end), claim))

    # A foreign feed's copy of a train is recognised whatever the time of day, also one filed a whole day off around
    # midnight: up to half an hour apart at two stations.
    def test_a_copy_filed_around_midnight_is_found_with_its_day(self):
        day, first, ride = whole('day'), whole('first'), whole('ride')
        off, other = whole('off'), whole('other')
        for shift in (0, -DAY, DAY):
            with self.subTest(shift=shift):
                own = {'serviceDay': day, 'stops': [{'name': 'Ljubljana'}, {'name': 'Zidani Most'}],
                       'scheduledDepartures': [day + first, day + first + ride]}
                copy = {'stops': own['stops'], 'scheduledDepartures': [day + first + shift + off, day + first + ride + shift + other]}
                near = [abs_within(x, abroad.COPY_TIME) for x in (off, other)]
                around_midnight = [] if not shift else [either(first < abroad.EARLY, first >= DAY)]
                self.assertIsNone(disproved([day > 0, first >= 0, first < DAY + abroad.EARLY, ride >= 600, ride <= 12 * 3600,
                                             *near, *around_midnight], lambda: abroad._shift_of(copy, own),
                                            lambda found: found is not None and found == shift))


def abs_within(number, most: int):
    return both(number >= -most, number <= most)
