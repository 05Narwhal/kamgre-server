"""LPP's BRT test line: the Saturdays its feed lacks, from the timetable PDFs (citytt/lpp_brt.py)."""
import io
import zipfile
from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

from prestop_api import city_journeys, supplement
from prestop_api.citytt import CITIES, lpp_brt, watch

FIXTURES = Path(__file__).resolve().parent / 'fixtures' / 'citytt' / 'lpp-brt'
# the validity of the saved PDFs (19 stop tables of 4 December 2026): a later timetable moves the city's, not theirs
CITY = replace(CITIES['LPP'], start=date(2026, 12, 2), end=date(2026, 12, 24))
ROUTE = f'LPP:{CITY.replaces[0][0]}'
FRIDAY, SATURDAY, SUNDAY = date(2026, 12, 4), date(2026, 12, 5), date(2026, 12, 6)


def pages() -> list[tuple[str, str]]:
    return [lpp_brt.STOP_PAGE.search(u).groups() for u in CITY.pages]


def sources() -> tuple:
    """The saved PDFs as fetched files, and a stand-in for the feed's stops and drawing (straight hops)."""
    files, codes = [], {}
    for n, (code, side) in enumerate(pages()):
        name = f'BRT_{lpp_brt.LETTER[side]}_{code}.pdf'
        files.append({'name': name, 'url': f'https://www.lpp.si/{name}', 'data': (FIXTURES / f'pdf_{side}_{code}.pdf').read_bytes()})
        code = lpp_brt.SAME_STOP.get(code, code)
        codes.setdefault(code, {'id': f'LPP:s{code}', 'name': code, 'lat': 46.04 + n * 0.001, 'lon': 14.50})
    codes.setdefault('202031', {'id': 'LPP:s202031', 'name': '202031', 'lat': 46.065, 'lon': 14.50})
    legs = {(a['id'], b['id']): [[a['lon'], a['lat']], [b['lon'], b['lat']]] for a in codes.values() for b in codes.values()}
    return files, codes, legs


def build() -> tuple[dict, dict]:
    files, codes, legs = sources()
    return lpp_brt.make(CITY, CITY.days, files, codes, legs, FRIDAY)


class Pdfs(SimpleTestCase):
    def test_saturday_and_working_day_runs_are_chained_from_the_stop_tables(self):
        docs = {f'BRT_{lpp_brt.LETTER[side]}_{code}.pdf': lpp_brt.parse(FIXTURES / f'pdf_{side}_{code}.pdf') for code, side in pages()}
        self.assertEqual(sorted(docs), sorted(CITY.files))
        self.assertEqual({d['from'] for d in docs.values()}, {CITY.start})
        ends = lambda table: [(next(v for v in r if v), r[-1]) for r in table['runs']]  # noqa: E731
        out, back = lpp_brt.tables(CITY, docs)
        # Savske stolpnice has no table as that direction's end: 2 min after Prekmurska; 09:20 starts at Ajdovščina
        self.assertEqual(ends(out), [('09:52', '10:21'), ('11:12', '11:41'), ('12:17', '12:46')])
        self.assertEqual(ends(back), [('09:20', '09:31'), ('10:25', '10:50'), ('11:45', '12:10')])
        self.assertEqual((out['stops'][-1], back['stops'][-1]), ('202031', '603061'))  # LPP's 603062 is the feed's one Murgle
        # the working-day column, which the feed already carries: the parser's ground truth
        out, back = lpp_brt.tables(CITY, docs, 'D')
        self.assertEqual([a for a, _ in ends(out)], ['09:52', '11:12', '12:17', '17:02', '18:22', '19:27'])
        self.assertEqual([a for a, _ in ends(back)], ['09:20', '10:25', '11:45', '16:30', '17:35', '18:55'])

    def test_a_run_that_skips_a_stop_fails_the_build(self):
        with self.assertRaisesRegex(ValueError, '09:00 does not go on'):
            lpp_brt.chain([[540], [], [546]])


