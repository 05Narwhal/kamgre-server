"""Address and place search: our own index of addresses and institutions (searchindex.py), Photon (OpenStreetMap,
with categories) and Pelias (OpenAddresses house numbers, localities) queried together and merged. The geocoders are
what answers for shops and other places the index lacks, for abroad, and for all of it while there is no index.

Every result carries a short `name`, a `detail` line (street and town) and a
`category` from a small fixed vocabulary that the app maps to icons. Transit stops
are left out: stations come from Prestop's own stop search, which knows their lines.
"""
import hashlib
import logging
import math
import re
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from typing import Optional

from django.conf import settings
from django.core.cache import cache

from . import names, searchindex
from .mapping import fold
from .upstream import UpstreamError, get_json

logger = logging.getLogger(__name__)
# Lookups outlive the request that started them (see search), so there is room for a few typists at once.
_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix='geocode')

GEOCODE_TTL = 3600  # s one geocoder's answer to one query is reused (Redis: shared by the workers)
FAILED_TTL = 60  # s a failed lookup counts as an empty answer, so a partial result does not stay partial
SOFT_WAIT = 0.3  # s a search waits for the slower geocoder once the other answered; the rest arrives on a refetch
HARD_WAIT = 8  # s at most for any answer at all
_inflight: dict[str, Future] = {}
_inflight_lock = threading.Lock()

