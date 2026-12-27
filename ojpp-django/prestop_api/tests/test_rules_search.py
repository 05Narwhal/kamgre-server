"""Rules of search (names, searchindex, sources.ranked_stations): see tests/rules.py."""
import itertools
import json
import tempfile
import unicodedata
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase, override_settings
from hypothesis import given
from hypothesis import strategies as st

from prestop_api import names, places, searchbuild, searchindex, sources, stopservice

from .rules import breaking, cases

# What a person with an English keyboard types for a letter that taking the marks off does not turn into one.
TYPED = str.maketrans({'đ': 'd', 'Đ': 'D', 'ß': 'ss', 'ẞ': 'SS', 'ł': 'l', 'Ł': 'L', 'ø': 'o', 'Ø': 'O', 'æ': 'ae', 'Æ': 'AE',
                       'œ': 'oe', 'Œ': 'OE', '’': "'", '‘': "'", '–': '-', '—': '-', '“': '"', '”': '"', '„': '"', '«': '"', '»': '"'})
ALPHABETS = 'abcčćdđefghijklmnopqrsštuvwxyzžäöüßàâáèéêìíîòóôùúûőűłńśźżřěůýťďňøæœ'


def plain(text: str) -> str:
    return ''.join(c for c in unicodedata.normalize('NFKD', text).translate(TYPED) if not unicodedata.combining(c))


def latin(text: str) -> bool:
    return all(not c.isalpha() or unicodedata.name(c, '').startswith('LATIN') for c in text)


def every_name():
    """Every name the search index and the place names hold."""
    for place in json.loads(names.PLACE_NAMES.read_text(encoding='utf-8'))['places']:
        yield from (n for n in place[4:] if n)
    for row in json.loads(searchbuild.INSTITUTIONS.read_text(encoding='utf-8'))['institutions']:
        yield from (n for n in (row[5:8] if len(row) > 5 else []) if n)


def settlements() -> list:
    """Slovenia's settlements of two words or more, without numbers: (name, latitude, longitude)."""
    return sorted({(p.slovene, p.latitude, p.longitude) for p in names.places()
                   if p.home and len(names.words(p.slovene)) > 1 and not any(c.isdigit() for c in p.slovene)})


def shortened(name: str):
    """The name with one word cut short and a dot behind it, every way: (short name, the word's position)."""
    tokens = name.split()
    for i, word in enumerate(tokens):
        if word.isalpha():
            for k in range(1, len(word)):
                yield ' '.join([*tokens[:i], f'{word[:k]}.', *tokens[i + 1:]]), i


class SpellingRules(SimpleTestCase):
    # Every name reads the same with its special letters and as typed without them, and no letter is lost.
    def test_every_name_reads_the_same_without_its_marks(self):
        self.assertEqual(breaking((n for n in every_name() if latin(n)), lambda n: names.fold(n) == plain(n).lower()), [])
        self.assertEqual(breaking(ALPHABETS + ALPHABETS.upper(), lambda c: names.fold(c) == plain(c).lower() != ''), [])

    # A search finds the same names with and without special letters.
    @cases(150)
    @given(st.lists(st.text(ALPHABETS, min_size=3, max_size=9), min_size=1, max_size=3))
    def test_typed_with_and_without_marks_finds_the_same(self, parts):
        name = ' '.join(parts)
        vocabulary = names.Vocabulary([name, 'Ljubljana Tivoli'])
        self.assertEqual(names.Query(name, vocabulary).match(name), names.EXACT)
        self.assertEqual(names.Query(plain(name), vocabulary).match(name), names.EXACT)

    # A short form written with a dot and its long form find the same stop: every settlement's name, any word cut short.
    def test_a_short_form_and_its_long_form_find_the_same_stop(self):
        def holds(case):
            full, short, cut = case
            words = [w for w, _ in names.words(full)]
            # A short form says nothing alone: another word must be a place word, typed as it is.
            if not any(i != cut and len(w) >= 3 and w not in names._GENERIC for i, w in enumerate(words)):
                return True
            vocabulary = names.Vocabulary([full, short])
            return names.Query(full, vocabulary).match(short) is not None and names.Query(short, vocabulary).match(full) is not None
        every = ((full, short, cut) for full, _, _ in settlements() for short, cut in shortened(full))
        self.assertEqual(breaking(every, holds), [])

    # The short forms written without a dot (AP, ŽP, OŠ, ZD, GD) and what they stand for find each other.
    def test_the_dotless_short_forms_find_each_other(self):
        def holds(case):
            (short, long), town = case
            a, b = f'{town} {" ".join(short).upper()}', f'{town} {" ".join(long)}'
            vocabulary = names.Vocabulary([a, b])
            return all(names.Query(q, vocabulary).match(n) is not None for q in (a, b) for n in (a, b))
        towns = ['Kranj', 'Novo mesto', 'Škofja Loka']
        self.assertEqual(breaking(((pair, town) for pair in names._PHRASES for town in towns), holds), [])

    # A stop's short form is written out only to the settlement it stands for there, and once is enough.
    def test_a_short_form_is_written_out_only_to_its_own_settlement(self):
        def holds(case):
            full, latitude, longitude, short = case
            out = names.full_name(short, latitude, longitude)
            return out in (short, full) and names.full_name(out, latitude, longitude) == out
        every = ((full, lat, lon, short) for full, lat, lon in settlements() for short, _ in shortened(full))
        self.assertEqual(breaking(every, holds), [])


