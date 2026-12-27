"""Names as people type them (names.py): short forms, typing errors, other languages, and the order of results."""
from unittest import mock

from django.test import SimpleTestCase

from prestop_api import names, places
from prestop_api.upstream import UpstreamError

STOPS = ['Sl.Konjice', 'Sp.Idrija ILES', 'Kranj ŽP', 'Kranj ZD', 'Železniška cesta', 'Stara cesta', 'Ljubljana Tivoli',
         'Sv.Trojica v Sl.G.', 'Cesta sl.borcev', 'Trubarjeva', 'Dunajska', 'Dunajsko polje', 'Slovenska cesta', 'Maribor AP']
VOCABULARY = names.Vocabulary(STOPS + ['Slovenske Konjice', 'Ljubljana', 'Celje'])


def match(q, name):
    return names.Query(q, VOCABULARY).match(name)


class MatchTests(SimpleTestCase):
    def test_both_ways_between_a_short_form_and_the_long_one(self):
        for q, name in (('Slovenske Konjice', 'Sl.Konjice'), ('sl. Konjice', 'Sl.Konjice'), ('slovenske konj', 'Sl.Konjice'),
                        ('Spodnja Idrija', 'Sp.Idrija ILES'), ('sveta trojica', 'Sv.Trojica v Sl.G.'),
                        ('zdravstveni dom Kranj', 'Kranj ZD'), ('Kranj železniška postaja', 'Kranj ŽP'),
                        ('maribor avtobusna postaja', 'Maribor AP'), ('tivoli', 'Ljubljana Tivoli')):
            self.assertIsNotNone(match(q, name), (q, name))

    def test_a_short_form_alone_is_not_enough(self):
        for q, name in (('Slovenska', 'Sl.Konjice'), ('Slovenska cesta', 'Cesta sl.borcev'), ('Spodnja', 'Sp.Idrija ILES')):
            self.assertIsNone(match(q, name), (q, name))

    def test_a_kind_word_inside_a_name_stays(self):
        query = names.Query('Železniška cesta', VOCABULARY)
        self.assertEqual((query.kind, query.match('Železniška cesta')), (None, names.EXACT))
        self.assertIsNone(query.match('Stara cesta'))
        self.assertEqual(names.Query('Kranj železniška', VOCABULARY).kind, 'rail')
        self.assertEqual(names.Query('železniška', VOCABULARY).kind, None)

    def test_a_typing_error_is_found_and_ranked_last(self):
        for q, name in (('Ljubljna', 'Ljubljana'), ('Tivloi', 'Ljubljana Tivoli'), ('Clje', 'Celje')):
            self.assertEqual(match(q, name), names.TYPO, q)
        self.assertLess(match('Ljubljana', 'Ljubljana'), names.TYPO)
        self.assertIsNone(match('Abc', 'Celje'))
        self.assertIsNone(match('Ljubljana 12', 'Ljubljana 13'))

    def test_odd_input_is_no_error(self):
        for q in ('', '.', '...', '/ -', 'a' * 100, '1234567', 'ß', 'Š.'):
            names.Query(q, VOCABULARY).match('Sl.Konjice')


class CorrectionTests(SimpleTestCase):
    def test_one_misspelt_word_is_put_right(self):
        self.assertEqual(names.corrected('Slovenksa cesta 10 Ljubljana', VOCABULARY), 'Slovenska cesta 10 Ljubljana')

    def test_nothing_is_corrected_that_may_be_right(self):
        for q in ('Slovenska cesta 10', 'Gregorčičeva 1', 'Xyzxyzxyz 4', 'Cesta 4. julija 42',
                  'Dunajska 100', 'Dunajsko 100', 'Trubarjevi 5'):  # another ending is grammar
            self.assertIsNone(names.corrected(q, VOCABULARY), q)
        # A word the geocoders' own results have is a word.
        self.assertIsNone(names.corrected('Slovenksa 10', VOCABULARY, {'slovenksa', 'cesta'}))

    def ask(self, q, photon_fails=False, limit=10, typed=()):
        asked = []

        def service(name):
            def answer(text, *args):
                asked.append(text)
                if name == 'photon' and photon_fails:
                    raise UpstreamError('down')
                if 'slovenska' in text.lower():
                    return [row('Slovenska cesta 10', 'Ljubljana')]
                return [row(n, 'Ljubljana') for n in typed]
            return answer

        with mock.patch.object(places, '_photon', service('photon')), mock.patch.object(places, '_pelias', service('pelias')), \
                mock.patch.object(places, '_cached', return_value={}), mock.patch.object(places, '_keep'):
            found, complete = places.search(q, limit, 'sl', correct=lambda t, seen: names.corrected(t, VOCABULARY, seen))
        return [p['name'] for p in found], complete, set(asked)

    def test_the_geocoders_are_asked_again_only_when_both_answered(self):
        found, complete, asked = self.ask('Slovenksa cesta 10')
        self.assertEqual((found, complete), (['Slovenska cesta 10'], True))
        self.assertEqual(asked, {'Slovenksa cesta 10', 'Slovenska cesta 10'})
        # Both names of one place typed, as maps write them.
        self.assertIsNotNone(names.Query('Koper / Capodistria', names.Vocabulary(['Koper'])).match('Koper'))
        self.assertIsNone(names.Query('Koper Ljubljana', names.Vocabulary(['Koper'])).match('Koper'))
        self.assertEqual(self.ask('Slovenksa cesta 10', photon_fails=True)[2], {'Slovenksa cesta 10'})

    def test_one_result_taken_unseen_is_never_corrected(self):
        self.assertEqual(self.ask('Slovenksa cesta 10', limit=1)[2], {'Slovenksa cesta 10'})

    def test_the_corrected_address_leads_also_when_the_typed_text_found_it(self):
        found, _, asked = self.ask('Slovenksa cesta 10a', typed=['Vrtna ulica', 'Slovenska cesta 10'])
        self.assertIn('Slovenska cesta 10', asked | set(found))
        self.assertEqual(found[0], 'Slovenska cesta 10')
        self.assertEqual(found.count('Slovenska cesta 10'), 1)

    def test_a_corrected_address_is_also_asked_without_its_house_letter(self):
        self.assertIn('slovenska cesta 10', self.ask('Slovenksa cesta 10a')[2])

    def test_a_failure_kept_in_the_cache_counts_as_one(self):
        def cached(keys):
            return {keys[0]: places.FAILED, **{k: [] for k in keys[1:]}}

        with mock.patch.object(places, '_cached', cached):
            found, complete = places.search('Slovenksa cesta', 10, 'sl', correct=mock.Mock(side_effect=AssertionError))
        self.assertEqual((found, complete), ([], True))


