"""Builds the search index (searchindex.py): every address of Slovenia from the state address register of GURS
(CC BY 4.0) and the institutions of data/institutions.json (OpenStreetMap, ODbL), in one SQLite file.

The new file is written beside the old one, checked, and only then put in its place; a build that fails for any
reason leaves the old file as it was. `manage.py search_index` runs it."""
import csv
import hashlib
import io
import json
import math
import os
import re
import shutil
import sqlite3
import tempfile
import zipfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator, NamedTuple, Optional

import requests

from . import names, places
from .upstream import USER_AGENT

SCHEMA = 1  # of the file; a reader takes no other (searchindex.py)
INSTITUTIONS = Path(__file__).resolve().parent / 'data' / 'institutions.json'  # scripts/build-institutions.py
# The register through the JGP application's own service: "Naslovi" (display group 120), the whole country (281).
GURS = 'https://ipi.eprostor.gov.si/jgp-service-api/display-views/groups/120/composite-products/281'
GURS_FILTER = {'filterParam': 'DRZAVA', 'filterValue': '1'}
GURS_HOST = 'https://ipi.eprostor.gov.si'
MAX_DOWNLOAD = 500 * 1024 * 1024  # the zip is about 110 MB
MAX_CSV = 2 * 1024 * 1024 * 1024  # and its CSV about 510 MB
COLUMNS = ('OBCINA_NAZIV', 'NASELJE_NAZIV', 'NASELJE_NAZIV_DJ', 'ULICA_NAZIV', 'ULICA_NAZIV_DJ', 'POSTNI_OKOLIS_SIFRA',
           'POSTNI_OKOLIS_NAZIV', 'POSTNI_OKOLIS_NAZIV_DJ', 'HS_STEVILKA', 'HS_DODATEK', 'E', 'N', 'EID_NASELJE', 'EID_ULICA')
BOUNDS = (45.3, 47.0, 13.2, 16.8)  # south, north, west, east: swapped or shifted coordinates fall outside
KNOWN_METERS = 300


class Checks(NamedTuple):
    """What a new index must have before it may take the old one's place."""
    houses: int = 500_000
    streets: int = 14_000
    institutions: int = 4_000
    kept: float = 0.9  # of each count of the old index
    # (street or village, settlement, house number, latitude, longitude), as OpenStreetMap places them.
    known: tuple = (('Prešernova ulica', 'Celje', '5', 46.22844, 15.26522), ('Slovenska cesta', 'Ljubljana', '10', 46.04824, 14.50176),
                    ('Zgornje Jezersko', 'Zgornje Jezersko', '12', 46.39602, 14.47731))


class BuildError(Exception):
    pass


# ---------------------------------------------------------------- the register

_A, _F = 6_378_137.0, 1 / 298.257222101  # GRS80
_K0, _LON0, _FALSE_E, _FALSE_N = 0.9999, math.radians(15), 500_000.0, -5_000_000.0  # D96/TM, EPSG:3794
_E2 = _F * (2 - _F)
_EP2 = _E2 / (1 - _E2)
_E1 = (1 - math.sqrt(1 - _E2)) / (1 + math.sqrt(1 - _E2))


def to_wgs84(east: float, north: float) -> tuple[float, float]:
    """(latitude, longitude) of D96/TM coordinates (the inverse transverse Mercator series, good to millimetres)."""
    mu = (north - _FALSE_N) / _K0 / (_A * (1 - _E2 / 4 - 3 * _E2 ** 2 / 64 - 5 * _E2 ** 3 / 256))
    phi = (mu + (3 * _E1 / 2 - 27 * _E1 ** 3 / 32) * math.sin(2 * mu) + (21 * _E1 ** 2 / 16 - 55 * _E1 ** 4 / 32) * math.sin(4 * mu)
           + 151 * _E1 ** 3 / 96 * math.sin(6 * mu) + 1097 * _E1 ** 4 / 512 * math.sin(8 * mu))
    sin, cos, tan = math.sin(phi), math.cos(phi), math.tan(phi)
    c, t = _EP2 * cos ** 2, tan ** 2
    normal = _A / math.sqrt(1 - _E2 * sin ** 2)
    radius = _A * (1 - _E2) / (1 - _E2 * sin ** 2) ** 1.5
    d = (east - _FALSE_E) / (normal * _K0)
    latitude = phi - normal * tan / radius * (
        d ** 2 / 2 - (5 + 3 * t + 10 * c - 4 * c ** 2 - 9 * _EP2) * d ** 4 / 24
        + (61 + 90 * t + 298 * c + 45 * t ** 2 - 252 * _EP2 - 3 * c ** 2) * d ** 6 / 720)
    longitude = _LON0 + (d - (1 + 2 * t + c) * d ** 3 / 6 + (5 - 2 * c + 28 * t - 3 * c ** 2 + 8 * _EP2 + 24 * t ** 2) * d ** 5 / 120) / cos
    return math.degrees(latitude), math.degrees(longitude)