# OpenStreetMap key=value (or key=*) -> category. First match wins.
OSM_CATEGORIES = [
    ('shop', 'supermarket', 'supermarket'), ('shop', 'convenience', 'supermarket'), ('shop', 'mall', 'mall'),
    ('shop', 'department_store', 'mall'), ('shop', 'bakery', 'bakery'), ('shop', 'car', 'car'), ('shop', 'car_repair', 'car'),
    ('shop', 'bicycle', 'bike'), ('shop', '*', 'shop'),
    ('amenity', 'restaurant', 'food'), ('amenity', 'fast_food', 'food'), ('amenity', 'food_court', 'food'),
    ('amenity', 'cafe', 'cafe'), ('amenity', 'ice_cream', 'cafe'), ('amenity', 'bar', 'bar'), ('amenity', 'pub', 'bar'),
    ('amenity', 'nightclub', 'bar'), ('amenity', 'fuel', 'fuel'), ('amenity', 'charging_station', 'charging'),
    ('amenity', 'parking', 'parking'), ('amenity', 'parking_entrance', 'parking'), ('amenity', 'bicycle_parking', 'bike'),
    ('amenity', 'bicycle_rental', 'bike'), ('amenity', 'car_sharing', 'car'), ('amenity', 'car_rental', 'car'),
    ('amenity', 'hospital', 'hospital'), ('amenity', 'clinic', 'doctor'), ('amenity', 'doctors', 'doctor'),
    ('amenity', 'dentist', 'doctor'), ('amenity', 'pharmacy', 'pharmacy'), ('amenity', 'school', 'school'),
    ('amenity', 'kindergarten', 'kindergarten'), ('amenity', 'university', 'university'), ('amenity', 'college', 'university'),
    ('amenity', 'library', 'library'), ('amenity', 'bank', 'bank'), ('amenity', 'atm', 'bank'),
    ('amenity', 'post_office', 'post'), ('amenity', 'parcel_locker', 'post'), ('amenity', 'place_of_worship', 'worship'),
    ('amenity', 'cinema', 'cinema'), ('amenity', 'theatre', 'theatre'), ('amenity', 'arts_centre', 'culture'),
    ('amenity', 'townhall', 'government'), ('amenity', 'courthouse', 'government'), ('amenity', 'police', 'police'),
    ('amenity', 'fire_station', 'police'), ('amenity', 'toilets', 'toilet'), ('amenity', '*', 'place'),
    ('tourism', 'hotel', 'hotel'), ('tourism', 'hostel', 'hotel'), ('tourism', 'guest_house', 'hotel'),
    ('tourism', 'apartment', 'hotel'), ('tourism', 'camp_site', 'camping'), ('tourism', 'museum', 'museum'),
    ('tourism', 'gallery', 'museum'), ('tourism', 'zoo', 'attraction'), ('tourism', 'theme_park', 'attraction'),
    ('tourism', 'viewpoint', 'mountain'), ('tourism', '*', 'attraction'),
    ('leisure', 'park', 'park'), ('leisure', 'garden', 'park'), ('leisure', 'playground', 'park'),
    ('leisure', 'swimming_pool', 'swimming'), ('leisure', 'water_park', 'swimming'), ('leisure', 'sports_centre', 'sport'),
    ('leisure', 'stadium', 'sport'), ('leisure', 'pitch', 'sport'), ('leisure', 'fitness_centre', 'sport'), ('leisure', '*', 'park'),
    ('historic', 'castle', 'castle'), ('historic', '*', 'attraction'),
    ('aeroway', '*', 'airport'), ('natural', 'peak', 'mountain'), ('natural', 'water', 'lake'), ('water', '*', 'lake'),
    ('natural', '*', 'nature'), ('landuse', 'retail', 'mall'), ('landuse', 'forest', 'nature'),
    ('office', 'government', 'government'), ('office', '*', 'office'), ('building', '*', 'address'),
    ('place', 'city', 'town'), ('place', 'town', 'town'), ('place', 'village', 'town'), ('place', 'hamlet', 'town'),
    ('place', 'suburb', 'town'), ('place', 'neighbourhood', 'town'), ('place', 'municipality', 'town'),
    ('place', 'locality', 'town'), ('place', 'house', 'address'), ('place', '*', 'town'),
    ('highway', '*', 'street'),
]
# Shown in Slovenia often enough that the name alone tells the category.
BRANDS = [
    (r'\b(hofer|lidl|spar|interspar|mercator|tu[sš]|eurospin|jager|e\.?leclerc|kaufland)\b', 'supermarket'),
    (r'\b(petrol|omv|mol|shell|lukoil)\b', 'fuel'),
    (r"\b(mcdonald'?s|burger king|kfc|subway)\b", 'food'),
    (r'\b(dm|m[uü]ller|bauhaus|merkur|obi|ikea|decathlon|big bang)\b', 'shop'),
    (r'\b(nlb|nkbm|unicredit|sparkasse|intesa|ok banka|abanka|delavska hranilnica|bankomat)\b', 'bank'),
    (r'\b(po[sš]ta|paketomat)\b', 'post'),
    (r'\b(lekarna)\b', 'pharmacy'),
    (r'\b(bolni[sš]nica|ukc|klinika)\b', 'hospital'),
    (r'\b(zdravstveni dom|ambulanta)\b', 'doctor'),
    (r'\b(o[sš]|osnovna [sš]ola|gimnazija|srednja [sš]ola)\b', 'school'),
    (r'\b(fakulteta|univerza)\b', 'university'),
    (r'\b(vrtec)\b', 'kindergarten'),
    (r'\b(hotel|hostel)\b', 'hotel'),
    (r'\b(cerkev|župnija|zupnija)\b', 'worship'),
    (r'\b(muzej|galerija)\b', 'museum'),
    (r'\b(grad)\b', 'castle'),
    (r'\b(parkiri[sš]{1,2}e|parking|p\+r)\b', 'parking'),
    (r'\b(letali[sš]{1,2}e|airport)\b', 'airport'),
]
TRANSIT = {('highway', 'bus_stop'), ('highway', 'platform'), ('railway', 'station'), ('railway', 'halt'), ('railway', 'stop'),
           ('railway', 'platform'), ('railway', 'tram_stop'), ('public_transport', '*'), ('amenity', 'bus_station')}
# Pelias layers that are areas, not points of interest.
PELIAS_AREAS = {'locality', 'localadmin', 'county', 'region', 'neighbourhood', 'borough', 'macrocounty', 'country'}


