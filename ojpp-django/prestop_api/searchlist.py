"""The measuring list of place search: queries and the place each must find (tests/search/queries.json), run over
recorded geocoder answers and a recorded stop list (tests/search/recorded.json.gz), so a run is the same every time.
`manage.py search_queries` shows where each query stands and records what is missing.

An entry: {"q", "group", "want": {"name", "detail"?, "kind"?, "category"?}, "top"? (3), "near"? [lat, lon],
"todo"? (the unit that will make it pass)}. `name` and `detail` are regular expressions over the folded text
(lower case, no diacritics).

The search index is tried as well, built from register_sample.zip: the rows of GURS's address register (CC BY 4.0,
the date is in the CSV's name) of every street and village the list's address and institution queries name, so that
their namesakes across the country compete as they do in the whole register.

The recorded answers are data of OpenStreetMap (© its contributors, ODbL) through Photon and Pelias, with
OpenAddresses through Pelias; the stop list is the one the app serves (see /legal)."""
import csv
import gzip
import io
import json
import re
import zipfile
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.test import RequestFactory, override_settings

from . import names, places, searchbuild, searchindex, sources, stopservice, views
from .mapping import fold
from .upstream import UpstreamError

FOLDER = Path(__file__).parent / 'tests' / 'search'
QUERIES = FOLDER / 'queries.json'
RECORDED = FOLDER / 'recorded.json.gz'
SAMPLE = FOLDER / 'register_sample.zip'
NEEDS_INDEX = ('address', 'institution')  # the groups the index answers on its own
LIMIT = 20  # as many as the planner asks for
# What the parsers read of an answer; the rest is not kept.
KEPT = ('osm_id', 'osm_type', 'osm_key', 'osm_value', 'name', 'street', 'housenumber', 'city', 'town', 'village', 'county',
        'countrycode', 'layer', 'label', 'locality', 'localadmin', 'region', 'gid', 'id')


def queries() -> list[dict]:
    return json.loads(QUERIES.read_text(encoding='utf-8'))


def load() -> dict:
    if not RECORDED.exists():
        return {'answers': {}, 'stops': None}
    return json.loads(gzip.decompress(RECORDED.read_bytes()))


def save(recorded: dict) -> None:
    text = json.dumps(recorded, ensure_ascii=False, separators=(',', ':'), sort_keys=True)
    RECORDED.write_bytes(gzip.compress(text.encode(), 9, mtime=0))


def sample(register: Path, date: str) -> int:
    """Writes SAMPLE from the whole register: the rows of every street or village that a word of an address or
    institution query begins (words that many streets share, and ones too short to choose by, aside)."""
    asked = set()
    for entry in queries():
        if entry['group'] in NEEDS_INDEX:
            asked |= {w for a in searchindex.parse(places.tidy(entry['q'])) for w in a.words
                      if len(w) >= 4 and not w[0].isdigit() and w not in searchindex._STREET_WORDS}
    text, chosen, count = io.StringIO(), {}, 0
    out = csv.DictWriter(text, searchbuild.COLUMNS, extrasaction='ignore', lineterminator='\n')
    out.writeheader()
    seen = set()
    for row in searchbuild.register_rows(register):
        name = row['ULICA_NAZIV'] or row['NASELJE_NAZIV']
        if name not in chosen:
            own = [w for w, _ in names.words(name)]
            chosen[name] = any(w.startswith(a) for w in own for a in asked)
        house = (row['EID_ULICA'] or row['ULICA_NAZIV'], row['EID_NASELJE'], row['POSTNI_OKOLIS_SIFRA'], row['HS_STEVILKA'], row['HS_DODATEK'])
        if chosen[name] and house not in seen:  # the register has a row per flat
            seen.add(house)
            row = {**row, 'E': str(round(float(row['E']))), 'N': str(round(float(row['N'])))}
            out.writerow(row)
            count += 1
    with zipfile.ZipFile(SAMPLE, 'w') as archive:  # the same bytes from the same register
        info = zipfile.ZipInfo(f'register_sample_{date.replace("-", "")}.csv', (2026, 1, 1, 0, 0, 0))
        info.compress_type = zipfile.ZIP_DEFLATED
        archive.writestr(info, text.getvalue().encode(), compresslevel=9)
    return count


