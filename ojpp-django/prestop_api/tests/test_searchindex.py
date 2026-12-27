"""The search index of addresses and institutions: building it (searchbuild.py), asking it (searchindex.py) and how
place search uses it (places.py)."""
import csv
import io
import json
import tempfile
import time
import zipfile
from io import StringIO
from pathlib import Path
from unittest import mock

from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, override_settings

from prestop_api import places, searchbuild, searchindex
from prestop_api.upstream import UpstreamError

# D96/TM of the made-up register: Ljubljana's and Domžale's middles, near enough.
LJ, DOM = (462000, 101000), (469000, 111000)
NONE = searchbuild.Checks(houses=1, streets=1, institutions=1, known=())


def row(street, number, settlement='Ljubljana', post=('1000', 'Ljubljana'), letter='', at=LJ, **more):
    return {'OBCINA_NAZIV': settlement, 'NASELJE_NAZIV': settlement, 'NASELJE_NAZIV_DJ': '', 'ULICA_NAZIV': street,
            'ULICA_NAZIV_DJ': '', 'POSTNI_OKOLIS_SIFRA': post[0], 'POSTNI_OKOLIS_NAZIV': post[1], 'POSTNI_OKOLIS_NAZIV_DJ': '',
            'HS_STEVILKA': str(number), 'HS_DODATEK': letter, 'E': str(at[0]), 'N': str(at[1]), 'EID_NASELJE': settlement,
            'EID_ULICA': f'{street}|{settlement}' if street else '', **more}


DOMZALE = {'settlement': 'Domžale', 'post': ('1230', 'Domžale'), 'at': DOM}
ROWS = [
    row('Cankarjeva cesta', 1), row('Cankarjeva cesta', 1, letter='a'), row('Cankarjeva cesta', 2, letter='b'),
    row('Cankarjeva ulica', 3, **DOMZALE),
    row('Kranjska cesta', 4), row('Cesta 4. julija', 42), row('Ulica 25. maja', 3, **DOMZALE),
    row('', 12, settlement='Zgornje Jezersko', post=('4206', 'Zgornje Jezersko'), at=(457000, 140000)),
    row('Ljubljanska cesta', 6, settlement='Koper', post=('6000', 'Koper'), at=(401000, 46000),
        ULICA_NAZIV_DJ='Strada di Lubiana', NASELJE_NAZIV_DJ='Capodistria'),
    row('Večna pot', 113), row('Večna pot', 113),  # a row per flat
    row('Cesta 4. julija', 4), row('Trg 1. maja', 1), row('Trg 1. maja', 2), row('Slovenska cesta', 10),
]


def institutions_file(folder: Path, rows=None) -> Path:
    path = folder / 'institutions.json'
    path.write_text(json.dumps({'institutions': rows if rows is not None else [
        ['N1', *searchbuild.to_wgs84(*LJ), 'amenity', 'arts_centre', 'Cankarjev dom', 'CD'],
        ['W2', 46.0503, 14.4689, 'building', 'university', 'Fakulteta za računalništvo in informatiko', '', '', 'Večna pot', '113', '1000', 'Ljubljana'],
        ['W3', 46.0503, 14.4690, 'amenity', 'university', 'Fakulteta za računalništvo in informatiko'],
        ['W4', 46.0540, 14.5211, 'amenity', 'hospital', 'Univerzitetni klinični center Ljubljana', '', 'UKC Ljubljana', 'Zaloška cesta', '7'],
    ]}, ensure_ascii=False), encoding='utf-8')
    return path


def register_zip(folder: Path, rows, columns=searchbuild.COLUMNS) -> Path:
    text = io.StringIO()
    out = csv.DictWriter(text, columns, extrasaction='ignore')
    out.writeheader()
    out.writerows(rows)
    path = folder / 'register.zip'
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('register.csv', '﻿' + text.getvalue())
    return path