def download(folder: Path) -> tuple[Path, str]:
    """The register's zip in `folder`, and the date of its data."""
    session = requests.Session()
    session.headers['User-Agent'] = USER_AGENT  # the service refuses the names of bare tools
    listed = session.get(f'{GURS}/result', params=GURS_FILTER, timeout=(10, 120))
    listed.raise_for_status()
    name = str(((listed.json() or {}).get('file') or {}).get('name') or '')
    dated = re.search(r'(20\d{2})(\d{2})(\d{2})\.zip$', name)
    if not dated:
        raise BuildError(f'the register offers no dated zip: {name!r}')
    link = session.get(f'{GURS}/file', params=GURS_FILTER, timeout=(10, 120))
    link.raise_for_status()
    url = str((link.json() or {}).get('url') or '').replace(':443/', '/')
    if not url.startswith(f'{GURS_HOST}/'):
        raise BuildError('the register gave no download address of its own')
    target, size = folder / 'register.zip', 0
    with session.get(url, stream=True, timeout=(10, 120)) as response, open(target, 'wb') as out:
        response.raise_for_status()
        for chunk in response.iter_content(1 << 20):
            size += len(chunk)
            if size > MAX_DOWNLOAD:
                raise BuildError('the download is far larger than the register')
            out.write(chunk)
    return target, '-'.join(dated.groups())


def register_rows(path: Path) -> Iterator[dict]:
    """The rows of the register's zip (one per flat), read without unpacking it to disk."""
    with zipfile.ZipFile(path) as archive:
        listed = [i for i in archive.infolist() if i.filename.lower().endswith('.csv')]
        if len(listed) != 1 or listed[0].file_size > MAX_CSV:
            raise BuildError('the zip does not hold the one CSV of the register')
        with archive.open(listed[0]) as raw:
            reader = csv.DictReader(io.TextIOWrapper(raw, encoding='utf-8-sig', newline=''))
            if missing := [c for c in COLUMNS if c not in (reader.fieldnames or ())]:
                raise BuildError(f'the register lacks columns: {", ".join(missing)}')
            yield from reader


class Street:
    __slots__ = ('name', 'other', 'village', 'settlement', 'settlement_other', 'settlement_id', 'post_code', 'post', 'post_other',
                 'municipality', 'houses')

    def __init__(self, row: dict):
        self.village = not row['ULICA_NAZIV']  # without streets, addresses go by the village's name
        self.name = row['ULICA_NAZIV'] or row['NASELJE_NAZIV']
        self.other = row['NASELJE_NAZIV_DJ' if self.village else 'ULICA_NAZIV_DJ']
        self.settlement, self.settlement_other = row['NASELJE_NAZIV'], row['NASELJE_NAZIV_DJ']
        self.settlement_id = row['EID_NASELJE']
        self.post_code, self.post, self.post_other = row['POSTNI_OKOLIS_SIFRA'], row['POSTNI_OKOLIS_NAZIV'], row['POSTNI_OKOLIS_NAZIV_DJ']
        self.municipality = row['OBCINA_NAZIV']
        self.houses: dict[tuple[int, str], tuple[int, int]] = {}  # (number, letter) -> (latitude, longitude) in 1e-6 degrees