def sample_index(target: Path) -> None:
    """The index the tests use: the sample with all the institutions."""
    searchbuild.build(target, SAMPLE, '2026-12-26', checks=searchbuild.Checks(houses=1000, streets=100))


def snapshot() -> dict:
    """The stop list as search_stations reads it, from the running sources."""
    markers = stopservice.markers()
    value = sources.stops.get().value
    return {'markers': [{k: s[k] for k in ('id', 'name', 'modes', 'latitude', 'longitude')} for s in markers],
            'siteOf': value.get('siteOf') or {}, 'siteNames': value.get('siteNames') or {},
            'abroad': sorted(value.get('abroad') or {})}


def _asked(url: str, params: dict) -> str:
    service = 'photon' if url == settings.PRESTOP_PHOTON_URL else 'pelias'
    text = params.get('q') or params.get('text')
    near = f'{params["lat"]},{params["lon"]}' if service == 'photon' and 'lat' in params else ''
    return f'{service}|{text}|{near}'


@contextmanager
def replayed(recorded: dict, missing: set, record=None, index: str = '', offline: bool = False):
    """Search answering from `recorded`, with the index file `index` (none: as without one) and, `offline`, with both
    geocoders switched off. A question it lacks goes into `missing` and fails like a service that is
    down, or with `record` (the real get_json) is asked and kept. One the service did not answer when it was
    recorded is kept as None: it fails the same way, and recording asks it again."""
    answers, stops = recorded['answers'], recorded['stops']

    def get_json(url, params, **kwargs):
        key = _asked(url, params)
        if offline:
            raise UpstreamError('the geocoders are switched off')
        if answers.get(key) is None:
            if not record:
                if key not in answers:
                    missing.add(key)
                raise UpstreamError(f'no recorded answer: {key}')
            answers[key] = None
            data = record(url, params, **kwargs)
            answers[key] =[{'geometry': {'coordinates': f['geometry']['coordinates'][:2]},
                             'properties': {k: v for k, v in (f.get('properties') or {}).items() if k in KEPT}}
                            for f in data.get('features') or [] if f.get('geometry')]
        return {'features': answers[key]}

    value = mock.Mock(value={'siteOf': stops['siteOf'], 'siteNames': stops['siteNames'], 'abroad': dict.fromkeys(stops['abroad'])})
    with override_settings(PRESTOP_SEARCH_INDEX=index), mock.patch.object(places, 'get_json', get_json), mock.patch.object(stopservice, 'markers', return_value=stops['markers']), \
            mock.patch.object(sources.stops, 'get', return_value=value), mock.patch.object(places, 'SOFT_WAIT', places.HARD_WAIT), \
            mock.patch.object(places, '_cached', return_value={}), mock.patch.object(places, '_keep'):
        yield


def answer(entry: dict) -> list[dict]:
    """What the app would be given for this query (within `replayed`)."""
    params = {'q': entry['q'], 'limit': LIMIT}
    if entry.get('near'):
        params['near'] = ','.join(str(v) for v in entry['near'])
    return json.loads(views.places(RequestFactory().get('/api/v1/places', params)).content)['data']


def wanted(place: dict, want: dict) -> bool:
    return all(re.search(want[k], fold(place.get(k) or '')) for k in ('name', 'detail') if k in want) \
        and all(place.get(k) == want[k] for k in ('kind', 'category') if k in want)


def rank(entry: dict, found: list[dict]) -> int:
    """The wanted place's position from 1, or 0 when it is not among the results."""
    return next((i for i, p in enumerate(found, 1) if wanted(p, entry['want'])), 0)


def passes(entry: dict, found: list[dict]) -> bool:
    return 0 < rank(entry, found) <= entry.get('top', 3)
