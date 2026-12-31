"""A train's type while no list of its day names it (spec 2026-12-04 §T2): the usual one, learned from the day lists
we saw (zamudil.si and our reader, `zamudil.classes`).

The file (PRESTOP_SZ_TRAIN_SETS_FILE; '' turns usual types off) holds `history` {day: {source: {class name: [train
numbers]}}}, `ends` {day: {line: [numbers]}} (where each number ran that day: one that a new timetable moves to another
line no longer counts its old days) and `usual` {number: [class name, source, 'number' | 'line' | 'last']}, rebuilt by
`manage.py sz_train_sets` (every night on the server, server/nightly.sh). Until that has written the configured file,
the copy checked in with the app is read.

A number's usual type is its own when one kind has SHARE of at least DAYS listed days; else its line's (category and
end stations, either direction) over at least LINE_DAYS train-days; else the last one it was listed with. (A number's
type one list earlier was right for 83 % of 534 trains, 27 Oct -> 3 Dec.)

For an international train whose own days settle nothing, the research's table (RESEARCH) comes before a line's or a
lone day's guess, after the last list that named it. Trains of other railways that no source names a type for
(NO_GUESS) take no guess at all. A list's "coaches of various make-ups" is shown as what it is (`coaches`).
"""
import json
import logging
import os
import time
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

from django.conf import settings

from . import zamudil

logger = logging.getLogger(__name__)
CHECKED_IN = Path(__file__).resolve().parent / 'data' / 'sz_train_sets.json'
DAYS, LINE_DAYS, SHARE = 2, 4, 0.6
# Trains no SŽ or zamudil.si list names, by hand (spec §T2, Julian 2026-12-04): HŽPP R 7352/7353 Čakovec–Lendava run with
# HŽ series 7122 (ex-SJ Y1): railpictures.net/photo/627274 (17 Aug 2017: 7122 025 worked the 7353 from Lendava) and a
# 1997 photo of 7122 007 at Lendava; no 2024-2026 source names the unit, so it is shown as usual, never as planned.
# MÁV R 9550/9557/9561/9568 Hodoš–Zalaegerszeg (Julian 2026-12-05): MÁV-START's class 117 Bzmot railcar, single or two coupled
# (a few trains GYSEV's 415 on weekdays). vonatosszeallitas.iwk.hu/25--zalaegerszeg-----hodos (compositions 2023-2024, updated
# 2022-09-12; 9550, 9557 and 9561 named, 9568 is the same line) and a Commons photo of 117 279 at Zalaegerszeg (2023). The
# list is old and no 2026 source names the unit, so it is shown as usual, never as planned.
# HŽPP R 7350/7351 Varaždin–Lendava: presumed the same unit as 7352/7353 on the same line (research 2026-12-30).
HAND = {**{n: ('HŽ 7122', 'HŽPP, usual unit') for n in ('7350', '7351', '7352', '7353')},
        **{n: ('MÁV 117 Bzmot', 'MÁV, usual unit') for n in ('9550', '9557', '9561', '9568')}}


def _numbers(spec: str) -> list[str]:
    """'18 310-319' -> ['18', '310', ..., '319']."""
    ends = (part.split('-') for part in spec.split())
    return [str(n) for e in ends for n in range(int(e[0]), int(e[-1]) + 1)]


# The usual set of the international trains, as zamudil.si's lists named them in production on 30 Dec 2026 and 5 Jan
# 2027 boards (docs/research/2026-12-30-train-sets.md; sleeper cars of EN 414/415: seat61.com). Nothing from vagonweb.
MIXED = 'Vlak v različnih sestavah vagonov'  # the lists' name for a locomotive and coaches
RESEARCH = {n: name for name, spec in (
    ('SŽ 510 Stadler FLIRT', '18-19 38-39 310-319 430-432 435 480-483 572-577 670 672 674 677-679 770-771 774-775 778-779 872-873 877 4098-4099'),
    ('SŽ 312 Siemens Desiro (tročleni)', '1824-1825 1896-1897 4434 4436-4443 4447-4449'),
    ('SŽ 610 Stadler FLIRT', '4445-4446 4459-4465 7808-7809 7812-7813'),
    ('SŽ 813 “Fiat”', '7802-7803 7806-7807'),
    (MIXED, '70-71 78-79 114-115 210-211 246-247 350-351 414-415 40237 40465'),
) for n in _numbers(spec)}
SLEEPERS = frozenset(('414', '415', '40237', '40465'))  # coaches with sleeper and couchette cars
# Day trains: the lists state one set of features for every train of coaches, so their 'sleeping' is not theirs.
DAY_COACHES = frozenset(_numbers('70-71 78-79 114-115 210-211 246-247 350-351'))
COACHES = {'seats': 'Lokomotiva in vagoni', 'sleepers': 'Spalni in sedežni vagoni'}  # shown names
# No source names a type: EN 40414, HŽPP Zabok–Rogatec, Trenitalia's trains to Nova Gorica. Only a day's list may.
NO_GUESS = frozenset(_numbers('40414 7280 7285-7286 7291 7974-7975 7982-7983 7985'))
# ...and the summer and seasonal trains no list of this timetable year has named yet: what the check calls a known gap.
NOT_KNOWN = NO_GUESS | frozenset(_numbers('1246-1247 1272-1273 1280-1281 1415-1417 1470-1475'))
KEEP_DAYS = 60          # of history, counted back from its newest day: with no new list the last ones stay
STAMP_CHECK = 60        # s between looks whether the file changed
_memo: dict = {'looked': float('-inf'), 'stamp': None, 'usual': {}}


def target() -> Optional[Path]:
    """Where the nightly run writes; None while usual types are off."""
    path = getattr(settings, 'PRESTOP_SZ_TRAIN_SETS_FILE', '')
    return Path(path) if path else None


