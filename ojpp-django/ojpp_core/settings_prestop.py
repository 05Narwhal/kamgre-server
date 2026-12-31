"""Prestop overlay on the upstream OJPP settings.

Upstream `settings.py` is left untouched. This overlay lets the server start
without NAP/IJPP credentials (only the public GTFS mirror and the public LPP
proxy are used locally), reads a database port, and registers Prestop apps.
"""
import os
import sys

# Upstream splits IJPP_LOGIN on ':' and reads LPP_API_KEY at import time.
# Feeds that need them stay unconfigured until real credentials are provided.
os.environ.setdefault('IJPP_LOGIN', ':')
os.environ.setdefault('LPP_API_KEY', '')

from ojpp_core.settings import *  # noqa: E402,F401,F403
from ojpp_core.settings import env, root, INSTALLED_APPS, DATABASES, CORS_ALLOWED_ORIGINS, MIDDLEWARE  # noqa: E402

DATABASES['default']['PORT'] = env('POSTGRES_PORT', default='5432')

# Parallel lane worktrees (scripts/lanes, e.g. prestop-si-wt/kg1-t) share one local Postgres: each checkout other than the
# main one gets its own test database, so one lane's test run never drops another's. The main checkout keeps Django's default.
_checkout = os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))
if _checkout != 'prestop-si':
    DATABASES['default']['TEST'] = {'NAME': 'test_%s_%s' % (DATABASES['default']['NAME'], ''.join(c if c.isalnum() else '_' for c in _checkout))}

INSTALLED_APPS = ['prestop_data', 'prestop_api', 'prestop_statistics', 'prestop_push', *INSTALLED_APPS]

# Load shedding for /api/v1 so a public server stays inside its free outbound allowance
# (prestop_api/traffic.py). Off locally; the production settings turn it on.
# ETag + 304 for every GET (request budget, spec N16): a client that already holds an unchanged answer (the country's stops, the
# alerts, the rail lines) is sent a header instead of the body, which is what the egress allowance is spent on. Inside the guard,
# so a refused visitor never reaches it; outside CORS/Common, so the validator covers the final headers. StableEtagMiddleware
# (prestop_api/etag.py) is inside it, so the ETag is set before ConditionalGet looks: the body minus its `generatedAt` second.
MIDDLEWARE = [MIDDLEWARE[0], 'prestop_api.analytics.AnalyticsMiddleware', 'prestop_api.traffic.TrafficGuardMiddleware',
              'django.middleware.http.ConditionalGetMiddleware', 'prestop_api.etag.StableEtagMiddleware', *MIDDLEWARE[1:]]
# Usage counts in Redis, flushed to Postgres by the collector (prestop_api/analytics.py); off under manage.py test.
PRESTOP_ANALYTICS = 'test' not in sys.argv[1:2] and env.bool('PRESTOP_ANALYTICS', default=True)
PRESTOP_ANALYTICS_REDIS_URL = env('PRESTOP_ANALYTICS_REDIS_URL', default='')
# Hop's presence and messages (prestop_api/hop.py); empty uses the cache's Redis.
PRESTOP_HOP_REDIS_URL = env('PRESTOP_HOP_REDIS_URL', default='')
PRESTOP_TRAFFIC_GUARD = env.bool('PRESTOP_TRAFFIC_GUARD', default=False)
# Header with the visitor's IP set by the trusted proxy (CF-Connecting-IP); empty uses REMOTE_ADDR.
PRESTOP_CLIENT_IP_HEADER = env('PRESTOP_CLIENT_IP_HEADER', default='')
# Directory where the egress guard writes `busy` / `stopped`; empty disables those checks.
PRESTOP_TRAFFIC_STATE_DIR = env('PRESTOP_TRAFFIC_STATE_DIR', default='')
PRESTOP_TRAFFIC_PER_MINUTE = env.int('PRESTOP_TRAFFIC_PER_MINUTE', default=1200)
PRESTOP_TRAFFIC_MAX_ACTIVE = env.int('PRESTOP_TRAFFIC_MAX_ACTIVE', default=3000)
PRESTOP_TRAFFIC_HOURLY_MB = env.int('PRESTOP_TRAFFIC_HOURLY_MB', default=30000)
# JSON file `{message: {sl, en}, until}` that push.sh writes shortly before a deploy restarts the API;
# /health reports it as `maintenance` so the app can say the server is updating. Empty disables it.
PRESTOP_MAINTENANCE_FILE = env('PRESTOP_MAINTENANCE_FILE', default='')

