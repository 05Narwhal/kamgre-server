"""KG3 T4: stations abroad keep their letters and their country, and none is left without a line."""
import json
import re
import unicodedata
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

from prestop_api import abroad, mapping, raillines, railtrack, station_names, stopservice, zamudil
from prestop_api.upstream import UpstreamError

from .shared_track import shared_track

# Every railway station abroad of the feed's trains on 27 Dec 2026, as the feed spells it: [name, id, lat, lon].
STATIONS = json.loads((Path(__file__).parent / 'fixtures' / 'foreign_stations.json').read_text(encoding='utf-8'))
FLAGS = {'AT', 'CH', 'DE', 'HR', 'HU', 'IT'}  # CountryFlag.tsx draws these (and RS, BA)
TODAY = date(2026, 12, 27)
HOME = {'gtfsId': 'IJPP:1122804', 'name': 'Ljubljana'}
SELZTHAL = {'gtfsId': 'IJPP:INTL-8100150', 'name': 'Selzthal Bahnhof'}


def bare(name: str) -> str:
    return re.sub(r'[^a-z0-9]', '', unicodedata.normalize('NFD', name.lower()).encode('ascii', 'ignore').decode())


def runs(days: int, *stops: dict) -> dict:
    return {'code': 'p', 'stops': list(stops), 'trips': [{'activeDates': [f'{TODAY + timedelta(days):%Y%m%d}']}]}


class ForeignStationTests(SimpleTestCase):
    def test_every_one_has_its_country_and_a_drawn_line(self):
        track = shared_track()
        wrong = []
        for name, stop_id, lat, lon in STATIONS:
            if abroad.country_of(name, stop_id) not in FLAGS:
                wrong.append(f'{name}: country {abroad.country_of(name, stop_id)}')
            if track.distance(*railtrack._xy([lon, lat]), radius=150) > 150:
                wrong.append(f'{name}: no track within 150 m')
        self.assertEqual(wrong, [])

    def test_names_get_their_letters_back_and_nothing_else_changes(self):
        for feed, spelled in station_names.NAMES.items():
            with self.subTest(feed):
                self.assertIn(bare(feed), (bare(spelled.replace('đ', 'd').replace('Đ', 'D')), bare(spelled.replace('đ', 'dj').replace('Đ', 'Dj'))))
        names = {station_names.spell({'name': name})['name'] for name, *_ in STATIONS}
        self.assertLessEqual({'Čakovec', 'Đurmanec', 'Mursko Središće', 'Šapjane', 'Žminj', 'Székesfehérvár'}, names)
        self.assertFalse({'Cakovec', 'Djurmanec', 'Sapjane'} & names)

    def test_the_timetable_answer_is_spelled_as_it_is_read(self):
        answer = json.loads('{"stops": [{"gtfsId": "IJPP:INTL-7800054", "name": "Cakovec"}], "headsign": "Cakovec", "note": "Cakovec"}',
                            object_hook=station_names.spell)
        self.assertEqual(answer, {'stops': [{'gtfsId': 'IJPP:INTL-7800054', 'name': 'Čakovec'}], 'headsign': 'Čakovec', 'note': 'Cakovec'})

    def test_d_with_a_stroke_is_still_found_when_typed_plainly(self):
        self.assertEqual(mapping.fold('Đurmanec'), 'durmanec')
        self.assertEqual(abroad.place('Đurmanec'), 'Đurmanec')


class LookAheadTests(SimpleTestCase):
    def served(self, *patterns) -> set:
        answer = {'routes': [{'patterns': list(patterns)}]}
        with mock.patch.object(stopservice, 'otp', return_value=mock.Mock(query=mock.Mock(return_value=answer))):
            return stopservice.served_abroad({SELZTHAL['gtfsId']: {'IJPP:r'}}, TODAY)

    def test_a_station_is_shown_with_a_train_within_sixty_days(self):
        for days, shown in ((0, True), (42, True), (60, True), (61, False), (-1, False)):
            with self.subTest(days):
                self.assertEqual(SELZTHAL['gtfsId'] in self.served(runs(days, HOME, SELZTHAL)), shown)

    def test_a_train_that_never_calls_in_slovenia_does_not_count(self):
        self.assertEqual(self.served(runs(1, SELZTHAL, {'gtfsId': 'IJPP:INTL-8100173', 'name': 'Graz Hbf'})), set())

    def test_an_unknown_line_is_no_answer_unless_its_feed_is_read_here(self):
        with mock.patch.object(stopservice, 'otp', return_value=mock.Mock(query=mock.Mock(return_value={'routes': [None]}))):
            with self.assertRaises(UpstreamError):
                stopservice.served_abroad({SELZTHAL['gtfsId']: {'IJPP:r'}}, TODAY)

    def test_a_foreign_train_or_a_line_seen_elsewhere_does_not_keep_a_station_abroad(self):
        away = SELZTHAL['gtfsId']
        snap = {'all': [{'id': away}, {'id': 'IJPP:home'}], 'abroad': {away: {'IJPP:r'}}, 'routes': {away: {'IJPP:r'}, 'IJPP:home': {'IJPP:r'}}}
        with mock.patch.object(stopservice.sources, 'patterns') as patterns, \
                mock.patch.object(stopservice, 'departures', side_effect=lambda ids, most: dict.fromkeys(ids, 1)), \
                mock.patch.object(stopservice, 'served_abroad', return_value=set()), \
                mock.patch.object(stopservice, 'live_routes', return_value={'IJPP:r'}), \
                mock.patch.object(stopservice.supplement, 'running_stops', return_value=set()), \
                mock.patch.object(raillines.scheduled, 'day_plan', return_value={}):
            patterns.get.return_value.value = {'by_stop': {away: [], 'IJPP:home': []}}
            served, why = stopservice.served_stops(snap)
        self.assertEqual((served, set(why)), ({'IJPP:home'}, {away}))

    def test_a_notice_keeps_its_number(self):
        self.assertEqual(zamudil.notice_number('https://x/y.pdf', 'Zabok - Đurmanec'), zamudil.notice_number('https://x/y.pdf', 'zabok urmanec'))

    def test_no_dates_is_no_answer_not_no_train(self):
        for patterns in ([], [{'stops': [HOME, SELZTHAL], 'trips': None}], [{'stops': [HOME, SELZTHAL], 'trips': [{'activeDates': None}]}]):
            with self.subTest(patterns), self.assertRaises(UpstreamError):
                self.served(*patterns)

    def test_an_empty_station_abroad_is_hidden_and_one_in_slovenia_stays(self):
        markers = [{'id': 'a', 'modes': ['rail'], 'country': 'AT'}, {'id': 'b', 'modes': ['rail']}]
        self.assertEqual(stopservice.empty_markers(markers, {'a', 'b'}, set()), {'a'})

    def test_its_line_is_drawn_as_far_ahead_only_when_it_goes_abroad(self):
        inside = [HOME, {'gtfsId': 'IJPP:1122865', 'name': 'Celje'}]
        shapes = {'p': {'distances': [0, 1]}}

        def drawn(pattern: dict) -> bool:
            with mock.patch.object(raillines.scheduled, 'service_day', return_value=TODAY):
                return bool(list(raillines._running([{'gtfsId': 'IJPP:r', 'mode': 'RAIL', 'patterns': [pattern]}], shapes)))

        self.assertTrue(drawn(runs(42, HOME, SELZTHAL)))
        self.assertTrue(drawn(runs(61, HOME, SELZTHAL)))  # a day wider than the stations'
        self.assertFalse(drawn(runs(62, HOME, SELZTHAL)))
        self.assertFalse(drawn(runs(42, *inside)))