class IndexCase(SimpleTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.addCleanup(searchindex.close)
        self.folder = Path(folder.name)
        self.target = self.folder / 'search' / 'search.sqlite'
        settings = override_settings(PRESTOP_SEARCH_INDEX=str(self.target))
        settings.enable()
        self.addCleanup(settings.disable)

    def build(self, rows=ROWS, checks=NONE, **how):
        searchindex.close()  # Windows will not replace a file that is open
        return searchbuild.build(self.target, register_zip(self.folder, rows), '2026-12-26', checks,
                                 how.get('institutions') or institutions_file(self.folder))

    def names(self, q, near=None):
        sure, other = searchindex.search(q, near)
        return [p['name'] for p in sure], [p['name'] for p in other]


class SearchTests(IndexCase):
    def setUp(self):
        super().setUp()
        self.build()

    def test_an_address_shows_street_number_post_code_and_town(self):
        sure, _ = searchindex.search('cankarjeva 1 ljubljana')
        self.assertEqual([(p['name'], p['detail'], p['category'], p['kind']) for p in sure],
                         [('Cankarjeva cesta 1', '1000 Ljubljana', 'address', 'address')])
        self.assertAlmostEqual(sure[0]['latitude'], 46.05, delta=0.02)
        self.assertAlmostEqual(sure[0]['longitude'], 14.51, delta=0.02)

    def test_house_letters_and_numbers_that_are_not_there(self):
        self.assertEqual(self.names('Cankarjeva 1a')[0], ['Cankarjeva cesta 1a'])
        self.assertEqual(self.names(places.tidy('Cankarjeva 1 a'))[0], ['Cankarjeva cesta 1a'])
        self.assertEqual(self.names('Cankarjeva 1c')[0], ['Cankarjeva cesta 1'])  # no such letter: the number itself
        self.assertEqual(self.names('Cankarjeva 2')[0], ['Cankarjeva cesta 2b'])
        sure, other = searchindex.search('Cankarjeva 99')  # no such number anywhere: the streets, not as sure answers
        self.assertEqual(sure, [])
        self.assertEqual(sorted(p['name'] for p in other), ['Cankarjeva cesta', 'Cankarjeva ulica'])

    def test_a_number_with_a_dot_is_part_of_the_name(self):
        self.assertEqual(self.names('Cesta 4. julija 42')[0], ['Cesta 4. julija 42'])
        self.assertEqual(self.names('Cesta 4. julija')[0], ['Cesta 4. julija'])
        self.assertEqual(self.names('Ulica 25. maja 3')[0], ['Ulica 25. maja 3'])

    def test_a_date_typed_without_its_dot_still_finds_the_street(self):
        sure, _ = self.names('Cesta 4 julija')
        self.assertEqual(sure, ['Cesta 4. julija', 'Cesta 4. julija 4'])
        self.assertEqual(self.names('Trg 1 maja')[0][0], 'Trg 1. maja')
        self.assertEqual(self.names('Trg 1 maja 2')[0], ['Trg 1. maja 2'])
        self.assertEqual(self.names('Slovenska cesta 10 Ljubljana')[0], ['Slovenska cesta 10'])

    def test_a_name_over_many_doors_is_no_sure_answer_without_a_town(self):
        offices = [[f'N{i}', 46.0 + i / 100, 14.5, 'office', 'insurance', 'Triglav', '', '', '', '', '1000', 'Ljubljana'] for i in range(10, 45)]
        self.build(institutions=institutions_file(self.folder, offices))
        sure, other = searchindex.search('Triglav')
        self.assertEqual((sure, len(other)), ([], searchindex.MAX_OTHER))
        sure, _ = searchindex.search('Triglav Ljubljana')
        self.assertEqual(len(sure), searchindex.MAX_SURE)

    def test_villages_short_forms_and_the_second_language(self):
        self.assertEqual(self.names('zgornje jezersko 12')[0], ['Zgornje Jezersko 12'])
        self.assertEqual(self.names('Zgornje Jezersko'), ([], []))  # the village itself is not the index's to find
        self.assertEqual(self.names('cankarjeva c. 1 lj')[0], ['Cankarjeva cesta 1'])
        self.assertEqual(self.names('Ljubljanska cesta 6 Capodistria')[0], ['Ljubljanska cesta 6'])
        self.assertEqual(self.names('strada di lubiana 6')[0], ['Ljubljanska cesta 6'])

    def test_only_an_answer_to_all_that_was_typed_is_sure(self):
        sure, other = self.names('Kranj')  # the town, not yet Kranjska cesta
        self.assertEqual(sure, [])
        self.assertIn('Kranjska cesta', other)
        sure, _ = self.names('Cankarjev dom')  # not a Cankarjeva street in Domžale
        self.assertEqual(sure, ['Cankarjev dom (CD)'])  # the street is only a half answer

    def test_institutions_by_name_and_short_form_once_each(self):
        for q in ('FRI', 'fri ljubljana', 'Fakulteta za računalništvo in informatiko'):
            self.assertEqual(self.names(q)[0], ['Fakulteta za računalništvo in informatiko (FRI)'], q)
        self.assertEqual(self.names('UKC Ljubljana')[0], ['Univerzitetni klinični center Ljubljana (UKC)'])
        fri = searchindex.search('FRI')[0][0]
        self.assertEqual((fri['id'], fri['detail'], fri['category'], fri['kind']), ('osm:W2', 'Večna pot 113, 1000 Ljubljana', 'university', 'poi'))

    def test_no_house_number_is_taken_from_a_neighbour(self):
        self.assertEqual(searchindex.search('Cankarjev dom')[0][0]['detail'], '1000 Ljubljana')

    def test_hostile_and_empty_queries_find_nothing_and_break_nothing(self):
        for q in ('', '  ', '12', '"', 'a" OR "b', 'NEAR(x y)', 'named:ljubljana', '*', 'x' * 500, '.', '1. 2. 3.', '%_'):
            with self.assertNoLogs('prestop_api.searchindex', 'WARNING'):
                self.assertEqual(searchindex.search(q), ([], []), q)

    def test_a_new_build_is_picked_up_and_a_missing_or_broken_file_is_no_results(self):
        self.assertEqual(self.names('Nova ulica 5')[0], [])
        self.build([*ROWS, row('Nova ulica', 5)])
        self.assertEqual(self.names('Nova ulica 5')[0], ['Nova ulica 5'])
        self.assertEqual(searchindex.status(), {'state': 'ok', 'date': '2026-12-26', 'addresses': 15, 'institutions': 3})
        searchindex.close()
        self.target.write_bytes(b'not a database at all' * 100)
        self.assertEqual(searchindex.search('Nova ulica 5'), ([], []))
        self.assertEqual(searchindex.status()['state'], 'broken')
        self.target.unlink()
        self.assertEqual(searchindex.search('Nova ulica 5'), ([], []))
        self.assertEqual(searchindex.status(), {'state': 'missing', 'date': None, 'addresses': 0, 'institutions': 0})
        with override_settings(PRESTOP_SEARCH_INDEX=''):
            self.assertEqual(searchindex.search('Nova ulica 5'), ([], []))


class BuildTests(IndexCase):
    def test_coordinates(self):
        latitude, longitude = searchbuild.to_wgs84(500_000, 100_000)  # on the central meridian
        self.assertAlmostEqual(longitude, 15.0, places=9)
        self.assertAlmostEqual(latitude, 46.043, delta=0.01)

    def test_a_failed_build_leaves_the_old_index_and_no_leftovers(self):
        self.build()
        before = self.target.read_bytes()
        bad = self.folder / 'bad.zip'
        bad.write_bytes(b'half a download')
        swapped = [{**r, 'E': r['N'], 'N': r['E']} for r in ROWS]
        cases = {
            'not a zip': lambda: searchbuild.build(self.target, bad, '2026-12-27', NONE, institutions_file(self.folder)),
            'a column gone': lambda: searchbuild.build(self.target, register_zip(self.folder, ROWS, searchbuild.COLUMNS[1:]),
                                                       '2026-12-27', NONE, institutions_file(self.folder)),
            'swapped axes': lambda: self.build(swapped),
            'empty register': lambda: self.build([]),
            'too few': lambda: self.build(checks=searchbuild.Checks(known=())),
            'far smaller than the old': lambda: self.build(ROWS[:2]),
            'no institutions': lambda: self.build(institutions=institutions_file(self.folder, [])),
            'a known address elsewhere': lambda: self.build(checks=NONE._replace(known=(('Večna pot', 'Ljubljana', '113', 46.5, 15.5),))),
        }
        for name, attempt in cases.items():
            searchindex.close()
            with self.subTest(name), self.assertRaises(Exception):
                attempt()
            self.assertEqual(self.target.read_bytes(), before, name)
            self.assertEqual([p.name for p in self.target.parent.iterdir()], ['search.sqlite'], name)

    def test_a_download_that_fails_leaves_nothing_behind(self):
        with mock.patch.object(searchbuild.requests.Session, 'get', side_effect=searchbuild.requests.ConnectionError('down')), \
                self.assertRaises(searchbuild.requests.ConnectionError):
            searchbuild.build(self.target, institutions=institutions_file(self.folder), checks=NONE)
        self.assertEqual(list(self.target.parent.iterdir()), [])

    def test_when_the_index_is_stale(self):
        institutions = institutions_file(self.folder)
        self.assertEqual(searchbuild.stale(self.target, 28, institutions), 'there is no index')
        self.build(institutions=institutions)
        self.assertIsNone(searchbuild.stale(self.target, 28, institutions))
        self.assertIn('days old', searchbuild.stale(self.target, 0, institutions))
        with mock.patch.object(searchbuild.names, 'FOLD', searchbuild.names.FOLD + 1):
            self.assertEqual(searchbuild.stale(self.target, 28, institutions), 'its names are folded another way')
        institutions_file(self.folder, [['N1', 46.0, 14.5, 'amenity', 'library', 'Knjižnica']])
        self.assertEqual(searchbuild.stale(self.target, 28, institutions), 'the institutions have changed')

    def test_the_command_reports_a_failure_as_an_error(self):
        bad = self.folder / 'bad.zip'
        bad.write_bytes(b'')
        with self.assertRaisesMessage(CommandError, 'was not built'):
            call_command('search_index', register=bad, stdout=StringIO())
        self.assertFalse(self.target.exists())


def geocoded(name, osm='W9', category='university', lat=46.0503, lon=14.4689, detail='Ljubljana'):
    return {'id': f'osm:{osm}', 'name': name, 'detail': detail, 'category': category,
            'kind': 'address' if category in ('address', 'street', 'town') else 'poi', 'latitude': lat, 'longitude': lon, '_town': detail}


@override_settings(PRESTOP_SHORT_CACHE=False)
class MergedTests(IndexCase):
    def setUp(self):
        super().setUp()
        self.build()

    def search(self, q, photon=(), pelias=(), **how):
        def answer(found):
            def ask(*args):
                if found is None:
                    raise UpstreamError('down')
                return list(found)
            return ask

        with mock.patch.object(places, '_photon', answer(photon)), mock.patch.object(places, '_pelias', answer(pelias)):
            return places.search(q, 10, 'sl', **how)

    def test_the_institution_comes_before_what_hangs_on_its_wall(self):
        found, complete = self.search('UKC Ljubljana', photon=[geocoded('UKC Ljubljana defibrillator', 'N7', 'hospital', 46.054, 14.521)])
        self.assertEqual([p['name'] for p in found], ['Univerzitetni klinični center Ljubljana (UKC)', 'UKC Ljubljana defibrillator'])
        self.assertTrue(complete)

    def test_one_place_from_both_is_listed_once(self):
        name = 'Fakulteta za računalništvo in informatiko'
        for twin in (geocoded(name), geocoded('Another name', osm='W2'), geocoded(f'{name} (FRI)', lat=46.0504)):
            found, _ = self.search('FRI', photon=[twin])
            self.assertEqual([p['id'] for p in found], ['osm:W2'], twin['name'])
        # A second faculty in the same building stays.
        found, _ = self.search('FRI', photon=[geocoded('Fakulteta za kemijo')])
        self.assertEqual(len(found), 2)
        self.assertEqual([k for p in found for k in p if k.startswith('_')], [])

    def test_geocoders_that_are_down_leave_the_index_and_only_nothing_at_all_is_an_error(self):
        found, complete = self.search('Cankarjeva 1', photon=None, pelias=None)
        self.assertEqual(found[0]['name'], 'Cankarjeva cesta 1')
        self.assertTrue(complete)
        with self.assertRaises(UpstreamError):
            self.search('Nothing of the kind', photon=None, pelias=None)

    def test_the_index_is_not_kept_waiting_for_a_slow_geocoder(self):
        def slow(*args):
            time.sleep(1.5)
            return []

        started = time.monotonic()
        with mock.patch.object(places, '_photon', slow), mock.patch.object(places, '_pelias', slow):
            found, complete = places.search('Cankarjeva 1 Ljubljana', 10, 'sl', soft=0.1)
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual((found[0]['name'], complete), ('Cankarjeva cesta 1', False))

    def test_without_an_index_search_is_the_geocoders_alone(self):
        self.target.unlink()
        found, _ = self.search('UKC Ljubljana', photon=[geocoded('UKC Ljubljana defibrillator', 'N7', 'hospital')])
        self.assertEqual([p['name'] for p in found], ['UKC Ljubljana defibrillator'])