def streets_of(rows: Iterable[dict]) -> list[Street]:
    """The register's rows as streets (and villages without any) with their house numbers."""
    streets: dict[tuple, Street] = {}
    south, north, west, east = BOUNDS
    outside = total = 0
    for row in rows:
        key = (row['EID_ULICA'] or row['ULICA_NAZIV'], row['EID_NASELJE'], row['POSTNI_OKOLIS_SIFRA'])
        try:
            number = (int(row['HS_STEVILKA']), row['HS_DODATEK'].strip().lower())
            easting, northing = float(row['E']), float(row['N'])
        except ValueError:
            continue  # a row without a number or a position is no address to find
        street = streets.get(key)
        if street is None:
            street = streets[key] = Street(row)
        if number in street.houses:
            continue
        latitude, longitude = to_wgs84(easting, northing)
        total += 1
        if not (south <= latitude <= north and west <= longitude <= east):
            outside += 1
            continue
        street.houses[number] = (round(latitude * 1e6), round(longitude * 1e6))
    if outside > total * 0.001:
        raise BuildError(f'{outside} of {total} addresses lie outside Slovenia: the coordinates are not what we read them as')
    return [s for s in streets.values() if s.houses]


# ---------------------------------------------------------------- institutions

# Which comes first among institutions found alike: what people travel to before what hangs on its wall.
WEIGHTS = {'hospital': 9, 'university': 8, 'government': 7, 'library': 6, 'museum': 6, 'theatre': 6, 'culture': 6, 'mall': 6,
           'sport': 5, 'school': 5, 'doctor': 4, 'police': 4, 'kindergarten': 3, 'post': 3}
_ACRONYM = re.compile(r'[A-ZČŠŽ]{2,7}')
# Names a place goes by that OpenStreetMap does not give it, by its id there.
ALSO_CALLED = {'R15519473': ('BTC City',)}  # Ljubljana's shopping district, mapped as "BTC"
PUT_RIGHT = {'R1513771': 'Okrožno sodišče v Mariboru'}  # mapped as "sodiče"


def _category(key: str, value: str, name: str) -> str:
    if key == 'building':
        return 'hospital' if value == 'hospital' else 'university'
    if key == 'healthcare':
        return 'hospital' if value == 'hospital' else 'doctor'
    if key == 'office':
        return 'government' if value == 'government' else 'office'
    if value in ('conference_centre', 'exhibition_centre', 'community_centre'):
        return 'culture'
    return places.category_for(key, value, name) or 'place'


def short_form(name: str, short: str) -> str:
    """The short form an institution is commonly called by ("UKC", "FRI"), or ''."""
    first = short.split(' ')[0] if short else ''
    if _ACRONYM.fullmatch(first):
        return first
    if name.startswith('Univerzitetni klinični center'):
        return 'UKC'
    # "Fakulteta za računalništvo in informatiko" is FRI; a longer name with a comma or a town has its own.
    if match := re.fullmatch(r'Fakulteta za ([^,]+)', name):
        rest = [w for w in match[1].split() if w.lower() not in ('in', 'za', 'na', 'ter', 'o')]
        if 1 < len(rest) <= 4 and all(w[0].islower() for w in rest):
            return 'F' + ''.join(w[0].upper() for w in rest)
    return ''


class Institution(NamedTuple):
    osm: str
    latitude: float
    longitude: float
    category: str
    name: str
    short: str
    others: tuple[str, ...]
    street: str
    number: str
    post_code: str
    town: str


def institutions_of(path: Path = INSTITUTIONS) -> list[Institution]:
    """data/institutions.json, one row per institution: OpenStreetMap often has a building and its area both."""
    out: list[Institution] = []
    by_name: dict[str, list[int]] = {}
    for row in json.loads(path.read_text(encoding='utf-8'))['institutions']:
        osm, latitude, longitude, key, value, name, short, others, street, number, post_code, town = [*row, *([''] * (12 - len(row)))]
        name = PUT_RIGHT.get(osm, name)
        other = tuple(dict.fromkeys(n for n in (short, *others.split(';'), *ALSO_CALLED.get(osm, ())) if n))
        one = Institution(osm, latitude, longitude, _category(key, value, name), name, short_form(name, short), other,
                          street, number, post_code, town)
        same = next((i for i in by_name.get(names.fold(name), ())
                     if abs(out[i].latitude - latitude) < 0.003 and abs(out[i].longitude - longitude) < 0.004), None)
        if same is None:
            by_name.setdefault(names.fold(name), []).append(len(out))
            out.append(one)
            continue
        first, second = sorted((out[same], one), key=lambda i: not (i.street and i.number))  # the one with an address
        out[same] = first._replace(short=first.short or second.short, others=tuple(dict.fromkeys(first.others + second.others)))
    return out


