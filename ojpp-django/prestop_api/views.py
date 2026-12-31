"""/api/v1: the Prestop facade the React app's live mode talks to.

Responses use the `{data, meta}` envelope from `src/contracts/transit.ts`; errors are
`{error: {code, message, retryable}, requestId}`. Upstream failures become 503 with
`retryable: true`; a cached value is served as `stale` while it is recent enough.
"""
import json
import logging
import math
import re
import threading
import time
import uuid
from datetime import date, datetime, timedelta
from typing import Optional
from functools import wraps

from django.conf import settings
from django.db import InterfaceError, OperationalError, connection
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from . import journeys as planner
from . import places as place_search
from .citytt import watch
from . import citynet, citytt, city_feeds, coverage, geometry, gps_habit, mapping, maplinks, names, operator_notices, other_lines, platforms, searchindex, sources, stopservice, supplement, sz_list, trips, turnaround, variants, warm
from . import operators as companies
from . import traffic
from .upstream import Cached, UpstreamError, otp, otp_outage

logger = logging.getLogger(__name__)
STOPS_PAGE = 4000
ALERT_HORIZON = 3 * 86400       # a station or line: what concerns it now, and its next days
ALERT_LIST_HORIZON = 45 * 86400  # the list of disruptions, for planning ahead: SŽ posts its closures weeks before
ARRIVA_UPLOAD_LIVE = 3 * 86400  # s an upload of Arriva's notices counts as live: it comes when someone runs it
# Planning waits seconds on OTP; with gunicorn's few threads per worker, unbounded plans could take them all and
# stall every other request. At most PLAN_SLOTS plans per worker at once; one waits PLAN_WAIT s for a slot, then
# gets a retryable 503 (spec 2026-10-18 A6), less what it has already queued for a thread: waiting holds one too. Expanding a pasted short link (up to a few hops) gets one slot.
PLAN_SLOTS = 2
PLAN_WAIT = 5.0
_plan_slots = threading.BoundedSemaphore(PLAN_SLOTS)
_expand_slots = threading.BoundedSemaphore(1)
# Saved trips have one slot of their own and wait little for it: with two plans running, a thread is still free for
# boards and /health (a worker has four). The app asks for its cards one after another.
CHAIN_WAIT = 1.0
_chain_slots = threading.BoundedSemaphore(1)
SLOVENIA = (13.3, 45.38, 16.65, 46.9)


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, retryable: bool = False):
        super().__init__(message)
        self.status, self.code, self.message, self.retryable = status, code, message, retryable


def error_response(status, code, message, retryable=False):
    return JsonResponse({'error': {'code': code, 'message': message, 'retryable': retryable}, 'requestId': uuid.uuid4().hex[:12]}, status=status)


def bounded(slots: threading.BoundedSemaphore, wait: Optional[float] = None):
    """Runs the view only when one of `slots` is free within `wait` s (PLAN_WAIT); else a retryable 503."""
    def wrap(view):
        @wraps(view)
        def inner(request, *args, **kwargs):
            if not slots.acquire(timeout=max(0.0, (PLAN_WAIT if wait is None else wait) - traffic.waited(request))):
                raise ApiError(503, 'BUSY', 'Many trips are being planned right now. Please try again in a moment.', True)
            try:
                return view(request, *args, **kwargs)
            finally:
                slots.release()
        return inner
    return wrap