def row(name, detail=''):
    return {'id': f'osm:{name}{detail}', 'name': name, 'detail': detail or None, 'category': 'address', 'kind': 'address',
            'latitude': 46.05, 'longitude': 14.5, '_town': detail}


def station(name):
    return {'id': name, 'name': name, 'kind': 'station'}


class OrderTests(SimpleTestCase):
    def names(self, q, stations, found, limit=20):
        return [p['name'] for p in places.ordered(q, stations, found, limit)]

    def test_stops_then_places_then_stops_that_only_contain_the_text(self):
        stations = [(names.EXACT, station('Ljubljana Tivoli')), (names.INSIDE, station('Ktivolik'))]
        self.assertEqual(self.names('tivoli', stations, [row('Tivoli park')]), ['Ljubljana Tivoli', 'Tivoli park', 'Ktivolik'])

    def test_a_brand_finds_the_shop_before_a_stop_named_after_it(self):
        stations = [(names.EXACT, station('Boštanj - HOFER'))]
        self.assertEqual(self.names('hofer', stations, [row('Hofer')]), ['Hofer', 'Boštanj - HOFER'])
        self.assertEqual(self.names('grad', [(names.EXACT, station('Stari Grad'))], [row('Grad')]), ['Stari Grad', 'Grad'])

    def test_a_misspelt_station_stays_behind_a_house_number_and_every_exact_place(self):
        stations = [(names.TYPO, station('Trubarjeve'))]
        # A contact's address takes the first result unseen (limit 1).
        self.assertEqual(self.names('Trubarjeva 5', stations, [row('Trubarjeva cesta 5')], limit=1), ['Trubarjeva cesta 5'])
        self.assertEqual(self.names('Trubarjeva 5', stations, [row('Vrtna ulica')]), ['Vrtna ulica', 'Trubarjeve'])
        self.assertEqual(self.names('Trubarjeva', stations, [row('Vrtna ulica')]), ['Trubarjeve', 'Vrtna ulica'])


class PlaceNameTests(SimpleTestCase):
    def test_a_short_form_is_written_out_where_one_settlement_fits(self):
        self.assertEqual(names.full_name('Sl.Konjice', 46.338, 15.423), 'Slovenske Konjice')
        self.assertEqual(names.full_name('Sp.Idrija ILES', 46.033, 14.021), 'Spodnja Idrija ILES')
        # Not far from any settlement of the name, not inflected, not without a whole word beside it.
        self.assertEqual(names.full_name('Sl.Konjice', 45.5, 13.6), 'Sl.Konjice')
        self.assertEqual(names.full_name('Sele/Sl.Gradcu', 46.51, 15.08), 'Sele/Sl.Gradcu')
        self.assertEqual(names.full_name('Sl.G.', 46.55, 15.8), 'Sl.G.')

    def test_other_names_of_a_place(self):
        self.assertIn('koper', names.other_names('Capodistria'))
        self.assertIn('trieste', names.other_names('Trst'))
        self.assertIn('szentgotthard', names.other_names('Monošter'))
        # Tržič in Slovene is Monfalcone too, and a town here: only its own.
        self.assertNotIn('trzic', names.other_names('Monfalcone'))
        self.assertEqual(names.other_names('Capodistria bolnišnica'), set())

    def test_a_town_abroad_is_offered_where_no_stop_answers_for_it(self):
        town, at = names.town_abroad('Celovec', [])
        self.assertEqual((town['name'], town['category'], at), ('Celovec / Klagenfurt', 'town', 0))
        self.assertNotIn('stopId', town)
        villach = {'latitude': 46.618, 'longitude': 13.848}
        self.assertEqual(names.town_abroad('Beljak', [villach])[0], None)
        self.assertEqual(names.town_abroad('Tržič', [])[1], None)  # a town here too, and Monfalcone is only a town: last
        self.assertEqual(names.town_abroad('Reka', [])[0]['name'], 'Reka / Rijeka')  # the city, not a nearer hamlet
        # Hamlets abroad that are called like places here (Mariazell is "Celje" in Croatian).
        for q in ('Celje', 'Moste', 'Dravlje'):
            self.assertIsNone(names.town_abroad(q, [])[0], q)
        self.assertEqual(names.town_abroad('Ljubljana', [])[0], None)