# The stations one might be looking for: (the name in the stop list, its mode, the words for its kind in full).
WANTED = [('{town}', 'rail', ['železniška postaja', 'zelezniska postaja', 'železniška', 'railway station', 'train station']),
          ('{town} ŽP', 'bus', ['železniška postaja']), ('{town} AP', 'bus', ['avtobusna postaja', 'bus station', 'avtobusna']),
          ('{town} ZD', 'bus', ['zdravstveni dom']), ('{town} OŠ', 'bus', ['osnovna šola']), ('{town} GD', 'bus', ['gasilski dom'])]
TOWNS = ['Kranj', 'Ljubljana', 'Novo mesto', 'Škofja Loka', 'Celje', 'Ptuj', 'Murska Sobota']


def found(query: str, name: str, mode: str, others=()) -> bool:
    """Whether typing `query` finds the station, as sources.ranked_stations asks."""
    q = names.Query(query, names.Vocabulary([name, *others]))
    return q.match(name, rail=mode == 'rail') is not None


class TypingRules(SimpleTestCase):
    # Typing more letters never loses the wanted station: from its town on, through the words for its kind.
    def test_typing_on_never_loses_the_station(self):
        def every():
            for pattern, mode, kinds in WANTED:
                for town in TOWNS:
                    name = pattern.format(town=town)
                    for kind in kinds:
                        full = f'{town} {kind}'
                        for end in range(len(town), len(full) + 1):
                            yield full[:end], name, mode
        self.assertEqual(breaking(every(), lambda case: found(*case)), [])

    # The same for any words of its name, the ones between left out: once found by what was typed, typing on keeps it.
    def test_once_found_typing_on_keeps_it(self):
        parts = ['Kranj', 'Zlato', 'polje', 'Sl.', 'AP', 'smer', '12']
        others = ['Kranjska Gora', 'Zlatoličje', 'Stara Loka 1', 'Polje 120']

        def lost():
            for name_words in (p for n in (2, 3) for p in itertools.permutations(parts, n)):
                name = ' '.join(name_words)
                vocabulary = names.Vocabulary([name, *others])
                for count in range(1, len(name_words) + 1):
                    for typed in map(' '.join, itertools.combinations(name_words, count)):
                        had = False
                        for end in range(1, len(typed) + 1):
                            # An end that cuts a number short asks for another number: "1" is never 12.
                            if typed[end - 1].isdigit() and typed[end:end + 1].isdigit():
                                continue
                            has = names.Query(typed[:end], vocabulary).match(name) is not None
                            if had and not has:
                                yield typed[:end], name
                            had = had or has
        self.assertEqual(breaking(lost(), lambda case: False), [])


STATIONS = ['Kranj', 'Kranj AP', 'Kranj Zlato polje', 'Kranj ZD', 'Tivoli', 'Ljubljana Tivoli', 'Ljubljana', 'Celje', 'Celje Lava',
            'Sl.Konjice', 'Slovenske Konjice', 'Stara cesta', 'Brezje', 'Breze']


class StationRankingRules(SimpleTestCase):
    # A station named exactly as typed is never listed behind one that is not (a town's own two stations aside).
    @cases(250)
    @given(st.lists(st.tuples(st.sampled_from(STATIONS), st.sampled_from(['bus', 'bus', 'rail']), st.integers(0, 60), st.integers(0, 60)),
                    min_size=2, max_size=8), st.data())
    def test_an_exact_name_comes_first(self, rows, data):
        markers = [{'id': f'IJPP:{i}', 'name': n, 'modes': [mode], 'latitude': 46.0 + y / 1000, 'longitude': 14.0 + x / 1000}
                   for i, (n, mode, x, y) in enumerate(rows)]
        wanted = data.draw(st.sampled_from([m['name'] for m in markers]))
        typed = data.draw(st.sampled_from([wanted, wanted.lower(), plain(wanted), f'  {wanted} ']))
        value = {}
        with mock.patch.object(stopservice, 'markers', return_value=markers), \
                mock.patch.object(sources.stops, 'get', return_value=SimpleNamespace(value=value)), \
                mock.patch.object(sources, 'vocabulary', return_value=names.Vocabulary([m['name'] for m in markers])):
            results = sources.search_stations(typed, 20)
        by_id = {m['id']: m for m in markers}
        exact = []
        skip = 0
        for place in results:
            if place.get('category') == 'town':
                skip = 2  # the town and its two stations, together
            elif skip:
                skip -= 1
            else:
                exact.append(names.fold(by_id[place['id']]['name']) == names.fold(wanted))
        self.assertEqual(exact, sorted(exact, reverse=True), [(p['id'], p['name']) for p in results])


