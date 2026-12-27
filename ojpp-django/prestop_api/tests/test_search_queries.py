"""The search measuring list (searchlist.py), and the address faults it found."""
import tempfile
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase, override_settings

from prestop_api import places, searchindex, searchlist


@override_settings(ROOT_URLCONF='ojpp_core.urls_prestop')
class ListTests(SimpleTestCase):
    """The list with the index of the register sample, without an index, and with the geocoders switched off."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.addClassCleanup(folder.cleanup)
        cls.addClassCleanup(searchindex.close)
        cls.index = Path(folder.name) / 'search.sqlite'
        searchlist.sample_index(cls.index)

    def run_list(self, entries, **how) -> tuple[list, list, set]:
        missing: set[str] = set()
        failing, done = [], []
        with searchlist.replayed(searchlist.load(), missing, **how):
            for entry in entries:
                found = searchlist.answer(entry)
                if searchlist.passes(entry, found) == bool(entry.get('todo')):
                    (done if entry.get('todo') else failing).append(f'{entry["q"]!r} rank {searchlist.rank(entry, found)}')
        return failing, done, missing

    def test_every_query_finds_its_place_and_no_todo_is_left_standing(self):
        failing, done, missing = self.run_list(searchlist.queries(), index=str(self.index))
        self.assertEqual(missing, set(), 'record them: manage.py search_queries --record')
        self.assertEqual(failing, [], 'manage.py search_queries shows the results')
        self.assertEqual(done, [], 'these pass now: take their todo out of queries.json')

    def test_addresses_and_institutions_need_no_geocoder(self):
        entries = [e for e in searchlist.queries() if e['group'] in searchlist.NEEDS_INDEX]
        self.assertGreater(len(entries), 60)
        self.assertEqual(self.run_list(entries, index=str(self.index), offline=True)[0], [])

    def test_without_an_index_the_other_queries_still_pass(self):
        entries = [e for e in searchlist.queries() if e['group'] not in searchlist.NEEDS_INDEX]
        self.assertEqual(self.run_list(entries)[0], [])

    def test_the_list_is_large_and_asks_each_thing_once(self):
        entries = searchlist.queries()
        self.assertGreaterEqual(len(entries), 120)
        self.assertEqual(len({(e['q'], str(e.get('near'))) for e in entries}), len(entries))


def row(name, detail='', category='address', town=None, address=None, lat=46.05, lon=14.5):
    place = {'id': f'osm:{name}{detail}', 'name': name, 'detail': detail or None, 'category': category,
             'kind': 'address' if category in ('address', 'street', 'town') else 'poi', 'latitude': lat, 'longitude': lon,
             '_town': detail if town is None else town}
    return {**place, '_address': address} if address else place


def names(q, photon=(), pelias=()):
    return [(p['name'], p['detail']) for p in places.merge(q, list(photon), list(pelias), None, 10)]


class HouseNumberTests(SimpleTestCase):
    def test_a_letter_typed_apart_is_joined_to_its_number(self):
        self.assertEqual(places.tidy(' Zgornje Jezersko 12 a '), 'Zgornje Jezersko 12a')
        self.assertEqual(places.tidy('Vas 3 B, Kranj'), 'Vas 3B, Kranj')
        # "v" and "z" are words, and so is the start of a longer one.
        for q in ('Prešernova 5 v Celju', 'Cesta 1 z leve', 'Prešernova 5 Celje', 'Ulica 25. maja 3'):
            self.assertEqual(places.tidy(q), q)

    def test_the_town_typed_beats_the_same_number_elsewhere(self):
        found = names('Trubarjeva 12a Ljubljana', [row('Trubarjeva cesta 12a', 'Šentjernej')],
                      [row('Trubarjeva cesta 12', 'Ljubljana')])
        self.assertEqual(found[0], ('Trubarjeva cesta 12', 'Ljubljana'))

    def test_a_half_typed_town_ranks_its_street_first(self):
        found = names('Mlinska ulica 5 Mar', [row('Mlinska ulica 5', 'Odranci'), row('Mlinska ulica', 'Maribor', 'street')])
        self.assertEqual(found[0], ('Mlinska ulica', 'Maribor'))

    def test_the_asked_number_comes_before_its_letters_and_neighbours(self):
        found = names('Slovenska cesta 1', [row('Slovenska cesta 10', 'A'), row('Slovenska cesta 1a', 'B'), row('Slovenska cesta 1', 'C')])
        self.assertEqual([town for _, town in found], ['C', 'B', 'A'])

    def test_each_service_takes_a_turn_so_the_second_ones_best_is_not_last(self):
        photon = [row('Aškerčeva ulica 6', town) for town in ('Brežice', 'Sobota', 'Maribor', 'Krško', 'Dob', 'Mozirje')]
        found = names('Askerceva 6', photon, [row('Aškerčeva cesta 6', 'Ljubljana')])
        self.assertEqual(found[1], ('Aškerčeva cesta 6', 'Ljubljana'))

    def test_an_address_only_an_institution_carries_is_offered(self):
        kindergarten = row('Vrtec Ciciban', 'Cankarjeva ulica 1, Nova Gorica', 'kindergarten', town='Nova Gorica', address='Cankarjeva ulica 1')
        found = places.merge('Cankarjeva 1 Nova Gorica', [kindergarten], [], None, 10)
        self.assertEqual((found[0]['name'], found[0]['detail'], found[0]['kind']), ('Cankarjeva ulica 1', 'Nova Gorica', 'address'))
        self.assertEqual(found[1]['name'], 'Vrtec Ciciban')
        self.assertEqual([k for p in found for k in p if k.startswith('_')], [])
        # Not for another number, another street, or a search without one; not twice beside a real address.
        for q in ('Cankarjeva 2 Nova Gorica', 'Gregorčičeva 1 Nova Gorica', 'Vrtec Ciciban'):
            self.assertEqual([p['name'] for p in places.merge(q, [kindergarten], [], None, 10)], ['Vrtec Ciciban'], q)
        real = row('Cankarjeva ulica 1', 'Nova Gorica')
        self.assertEqual([p['id'] for p in places.merge('Cankarjeva 1', [kindergarten, real], [], None, 10)],
                         [real['id'], kindergarten['id']])

    def test_the_parsers_keep_the_town_and_the_address_for_the_merge(self):
        feature = {'geometry': {'coordinates': [13.6, 45.9]}, 'properties': {
            'name': 'Vrtec Ciciban', 'osm_key': 'amenity', 'osm_value': 'kindergarten', 'street': 'Cankarjeva ulica',
            'housenumber': '1', 'city': 'Nova Gorica'}}
        found = places.from_photon(feature)
        self.assertEqual((found['_town'], found['_address']), ('Nova Gorica', 'Cankarjeva ulica 1'))
        self.assertNotIn('_address', places.from_photon({**feature, 'properties': {**feature['properties'], 'name': None}}))

    def test_a_number_with_a_letter_is_also_asked_without_it(self):
        asked = []

        def lookup(service):
            def answer(q, *args):
                asked.append((service, q))
                return [] if 'a' in q.split()[1] else [row('Trubarjeva cesta 12', 'Ljubljana')]
            return answer

        with mock.patch.object(places, '_photon', lookup('photon')), mock.patch.object(places, '_pelias', lookup('pelias')), \
                mock.patch.object(places, '_cached', return_value={}), mock.patch.object(places, '_keep'):
            found = places.geocode('Trubarjeva 12 a', 10, 'sl')
        self.assertEqual([p['name'] for p in found], ['Trubarjeva cesta 12'])
        self.assertEqual({q for _, q in asked}, {'Trubarjeva 12a', 'trubarjeva 12'})
        self.assertEqual(len(asked), 4)