def category_for(key: Optional[str], value: Optional[str], name: str = '') -> Optional[str]:
    """Category from OSM tags, else from a well-known name (a brand, a hospital, a school)."""
    by_name = None
    folded = fold(name or '')
    for pattern, category in BRANDS:
        if re.search(pattern, folded):
            by_name = category
            break
    if key:
        for k, v, category in OSM_CATEGORIES:
            if k == key and (v == '*' or v == value):
                # Generic tags lose to a recognisable name ("Hofer" tagged only as a building).
                if category in ('address', 'place', 'shop', 'office', 'attraction') and by_name:
                    return by_name
                return category
    return by_name


def is_transit(key: Optional[str], value: Optional[str]) -> bool:
    return (key, value) in TRANSIT or (key, '*') in TRANSIT


def _join(*parts) -> str:
    return ', '.join(p for p in parts if p)


def from_photon(feature: dict) -> Optional[dict]:
    p = feature.get('properties') or {}
    try:
        lon, lat = feature['geometry']['coordinates'][:2]
    except (KeyError, TypeError, ValueError):
        return None
    key, value = p.get('osm_key'), p.get('osm_value')
    if is_transit(key, value) or p.get('countrycode', 'SI') not in ('SI', None):
        return None
    street = _join(p.get('street'), p.get('housenumber')).replace(', ', ' ')
    town = p.get('city') or p.get('town') or p.get('village') or p.get('county')
    name = p.get('name')
    if not name:
        if not street:
            return None
        name, street = street, ''
    category = category_for(key, value, name)
    detail = _join(street, town if fold(town or '') != fold(name) else None)
    kind = 'address' if category in ('address', 'street', 'town', None) else 'poi'
    place = {'id': f'osm:{(p.get("osm_type") or "")[:1]}{p.get("osm_id", "")}', 'name': name, 'detail': detail or None,
             'category': category or ('address' if kind == 'address' else 'place'), 'kind': kind,
             'latitude': round(lat, 6), 'longitude': round(lon, 6), '_town': town or ''}
    # Many addresses exist only as tags of the shop or office there (merge offers them as addresses).
    if p.get('name') and p.get('street') and p.get('housenumber'):
        place['_address'] = f'{p["street"]} {p["housenumber"]}'
    return place


def from_pelias(feature: dict) -> Optional[dict]:
    p = feature.get('properties') or {}
    try:
        lon, lat = feature['geometry']['coordinates'][:2]
    except (KeyError, TypeError, ValueError):
        return None
    layer = p.get('layer')
    if layer in ('stops', 'station'):
        return None
    name = p.get('name') or p.get('label')
    if not name:
        return None
    town = p.get('locality') or p.get('localadmin') or p.get('county')
    if layer in PELIAS_AREAS:
        category, kind, detail = 'town', 'address', p.get('region') or p.get('county')
    elif layer in ('address', 'street'):
        category, kind, detail = ('address' if layer == 'address' else 'street'), 'address', town
    else:
        category, kind = category_for(None, None, name) or 'place', 'poi'
        detail = _join(_join(p.get('street'), p.get('housenumber')).replace(', ', ' '), town)
    return {'id': f'pelias:{p.get("gid") or p.get("id")}', 'name': name, 'detail': detail or None, 'category': category, 'kind': kind,
            'latitude': round(lat, 6), 'longitude': round(lon, 6), '_town': town or ''}


def _meters(a: dict, b: dict) -> float:
    kx = 111_320 * math.cos(math.radians(a['latitude']))
    return math.hypot((a['longitude'] - b['longitude']) * kx, (a['latitude'] - b['latitude']) * 110_574)


# A house letter typed apart ("12 a"). a to h only: v, k, s, z and o are words of their own.
_SPLIT_NUMBER = re.compile(r'\b(\d+)\s+([a-hA-H])(?=$|[\s,.])')
_HOUSE_NUMBER = re.compile(r'\b(\d+)([a-z]?)\b')