def api(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if settings.PRESTOP_WARM:
            warm.touch(probe=request.path.rstrip('/').endswith('/health'))
        try:
            return view(request, *args, **kwargs)
        except ApiError as e:
            return error_response(e.status, e.code, e.message, e.retryable)
        except planner.RequestError as e:
            return error_response(422, e.code, str(e))
        except UpstreamError as e:
            logger.warning('%s: upstream failed: %s', request.path, e)
            return error_response(503, 'UPSTREAM_UNAVAILABLE', 'A transit data source is temporarily unavailable. Please retry.', True)
        except (OperationalError, InterfaceError) as e:  # the database restarting or gone: not a fault of this request
            logger.error('%s: database unavailable: %s', request.path, e)
            return error_response(503, 'UNAVAILABLE', 'KamGre is briefly unavailable. Please retry.', True)
    return wrapper


# ---------------------------------------------------------------- envelope

def _source(id_, name, cache: Cached, capabilities, live_age: float):
    snap = cache.peek()
    if not snap:
        status, updated = 'unavailable', None
    else:
        status = 'stale' if snap.error or snap.age > live_age else 'live'
        updated = mapping.iso(snap.fetched_at)
    return {'id': id_, 'name': name, 'status': status, 'updatedAt': updated, 'capabilities': capabilities}


def _collector_source():
    from prestop_statistics.models import CollectorState
    from prestop_statistics.collector import SOURCE
    state = CollectorState.objects.filter(source=SOURCE).first()
    if not state or not state.last_success:
        return {'id': 'prestop:statistics', 'name': 'KamGre delay collector', 'status': 'unavailable', 'updatedAt': None, 'capabilities': ['statistics']}
    age = time.time() - state.last_success.timestamp()
    return {'id': 'prestop:statistics', 'name': 'KamGre delay collector', 'status': 'live' if age < 300 else 'stale',
            'updatedAt': state.last_success.isoformat().replace('+00:00', 'Z'), 'capabilities': ['statistics']}


def _timetables_source():
    """`unavailable` while no OTP server answers: the line list it is dated by is cached for a day, so it alone said
    `stale` while every board and journey failed, and the app's launch notice stayed quiet."""
    source = _source('otp:timetables', 'OpenTripPlanner (OJPP gateway): timetables with realtime, journeys', sources.routes,
                     ['stops', 'boards', 'journeys'], 2 * 3600)
    return {**source, 'status': 'unavailable'} if otp_outage.down() else source


def all_sources():
    return [
        _timetables_source(),
        _source('gtfs-rt:vehicles', 'Combined GTFS-Realtime vehicle positions', sources.positions, ['vehicles'], 60),
        _source('gtfs-rt:trip-updates', 'Combined GTFS-Realtime trip updates', sources.trip_updates, ['vehicles', 'boards'], 120),
        _source('otp:alerts', 'Provider service alerts (incl. SŽ disruptions)', sources.alerts_raw, ['alerts'], 300),
        _source('otp:rentals', 'Bike and scooter sharing (GBFS via OTP)', sources.rentals, ['rentals'], 300),
        _sz_source(),
        _sz_delays_source(),
        _sz_notices_source(),
        *_zamudil_sources(),
        _sz_news_source(),
        *sz_list.health(),
        *_szsite_sources(),
        # Arriva's site notices: the server can be shut out of the site (ConnectTimeout from Oracle on 2026-10-15),
        # so /health says when they are missing instead of the disruptions list just lacking them.
        _arriva_source(),
        *_gbfs_sources(),
        # City bus timetables built from the operators' pages on a PC (citytt): a failed build or one near its end.
        *citytt.health(datetime.now(supplement.LOCAL).date()),
        *other_lines.health(datetime.now(supplement.LOCAL).date()),
    ]


def _gbfs_sources():
    """One entry per operator GBFS feed read directly; a failed feed is listed as unavailable."""
    from . import gbfs
    snap = gbfs.networks.peek()
    out = []
    for network in gbfs.feeds():
        feed = (snap.value if snap else {}).get(network) or {}
        ok = bool(feed.get('ok'))
        status = ('stale' if time.time() - feed['updated'] > 600 else 'live') if ok else 'unavailable'
        out.append({'id': f'gbfs:{network}', 'name': f'Bike share: {mapping.provider_name(network)} (GBFS {feed.get("version", "?")})',
                    'status': status, 'updatedAt': mapping.iso(feed['updated']) if ok else None, 'capabilities': ['rentals']})
    return out


def _sz_source():
    from . import sz
    return sz_feed_source('sz:live', 'SŽ live train delays (community feed)', sz.live, ['vehicles'])


def _arriva_source():
    """Arriva's notices: live while the server reads the site. An upload newer than that (`yarn server:update`, the site
    blocks the server at times) counts as live for ARRIVA_UPLOAD_LIVE; it is then as fresh as whoever last ran it."""
    entry = _source('operator-site:arriva', "Arriva's website notices", operator_notices.arriva, ['alerts'], 3600)
    upload, snap = operator_notices.arriva_upload(), operator_notices.arriva.peek()
    if upload and (not snap or upload['at'] > snap.fetched_at):
        fresh = time.time() - upload['at'] < ARRIVA_UPLOAD_LIVE
        return {**entry, 'status': 'live' if fresh else 'stale', 'updatedAt': mapping.iso(upload['at'])}
    return entry


def _sz_news_source():
    """SŽ's RSS (every passenger notice in effect, and the timetables they link ahead); `since`: its last answer."""
    entry = _source('sz:news', "SŽ news and passenger notices (RSS)", operator_notices.sz_news, ['alerts'], 3600)
    snap = operator_notices.sz_news.peek()
    return {**entry, 'since': mapping.iso(snap.fetched_at) if snap else None}


def _sz_delays_source():
    from . import sz
    return sz_feed_source('sz:delays', "SŽ delay table: measured and expected delays (derp-si scraper)", sz.delays, ['vehicles'])


def sz_feed_source(id_, name, feed, capabilities):
    """A polled SŽ feed (sz.Feed); `since`: when it last answered (outages() counts from it)."""
    since = mapping.iso(feed.last_ok) if feed.last_ok else None
    return {'id': id_, 'name': name, 'status': feed.status(), 'updatedAt': since, 'capabilities': capabilities, 'since': since}


def _sz_debug() -> dict:
    """Debug counts for SŽ delays (not shown in the app): which source each train's delay came from, how often two
    fresh sources disagreed by over 2 min today (trainlive.agreement), and ijpp-rt's own trip-update feed."""
    from . import sz, trainlive
    rt = sz_feed_source('sz:rt', 'ijpp-rt SŽ trip updates', sz.rt, [])
    return {**trainlive.agreement.counts(), 'rt': {'status': rt['status'], 'since': rt['since'], 'url': sz.rt.used}}


STARTED = time.time()
OUTAGE = 30 * 60  # s an SŽ source may be down before /health lists it under `outages` (server:top, the watchdog)


def outages(srcs: list[dict], now: Optional[float] = None) -> list[dict]:
    """SŽ sources not live for more than OUTAGE s, counted from their last success (or this server's start)."""
    now = now or time.time()
    out = []
    for s in srcs:
        if not s['id'].startswith('sz:') or s['status'] == 'live':
            continue
        since = datetime.fromisoformat(s['since'].replace('Z', '+00:00')).timestamp() if s.get('since') else STARTED
        if now - since > OUTAGE:
            out.append({'id': s['id'], 'status': s['status'], 'since': s.get('since'), 'minutes': int((now - since) // 60)})
    return out


def _szsite_sources():
    """Our reader of SŽ's website (notices, works, train sets, live trains), when it runs on this server."""
    from .szsite import health
    return health.health()


def _zamudil_sources():
    """zamudil.si's notices, planned classes and line works (`since`: each one's last good answer)."""
    from . import zamudil
    return zamudil.health()


def _sz_notices_source():
    from . import closures
    return closures.notices_source()


def envelope(data, status: str, used=(), source_updated=None, extra: dict | None = None, srcs: list | None = None):
    data = companies.rewrite(data)  # one operator id per company, whichever feed it came from
    if srcs is None:
        srcs = [s for s in all_sources() if not used or s['id'] in used]
    if source_updated is None:
        stamps = [s['updatedAt'] for s in srcs if s['updatedAt']]
        source_updated = min(stamps) if stamps else None
    return JsonResponse({'data': data, 'meta': {'generatedAt': mapping.iso(time.time()), 'sourceUpdatedAt': source_updated,
                                                'status': status, 'sources': srcs}, **(extra or {})})


def snapshot_status(cache: Cached, live_age: float) -> str:
    snap = cache.peek()
    return 'unavailable' if not snap else ('stale' if snap.error or snap.age > live_age else 'live')


# ---------------------------------------------------------------- params

def language(request) -> str:
    lang = request.GET.get('lang') or request.headers.get('Accept-Language', '')
    return 'sl' if lang.lower().startswith('sl') else 'en'


def bbox_param(request, required=True):
    raw = request.GET.get('bbox')
    if not raw:
        if required:
            raise ApiError(422, 'INVALID_BBOX', 'bbox is required as minLon,minLat,maxLon,maxLat')
        return SLOVENIA
    try:
        box = [float(v) for v in raw.split(',')]
    except ValueError:
        box = []
    if len(box) != 4 or not all(math.isfinite(v) for v in box) or not (-180 <= box[0] <= box[2] <= 180 and -90 <= box[1] <= box[3] <= 90):
        raise ApiError(422, 'INVALID_BBOX', 'bbox must be minLon,minLat,maxLon,maxLat within valid ranges')
    return box


def operator_filter(operator):
    """Predicate for items run by `operator`, given by its canonical id or any id merged into it (operators.py)."""
    if not operator:
        return lambda op_id: True
    ids = companies.table()['canonical']
    want = companies.canonical(operator, ids)
    return lambda op_id: companies.canonical(op_id, ids) == want


def inside(item, box):
    return box[0] <= item['longitude'] <= box[2] and box[1] <= item['latitude'] <= box[3]


def parse_time(raw, field):
    try:
        value = datetime.fromisoformat(raw.replace('Z', '+00:00'))
    except (AttributeError, ValueError):
        raise ApiError(422, 'INVALID_TIME', f'{field} must be an ISO timestamp with offset')
    if value.tzinfo is None:
        raise ApiError(422, 'INVALID_TIME', f'{field} must include a UTC offset')
    return value


# ---------------------------------------------------------------- endpoints

@require_GET
@api
def health(request):
    database = 'ready'
    try:
        with connection.cursor() as cur:
            cur.execute('SELECT 1')
    except Exception:
        database = 'unavailable'
    # coverage: the collector's last count of the buses the map and a few boards leave out (coverage.Sampler)
    # bayStations.unresolved: bus stations with bays that match no feed stop (renumbered: buses lose their bays)
    # cityFeeds.empty: city networks with no trips on a coming day they normally run (city_feeds.py)
    # cityTimetables: per hand-kept city feed ok / expires / new / failed / unreachable (citytt/watch.py, nightly)
    srcs = all_sources()
    body = {'api': 'ready', 'database': database, 'sources': srcs, 'collector': _collector_source() if database == 'ready' else None,
            'maintenance': _maintenance(), 'coverage': coverage.latest(), 'outages': outages(srcs), 'sz': _sz_debug(),
            'bayStations': {'unresolved': platforms.unresolved()}, 'cityFeeds': city_feeds.latest(),
            'cityTimetables': watch.latest(datetime.now(supplement.LOCAL).date()),
            'ghostTrips': gps_habit.summary(),  # B1: the listed buses that almost never run, removed or labelled
            'searchIndex': searchindex.status()}  # our own addresses and institutions (searchbuild.py)
    return JsonResponse(body, status=200 if database == 'ready' else 503)


MAINTENANCE_GRACE = 600


def _maintenance():
    """The deploy's maintenance notice, or None. A flag left behind by a failed deploy stops
    counting ten minutes after its `until`, so the app never shows it for good."""
    path = settings.PRESTOP_MAINTENANCE_FILE
    if not path:
        return None
    try:
        with open(path, encoding='utf-8') as f:
            flag = json.load(f)
        until = datetime.fromisoformat(flag['until'])
        message = {'sl': str(flag['message']['sl']), 'en': str(flag['message']['en'])}
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if until.tzinfo is None or until.timestamp() + MAINTENANCE_GRACE < time.time():
        return None
    return {'message': message, 'until': until.isoformat()}


@require_GET
@api
def capabilities(request):
    routes = sources.routes.get().value
    operators = {}
    for r in routes.values():
        if not r.get('agencyId'):
            continue
        name = citynet.operator_name(r['agencyId']) or r.get('agencyName') or r['agencyId']  # one style for city feeds (M3)
        op = operators.setdefault(r['agencyId'], {'id': r['agencyId'], 'name': name, 'modes': set()})
        op['modes'].add(mapping.mode_of(r.get('mode')))
    try:
        from . import gbfs
        snap = gbfs.networks.peek()
        # A GBFS feed's own system name ("KolesCE") beats the generic one ("Nextbike").
        own = {n: f['name'] for n, f in (snap.value if snap else {}).items() if f.get('ok') and f.get('name')}
        providers = {}
        for item in sources.rentals.get().value:
            network = item['providerId'].split(':')[0]
            providers.setdefault(item['providerId'], {'id': item['providerId'], 'name': own.get(network) or mapping.provider_name(item['providerId']), 'modes': {item['mode']}})
    except UpstreamError:
        providers = {}
    listed = [{**o, 'modes': sorted(o['modes'])} for o in [*operators.values(), *providers.values()]]
    data = {
        'operators': sorted(companies.merge_rows(listed), key=lambda o: o['name']),
        'modes': ['walk', 'bus', 'rail', 'bike', 'scooter'],
        'sources': [*all_sources(), _collector_source()],
        'journeyPlanning': True, 'viaRouting': True,
        'insaneMode': settings.PRESTOP_INSANE_MODE,
        'push': bool(settings.PRESTOP_VAPID_PUBLIC_KEY and settings.PRESTOP_VAPID_PRIVATE_KEY),
    }
    if data['push']:
        data['pushKey'] = settings.PRESTOP_VAPID_PUBLIC_KEY
    if register := searchindex.status()['date']:
        data['addressRegisterDate'] = register  # CC BY 4.0: the app names the register with its date
    return envelope(data, snapshot_status(sources.routes, 2 * 3600))


@require_GET
@api
def locale(request):
    header = settings.PRESTOP_TRUSTED_COUNTRY_HEADER
    country = request.headers.get(header, '') if header else ''
    if country:
        return envelope({'suggestedLanguage': 'sl' if country.upper() == 'SI' else 'en', 'source': 'ip'}, 'live', used=['none'])
    return envelope({'suggestedLanguage': 'en', 'source': 'default'}, 'live', used=['none'])


def _linked_places(q: str, scope: str, limit: int, lang: str) -> list[dict]:
    """A pasted map link or coordinates: the pinned place, or with `stations` the stops nearest to it."""
    coords, name = maplinks.parse_coordinates(q), None
    if not coords:
        url = q
        if not q.lower().startswith('geo:'):
            # One expansion at a time per worker: a short link costs a few requests to Google.
            if not _expand_slots.acquire(timeout=2):
                return []
            try:
                url = maplinks.expand(q)
            finally:
                _expand_slots.release()
        parsed = maplinks.parse_link(url) if url else None
        if not parsed:
            return []
        if not parsed['coords']:
            try:
                found = sources.geocode(parsed['query'], limit, lang)
            except UpstreamError:
                return []
            if scope != 'stations' or not found:
                return found
            coords = (found[0]['latitude'], found[0]['longitude'])
        else:
            coords, name = parsed['coords'], parsed['name']
    lat, lon = coords
    if scope == 'stations':
        near = sorted(((geometry.distance([lon, lat], [s['longitude'], s['latitude']]), s) for s in stopservice.markers()
                       if abs(s['latitude'] - lat) < 0.02 and abs(s['longitude'] - lon) < 0.03), key=lambda pair: pair[0])
        # Nearest platform per stop name: one row per station, not per platform.
        nearest = {}
        for d, s in near:
            if d <= 1500:
                nearest.setdefault(s['name'], s)
        return [{'id': s['id'], 'name': s['name'], 'kind': 'station', 'stopId': s['id'], 'modes': s['modes'], **({'vehicle': s['vehicle']} if s.get('vehicle') else {}),
                 'latitude': s['latitude'], 'longitude': s['longitude']} for s in nearest.values()][:limit]
    return [{'id': f'geo:{lat:.6f},{lon:.6f}', 'name': name or f'{lat:.5f}, {lon:.5f}', 'latitude': round(lat, 6), 'longitude': round(lon, 6),
             'kind': 'poi' if name else 'address'}]


def near_param(request):
    """Optional `near=lat,lon` (the person's location or the map centre) to bias place search."""
    try:
        lat, lon = (float(v) for v in (request.GET.get('near') or '').split(','))
    except ValueError:
        return None
    return (lat, lon) if 45 < lat < 47.5 and 12.5 < lon < 17.5 else None


@require_GET
@api
def places(request):
    q = (request.GET.get('q') or '').strip()
    scope = request.GET.get('scope', 'all')
    try:
        limit = max(1, min(20, int(request.GET.get('limit', 10))))
    except ValueError:
        raise ApiError(422, 'INVALID_LIMIT', 'limit must be a number')
    if scope not in ('all', 'stations'):
        raise ApiError(422, 'INVALID_SCOPE', 'scope must be all or stations')
    if len(q) < 2:
        return envelope([], 'live', used=['otp:timetables'])
    if maplinks.parse_coordinates(q) or maplinks.looks_like_link(q):
        return envelope(_linked_places(q, scope, limit, language(request)), 'live', used=['otp:timetables'])
    q = q[:200]  # no name or address is longer; a map link, above, may be
    ranked = sources.ranked_stations(q, limit)
    if scope == 'stations':
        return envelope([s for _, s in ranked], 'live', used=['otp:timetables'])
    try:
        addresses, complete = sources.geocode_soon(q, limit, language(request), near_param(request))
    except UpstreamError:
        addresses, complete = [], True
    result = place_search.ordered(q, ranked, addresses, limit)
    # A town abroad that none of our stops answers for ("Celovec") is offered as a place of its own.
    town, at = names.town_abroad(q, [s for match, s in ranked if match <= names.SHORT])
    # One result is taken unseen (a contact's address): a town abroad never replaces the place here of the same name.
    if town and (limit > 1 or at == 0 or not result):
        at = limit - 1 if at is None else at
        result = [*result[:at], town, *result[at:]][:limit]
    # partial: a geocoder is still answering (places.search); asking again shortly gives the whole list.
    return envelope(result, 'live', used=['otp:timetables'], extra=None if complete else {'partial': True})


@require_GET
@api
def stops(request):
    box = bbox_param(request)
    mode, run_by = request.GET.get('mode'), operator_filter(request.GET.get('operatorId'))
    # Stops with no trip in the next days are left out (stopservice.py); `stopId` finds the one holding that stop anyway.
    items = [s for s in stopservice.markers(request.GET.get('stopId')) if inside(s, box) and (not mode or mode in s['modes']) and run_by(s['operatorId'])]
    try:
        offset = int(request.GET.get('cursor') or 0)
    except ValueError:
        raise ApiError(422, 'INVALID_CURSOR', 'Unknown cursor')
    page = items[offset:offset + STOPS_PAGE]
    cursor = str(offset + STOPS_PAGE) if offset + STOPS_PAGE < len(items) else None
    return envelope({'items': page, 'cursor': cursor}, 'scheduled', used=['otp:timetables'])


@require_GET
@api
def vehicles(request):
    route = request.GET.get('routeId')
    box = bbox_param(request, required=not route)
    mode, run_by = request.GET.get('mode'), operator_filter(request.GET.get('operatorId'))
    items = [v for v in sources.vehicles.get().value if inside(v, box) and (not mode or v['mode'] == mode)
             and run_by(v['operatorId']) and (not route or v['routeId'] == route)]
    if route and request.GET.get('turnaround') == '1':
        # L4: vehicles on another line's trip that go on as a trip of this line, after the line's own (opt-in: the shared answer stays as it was)
        items += turnaround.vehicles_into(route)
    incoming = request.GET.get('incoming')
    if route and incoming:
        # KG4 R1: only the vehicle coming to run that trip of the line, which no vehicle runs yet
        items = turnaround.coming_for(route, incoming[:200])
    return envelope(items, snapshot_status(sources.positions, 60), used=['gtfs-rt:vehicles', 'gtfs-rt:trip-updates', 'sz:live', 'sz:delays'])


@require_GET
@api
def rentals(request):
    box = bbox_param(request)
    by = operator_filter(request.GET.get('provider'))
    items = [r for r in sources.rentals.get().value if inside(r, box) and by(r['providerId'])]
    return envelope(items, snapshot_status(sources.rentals, 300), used=['otp:rentals'])


@require_GET
@api
def board(request, stop_id):
    kind = request.GET.get('kind', 'departure')
    if kind not in ('departure', 'arrival'):
        raise ApiError(422, 'INVALID_KIND', 'kind must be departure or arrival')
    at = parse_time(request.GET.get('at') or mapping.iso(time.time()), 'at')
    # `place=1`: every pole of the stop's place (one marker below z16), each row with its pole's `towards`.
    items = sources.board(stop_id, kind, int(at.timestamp()), language(request), place=request.GET.get('place') == '1')
    if items is None:
        raise ApiError(404, 'STOP_NOT_FOUND', 'This stop is not in the current timetable.')
    status = 'live' if any(i['quality'] for i in items) else 'scheduled'
    # What leaves on demand (the funicular) is said as that day's opening hours, never as departures.
    frequent = []
    poles = sources.board_poles(stop_id, request.GET.get('place') == '1')
    day = at.astimezone(supplement.LOCAL).date()
    if kind == 'departure':
        frequent = supplement.frequent(poles, day)
    extra = {'frequent': [{**f, 'mode': mapping.mode_of(f['mode'])} for f in frequent]} if frequent else {}
    if supplement.regular_stop(poles, day):
        extra['regularHours'] = True  # the app takes the year from the day it asked for
    return envelope({'items': items, 'cursor': None, **extra}, status, used=['otp:timetables', 'gtfs-rt:trip-updates'], source_updated=mapping.iso(time.time()))


@csrf_exempt
@require_POST
@api
@bounded(_plan_slots)
def journeys(request):
    try:
        body = json.loads(request.body or b'{}')
    except (ValueError, RecursionError):  # RecursionError: thousands of brackets inside one another
        raise ApiError(422, 'INVALID_REQUEST', 'Expected a JSON body')
    req = planner.parse_request(body, settings.PRESTOP_INSANE_MODE)
    from . import city_journeys
    # Where the town search of city buses OTP does not know got to on the page before (city_journeys.py).
    req, city_anchor = city_journeys.take_anchor(req)
    from . import scheduled
    # What replaces trains that day (today's and tomorrow's are kept warm; another date's takes a few seconds once):
    # OTP's time moves for the trains whose replacement bus has its own times (journey_legs.search_gain).
    from . import journey_legs
    day_plan = scheduled.plan_at(req['dateTime'].timestamp(), wait=6, cold=True)
    # A stop abroad only a hand-kept feed has (Trieste): the gateway plans to (from) the town's station, the city bus
    # there is joined below, on every page (KG2 F3).
    hub = city_journeys.hub_only(req)
    plan_req = {**req, hub[0]: hub[1]} if hub else req
    if not req['pageCursor'] and (shift := journey_legs.search_gain(day_plan, plan_req)):
        req = {**req, 'searchShift': shift}
        plan_req = {**plan_req, 'searchShift': shift}
    asked = [0]  # OTP queries this request (shared rules: at most planner.MAX_OTP_QUERIES with the extra searches)

    def counted(timeout, moved=True):
        def query(q, v):
            if asked[0] >= planner.MAX_OTP_QUERIES:
                return {'planConnection': {'edges': [], 'pageInfo': {}, 'routingErrors': []}}  # budget spent: nothing more
            asked[0] += 1
            return otp().query(q, v, timeout=timeout)
        return city_journeys.hub_query(query, req, *hub) if hub and moved else query
    data = planner.plan(plan_req, counted((5, 45)))
    page = planner.page_info(data, plan_req)
    data = planner.bet_on_delays(data, plan_req, counted((5, 20)))
    # Searches OTP cannot fold into one (driving, drive + park + ride, scooters next to bikes, the rider's own bike
    # networks): with what is left of the budget, and cached.
    data = planner.with_extras(data, plan_req, counted((5, 20)), budget=planner.MAX_OTP_QUERIES - asked[0])
    # City buses OTP does not know (Kranj's full timetable, Sevnica, Jesenice): inside a town, and at either end of
    # OTP's connections, with one more search via a town's station when none comes near (within the budget).
    data, city_anchors = city_journeys.add(data, req, city_anchor, counted((5, 20), moved=False), budget=planner.MAX_OTP_QUERIES - asked[0], hub=hub)
    page = city_journeys.mark(page, city_anchors)
    # The funicular and the cable car, only to or from their top (with one more search when it is far from them).
    if not hub:
        from . import lift_journeys
        data = lift_journeys.add(data, req, counted((5, 20), moved=False), budget=planner.MAX_OTP_QUERIES - asked[0])
    errors = (data.get('planConnection') or {}).get('routingErrors') or []
    try:
        alert_list = sources.alerts(language(request))
    except UpstreamError:
        alert_list = []
    result = planner.build_journeys(data, req, alert_list, plan_for=lambda when: scheduled.plan_at(when, wait=6, cold=True))
    result = planner.within_time(result, req)
    # Short lines per leg: the train a bus replaces, a detour or moved stop on the leg's line.
    from . import leg_alerts
    result = leg_alerts.add_notices(result, alert_list, language(request))
    try:  # works on the lines the journey's trains run (zamudil.si)
        from . import zamudil
        days = [datetime.fromisoformat(str(leg['scheduledDeparture']).replace('Z', '+00:00')).date() for j in result for leg in j['legs']
                if leg.get('mode') == 'rail' and leg.get('scheduledDeparture')]
        if days:
            result = leg_alerts.add_work_notices(result, zamudil.works_between(min(days) - timedelta(days=1), max(days) + timedelta(days=1)), language(request))
    except Exception as e:  # the journeys are still useful without them
        logger.warning('Works on the line failed: %r', e)
    if any(leg.get('rental') for j in result for leg in j['legs']):
        from . import sharing
        # E-scooters walk where they may not ride (roads over 50 km/h without a cycle lane, ZPrCP 97.a).
        result = [j for j in (sharing.scooter_rules(j) for j in result) if j is not None]
        # Shared rides: when their free time ends, and a swap at a station along the way when that keeps it free.
        try:
            stations = sources.rentals.get().value
        except UpstreamError:
            stations = []
        result = [sharing.free_periods(j, stations) for j in result]
    if req['maxTransfers'] is not None:
        # OTP's limit counts a stay-seated through-run differently; the rider's count is the one shown.
        result = [j for j in result if j['transferCount'] <= req['maxTransfers']]
    if req['riskMode'] == 'insane':
        result = planner.by_arrival(result)
    if req['showPrices']:
        # The rider's cards (request body only) price this answer and are dropped with it.
        from . import pricing
        result = [pricing.price_journey(j, req['priceProfile'], language(request)) for j in result]
        result = pricing.rank(pricing.member_rides(result, req), req)
    result = planner.often_missing_last(result)  # B1: a bus that often does not run is the last resort
    if not result and errors:
        codes = {e.get('code') for e in errors}
        if codes & {'OUTSIDE_BOUNDS', 'LOCATION_NOT_FOUND'}:
            raise ApiError(422, 'LOCATION_NOT_FOUND', 'A place is outside the area we cover or too far from any street.')
        if 'OUTSIDE_SERVICE_PERIOD' in codes:
            raise ApiError(422, 'OUTSIDE_SERVICE_PERIOD', 'No timetable is published for that date yet.')
    status = 'live' if any(j['freshness'] == 'live' for j in result) else 'scheduled'
    # `wider`: nothing within the usual limits, so these were found as Insane mode would search (journeys.plan).
    return envelope(result, status, used=['otp:timetables', 'gtfs-rt:trip-updates'], source_updated=mapping.iso(time.time()),
                    extra={'page': page, **({'wider': True} if data.get('wider') and result else {})})


@csrf_exempt
@require_POST
@api
def journey_chain(request):
    """A saved trip's next times (chains.py). Its stops come in the body, never in the address the access log keeps."""
    try:
        body = json.loads(request.body or b'{}')
    except (ValueError, RecursionError):
        raise ApiError(422, 'INVALID_REQUEST', 'Expected a JSON body')
    from . import chains
    req, lang = chains.parse_request(body, time.time()), language(request)
    found = chains.cached(req, lang) or bounded(_chain_slots, CHAIN_WAIT)(lambda _: chains.answer(req, lang))(request)
    status = 'live' if any(j['freshness'] == 'live' for j in found['data']) else 'scheduled'
    return envelope(found['data'], status, used=['otp:timetables', 'gtfs-rt:trip-updates'], source_updated=mapping.iso(time.time()),
                    extra={'nextDay': found['nextDay']} if found.get('nextDay') else None)


@require_GET
@api
def weather(request):
    # ARSO's stations now, the same list for everyone (weather.py): the app picks what is near by itself.
    from . import weather as arso
    items = arso.stations()
    updated = mapping.iso(max(s['at'] for s in items)) if items else None
    data = [{**{k: v for k, v in s.items() if k != 'at'}, 'time': mapping.iso(s['at'])} for s in items]
    status = 'live' if items else 'unavailable'
    source = {'id': 'arso:weather', 'name': 'ARSO', 'status': status, 'updatedAt': updated, 'capabilities': ['weather']}
    response = envelope(data, status, source_updated=updated, srcs=[source])
    # An empty list is never kept: the first reading of ARSO's file may be under way right now.
    response['Cache-Control'] = 'public, max-age=300' if items else 'no-store'
    return response


@require_GET
@api
def pricing_catalog(request):
    # Static: the dated tariff file's cards and bike memberships with their regions; cached a day.
    from . import pricing
    response = envelope(pricing.catalog(), 'live', used=['otp:timetables'])
    response['Cache-Control'] = 'public, max-age=86400'
    return response


@require_GET
@api
def alerts(request):
    # Notices in effect now or starting within the horizon. The whole list reaches further than one station's or line's:
    # the app lists what is still to come apart from what is in effect, so it does not bury today's.
    stop_id, route_id = request.GET.get('stopId'), request.GET.get('routeId')
    horizon = time.time() + (ALERT_HORIZON if stop_id or route_id else ALERT_LIST_HORIZON)
    items = [a for a in sources.alerts(language(request)) if a['_from'] <= horizon]
    if stop_id:
        poles = sources.site_poles(stop_id)  # the station page is the whole site, both sides of the road
        routes = sources.stops.get().value['routes']
        serving = set().union(*(routes.get(p, set()) for p in poles), routes.get(stop_id, set()))
        members = {m for p in poles for m in sources.stop_group(p)} | {stop_id}
        items = [a for a in items if members & set(a['stopIds']) or serving & set(a['routeIds'])]
    if route_id:
        items = [a for a in items if route_id in a['routeIds']]
    if request.GET.get('journeyId'):
        items = []  # journeys are not stored; legs carry their own alertIds
    return envelope([mapping.public_alert(a) for a in items], snapshot_status(sources.alerts_raw, 300), used=['otp:alerts', 'sz:notices', 'operator-site:arriva'])


@csrf_exempt
@require_POST
@api
def alert_votes(request, alert_id):
    """Contract 6: "Is this right?" on a detected alert. Anonymous: no location, one vote per alert and device."""
    from . import detected
    try:
        body = json.loads(request.body or b'{}')
    except (ValueError, RecursionError):  # RecursionError: thousands of brackets inside one another
        raise ApiError(422, 'INVALID_REQUEST', 'Expected a JSON body')
    if not isinstance(body, dict):
        raise ApiError(422, 'INVALID_REQUEST', 'Expected a JSON object')
    header = settings.PRESTOP_CLIENT_IP_HEADER
    ip = (request.headers.get(header) if header else None) or request.META.get('REMOTE_ADDR') or ''
    try:
        votes = detected.vote(alert_id, body.get('vote'), body.get('deviceId'), ip)
    except detected.VoteError as e:
        raise ApiError(e.status, e.code, str(e))
    return envelope({'id': alert_id, 'votes': votes}, 'live')


@csrf_exempt
@require_POST
@api
def stats_hello(request):
    """The app's one-time "onboarding done": counts a new user (analytics.hello). No body, nothing stored about who."""
    from . import analytics
    ip = analytics.client_ip(request)
    if ip and settings.PRESTOP_ANALYTICS:
        try:
            analytics.hello(ip, request.headers.get('User-Agent', ''))
        except Exception as e:  # noqa: BLE001 — a lost count is no error for the app
            logger.info('stats hello not counted: %r', e)
    return HttpResponse(status=204)


def _hop(action):
    """Runs a Hop call (hop.py): its own errors become API errors, Redis trouble a retryable 503."""
    import redis
    from . import hop
    try:
        return action(hop)
    except hop.HopError as e:
        raise ApiError(e.status, e.code, str(e))
    except redis.RedisError:
        raise ApiError(503, 'HOP_UNAVAILABLE', 'Hop is not available right now. Please try again.', True)


def _hop_body(request) -> dict:
    from . import hop
    if len(request.body or b'') > hop.MAX_BODY:
        raise ApiError(413, 'TOO_LARGE', 'At most 4 KB.')
    try:
        body = json.loads(request.body or b'{}')
    except (ValueError, RecursionError):  # RecursionError: thousands of brackets inside one another
        raise ApiError(422, 'INVALID_REQUEST', 'Expected a JSON body')
    if not isinstance(body, dict):
        raise ApiError(422, 'INVALID_REQUEST', 'Expected a JSON object')
    return body


def _hop_ip(request) -> str:
    from . import analytics
    return analytics.client_ip(request) or request.META.get('REMOTE_ADDR') or ''


@csrf_exempt
@require_POST
@api
def hop_presence(request):
    """Hop: this device is here (every ~15 s while the app is visible); answers its code and the hops waiting for it."""
    body = _hop_body(request)
    return envelope(_hop(lambda hop: hop.presence(body, _hop_ip(request))), 'live', used=['none'])


@csrf_exempt
@require_POST
@api
def hop_nearby(request):
    """Hop: the phones nearby this device can send to, under tokens only it can use. A POST, so the device id
    stays out of the access log (which records URLs)."""
    body = _hop_body(request)
    return envelope(_hop(lambda hop: hop.nearby(body.get('device') if isinstance(body.get('device'), str) else '')), 'live', used=['none'])


@csrf_exempt
@require_POST
@api
def hop_send(request):
    """Hop: sends an app object (journey, stop, line, vehicle) to a nearby peer or a code."""
    body = _hop_body(request)
    return envelope(_hop(lambda hop: hop.send(body)), 'live', used=['none'])


def _run_ends() -> dict[str, tuple[str, str]]:
    """Route id -> (first stop, last stop) of its runs: the busiest ends (mapping.popular_ends), else the first run's;
    {} without patterns."""
    try:
        runs = sources.patterns.get().value['patterns']
        names = {s['id']: s['name'] for s in sources.stops.get().value['all']}
    except UpstreamError:
        return {}
    by_route: dict[str, list[dict]] = {}
    for p in runs:
        ids = p.get('stops') or []
        if p.get('routeId') and len(ids) > 1 and ids[0] in names:
            by_route.setdefault(p['routeId'], []).append({'tripCount': 1, 'stops': [{'name': names[ids[0]]}, {'name': p.get('last') or names.get(ids[-1], '')}]})
    # A loop (one stop at both ends, Brežice's Modra linija) gets that stop at both ends.
    return {rid: mapping.popular_ends(ps, ('', '')) or (ps[0]['stops'][0]['name'], ps[0]['stops'][1]['name']) for rid, ps in by_route.items()}


@require_GET
@api
def statistics_routes(request):
    from prestop_statistics.models import TripDelay
    q, mode = mapping.fold(request.GET.get('q', '')), request.GET.get('mode')
    ids, run_by = companies.table()['canonical'], operator_filter(request.GET.get('operatorId'))
    since = date.today() - timedelta(days=30)
    measured = set(TripDelay.objects.filter(service_date__gte=since).values_list('route_id', flat=True).distinct())
    items = []
    idle = other_lines.idle(date.today())[0]
    groups = variants.table()  # contract 4: groupId and via
    trains, listed = variants.runs(), sources.routes.get().value
    # A foreign feed's leg of a train is not a line of its own here (statistics are Slovenia's): it is named on the
    # train's entry, so an old link to it still opens the line.
    legs: dict[str, list[str]] = {}
    for rid, run in trains.items():
        if run['head'] != rid and rid in listed:
            legs.setdefault(run['head'], []).append(rid)
    plain = None
    for r in listed.values():
        run = trains.get(r['gtfsId'])
        if run and run['head'] != r['gtfsId']:
            continue
        origin, destination = (run['from'], run['to']) if run else mapping.route_ends(r)
        if not origin or not destination:
            # A feed with neither "A – B" long names nor headsigns (Postojna's "Linija 1"): the ends its runs serve most.
            plain = _run_ends() if plain is None else plain
            origin, destination = plain.get(r['gtfsId']) or (origin or r.get('longName') or '', destination)
        operator = companies.canonical(r.get('agencyId'), ids) or f'{r["gtfsId"].split(":")[0]}:unknown'
        item = {'id': r['gtfsId'], 'name': mapping.route_name(r) or r['gtfsId'], 'operatorId': operator,
                'mode': mapping.mode_of(r.get('mode')), 'origin': origin, 'destination': destination,
                'directions': mapping.route_directions(r), 'qualities': ['observed'], **mapping.city_of(r), **mapping.vehicle_field(r),
                **({'season': r['season']} if r.get('season') else {}),
                **({'outOfSeason': idle[r['gtfsId']]} if r['gtfsId'] in idle else {}),
                **({'legIds': sorted(legs[r['gtfsId']])} if r['gtfsId'] in legs else {}),
                **groups.get(r['gtfsId'], variants.of(r['gtfsId']))}
        # A train is also found by the name a foreign feed gives its stretch abroad ("IR 39" is MV 39).
        also = ' '.join(mapping.route_name(listed[leg]) or '' for leg in item.get('legIds', []))
        if q and q not in mapping.fold(f'{item["name"]} {also} {origin} {destination} {item["via"] or ""}'):
            continue
        if not run_by(item['operatorId']) or (mode and item['mode'] != mode):
            continue
        items.append((item['id'] not in measured, item['operatorId'], item['name'], item))
    items.sort(key=lambda t: t[:3])
    return envelope({'items': [t[3] for t in items], 'cursor': None}, 'live', used=['otp:timetables'])


_scheduled_cache: dict[str, tuple[float, dict]] = {}


def scheduled_trip_counts(route_id: str):
    hit = _scheduled_cache.get(route_id)
    if hit and time.time() - hit[0] < 3600:
        return hit[1]
    data = otp().query('query($id: String!) { route(id: $id) { patterns { directionId trips { activeDates } } } }', {'id': route_id})
    counts: dict = {}
    for p in ((data.get('route') or {}).get('patterns') or []):
        direction = mapping.direction_key(p.get('directionId'))
        for t in p.get('trips') or []:
            for d in t.get('activeDates') or []:
                key = (datetime.strptime(d, '%Y%m%d').date(), direction)
                counts[key] = counts.get(key, 0) + 1
    if len(_scheduled_cache) > 2000:
        _scheduled_cache.clear()
    _scheduled_cache[route_id] = (time.time(), counts)
    return counts


@require_GET
@api
def statistics_daily(request, route_id):
    from prestop_statistics.aggregation import daily_statistics
    try:
        start, end = date.fromisoformat(request.GET['from']), date.fromisoformat(request.GET['to'])
    except (KeyError, ValueError):
        raise ApiError(422, 'INVALID_DATE_RANGE', 'from and to must be YYYY-MM-DD dates')
    if end < start or (end - start).days > 730:
        raise ApiError(422, 'INVALID_DATE_RANGE', 'The range must be ascending and at most 731 days')
    quality = request.GET.get('quality', 'observed')
    if quality not in ('observed', 'inferred', 'predicted'):
        raise ApiError(422, 'INVALID_QUALITY', 'quality must be observed, inferred or predicted')
    direction = request.GET.get('direction', 'all')
    try:
        scheduled = scheduled_trip_counts(route_id)
    except UpstreamError:
        scheduled = None
    days = daily_statistics(route_id, start, end, direction, quality, scheduled)
    collector = _collector_source()
    return envelope(days, collector['status'], used=['otp:timetables'], source_updated=collector['updatedAt'])


# ---------------------------------------------------------------- trips, lines, reliability

MAX_TRIPS = 60
MAX_RELIABILITY = 80
POINT_BUDGET = 40_000  # shape points per response (~0.9 MB of JSON): the app refuses responses over 2 MB
_derived: dict[tuple, tuple[float, object]] = {}


def _memo(key: tuple, ttl: float, load):
    """Small process-local memo for per-route statistics derived from the database."""
    hit = _derived.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    value = load()
    if len(_derived) > 5000:
        _derived.clear()
    _derived[key] = (time.time(), value)
    return value


def typical_segments(route_id: str) -> dict:
    from prestop_statistics.aggregation import typical_segments as load
    return _memo(('segments', route_id), 600, lambda: load(route_id, trips.service_day()))


def _dense(shapes: list[dict]) -> list[dict]:
    """Trips or line variants with their shapes densified, so the app can move vehicles smoothly along them
    (geometry.DENSE_STEP apart, wider when the response would get too big). Copies; cached values stay as they are."""
    step = max(geometry.DENSE_STEP, sum(s.get('length') or 0 for s in shapes) / POINT_BUDGET)
    rail = max(step, geometry.RAIL_DENSE_STEP)
    return [{**s, 'geometry': geometry.densify(s['geometry'], rail if s.get('mode') == 'rail' else step)} if s.get('geometry') else s for s in shapes]


def _typical(entry: dict) -> dict:
    """{'typical': {"from>to": s}, 'dwells': {stopId: learned}} for build_trip: the running and dwell times learned
    for the trip's route on its kind of day at its hour (prestop_statistics.learned), backed off to the route's
    plain 21-day medians."""
    # A synthetic replacement bus shares the train's route and stops, not its running times.
    if entry['static'].get('synthetic'):
        return {'typical': {}, 'dwells': {}}
    from prestop_statistics import learned
    from prestop_statistics.aggregation import day_kind
    route = entry['static']['routeId']
    first = min(entry['times'], key=lambda s: s['stopPosition'], default=None)
    hour = (first['scheduledDeparture'] // 3600) if first else 12
    segments, dwells = learned.lookup(route, day_kind(entry['serviceDate']), hour)
    return {'typical': {**typical_segments(route), **segments}, 'dwells': dwells}


def _ids_param(request, name: str, limit: int) -> list[str]:
    ids = [i for i in dict.fromkeys((request.GET.get(name) or '').split(',')) if i.strip()]
    if not ids:
        raise ApiError(422, 'INVALID_IDS', f'{name} is required as a comma-separated list')
    if len(ids) > limit:
        raise ApiError(422, 'INVALID_IDS', f'At most {limit} ids per request')
    return ids


def _day_param(request):
    raw = request.GET.get('date')
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise ApiError(422, 'INVALID_DATE', 'date must be YYYY-MM-DD')


@require_GET
@api
def trip_list(request):
    ids = _ids_param(request, 'ids', MAX_TRIPS)
    geometry = request.GET.get('geometry', '1') != '0'
    legs = trips.leg_ids(ids, _day_param(request) or datetime.now(trips.LJUBLJANA).date())
    found = trips.load_trips(list(dict.fromkeys(legs.values())), _day_param(request))
    asked = {}  # the loaded trip -> the ids it was asked for by
    for trip_id, leg in legs.items():
        asked.setdefault(leg, []).append(trip_id)
    data = [trips.build_trip(found[t], geometry=geometry, **_typical(found[t])) for t in asked if t in found]
    data = [t for t in data if not _is_ghost(t)]  # B1: listed but almost never runs, until live data for it comes
    _with_observed(data, found)
    _with_replaced(data)
    drawn = time.monotonic() + trips.ROAD_WAIT
    lines = {} if geometry else {t: found[t]['static'].get('geometry') for t in found}  # for the distances, not sent
    data = _dense([trips.whole_trip(t, deadline=drawn, line=lines.get(t['id'])) for t in data])
    data = [{**t, 'id': trip_id} for t in data for trip_id in asked[t['id']]]
    status = 'live' if any(t['realtime'] for t in data) else 'scheduled'
    return envelope(data, status, used=['otp:timetables', 'gtfs-rt:trip-updates'], source_updated=mapping.iso(time.time()))


@require_GET
@api
def trip_detail(request, trip_id):
    leg = trips.leg_ids([trip_id], _day_param(request) or datetime.now(trips.LJUBLJANA).date())[trip_id]
    found = trips.load_trips([leg], _day_param(request)).get(leg)
    if not found:
        raise ApiError(404, 'TRIP_NOT_FOUND', 'This trip is not in the current timetable.')
    data = trips.build_trip(found, **_typical(found))
    if _is_ghost(data):
        raise ApiError(404, 'TRIP_NOT_RUNNING', 'This bus is in the timetable but almost never runs.')
    _with_observed([data], {leg: found})
    _with_replaced([data])
    [data] = _dense([trips.whole_trip(data)])
    data = {**data, 'id': trip_id}
    return envelope(data, 'live' if data['realtime'] else 'scheduled', used=['otp:timetables', 'gtfs-rt:trip-updates'], source_updated=mapping.iso(time.time()))


def _with_replaced(data: list[dict]) -> None:
    """Each train's stretches that a replacement bus runs instead that day (`replacedSections`)."""
    from . import replacement, scheduled
    for trip in data:
        if trip['mode'] != 'rail' or not trip['stops']:
            continue
        try:
            plan = scheduled.plan_at(replacement._epoch(trip['stops'][0]['scheduledDeparture']), wait=3)
            sections = replacement.trip_sections(trip, plan)
            connecting = replacement.connecting_buses(trip, plan)
        except Exception as e:  # The trip is still useful without them.
            logger.warning('Replaced sections failed: %r', e)
            continue
        if sections:
            trip['replacedSections'] = sections
        if connecting:
            trip['connectingBuses'] = connecting


def _with_observed(data: list[dict], found: dict[str, dict]) -> None:
    """Each stop's delay as the collector observed it once passed (null: never observed, not zero)."""
    from prestop_statistics.aggregation import observed_trip_delays
    try:
        observed = observed_trip_delays([(trip['id'], found[trip['id']]['serviceDate']) for trip in data])
    except Exception as e:  # The trips are still useful without their history.
        logger.warning('Observed delays failed: %r', e)
        return
    for trip in data:
        entry = found[trip['id']]
        delays = observed.get((trip['id'], entry['serviceDate']), {})
        # Stops in order; a loop line visits a stop twice, each visit with its own sequence.
        positions: dict[str, list[int]] = {}
        for stop in entry['static']['stops']:
            positions.setdefault(stop['stopId'], []).append(stop['position'])
        for stop in trip['stops']:
            queue = positions.get(stop['stopId']) or [None]
            position = queue.pop(0) if len(queue) > 1 else queue[0]
            stop['observedDelaySeconds'] = delays.get(str(position)) if position is not None else None
        _with_carried(trip['stops'])
        _with_carried_outside(trip)


def _with_carried(stops: list[dict]) -> None:
    """A stop the vehicle surely passed (a later stop has an observed delay) but with none of its own gets
    `carriedDelaySeconds`: the delay of the last observed stop before it (or, before the first one, of that first one),
    shown as estimated. Stops after the last observed one get none: the live estimate covers them."""
    seen = [i for i, s in enumerate(stops) if s.get('observedDelaySeconds') is not None]
    if not seen:
        return
    carried = stops[seen[0]]['observedDelaySeconds']
    for stop in stops[:seen[-1]]:
        if stop.get('observedDelaySeconds') is not None:
            carried = stop['observedDelaySeconds']
        else:
            stop['carriedDelaySeconds'] = carried


def _with_carried_outside(trip: dict) -> None:
    """`_with_carried` for an international train's stops outside Slovenia (`stopsBefore`, `stopsAfter`), over its whole
    run: a stop with no delay of its own that it surely passed (a later stop, here or abroad, has a measured one) gets
    `carriedDelaySeconds`, the last measured delay before it, or before the first one, that first one's. No official
    source gives delays abroad, and the feed reports none for some legs (from Zagreb: every stop a bulk 0), so this is
    an estimate. Only kept measurements count (`observedDelaySeconds`; a live figure ahead is a forecast). Never a 0:
    an on-time border station says nothing about the train abroad. Stops in Slovenia are left as `_with_carried` had them."""
    zones = (trip.get('stopsBefore') or [], trip['stops'], trip.get('stopsAfter') or [])
    if not zones[0] and not zones[2]:
        return
    run = [(zone is not trip['stops'], stop) for zone in zones for stop in zone]
    seen = [i for i, (_, s) in enumerate(run) if s.get('observedDelaySeconds') is not None]
    if not seen:
        return
    carried = run[seen[0]][1]['observedDelaySeconds']
    for outside, stop in run[:seen[-1]]:
        if stop.get('observedDelaySeconds') is not None:
            carried = stop['observedDelaySeconds']
        elif outside and carried and stop.get('delaySeconds') is None:
            stop['carriedDelaySeconds'] = carried


@require_GET
@api
def line_detail(request, route_id):
    line = trips.load_line(route_id, _day_param(request))
    if not line:
        raise ApiError(404, 'LINE_NOT_FOUND', 'This line is not in the current timetable.')
    line = without_ghosts(_with_final_delays(line))
    # Contract 4: the line's group, what sets it apart, and the other variants of the group.
    grouped = {**variants.of(line['id']), 'variants': variants.siblings(line['id'])}
    patterns = line['patterns']
    extra = {}
    if line.get('mode') == 'rail' and line.get('vehicle') not in mapping.OWN_WAY:
        patterns = _one_way(line['id'], patterns)
        patterns = _with_sibling_trains(line['id'], patterns, variants.same_way(line['id']), _day_param(request))
        if back := variants.way_back(line['id']):
            extra['reverse'] = back
        patterns = _with_sibling_delays(line['id'], patterns, date.fromisoformat(line['serviceDate']))
        runs = _replaced_runs(patterns, date.fromisoformat(line['serviceDate']))
        if runs is not None:
            extra['replacedRuns'] = runs
        if not line.get('replacement'):  # to the train's real first and last station, as its trip page (K1)
            line, patterns = trips.whole_line(line, patterns, date.fromisoformat(line['serviceDate']))
    extra.update(other_lines.line_extra(line, date.today(), date.fromisoformat(line['serviceDate'])))
    return envelope({**line, **grouped, 'patterns': _dense(patterns), **extra}, 'scheduled', used=['otp:timetables'])


def _is_ghost(trip: dict) -> bool:
    """A direct link to a bus trip that almost never runs (gps_habit.trip_verdict, B1), with no live data for it."""
    if trip.get('mode') == 'rail' or not trip.get('stops') or gps_habit.ghost_mode() == 'off':
        return False
    day = date.fromisoformat(trip['serviceDate'])
    began = supplement.day_start(day)  # start times count from here
    start = round(datetime.fromisoformat(trip['stops'][0]['scheduledDeparture']).timestamp() - began)
    direction = int(trip['directionId']) if trip.get('directionId') in ('0', '1') else None
    return gps_habit.trip_verdict(trip.get('operatorId'), trip.get('routeName'), direction, start, day, bool(trip.get('realtime'))) == 'ghost'


def without_ghosts(line: dict, updates: Optional[dict] = None) -> dict:
    """The line screen's departures through gps_habit.trip_verdict (B1): a trip that almost never runs is left out
    until live data for it comes, one that often does not run gets `oftenMissing`. The cached line is not changed."""
    if gps_habit.ghost_mode() == 'off' or line.get('mode') == 'rail':
        return line
    if updates is None:
        from . import trainlive
        updates = trainlive.trip_updates()
    day = date.fromisoformat(line['serviceDate'])
    began = supplement.day_start(day)  # start times count from here
    patterns = []
    for p in line['patterns']:
        direction = int(p['directionId']) if p.get('directionId') in ('0', '1') else None
        kept = []
        for d in p.get('departures') or []:
            start = round(datetime.fromisoformat(d['departure']).timestamp() - began)
            v = gps_habit.trip_verdict(line.get('operatorId'), line.get('name'), direction, start, day, d['tripId'] in updates)
            if v != 'ghost':
                kept.append({**d, 'oftenMissing': True} if v == 'irregular' else d)
        changed = kept != (p.get('departures') or [])
        patterns.append({**p, 'departures': kept, 'tripCount': len(kept)} if changed else p)
    return {**line, 'patterns': patterns}


def _replaced_runs(patterns: list[dict], day: date) -> Optional[list[dict]]:
    """The line's runs that day a bus runs instead of (replacement.replaced_runs); None while that day's plan is not
    worked out (the app then shows the runs as trains)."""
    from . import replacement, scheduled
    try:
        plan = scheduled.day_plan(day, wait=8)
        return replacement.replaced_runs(plan, [d for p in patterns for d in p.get('departures') or []]) if plan else None
    except Exception as e:  # the line is still useful without them
        logger.warning('Replaced runs failed: %r', e)
        return None


SIBLING_TRAINS = 40


def _one_way(route_id: str, patterns: list[dict]) -> list[dict]:
    """variants.one_way for a route of the loaded timetable; a route that is no train of it keeps its patterns."""
    run = variants.runs().get(route_id)
    return variants.one_way(run, patterns) if run else patterns


def _with_sibling_trains(route_id: str, patterns: list[dict], siblings: list[str], day) -> list[dict]:
    """A train's line lists every train going its way (variants.same_way) by departure, not by the way each takes: a
    sibling's departures join the pattern ending at the same stop, else the busiest one (another way there, or its
    stretch in Slovenia ends elsewhere), marked with their own `routeId`."""
    others = siblings[:SIBLING_TRAINS]
    if not others or not patterns:
        return patterns
    patterns = [{**p, 'departures': [{**d, 'routeId': route_id} for d in p.get('departures') or []]} for p in patterns]
    by_end = {p['stops'][-1]['name']: p for p in patterns if p.get('stops')}
    for rid in others:
        try:
            other = trips.load_line(rid, day)
        except Exception as e:  # The line is still useful with its own trains only.
            logger.warning('Sibling train %s failed: %r', rid, e)
            continue
        for p in _one_way(rid, (other or {}).get('patterns') or []):
            target = (by_end.get(p['stops'][-1]['name']) if p.get('stops') else None) or patterns[0]
            added = [{**d, 'routeId': rid} for d in p.get('departures') or []]
            target['departures'] += added
            target['tripCount'] = target.get('tripCount', 0) + sum(not d.get('continued') for d in added)  # "3 trips today": as many as the pills
    for p in patterns:
        p['departures'].sort(key=lambda d: d['departure'])
    return patterns


def _with_final_delays(line: dict) -> dict:
    """Departures that already ran carry the delay last observed on them (absent: never observed)."""
    from prestop_statistics.aggregation import final_observed_delays
    day = date.fromisoformat(line['serviceDate'])
    try:
        final = _memo(('final', line['id'], day), 60, lambda: final_observed_delays(line['id'], day))
    except Exception as e:
        logger.warning('Final delays failed: %r', e)
        return line
    if not final:
        return line
    # The cached line is shared: copy the patterns instead of writing into them.
    patterns = [{**p, 'departures': [{**d, 'observedDelaySeconds': final[d['tripId']]} if d['tripId'] in final else d for d in p.get('departures') or []]} for p in line['patterns']]
    return {**line, 'patterns': patterns}


def _with_sibling_delays(route_id: str, patterns: list[dict], day: date) -> list[dict]:
    """`_with_final_delays` for the departures `_with_sibling_trains` added, all of them in one query."""
    from prestop_statistics.aggregation import final_delays_of
    ids = sorted({d['tripId'] for p in patterns for d in p.get('departures') or [] if d.get('routeId', route_id) != route_id})
    if not ids:
        return patterns
    try:
        final = _memo(('final-siblings', route_id, day), 60, lambda: final_delays_of(ids, day))
    except Exception as e:
        logger.warning('Sibling delays failed: %r', e)
        return patterns
    return [{**p, 'departures': [{**d, 'observedDelaySeconds': final[d['tripId']]} if d['tripId'] in final else d for d in p.get('departures') or []]} for p in patterns]


@require_GET
@api
def statistics_reliability(request):
    from prestop_statistics.aggregation import route_reliability
    ids = _ids_param(request, 'routeIds', MAX_RELIABILITY)
    today = trips.service_day()
    data = [_memo(('reliability', r, today), 600, lambda r=r: route_reliability(r, today)) for r in ids]
    collector = _collector_source()
    return envelope(data, collector['status'], used=['otp:timetables'], source_updated=collector['updatedAt'])


# ---------------------------------------------------------------- SŽ trains and the statistics overview (F7)

TRAIN_NUMBER = re.compile(r'^\d{1,6}$')


def _number_param(number: str) -> str:
    number = (number or '').lstrip('0')
    if not TRAIN_NUMBER.match(number):
        raise ApiError(422, 'INVALID_TRAIN', 'A train number is 1 to 6 digits')
    return number


def _days_param(request, default: int = 30) -> int:
    from . import trains
    try:
        days = int(request.GET.get('days') or default)
    except ValueError:
        raise ApiError(422, 'INVALID_DAYS', 'days must be a whole number')
    if not 1 <= days <= trains.MAX_DAYS:
        raise ApiError(422, 'INVALID_DAYS', f'days must be 1 to {trains.MAX_DAYS}')
    return days


@require_GET
@api
def train_detail(request, number):
    from . import scheduled, trains
    number = _number_param(number)
    day = _day_param(request) or scheduled.service_day()
    data = trains.train(number, day, language(request))
    if not data:
        raise ApiError(404, 'TRAIN_NOT_FOUND', 'No train with this number runs that day.')
    status = 'live' if data['vehicle'] or (data['trip'] or {}).get('realtime') else 'scheduled'
    return envelope(data, status, used=['otp:timetables', 'gtfs-rt:trip-updates', 'sz:live', 'sz:delays'], source_updated=mapping.iso(time.time()))


@require_GET
@api
def rail_works(request):
    """Works on railway lines in effect on any day from `from` to `to` (default today; at most 14 days ahead), from
    zamudil.si's maintenance copy (polled hourly). Empty while it never answered."""
    from . import scheduled, zamudil
    today = scheduled.service_day()
    first = _day_param_named(request, 'from') or today
    last = _day_param_named(request, 'to') or first
    if last < first or (last - first).days > zamudil.WORKS_AHEAD or last > today + timedelta(days=zamudil.WORKS_AHEAD):
        raise ApiError(422, 'INVALID_DATES', f'from..to must be in order, at most {zamudil.WORKS_AHEAD} days and at most {zamudil.WORKS_AHEAD} days ahead')
    return envelope(zamudil.works_between(first, last), 'scheduled', used=[zamudil.works_source()])


@require_GET
@api
def rail_lines(request):
    """The railway lines with a train in the coming week, each stretch of track once (raillines.py)."""
    from . import raillines
    response = envelope(raillines.network.get().value, 'scheduled', used=['otp:timetables'])
    response['Cache-Control'] = 'public, max-age=1800'
    return response


def _day_param_named(request, name: str):
    raw = request.GET.get(name)
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise ApiError(422, 'INVALID_DATE', f'{name} must be YYYY-MM-DD')


@require_GET
@api
def other_lines_view(request):
    """The coast boat, the funicular, the cable car and the car train, for the map (other_lines.py)."""
    response = envelope(other_lines.map_lines(date.today()), 'scheduled', used=['otp:timetables'])
    response['Cache-Control'] = 'public, max-age=1800'
    return response


@require_GET
@api
def train_history(request, number):
    from . import scheduled, trains
    number, days = _number_param(number), _days_param(request)
    today = scheduled.service_day()  # kept an hour; a new night's rows (the latest rollup day) start a new one
    data = _memo(('train-history', number, days, today, trains.latest_rollup()), trains.TRENDS_TTL, lambda: trains.history(number, days, today))
    collector = _collector_source()
    return envelope(data, collector['status'], used=['otp:timetables'], source_updated=collector['updatedAt'])


@require_GET
@api
def statistics_overview(request):
    from . import buses, scheduled, trains
    data = {**trains.overview(scheduled.service_day()), 'buses': buses.now()}
    try:  # the dashed curve beside the live one: the page stands without it
        from prestop_statistics import usual
        found = usual.usual(scheduled.service_day(), datetime.now(usual.LOCAL).hour)
        if found:
            data['usual'] = found
        week = usual.week(scheduled.service_day())
        if week:
            data['week'] = week
    except Exception as e:  # noqa: BLE001 - the cache or the database away
        logger.warning('No usual day for the overview: %r', e)
    return envelope(data, snapshot_status(sources.positions, 60), used=['gtfs-rt:trip-updates', 'sz:live', 'sz:delays'], source_updated=mapping.iso(time.time()))


@require_GET
@api
def statistics_buses(request):
    """Every line but SŽ's trains over the last 7, 30 or 90 days from the nightly RouteDay rows (bus_rollup.py)."""
    from . import buses, scheduled
    days = _days_param(request, 30)
    if days not in buses.TREND_DAYS:
        raise ApiError(422, 'INVALID_DAYS', 'days must be 7, 30 or 90')
    data = buses.trends_cached(days, scheduled.service_day())
    collector = _collector_source()
    return envelope(data, collector['status'], used=['gtfs-rt:trip-updates'], source_updated=collector['updatedAt'])


@require_GET
@api
def statistics_departure(request):
    """One bus departure (the line, direction and first time of `tripId`) on each of the last days."""
    from . import buses, scheduled
    trip_id = (request.GET.get('tripId') or '').strip()
    if not trip_id or len(trip_id) > 200:
        raise ApiError(422, 'INVALID_TRIP', 'tripId is required')
    days = _days_param(request)
    data = _memo(('departure', trip_id, days), 600, lambda: buses.departure(trip_id, days, scheduled.service_day()))
    if not data:
        raise ApiError(404, 'NO_STATISTICS', 'Nothing is known about this departure yet.')
    collector = _collector_source()
    return envelope(data, collector['status'], used=['gtfs-rt:trip-updates'], source_updated=collector['updatedAt'])


@require_GET
@api
def statistics_stations(request):
    """The busiest stations (`mode` rail) or bus stops (`mode` bus) of the last days, or those matching `q`."""
    from . import buses, scheduled
    mode = request.GET.get('mode', 'bus')
    if mode not in ('rail', 'bus'):
        raise ApiError(422, 'INVALID_MODE', 'mode must be rail or bus')
    data = buses.station_list(mode, request.GET.get('q', '')[:80], scheduled.service_day())
    collector = _collector_source()
    return envelope(data, collector['status'], used=['otp:timetables'], source_updated=collector['updatedAt'])


@require_GET
@api
def statistics_trains(request):
    """All SŽ trains over the last 7, 30 or 90 days from the nightly rollups (spec 2026-10-31 H2), kept an hour and
    rebuilt by the warmer right after the night's rollup."""
    from . import scheduled, trains
    days = _days_param(request, 30)
    if days not in trains.TREND_DAYS:
        raise ApiError(422, 'INVALID_DAYS', 'days must be 7, 30 or 90')
    data = trains.trends_cached(days, scheduled.service_day())
    collector = _collector_source()
    return envelope(data, collector['status'], used=['otp:timetables'], source_updated=collector['updatedAt'])


@require_GET
@api
def station_statistics(request, stop_id):
    from . import scheduled, trains
    days = _days_param(request)
    mode = request.GET.get('mode', 'rail')  # 'bus': the stop's buses (bus_rollup.py)
    if mode not in ('rail', 'bus'):
        raise ApiError(422, 'INVALID_MODE', 'mode must be rail or bus')
    members = sorted(set(sources.stop_group(stop_id, wait=True)) | {stop_id})
    data = _memo(('station-stats', tuple(members), days, mode), 600, lambda: trains.station(members, days, scheduled.service_day(), mode))
    if not data:
        raise ApiError(404, 'NO_STATISTICS', 'No statistics for this stop yet.')
    collector = _collector_source()
    return envelope({**data, 'stopId': stop_id}, collector['status'], used=['otp:timetables'], source_updated=collector['updatedAt'])