ROOT_URLCONF = 'ojpp_core.urls_prestop'

# Upstream's admin uses django-ckeditor, which warns on every command about the bundled
# CKEditor 4. The editor only appears in OJPP's admin, not in the Prestop API.
SILENCED_SYSTEM_CHECKS = ['ckeditor.W001']

CORS_ALLOWED_ORIGINS = [
    *CORS_ALLOWED_ORIGINS,
    'http://localhost:5173',
    'http://127.0.0.1:5173',
]

# Public, credential-free GTFS mirror maintained by the OJPP authors.
PRESTOP_GTFS_MIRROR = env('PRESTOP_GTFS_MIRROR', default='http://gtfs.derp.si/')
PRESTOP_GTFS_DIR = env('PRESTOP_GTFS_DIR', default=str(root / 'data/gtfs'))
# Addresses and institutions of our own (searchindex.py), beside the GTFS folder; `manage.py search_index` builds it.
PRESTOP_SEARCH_INDEX = '' if 'test' in sys.argv[1:2] else env('PRESTOP_SEARCH_INDEX', default=str(Path(PRESTOP_GTFS_DIR).parent / 'search' / 'search.sqlite'))

# Upstream jobs run by `manage.py run_ingestion`. NAP/IJPP jobs need B2B credentials
# and the generated NeTEx/SIRI bindings, so they are not enabled by default.
PRESTOP_INGESTION_JOBS = env.list('PRESTOP_INGESTION_JOBS', default=[
    'lpp_update_locations',
    'prestop_refresh_gtfs',
])