def tidy(q: str) -> str:
    """The query as the geocoders understand it: a house letter joined to its number."""
    return _SPLIT_NUMBER.sub(r'\1\2', q.strip())


def _words(text: str) -> list[str]:
    return [w for w in re.split(r'\W+', fold(text)) if w]


def _house_number(words: list[str]) -> Optional[tuple[str, str]]:
    """The house number asked for and its letter: the last one, as a street's own number comes first ("Ulica 25. maja 3").
    A postcode (four digits) is not one."""
    for word in reversed(words):
        match = _HOUSE_NUMBER.fullmatch(word)
        if match and len(match[1]) < 4:
            return match[1], match[2]
    return None


def _has_word(word: str, words: list[str], text: str) -> bool:
    """Whether a result has a query word: a number as a whole number, with or without its letter ("12a" in "12"),
    other words anywhere."""
    match = _HOUSE_NUMBER.fullmatch(word)
    if not match:
        return word in text
    return any(m and m[1] == match[1] for m in map(_HOUSE_NUMBER.fullmatch, words))


def _addresses_of(places: list[dict], asked: tuple[str, str], words: list[str]) -> list[dict]:
    """The asked address where only a shop or an institution carries it."""
    out = []
    for p in places:
        address = p.get('_address')
        if not address:
            continue
        own = _words(address)
        number = _house_number(own)
        street = [w for w in words if len(w) >= 3 and not w[0].isdigit()]
        if not number or number[0] != asked[0] or not any(o.startswith(w) for w in street for o in own):
            continue
        out.append({'id': f'{p["id"]}/address', 'name': address, 'detail': p.get('_town') or None, 'category': 'address',
                    'kind': 'address', 'latitude': p['latitude'], 'longitude': p['longitude'], '_town': p.get('_town', '')})
    return out


def merge(q: str, photon: list[dict], pelias: list[dict], near: Optional[tuple[float, float]], limit: int,
          others: tuple = ()) -> list[dict]:
    """One list without duplicates (same name within 150 m), best matches first.

    Ranking: names that start with the query, names containing it, results having all its words, the rest;
    then those in a town the query names (half typed will do); then the asked house number, then the same
    number with another letter or none; then nearer to `near`; then each service's own order, taken in turns, and
    `others` (the index's less certain rows) after them.
    """
    needle = fold(tidy(q)).strip(' ,.')
    words = _words(needle)
    asked = _house_number(words)
    # (turn, result), Photon's first: of two rows for one place its richer one is kept, at the better turn.
    found = [(2 * i, p) for i, p in enumerate(photon)] + [(2 * i + 1, p) for i, p in enumerate(pelias)]
    if asked:
        found += [(2 * len(found) + i, p) for i, p in enumerate(_addresses_of([p for _, p in found], asked, words))]
    found += [(4 * (len(photon) + len(pelias)) + i, p) for i, p in enumerate(others)]
    out: list[dict] = []
    for order, source in found:
        place = {**source}  # answers are shared by the requests waiting on one lookup
        place.pop('_address', None)
        town = _words(place.pop('_town', ''))
        own_names = place.pop('_names', None)  # only the index's rows carry their other names

        # Same name close by (or the same OpenStreetMap object) is the same place; a town and its municipality (or another
        # source's centre) can lie km apart, and so can the middles two sources give one street of one town.
        same = next((other for other in out if other['id'] == place['id']
                     or (fold(place['name']) == fold(other['name'])
                         and (_meters(place, other) < (15000 if place['category'] == other['category'] == 'town' else 150)
                              or place['category'] == other['category'] == 'street' and set(town) & set(other['_in'])))
                     or own_names and fold(other['name']) in own_names and _meters(place, other) < 150), None)
        if same:
            same['_rank'] = min(same['_rank'], (*same['_rank'][:-1], order))
            if own_names:  # the index's row says more: the full name, the post code
                same.update(place)
            continue
        name = fold(place['name'])
        full = fold(_join(place['name'], place.get('detail')))
        every = _words(full)
        tier = 0 if name.startswith(needle) else 1 if needle in name else 2 if words and all(_has_word(w, every, full) for w in words) else 3
        # Words that are not the result's name and begin its town's: "Mar" after an address in Maribor.
        named = sum(1 for w in words if len(w) >= 2 and not w[0].isdigit() and w not in name and any(t.startswith(w) for t in town))
        number = _house_number(_words(name)) if asked else None
        house = 2 if not number or number[0] != asked[0] or place['category'] != 'address' else 0 if number == asked else 1
        distance = _meters(place, {'latitude': near[0], 'longitude': near[1]}) if near else 0
        place['_rank'] = (tier, -named, house, round(math.log1p(distance / 500), 1), order)
        place['_in'] = town
        out.append(place)
    out.sort(key=lambda p: p.pop('_rank'))
    for place in out:
        del place['_in']
    return out[:limit]