def load(path: Path) -> dict:
    try:
        found = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as e:
        if path.exists():
            logger.warning('train sets file %s unreadable: %r', path, e)
        return {}
    return found if isinstance(found, dict) else {}


def _table(now: Optional[float] = None) -> dict:
    path = target()
    if path is None:
        return {}
    if not path.exists():
        path = CHECKED_IN
    now = time.monotonic() if now is None else now
    if now - _memo['looked'] >= STAMP_CHECK or (_memo['stamp'] or ('',))[0] != str(path):
        _memo['looked'] = now
        try:
            info = os.stat(path)
            stamp = (str(path), info.st_mtime_ns, info.st_size)
        except OSError:
            stamp = None
        if stamp != _memo['stamp']:
            _memo.update(stamp=stamp, usual=(load(path).get('usual') or {}) if stamp else {})
    return _memo['usual']


def count() -> int:
    return len(_table())


def class_of(number: Optional[str], day: date) -> Optional[dict]:
    """The trainClass of train `number` on service day `day`: the one planned in that day's list (`planned`), else the
    usual one (`usual`, not planned), else, before a night has learned it, an earlier day's. A locomotive with coaches
    also says which `coaches` it pulls."""
    if not number:
        return None
    key = str(number).lstrip('0')
    found = _class_of(key, number, day)
    if not found or zamudil.fold(MIXED) not in zamudil.fold(found['name']):
        return found
    coaches = 'sleepers' if key in SLEEPERS else 'seats'
    features = [f for f in found['features'] if f != 'sleeping' or key not in DAY_COACHES]
    if coaches == 'sleepers' and 'sleeping' not in features:
        features = [*features, 'sleeping']
    return {**found, 'name': COACHES[coaches], 'coaches': coaches, 'features': features}


def _class_of(key: str, number: str, day: date) -> Optional[dict]:
    listed = zamudil.classes(day).get(key)
    if listed:
        return {**listed, 'features': list(listed['features'])}
    carried = zamudil.class_of(number, day)  # an earlier day's list, kept up to PAST_LISTS days
    entry = None if key in NO_GUESS else _table().get(key)
    researched = RESEARCH.get(key) if target() else None
    if entry and researched and entry[2:] != ['number']:
        entry = None  # a line's or a lone day's guess gives way
    if key in HAND:  # no list ever names these; not part of the learned table, so a night's rebuild keeps them
        made = {**zamudil.train_class({'name': HAND[key][0]}), 'source': HAND[key][1]}
    elif entry:
        made = {**zamudil.train_class({'name': entry[0]}), 'source': entry[1]}
        if carried and carried['series'] == made['series']:
            made['features'] = list(carried['features'])  # the table keeps names only
    elif carried or not researched:
        made = carried
    else:
        made = zamudil.train_class({'name': researched})
    return {**made, 'planned': False, 'usual': True} if made else None


# ---------------------------------------------------------------- learning


def line_key(run: dict) -> str:
    """A timetable run's line (train_stays.timetable): its category and end stations, either direction."""
    from . import sz
    ends = sorted(sz.station_key(run['stops'][i]['name']) for i in (0, -1))
    return '|'.join([sz.train_parts(run['name'])[0] or '', *ends])


def unpack(day: dict) -> dict[str, tuple[str, str]]:
    """{source: {name: [numbers]}} -> {number: (name, source)}."""
    return {str(int(n)): (name, source) for source, names in day.items() for name, numbers in names.items() for n in numbers}


def pack(trains: dict[str, tuple[str, str]]) -> dict:
    out: dict = {}
    for number, (name, source) in sorted(trains.items(), key=lambda t: int(t[0])):
        out.setdefault(source, {}).setdefault(name, []).append(int(number))
    return out


def recent(history: dict) -> dict:
    if not history:
        return {}
    first = (date.fromisoformat(max(history)) - timedelta(days=KEEP_DAYS)).isoformat()
    return {day: found for day, found in history.items() if day >= first}


def _kind(name: str) -> tuple:
    made = zamudil.train_class({'name': name})
    return (made['series'], made.get('cars')) if made['series'] != 'unknown' else ('unknown', name)


def _common(rows: list[tuple], least: int) -> Optional[tuple]:
    """The newest of rows (day, name, source, line) of the kind that has SHARE of at least `least` of them."""
    if len(rows) < least:
        return None
    kinds = [_kind(r[1]) for r in rows]
    best, n = Counter(kinds).most_common(1)[0]
    if n < SHARE * len(rows):
        return None
    return max((r for r, k in zip(rows, kinds) if k == best), key=lambda r: r[0])


def learn(history: dict, ends: dict, week: dict[str, set]) -> dict[str, list]:
    """{number: [name, source, basis]} for every number listed or running; `week`: number -> its lines in the coming
    week's timetable. A day on which a number ran another line than any of those does not count for it."""
    own: dict[str, list] = defaultdict(list)
    lines: dict[str, list] = defaultdict(list)
    for day in sorted(history):
        ran = {str(n): line for line, numbers in (ends.get(day) or {}).items() for n in numbers}
        for number, (name, source) in unpack(history[day]).items():
            line = ran.get(number)
            row = (day, name, source, line)
            if line:
                lines[line].append(row)
            if line is None or number not in week or line in week[number]:
                own[number].append(row)
    out: dict[str, list] = {}
    for number in set(own) | set(week):
        rows = own.get(number) or []
        found, basis = _common(rows, DAYS), 'number'
        if not found:
            found, basis = _common([r for line in week.get(number, ()) for r in lines.get(line, ())], LINE_DAYS), 'line'
        if not found and rows:
            found, basis = rows[-1], 'last'
        if found:
            out[number] = [found[1], found[2], basis]
    return out