def _nearest(cells: dict, latitude: float, longitude: float) -> Optional[Street]:
    """The street of the register's house nearest a point, within about 200 m."""
    y, x = int(latitude * 500), int(longitude * 350)  # cells of about 220 by 220 m
    best = None
    for cy in (y - 1, y, y + 1):
        for cx in (x - 1, x, x + 1):
            for lat, lon, street in cells.get((cy, cx), ()):
                d = math.hypot((lat - latitude * 1e6) * 0.1106, (lon - longitude * 1e6) * 0.077)
                if d <= 200 and (best is None or d < best[0]):
                    best = (d, street)
    return best and best[1]


# ---------------------------------------------------------------- the file

def folded(*texts: str) -> str:
    """Names as the index searches them: folded words, one name per line."""
    return '\n'.join(dict.fromkeys(' '.join(w for w, _ in names.words(t)) for t in texts if t))


def _write(path: Path, streets: list[Street], institutions: list[Institution], meta: dict) -> None:
    sizes: dict[str, int] = {}
    cells: dict[tuple[int, int], list] = {}
    for street in streets:
        sizes[street.settlement_id] = sizes.get(street.settlement_id, 0) + len(street.houses)
        for lat, lon in street.houses.values():
            cells.setdefault((lat // 2000, int(lon * 350 // 1_000_000)), []).append((lat, lon, street))
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE street(id INTEGER PRIMARY KEY, name TEXT, settlement TEXT, post_code TEXT, post TEXT, village INTEGER,
                                size INTEGER, lat INTEGER, lon INTEGER, named TEXT, place TEXT, region TEXT);
            CREATE TABLE house(street INTEGER, number INTEGER, letter TEXT, lat INTEGER, lon INTEGER,
                               PRIMARY KEY(street, number, letter)) WITHOUT ROWID;
            CREATE TABLE inst(id INTEGER PRIMARY KEY, osm TEXT, name TEXT, category TEXT, detail TEXT, town TEXT, lat REAL, lon REAL,
                              weight INTEGER, named TEXT, place TEXT);
            CREATE VIRTUAL TABLE street_words USING fts5(named, place, region, content='', prefix='1 2 3');
            CREATE VIRTUAL TABLE inst_words USING fts5(named, place, content='', prefix='1 2 3');
        """)
        for i, street in enumerate(sorted(streets, key=lambda s: (s.name, s.settlement, s.post_code)), 1):
            named = folded(street.name, street.other)
            place = folded(street.settlement, street.settlement_other, street.post, street.post_other, street.post_code)
            region = folded(street.municipality)
            houses = sorted(street.houses)
            middle = street.houses[houses[len(houses) // 2]]
            db.execute('INSERT INTO street VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                       (i, street.name, street.settlement, street.post_code, street.post, street.village, sizes[street.settlement_id],
                        *middle, named, place, region))
            db.execute('INSERT INTO street_words(rowid, named, place, region) VALUES (?,?,?,?)', (i, named, place, region))
            db.executemany('INSERT INTO house VALUES (?,?,?,?,?)', [(i, *number, *street.houses[number]) for number in houses])
        for i, one in enumerate(institutions, 1):
            near = _nearest(cells, one.latitude, one.longitude)
            post_code = one.post_code or (near.post_code if near else '')
            town = one.town.split(' / ')[0] or (near.post if near else '')
            # Never a house number guessed from the neighbours: without OpenStreetMap's address, the post and town alone.
            address = f'{one.street.split(" / ")[0]} {one.number}' if one.street and one.number else ''
            detail = ', '.join(p for p in (address, f'{post_code} {town}'.strip()) if p)
            shown = one.name if not one.short or names.fold(one.short) in names.fold(one.name) else f'{one.name} ({one.short})'
            named = folded(one.name, one.short, *one.others)
            place = folded(town, post_code, near.settlement if near else '', near.settlement_other if near else '')
            db.execute('INSERT INTO inst VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                       (i, one.osm, shown, one.category, detail, town, one.latitude, one.longitude, WEIGHTS.get(one.category, 2), named, place))
            db.execute('INSERT INTO inst_words(rowid, named, place) VALUES (?,?,?)', (i, named, place))
        counts = {'schema': SCHEMA, 'streets': len(streets), 'houses': sum(len(s.houses) for s in streets), 'institutions': len(institutions)}
        db.executemany('INSERT INTO meta VALUES (?,?)', [(k, str(v)) for k, v in {**meta, **counts}.items()])
        db.commit()


def read_meta(path: Path) -> Optional[dict]:
    """What an index file says of itself, or None when it is not there or not an index."""
    if not path.is_file():
        return None
    try:
        with closing(sqlite3.connect(f'{path.resolve().as_uri()}?mode=ro', uri=True)) as db:
            return dict(db.execute('SELECT key, value FROM meta'))
    except (sqlite3.Error, ValueError):
        return None


def _check(path: Path, old: Optional[dict], checks: Checks) -> None:
    with closing(sqlite3.connect(path)) as db:
        if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise BuildError('the new file fails its own check')
        meta = dict(db.execute('SELECT key, value FROM meta'))
        for key in ('houses', 'streets', 'institutions'):
            count, floor = int(meta[key]), getattr(checks, key)
            if old and str(old.get(key, '')).isdigit():
                floor = max(floor, int(int(old[key]) * checks.kept))
            if count < floor:
                raise BuildError(f'only {count} {key}, at least {floor} expected')
        for street, settlement, number, latitude, longitude in checks.known:
            found = db.execute('SELECT h.lat, h.lon FROM street s JOIN house h ON h.street = s.id '
                               "WHERE s.name = ? AND s.settlement = ? AND h.number = ? AND h.letter = ''",
                               (street, settlement, int(number))).fetchone()
            if not found or math.hypot((found[0] / 1e6 - latitude) * 110_574, (found[1] / 1e6 - longitude) * 77_000) > KNOWN_METERS:
                raise BuildError(f'{street} {number}, {settlement} is not where it should be: {found}')


def _institutions_hash(path: Path) -> str:
    return hashlib.sha1(path.read_bytes().replace(b'\r\n', b'\n')).hexdigest()


def stale(path: Path, max_days: int, institutions: Path = INSTITUTIONS) -> Optional[str]:
    """Why the index at `path` should be built again, or None."""
    meta = read_meta(path)
    if not meta:
        return 'there is no index'
    if meta.get('schema') != str(SCHEMA):
        return 'the index is of an older form'
    if meta.get('institutionsHash') != _institutions_hash(institutions):
        return 'the institutions have changed'
    if meta.get('fold') != str(names.FOLD):
        return 'its names are folded another way'
    try:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(meta['built'])
    except (KeyError, ValueError, TypeError):
        return 'the index does not say when it was built'
    return f'the index is {age.days} days old' if age.days >= max_days else None


def build(target: Path, register: Optional[Path] = None, date: str = '', checks: Checks = Checks(),
          institutions: Path = INSTITUTIONS) -> dict:
    """Builds the index from `register` (a zip as GURS gives it, of `date`; downloaded when not given) and puts it at
    `target`. Returns what the new file says of itself. Raises on any failure, with `target` untouched."""
    target.parent.mkdir(parents=True, exist_ok=True)
    for left in target.parent.glob('.build-*'):  # of a run that was killed
        shutil.rmtree(left, ignore_errors=True)
    work = Path(tempfile.mkdtemp(prefix='.build-', dir=target.parent))  # beside the target, so the rename is one step
    try:
        if register is None:
            register, date = download(work)
        new = work / 'search.sqlite'
        meta = {'date': date, 'built': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                'institutionsHash': _institutions_hash(institutions), 'fold': names.FOLD}
        _write(new, streets_of(register_rows(register)), institutions_of(institutions), meta)
        _check(new, read_meta(target), checks)
        with open(new, 'rb+') as written:
            os.fsync(written.fileno())
        os.replace(new, target)
        if os.name == 'posix':
            folder = os.open(target.parent, os.O_RDONLY)
            try:
                os.fsync(folder)
            finally:
                os.close(folder)
        return read_meta(target)
    finally:
        shutil.rmtree(work, ignore_errors=True)