def _photon(q: str, limit: int, language: str, near):
    params = {'q': q, 'limit': limit + 6, 'bbox': '13.3,45.4,16.7,46.9', 'lang': 'en' if language == 'en' else 'default'}
    if near:
        params.update({'lat': near[0], 'lon': near[1], 'location_bias_scale': 0.3})
    data = get_json(settings.PRESTOP_PHOTON_URL, params, limit=2 * 1024 * 1024, timeout=(3, 6))
    return [p for p in map(from_photon, data.get('features') or []) if p]


def _pelias(q: str, limit: int, language: str, near):
    lat, lon = near or (46.05, 14.5)
    data = get_json(settings.PRESTOP_PELIAS_URL.rstrip('/') + '/autocomplete', {
        'text': q, 'size': limit, 'lang': language, 'boundary.country': 'SVN', 'focus.point.lat': lat, 'focus.point.lon': lon,
    }, limit=2 * 1024 * 1024, timeout=(3, 6))
    return [p for p in map(from_pelias, data.get('features') or []) if p]


GEOCODERS = ('photon', 'pelias')
FAILED = 'failed'  # kept for FAILED_TTL: no answer, which is not the same as an answer with nothing in it
# Brands typed to find the shop, not a stop named after one ("Boštanj - HOFER").
_SHOPPING = {'supermarket', 'shop', 'fuel', 'food', 'bank'}
_COUNTRY = {'slovenija', 'slovenia'}  # in neither a name nor a detail, like a postcode


def _whole(words: list[str], place: dict) -> bool:
    """Whether a place has every word typed, in its name or its detail (a postcode or the country is in neither)."""
    full = fold(_join(place['name'], place.get('detail')))
    every = _words(full)
    return bool(words) and all(_has_word(w, every, full) for w in words if not (len(w) == 4 and w.isdigit() or w in _COUNTRY))


def _same(a: dict, b: dict) -> bool:
    """One place from two answers: the services give it different ids."""
    return a['id'] == b['id'] or fold(a['name']) == fold(b['name']) and _meters(a, b) < 150


class Sure(dict):
    """A result of the index that has every word typed, short forms included ("zd" for "Zdravstveni dom")."""


def ordered(q: str, stations: list[tuple[int, dict]], found: list[dict], limit: int) -> list[dict]:
    """One list of the stations (sources.ranked_stations, with how well each answers) and the geocoders' places:
    stations that have every word typed, places that have them, stations found despite a typing error, other places,
    stations that only contain the text. Behind a house number a misspelt station goes after all places."""
    needle, words = fold(q.strip()), _words(tidy(q))
    brand = any(re.fullmatch(pattern, needle) for pattern, category in BRANDS if category in _SHOPPING)
    first, typos, weak = [], [], []
    for match, station in stations:
        if match == names.TYPO:
            typos.append(station)
        elif match == names.INSIDE or (brand and not fold(station['name']).startswith(needle)):
            weak.append(station)
        else:
            first.append(station)
    take = max(math.ceil(limit * 0.6), limit - len(found))  # places keep their share of a long list
    first = first[:take]
    typos = typos[:take - len(first)]
    whole = [p for p in found if isinstance(p, Sure) or _whole(words, p)]
    rest = [p for p in found if p not in whole]
    middle = [*rest, *typos] if _house_number(words) else [*typos, *rest]
    return [*first, *whole, *middle, *weak][:limit]