# Live data for /api/v1 (prestop_api): the public OpenTripPlanner and combined
# GTFS-Realtime feeds run by the OJPP authors, the same sources brezavta.si uses.
PRESTOP_OTP_URLS = env.list('PRESTOP_OTP_URLS', default=[
    'https://otp.ojpp-gateway.derp.si/otp/gtfs/v1',
    'http://otp1.ojpp-gateway.derp.si/otp/gtfs/v1',
    'http://otp2.ojpp-gateway.derp.si/otp/gtfs/v1',
])
PRESTOP_RT_VEHICLES_URL = env('PRESTOP_RT_VEHICLES_URL', default='https://rt.gtfs.ijpp.prometko.si/combined/rt/vl')
PRESTOP_RT_TRIP_UPDATES_URL = env('PRESTOP_RT_TRIP_UPDATES_URL', default='https://rt.gtfs.ijpp.prometko.si/combined/rt/tu?type=json')
# The Kranj city buses' full timetable from the operator (Ridango), read instead of OTP's broken copy
# (prestop_api/supplement.py); '' turns it off.
PRESTOP_KRANJ_GTFS_URL = '' if 'test' in sys.argv[1:2] else env('PRESTOP_KRANJ_GTFS_URL', default='https://kranj-avl-prod.ridango.cloud/data/gtfs/v2/gtfs.zip')
# City bus timetables kept by hand in prestop_api/data/gtfs/<feedId>/ (read like the Kranj file).
PRESTOP_LOCAL_GTFS = False if 'test' in sys.argv[1:2] else env.bool('PRESTOP_LOCAL_GTFS', default=True)
# ARSO's automatic weather stations for the 3D map (prestop_api/weather.py); '' turns it off.
PRESTOP_WEATHER_URL = '' if 'test' in sys.argv[1:2] else env('PRESTOP_WEATHER_URL', default='https://meteo.arso.gov.si/uploads/probase/www/observ/surface/text/sl/observationAms_si_latest.xml')
PRESTOP_PELIAS_URL =env('PRESTOP_PELIAS_URL', default='http://pelias.ojpp.derp.si/v1')
PRESTOP_PHOTON_URL = env('PRESTOP_PHOTON_URL', default='https://photon.komoot.io/api/')
# SŽ sources are URL lists (comma-separated in the env, tried in order, the last one that answered first;
# upstream.Mirrors): derp-si's sz-platform-scraper under its two host names, then older services. '' turns one off.
# docs/research/2026-10-26-sz-source-chain.md lists who runs what.
SZ_SCRAPER = ('http://sz-platform-scraper.coolify.pve.si:12669', 'http://l10wspc3n0hqslvh6xuyd8la.141.255.217.12.sslip.io:12669')
# SŽ live trains: delay, next station, coordinates (prestop_api/sz.py).
PRESTOP_SZ_LIVE_URL = [] if 'test' in sys.argv[1:2] else env.list('PRESTOP_SZ_LIVE_URL', default=[f'{h}/active_trains' for h in SZ_SCRAPER] + ['https://api.modra.ninja/sz/lokacije'])
# SŽ's delay table: actual and predicted delays, arrival or departure (prestop_api/sz.py).
PRESTOP_SZ_DELAYS_URL = [] if 'test' in sys.argv[1:2] else env.list('PRESTOP_SZ_DELAYS_URL', default=[f'{h}/delays' for h in SZ_SCRAPER])
# ijpp-rt's own SŽ trip updates, a second path that skips the combined aggregator (gtfs-rt-aggregator providers/ijpp.js).
PRESTOP_SZ_RT_URL = [] if 'test' in sys.argv[1:2] else env.list('PRESTOP_SZ_RT_URL', default=['http://jckcw4scco8wgo80c804gg0k.141.255.217.12.sslip.io/data/raw/sz/rt/trip-updates?type=json'])
# SŽ track numbers announced today (prestop_api/tracks.py); off: trains show their usual track from data/sz_tracks.json.
PRESTOP_SZ_TRACKS_URL = [] if 'test' in sys.argv[1:2] else env.list('PRESTOP_SZ_TRACKS_URL', default=[f'{h}/train_data' for h in SZ_SCRAPER])
# Each train's usual track per station (prestop_api/tracks.py); empty: the copy checked in with the app.
PRESTOP_SZ_USUAL_TRACKS_FILE = '' if 'test' in sys.argv[1:2] else env('PRESTOP_SZ_USUAL_TRACKS_FILE', default='')
# Each train's usual type, learned from the class lists and used while a day's list lacks it (prestop_api/usual_sets.py,
# `manage sz_train_sets`; by default the copy checked in with the app); '': off.
PRESTOP_SZ_TRAIN_SETS_FILE = '' if 'test' in sys.argv[1:2] else env('PRESTOP_SZ_TRAIN_SETS_FILE', default=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'prestop_api', 'data', 'sz_train_sets.json'))
# zamudil.si (allowed by its author 2026-10-27, source named, our User-Agent): SŽ's notices per service date, the
# planned class of each train and the works on the lines (prestop_api/zamudil.py). Its notices go first, before
# PRESTOP_SZ_NOTICES_URL. The last good copy of each endpoint and date is kept in PRESTOP_ZAMUDIL_DIR, which the API's
# workers and szpdf_sync share; '' keeps copies in memory only.
PRESTOP_ZAMUDIL_URL = [] if 'test' in sys.argv[1:2] else env.list('PRESTOP_ZAMUDIL_URL', default=['https://api.zamudil.si/api'])
PRESTOP_ZAMUDIL_DIR = '' if 'test' in sys.argv[1:2] else env('PRESTOP_ZAMUDIL_DIR', default=str(root / 'data/zamudil'))
# SŽ disruption notices with their HTML (map links of replacement stops; see prestop_api/closures.py), read when
# zamudil.si has no copy; the last good notices are kept on disk.
PRESTOP_SZ_NOTICES_URL = [] if 'test' in sys.argv[1:2] else env.list('PRESTOP_SZ_NOTICES_URL', default=['https://api.modra.ninja/sz/ovire_raw?lang=sl'])
# The last good notices, so a restart while every notices URL fails keeps today's closures (closures.py).
PRESTOP_SZ_NOTICES_FILE = '' if 'test' in sys.argv[1:2] else env('PRESTOP_SZ_NOTICES_FILE', default=str(root / 'data/sz-notices.json'))
# SŽ closure days kept for the ghost-trip rule (prestop_api/gps_habit.py, `manage gps_habit --learn`).
PRESTOP_GHOST_FILE = '' if 'test' in sys.argv[1:2] else env('PRESTOP_GHOST_FILE', default=str(root / 'data/ghost-closures.json'))
# Listed buses that almost never run: hide (removed everywhere until live data comes) | mark (shown as "often doesn't
# run") | off (shown as listed). Measured on prod 11-24 Nov: no false hides (spec 2026-11-25 B1).
GHOST_TRIPS = env('PRESTOP_GHOST_TRIPS', default='hide')
# SŽ's own RSS (its "Obvestila za potnike"; no bot check): every post in effect, and the timetables they link ahead.
PRESTOP_SZ_NEWS_URL = [] if 'test' in sys.argv[1:2] else env.list('PRESTOP_SZ_NEWS_URL', default=['https://potniski.sz.si/feed/?category_name=obvestila-za-potnike'])
# Arriva's posts read elsewhere and uploaded (manage.py arriva_notices, `yarn server:update`), for when its site blocks the server.
PRESTOP_ARRIVA_UPLOAD_FILE = '' if 'test' in sys.argv[1:2] else env('PRESTOP_ARRIVA_UPLOAD_FILE', default=str(root / 'data/arriva-posts.json'))
# SŽ's list of disruptions as last saved from a browser and uploaded (sz_list.py).
PRESTOP_SZ_LIST_FILE = '' if 'test' in sys.argv[1:2] else env('PRESTOP_SZ_LIST_FILE', default=str(root / 'data/sz-list.json'))
# Our own reader of SŽ's site (prestop_api/szsite, `manage.py szsite`): FlareSolverr's URL (empty: it cannot solve
# Cloudflare's check, so it needs a clearance file) and its state folder (clearance, last good copies), by default
# `szsite` beside the list file above.
PRESTOP_SZSITE_SOLVER = '' if 'test' in sys.argv[1:2] else env('PRESTOP_SZSITE_SOLVER', default='')
PRESTOP_SZSITE_DIR = '' if 'test' in sys.argv[1:2] else env('PRESTOP_SZSITE_DIR', default=os.path.join(os.path.dirname(PRESTOP_SZ_LIST_FILE), 'szsite') if PRESTOP_SZ_LIST_FILE else '')
# Optional proxy for both the solver and the plain requests after it (the clearance cookie is tied to one exit IP),
# e.g. the anonymous WARP container's http://127.0.0.1:40000 (server/szsite.sh). Empty: direct.
PRESTOP_SZSITE_PROXY = '' if 'test' in sys.argv[1:2] else env('PRESTOP_SZSITE_PROXY', default='')
# The reader's /status (szsite/health.py: /health sz:site-*); empty = the reader is not listed. The server sets it with PRESTOP_SZSITE=on.
PRESTOP_SZSITE_STATUS_URL = '' if 'test' in sys.argv[1:2] else env('PRESTOP_SZSITE_STATUS_URL', default='')
# SŽ's list (above) ahead of zamudil.si's notices while it is fresh (closures.read_notices): on with the reader, where
# it saves the list every 30 minutes (`PRESTOP_SZSITE_NOTICES=off` puts zamudil.si first again).
PRESTOP_SZSITE_NOTICES = False if 'test' in sys.argv[1:2] else env('PRESTOP_SZSITE_NOTICES', default='off') == 'on'
# SŽ's works (the reader's PRESTOP_SZSITE_DIR/works.json) ahead of zamudil.si's maintenance while fresh (szsite/works.py).
PRESTOP_SZSITE_WORKS = False if 'test' in sys.argv[1:2] else env('PRESTOP_SZSITE_WORKS', default='off') == 'on'
# SŽ's planned train sets (the reader's PRESTOP_SZSITE_DIR/train_sets.json, today's) ahead of zamudil.si's (szsite/sets.py).
PRESTOP_SZSITE_CLASSES = False if 'test' in sys.argv[1:2] else env('PRESTOP_SZSITE_CLASSES', default='off') == 'on'
# The notices' replacement-timetable PDFs, read by `manage.py szpdf_sync` (prestop_api/szpdf) into one JSON
# file per PDF plus index.json, which the API reads (prestop_api/sztimetables.py). Tests set their own directory.
PRESTOP_SZ_TIMETABLES_DIR = '' if 'test' in sys.argv[1:2] else env('PRESTOP_SZ_TIMETABLES_DIR', default=str(root / 'data/sz-timetables'))
# The nightly look at the hand-kept city timetables (prestop_api/citytt/watch.py, `manage.py citytt_check`): its last answer, for /health.
PRESTOP_CITYTT_CHECK_FILE = '' if 'test' in sys.argv[1:2] else env('PRESTOP_CITYTT_CHECK_FILE', default=str(root / 'data/citytt-check.json'))
# Road routing (bus costing) for bus patterns without a usable shape; empty disables it.
# Routed legs are stored in the database, so the public FOSSGIS server sees each once.
# Tests never route (they would reach the public server from a background thread).
PRESTOP_VALHALLA_URL = '' if 'test' in sys.argv[1:2] else env('PRESTOP_VALHALLA_URL', default='https://valhalla1.openstreetmap.de/route')
# Seconds between requests from the background workers (0 for a local router).
PRESTOP_VALHALLA_GAP = env.float('PRESTOP_VALHALLA_GAP', default=0.35)
# Map-match every bus shape onto the roads (roads.matched), so lines follow the streets exactly.
PRESTOP_SHAPE_MATCH = env.bool('PRESTOP_SHAPE_MATCH', default=True)
# Vehicles standing at a stop become "possible disruption" alerts (detected.py). Off: Slovenian buses are
# usually just late, and the alerts (and the notifications they set off) came too often.
PRESTOP_DETECTED_ALERTS = env.bool('PRESTOP_DETECTED_ALERTS', default=False)
# AP Ljubljana's departure board (bay per departure, platforms.py); empty disables it.
PRESTOP_AP_LJUBLJANA_URL = '' if 'test' in sys.argv[1:2] else env('PRESTOP_AP_LJUBLJANA_URL', default='https://www.ap-ljubljana.si/api/upcoming')
# Header set by a trusted reverse proxy (e.g. CF-IPCountry); empty disables IP-based language hints.
PRESTOP_TRUSTED_COUNTRY_HEADER = env('PRESTOP_TRUSTED_COUNTRY_HEADER', default='')
# Keep the timetable and stop indexes fresh while the app is in use (prestop_api/warm.py); never in tests.
PRESTOP_WARM = False if 'test' in sys.argv[1:2] else env.bool('PRESTOP_WARM', default=True)
# Boards and the built alert list are reused for a few seconds (sources.board, sources.alerts); off under
# manage.py test, where tests turn it on themselves.
PRESTOP_SHORT_CACHE = 'test' not in sys.argv[1:2] and env.bool('PRESTOP_SHORT_CACHE', default=True)
# Insane mode: same-minute transfers, no transfer penalty and a brisk walking pace.
PRESTOP_INSANE_MODE = env.bool('PRESTOP_INSANE_MODE', default=True)
# Predicted delays on journey legs from history and the vehicle's previous trip (predictions.py); off under
# manage.py test, where tests turn it on themselves.
PRESTOP_PREDICTIONS = 'test' not in sys.argv[1:2] and env.bool('PRESTOP_PREDICTIONS', default=True)
# Web Push (prestop_push): VAPID key pair from `vapid --gen` (see deploy/oracle/README.md).
# Empty keys turn push off; only the public key is ever sent to clients.
PRESTOP_VAPID_PUBLIC_KEY = env('PRESTOP_VAPID_PUBLIC_KEY', default='')
PRESTOP_VAPID_PRIVATE_KEY = env('PRESTOP_VAPID_PRIVATE_KEY', default='')
PRESTOP_VAPID_SUBJECT = env('PRESTOP_VAPID_SUBJECT', default='mailto:push@kamgre.si')