WORDS = ['Gimnazija', 'Vrtec', 'Knjižnica', 'Kranj', 'Tivoli', 'Center', 'Mestna', 'Šiška']
STREETS = ['Koroška', 'Koroška cesta', 'Cesta v Kranj', 'Kranjska cesta', 'Trg svobode', 'Tivoli', 'Šiška']
POSTS = {'Kranj': ('4000', 'Kranj'), 'Ljubljana': ('1000', 'Ljubljana'), 'Center': ('2000', 'Center')}


@st.composite
def indexes(draw):
    """(institutions, street rows) of a small search index."""
    # Institutions named by words, and some after a street ("Vrtec Koroška cesta"): a name that only holds the street's.
    word = st.lists(st.sampled_from(WORDS), min_size=1, max_size=3).map(' '.join)
    after = st.tuples(st.sampled_from(WORDS), st.sampled_from(STREETS)).map(' '.join)
    institutions = [searchbuild.Institution(f'N{i}', 46.05 + i / 1000, 14.5, draw(st.sampled_from(['school', 'library', 'hospital', 'place'])),
                                            name, '', (), '', '', '', draw(st.sampled_from(sorted(POSTS))))
                    for i, name in enumerate(draw(st.lists(st.one_of(word, after), min_size=1, max_size=6, unique=True)))]
    rows = []
    for i, (name, town) in enumerate(draw(st.lists(st.tuples(st.sampled_from(STREETS), st.sampled_from(sorted(POSTS))), max_size=5, unique=True))):
        for number in range(1, draw(st.integers(1, 4)) + 1):
            rows.append({'OBCINA_NAZIV': town, 'NASELJE_NAZIV': town, 'NASELJE_NAZIV_DJ': '', 'ULICA_NAZIV': name, 'ULICA_NAZIV_DJ': '',
                         'POSTNI_OKOLIS_SIFRA': POSTS[town][0], 'POSTNI_OKOLIS_NAZIV': POSTS[town][1], 'POSTNI_OKOLIS_NAZIV_DJ': '',
                         'HS_STEVILKA': str(number), 'HS_DODATEK': '', 'E': str(462000 + i * 50), 'N': '101000', 'EID_NASELJE': town,
                         'EID_ULICA': f'{name}|{town}'})
    return institutions, rows


class IndexRankingRules(SimpleTestCase):
    # An institution or a street named exactly as typed is the first the index answers with.
    @cases(100)
    @given(indexes())
    def test_an_exact_name_comes_first(self, index):
        institutions, rows = index
        streets = searchbuild.streets_of(rows)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            target = Path(folder) / 'search.sqlite'
            searchbuild._write(target, streets, institutions, {})
            with override_settings(PRESTOP_SEARCH_INDEX=str(target)):
                try:
                    for wanted in {i.name for i in institutions} | {s.name for s in streets}:
                        for typed in (wanted, plain(wanted).lower()):
                            sure, other = searchindex.search(typed)
                            results = [*sure, *other]
                            self.assertTrue(results, typed)
                            self.assertEqual(names.fold(results[0]['name']), names.fold(wanted), [(r['name'], r['detail']) for r in results])
                finally:
                    searchindex.close()


class MergeRankingRules(SimpleTestCase):
    # In the merged list of places, a name that begins with what was typed is never behind one that does not.
    @cases(200)
    @given(st.lists(st.tuples(st.lists(st.sampled_from(WORDS), min_size=1, max_size=3).map(' '.join), st.integers(0, 300), st.booleans()),
                    max_size=10), st.sampled_from(WORDS), st.booleans())
    def test_names_that_begin_with_the_query_come_first(self, rows, q, near):
        photon, pelias = [], []
        for i, (name, east, first) in enumerate(rows):
            (photon if first else pelias).append({'id': f'x{i}', 'name': name, 'detail': None, 'category': 'place', 'kind': 'poi',
                                                  'latitude': 46.05, 'longitude': 14.5 + east / 100, '_town': ''})
        out = places.merge(q, photon, pelias, (46.05, 14.5) if near else None, 20)
        begins = [names.fold(p['name']).startswith(names.fold(q)) for p in out]
        self.assertEqual(begins, sorted(begins, reverse=True), [p['name'] for p in out])