class Build(SimpleTestCase):
    def test_a_build_writes_the_saturdays_as_a_correction_of_lpps_feed(self):
        out, status = build()
        self.assertEqual(out['replaces.txt'], f'route_id,mode\n{CITY.replaces[0][0]},replace\n')
        self.assertEqual(list(status['lines'].values()), [6])
        self.assertEqual(sorted(f['file'] for f in status['files']), sorted(CITY.files))
        files, codes, legs = sources()
        with self.assertRaisesRegex(lpp_brt.build.BuildError, 'a new timetable'):
            lpp_brt.make(replace(CITY, start=date(2026, 12, 1)), CITY.days, files, codes, legs, FRIDAY)

    def test_links_relative_to_a_stop_page_are_fetched_from_there(self):
        city = replace(CITY, pages=CITY.pages[:1], files=('BRT_Z_603061.pdf',))
        answers = {city.page: b'', city.pages[0]: b"<a href='tmp/files/1910/BRT_Z_603061.pdf'>PDF</a>"}
        with mock.patch.object(lpp_brt.build, '_get', side_effect=lambda u: answers.get(u, b'%PDF')), \
                mock.patch.object(lpp_brt.build, 'FETCH_GAP', 0):
            _, files = lpp_brt.build.fetch(city)
        self.assertEqual(files[0]['url'], 'https://www.lpp.si/sites/default/files/lpp_vozniredi/iskalnik/tmp/files/1910/BRT_Z_603061.pdf')

    def test_a_file_lpp_writes_anew_with_the_same_size_is_no_new_timetable(self):
        url = 'https://www.lpp.si/tmp/files/1910/BRT_Z_603061.pdf'
        look = watch.look(replace(CITY, pages=()), {'files': [{'file': 'BRT_Z_603061.pdf', 'url': url}]},
                          lambda u: 'tmp/files/1910/BRT_Z_603061.pdf', lambda u: ('Sat, 05 Dec 2026 06:21:00 GMT', '23026'),
                          {url: ['', '23026']})
        self.assertEqual(look['network'], 'ok')


class Correction(SimpleTestCase):
    def setUp(self):
        out, _ = build()
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w') as z:
            for name, text in out.items():
                z.writestr(name, text)
        self.feed = supplement.parse('LPP', data.getvalue())
        patcher = mock.patch.object(supplement, '_feeds', return_value={'LPP': self.feed})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_only_the_saturday_runs_are_ours_and_lpps_feed_stays(self):
        # without replaces.txt the folder would stand for LPP's whole feed and empty every board in Ljubljana
        self.assertEqual(supplement.whole(supplement._feeds()), {})
        for other in ('LPP:600011-other-stop', 'LPP:some-other-trip', ROUTE):
            self.assertFalse(supplement.owns(other), other)
        running = lambda day: sum(supplement.runs(self.feed, t['serviceId'], day) for t in self.feed['trips'].values())  # noqa: E731
        self.assertEqual([running(d) for d in (FRIDAY, SATURDAY, SUNDAY)], [0, 6, 0])
        self.assertFalse(supplement.replaced(ROUTE, FRIDAY))
        self.assertTrue(supplement.replaced(ROUTE, SATURDAY))  # should the feed gain Saturdays, no run twice

    def test_the_line_page_lists_each_direction_once(self):
        ours = supplement.added_route(ROUTE, FRIDAY)['patterns']
        otp = {'gtfsId': ROUTE, 'patterns': [{'code': f'otp{n}', 'stops': p['stops'], 'tripsForDate': []} for n, p in enumerate(ours)]}
        for day in (FRIDAY, SUNDAY):
            self.assertEqual(supplement.corrected_route(otp, day)['patterns'], otp['patterns'])
        saturday = supplement.corrected_route(otp, SATURDAY)['patterns'][len(ours):]
        self.assertEqual(sum(len(p['tripsForDate']) for p in saturday), 6)

    def test_central_ljubljana_is_no_town_search_on_days_without_runs(self):
        with mock.patch.object(city_journeys, '_feeds', return_value={'LPP': self.feed}):
            self.assertEqual(city_journeys._idle(date(2026, 12, 9)), {'LPP'})  # Wednesday
            self.assertEqual(city_journeys._idle(FRIDAY), set())              # its pages reach Saturday
            self.assertEqual(city_journeys._idle(SATURDAY), set())