def _key(name: str, q: str, limit: int, language: str, near) -> str:
    where = f'{near[0]:.2f},{near[1]:.2f}' if near else ''
    return 'geocode:' + hashlib.sha1(f'{name}|{fold(q.strip())}|{limit}|{language}|{where}'.encode()).hexdigest()


def _cached(keys: list[str]) -> dict:
    if not settings.PRESTOP_SHORT_CACHE:
        return {}
    try:
        return cache.get_many(keys)
    except Exception as e:  # noqa: BLE001 — without Redis every search asks the geocoders
        logger.info('Geocode cache unavailable: %r', e)
        return {}


def _keep(key: str, value, ttl: float) -> None:
    if settings.PRESTOP_SHORT_CACHE:
        try:
            cache.set(key, value, ttl)
        except Exception as e:  # noqa: BLE001
            logger.info('Geocode cache unavailable: %r', e)


def _lookup(name: str, key: str, *args) -> list[dict]:
    try:
        found = (_photon if name == 'photon' else _pelias)(*args)
    except Exception:
        _keep(key, FAILED, FAILED_TTL)
        raise
    finally:
        with _inflight_lock:
            _inflight.pop(key, None)
    _keep(key, found, GEOCODE_TTL)
    return found


def _start(name: str, key: str, *args) -> Future:
    """One lookup per query at a time: a request for a query already being looked up waits on that lookup."""
    with _inflight_lock:
        job = _inflight.get(key)
        if job is None:
            job = _inflight[key] = _pool.submit(_lookup, name, key, *args)
    return job


def _ask(texts: list[str], limit: int, language: str, near, soft: Optional[float], known: bool = False) -> tuple[dict, bool, bool]:
    """Both services for each of `texts`: their answers, whether all are in and whether any failed. UpstreamError
    only if every lookup just asked for failed. With `known` results already in hand (the index's), neither service
    is waited for longer than `soft`."""
    start = time.monotonic()
    asks = {(name, text): _key(name, text, limit, language, near) for text in texts for name in GEOCODERS}
    hits = _cached(list(asks.values()))
    failed = sum(1 for key in asks.values() if hits.get(key) == FAILED)
    results = {ask: [] if hits[key] == FAILED else hits[key] for ask, key in asks.items() if key in hits}
    waiting = {_start(ask[0], key, ask[1], limit, language, near): ask for ask, key in asks.items() if ask not in results}
    errors = []
    while waiting:
        answered = known or len(results) > len(errors)
        until = start + (soft if soft is not None and answered else HARD_WAIT)
        done, _ = wait(list(waiting), timeout=max(0.0, until - time.monotonic()), return_when=FIRST_COMPLETED)
        if not done:
            break
        for job in done:
            ask = waiting.pop(job)
            try:
                results[ask] = job.result()
            except Exception as e:  # noqa: BLE001 — one geocoder failing must not hide the other
                logger.info('%s failed: %r', ask[0], e)
                errors.append(e)
                results[ask] = []
    if len(errors) == len(asks):
        raise UpstreamError(f'Geocoders failed: {errors[0]!r}')
    if waiting and not soft:
        logger.info('Geocoders timed out: %s', ', '.join(ask[0] for ask in waiting.values()))
    return results, not waiting, bool(errors or failed)


def _plain(name: str) -> str:
    """A name without the short form behind it ("Fakulteta za računalništvo in informatiko (FRI)")."""
    return fold(re.sub(r'\s*\([^)]*\)$', '', name))


