"""A train's usual type (prestop_api/usual_sets.py, spec 2026-12-04 §T2)."""
import json
import tempfile
from datetime import date
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase, override_settings

from prestop_api import usual_sets, zamudil

DAY = date(2026, 12, 4)
FLIRT = 'SŽ 312 Siemens Desiro (tročleni)'
KISS = 'SŽ 510 Stadler KISS'
LINE_A, LINE_B = 'LPV|ljubljana|pivka', 'LPV|maribor|pragersko'


def listed(name: str, source: str = 'zamudil.si') -> dict:
    return {'series': '312', 'name': name, 'features': ['bikes'], 'planned': True, 'source': source}


def day(**names: list) -> dict:
    return {'zamudil.si': {name.replace('_', ' '): numbers for name, numbers in names.items()}}


class ClassOf(SimpleTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.file = Path(self.dir.name) / 'sets.json'
        self.file.write_text(json.dumps({'usual': {'2616': [FLIRT, 'zamudil.si', 'line']}}), encoding='utf-8')
        self.settings_ = override_settings(PRESTOP_SZ_TRAIN_SETS_FILE=str(self.file))
        self.settings_.enable()
        usual_sets._memo.update(looked=float('-inf'), stamp=None, usual={})

    def tearDown(self):
        self.settings_.disable()
        self.dir.cleanup()

    def test_the_list_of_the_day_wins_and_is_planned(self):
        with mock.patch.object(zamudil, 'classes', return_value={'2616': listed(KISS)}):
            got = usual_sets.class_of('2616', DAY)
        self.assertEqual((got['name'], got['planned']), (KISS, True))
        self.assertNotIn('usual', got)

    def test_without_the_list_the_usual_type_is_marked_usual(self):
        with mock.patch.object(zamudil, 'classes', return_value={}):
            got = usual_sets.class_of('2616', DAY)
        self.assertEqual((got['series'], got['cars'], got['planned'], got['usual']), ('312', 3, False, True))

    def test_the_usual_type_keeps_the_features_of_a_carried_copy_of_the_same_series(self):
        with mock.patch.object(zamudil, 'classes', return_value={}), mock.patch.object(zamudil, 'class_of', return_value=listed(FLIRT)):
            self.assertEqual(usual_sets.class_of('2616', DAY)['features'], ['bikes'])
        with mock.patch.object(zamudil, 'classes', return_value={}), mock.patch.object(zamudil, 'class_of', return_value={**listed(KISS), 'series': '510'}):
            self.assertEqual(usual_sets.class_of('2616', DAY)['features'], [])

    def test_hand_entries_beat_the_table_and_name_the_7122_for_the_lendava_trains(self):
        with mock.patch.object(zamudil, 'classes', return_value={}), mock.patch.object(zamudil, 'class_of', return_value=None):
            got = usual_sets.class_of('7352', DAY)
        self.assertEqual((got['series'], got['usual'], got['planned']), ('7122', True, False))

    def test_hand_entries_name_the_117_bzmot_for_the_hodos_zalaegerszeg_trains(self):
        for number in ('9550', '9557', '9561', '9568'):
            with mock.patch.object(zamudil, 'classes', return_value={}), mock.patch.object(zamudil, 'class_of', return_value=None):
                got = usual_sets.class_of(number, DAY)
            self.assertEqual((got['series'], got['usual'], got['planned'], got['source']), ('mav-117', True, False, 'MÁV, usual unit'))

    def test_a_number_nobody_learned_falls_back_to_the_last_copy_then_nothing(self):
        with mock.patch.object(zamudil, 'classes', return_value={}), mock.patch.object(zamudil, 'class_of', return_value=listed(KISS)):
            self.assertTrue(usual_sets.class_of('9999', DAY)['usual'])
        with mock.patch.object(zamudil, 'classes', return_value={}), mock.patch.object(zamudil, 'class_of', return_value=None):
            self.assertIsNone(usual_sets.class_of('9999', DAY))

    def test_off_with_no_file_setting(self):
        with override_settings(PRESTOP_SZ_TRAIN_SETS_FILE=''), mock.patch.object(zamudil, 'classes', return_value={}), mock.patch.object(zamudil, 'class_of', return_value=None):
            self.assertIsNone(usual_sets.class_of('2616', DAY))


class Learn(SimpleTestCase):
    def test_a_number_listed_on_two_days_with_one_type_is_usual_by_number(self):
        history = {'2026-11-01': day(**{FLIRT.replace(' ', '_'): [2616]}), '2026-11-02': day(**{FLIRT.replace(' ', '_'): [2616]})}
        out = usual_sets.learn(history, {}, {'2616': {LINE_A}})
        self.assertEqual(out['2616'][2:], ['number'])

    def test_a_number_listed_once_takes_its_lines_type_and_a_lone_one_its_last(self):
        names = FLIRT.replace(' ', '_')
        history = {'2026-11-01': day(**{names: [2616, 2618, 2620, 2622, 2700]})}
        ends = {'2026-11-01': {LINE_A: [2616, 2618, 2620, 2622], LINE_B: [2700]}}
        out = usual_sets.learn(history, ends, {'2616': {LINE_A}, '2624': {LINE_A}, '2700': {LINE_B}})
        self.assertEqual(out['2616'][2], 'line')  # one day of its own is below DAYS, its line has four train-days
        self.assertEqual(out['2624'][2], 'line')  # never listed itself
        self.assertEqual(out['2700'][2], 'last')  # its line has one train-day

    def test_a_day_on_another_line_does_not_count_for_a_number_the_new_timetable_moved(self):
        names = FLIRT.replace(' ', '_')
        history = {'2026-11-01': day(**{names: [2616]}), '2026-11-02': day(**{names: [2616]})}
        ends = {d: {LINE_B: [2616]} for d in history}
        out = usual_sets.learn(history, ends, {'2616': {LINE_A}})
        self.assertNotEqual(out.get('2616', [0, 0, ''])[2], 'number')
