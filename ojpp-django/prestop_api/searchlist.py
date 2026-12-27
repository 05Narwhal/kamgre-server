"""The measuring list of place search: queries and the place each must find (tests/search/queries.json), run over
recorded geocoder answers and a recorded stop list (tests/search/recorded.json.gz), so a run is the same every time.
`manage.py search_queries` shows where each query stands and records what is missing.

An entry: {"q", "group", "want": {"name", "detail"?, "kind"?, "category"?}, "top"? (3), "near"? [lat, lon],
"todo"? (the unit that will make it pass)}. `name` and `detail` are regular expressions over the folded text
(lower case, no diacritics).

The recorded answers are data of OpenStreetMap (© its contributors, ODbL) through Photon and Pelias, with
OpenAddresses through Pelias; the stop list is the one the app serves (see /legal)."""
import gzip
import json
import re
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.test import RequestFactory

from . import places, sources, stopservice, views
from .mapping import fold
from .upstream import UpstreamError

FOLDER = Path(__file__).parent / 'tests' / 'search'
QUERIES = FOLDER / 'queries.json'
RECORDED = FOLDER / 'recorded.json.gz'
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
def replayed(recorded: dict, missing: set, record=None):
    """Search answering from `recorded`. A question it lacks goes into `missing` and fails like a service that is
    down, or with `record` (the real get_json) is asked and kept. One the service did not answer when it was
    recorded is kept as None: it fails the same way, and recording asks it again."""
    answers, stops = recorded['answers'], recorded['stops']

    def get_json(url, params, **kwargs):
        key = _asked(url, params)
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
    with mock.patch.object(places, 'get_json', get_json), mock.patch.object(stopservice, 'markers', return_value=stops['markers']), \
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