def _twin(a: dict, b: dict) -> bool:
    """One place from the index and from a geocoder: the same OpenStreetMap object, or the same name close by. An
    address alone never makes two the same: a building's institutions share it."""
    called = {_plain(b['name']), *getattr(b, 'names', ())}
    return a['id'] == b['id'] or _plain(a['name']) in called and (_meters(a, b) < 150 or a['category'] == b['category'] == 'street'
                                                                  and set(_words(a.get('detail') or '')) & set(_words(b.get('detail') or '')))


def _merged(q: str, texts: list[str], results: dict, local: tuple, near, limit: int) -> list[dict]:
    """The index's sure results, then everything else ranked (merge)."""
    found = {name: [p for text in texts for p in results.get((name, text), [])] for name in GEOCODERS}
    sure = []
    for p in local[0]:
        sure.append(Sure({k: v for k, v in p.items() if k not in ('_town', '_names')}))
        sure[-1].names = p.get('_names', set())
    rest = merge(q, found['photon'], found['pelias'], near, limit + len(sure), others=local[1])
    return [*sure, *(p for p in rest if not any(_twin(p, own) for own in sure))][:limit]


def _texts(q: str) -> list[str]:
    """The query, and without its house letter."""
    plain = _HOUSE_NUMBER.sub(lambda m: m[1], q.lower())
    return [q] if plain == q.lower() else [q, plain]


def _answers(q: str, limit: int, language: str, near, soft: Optional[float]) -> tuple[tuple, dict, bool, bool]:
    """What the index and the geocoders say to a query: (the index's sure and other rows, the geocoders' answers,
    whether all are in, whether any failed). UpstreamError only when nobody has anything to say."""
    local = searchindex.search(q, near)
    known = bool(local[0] or local[1])
    try:
        results, complete, failed = _ask(_texts(q), limit, language, near, soft, known)
    except UpstreamError:
        if not known:
            raise
        return local, {}, True, True
    return local, results, complete, failed


def search(q: str, limit: int, language: str, near: Optional[tuple[float, float]] = None,
           soft: Optional[float] = None, correct=None) -> tuple[list[dict], bool]:
    """The index and both services, merged, and whether the answer is complete. Any may fail alone; UpstreamError
    only if both services do and the index has nothing. Answers of the services are kept for GEOCODE_TTL. Photon
    (public, 0.6-1.8 s a query) is far slower than Pelias (~0.1 s): with `soft`, once one has answered (or the index
    has) the search waits until `soft` s after it began, and a geocoder still asking by then finishes into the cache
    for the next request (the answer is not complete). A house number with a letter is also asked without it, for the
    many letters no service knows. When every service answered and nothing has all the words, `correct(q, words
    found)` may offer the text with a typing error put right (names.corrected); what that then finds with every word
    comes first."""
    q = tidy(q)
    local, results, complete, failed = _answers(q, limit, language, near, soft)
    found = _merged(q, _texts(q), results, local, near, limit)
    # A word is only taken for misspelt after everything the services answered, not just what is shown. A search for
    # one result (a contact's address, taken unseen) is never corrected.
    raw = [*local[1], *(p for answered in results.values() for p in answered)]
    fixed = None
    if correct and limit > 1 and complete and not failed and not local[0] and not any(_whole(_words(q), p) for p in raw):
        fixed = correct(q, {w for p in raw for w in _words(_join(p['name'], p.get('detail')))})
    if fixed:
        try:
            local, results, complete, _ = _answers(fixed, limit, language, near, soft)
        except UpstreamError:
            return found, complete
        # What has every word of the corrected text comes first: nothing of the typed text had every word.
        more = _merged(fixed, _texts(fixed), results, local, near, limit)
        whole = [p for p in more if isinstance(p, Sure) or _whole(_words(fixed), p)]
        found = [*whole, *(p for p in found if not any(_same(p, other) for other in whole))]
        found += [p for p in more if p not in whole and not any(_same(p, other) for other in found)]
    return found[:limit], complete


def geocode(q: str, limit: int, language: str, near: Optional[tuple[float, float]] = None) -> list[dict]:
    """Both services at once, waiting for both (see search)."""
    return search(q, limit, language, near)[0]
