"""Production settings for the Oracle server: the Prestop overlay plus hardening.

Kept in backend/deploy so no backend source file changes. The systemd units put this
directory on PYTHONPATH and set DJANGO_SETTINGS_MODULE=prestop_production.
"""
from ojpp_core.settings_prestop import *  # noqa: F401,F403
from ojpp_core.settings_prestop import env, DATABASES, MIDDLEWARE  # noqa: E402

DEBUG = False
SECRET_KEY = env('SECRET_KEY')  # required: no insecure fallback in production

PRESTOP_DOMAIN = env('PRESTOP_DOMAIN')
# The app is served by Vercel on the domain; this server answers only on api.<domain>.
ALLOWED_HOSTS = [f'api.{PRESTOP_DOMAIN}', '127.0.0.1', 'localhost']
CSRF_TRUSTED_ORIGINS = [f'https://{PRESTOP_DOMAIN}', f'https://www.{PRESTOP_DOMAIN}']
# Only the app's own origins may call the API from a browser, with cookies (kg_admit).
CORS_ALLOWED_ORIGINS = [f'https://{PRESTOP_DOMAIN}', f'https://www.{PRESTOP_DOMAIN}']
CORS_ALLOWED_ORIGIN_REGEXES = []
CORS_ALLOW_CREDENTIALS = True
CORS_URLS_REGEX = r'^/api/v1/'
CORS_PREFLIGHT_MAX_AGE = 86400
# CORS runs first, so the traffic guard's 429/503 answers carry CORS headers and the app can
# show their message, and preflight requests are answered without counting against a visitor.
MIDDLEWARE = ['corsheaders.middleware.CorsMiddleware', *(m for m in MIDDLEWARE if m != 'corsheaders.middleware.CorsMiddleware')]

# Cloudflare terminates HTTPS; Caddy forwards X-Forwarded-Proto from cloudflared.
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True

# Load shedding (prestop_api/traffic.py), always on in production: new visitors are refused when
# the server is busy, and everything stops when the egress guard trips. Visitors only arrive through
# the Cloudflare tunnel, which sets CF-Connecting-IP; requests without it come from the server itself.
PRESTOP_TRAFFIC_GUARD = True
PRESTOP_CLIENT_IP_HEADER = 'CF-Connecting-IP'
PRESTOP_TRAFFIC_STATE_DIR = '/var/lib/prestop/traffic'
# Written by server/maintenance.sh (push.sh calls it around the restart).
PRESTOP_MAINTENANCE_FILE = '/var/lib/prestop/maintenance.json'
# SŽ replacement timetables read from the notices' PDFs (prestop-szpdf.timer writes, the API reads).
PRESTOP_SZ_TIMETABLES_DIR = '/var/lib/prestop/sz-timetables'
# The last good SŽ notices (closures.py), so a restart while every notices URL fails keeps today's closures.
PRESTOP_SZ_NOTICES_FILE = '/var/lib/prestop/sz-notices.json'
# SŽ closure days the nightly `gps_habit --learn` keeps (56 days) for the ghost-trip rule.
PRESTOP_GHOST_FILE = '/var/lib/prestop/ghost-closures.json'
# zamudil.si's last good copies (notices per date, planned classes, line works), shared by the API workers and szpdf.
PRESTOP_ZAMUDIL_DIR = '/var/lib/prestop/zamudil'
# Arriva's posts as read from the deployer's PC (`yarn server:update`): its site has blocked this server's network.
PRESTOP_ARRIVA_UPLOAD_FILE = '/var/lib/prestop/arriva-posts.json'
PRESTOP_SZ_LIST_FILE = '/var/lib/prestop/sz-list.json'
# Each train's usual track, rebuilt on Sundays by the night window (server/nightly.sh); the app's copy until then.
PRESTOP_SZ_USUAL_TRACKS_FILE = '/var/lib/prestop/sz_tracks.json'
# Each train's usual type and the class lists it is learned from, added to every night; the app's copy until then.
PRESTOP_SZ_TRAIN_SETS_FILE = '/var/lib/prestop/sz_train_sets.json'
# Our own SŽ website reader first when it is on (server/szsite.sh, README: SŽ reader); derp-si's scraper and
# the rest stay behind it as fallbacks. Its server answers 503 when its copy is stale, so the next URL is used.
if env('PRESTOP_SZSITE', default='off') == 'on':
    from ojpp_core.settings_prestop import PRESTOP_SZ_LIVE_URL, PRESTOP_SZ_TRACKS_URL  # noqa: E402
    _SZSITE = f"http://127.0.0.1:{env('PRESTOP_SZSITE_PORT', default='8095')}"
    PRESTOP_SZ_LIVE_URL = [f'{_SZSITE}/active_trains'] + [u for u in PRESTOP_SZ_LIVE_URL if not u.startswith(_SZSITE)]
    PRESTOP_SZ_TRACKS_URL = [f'{_SZSITE}/train_data'] + [u for u in PRESTOP_SZ_TRACKS_URL if not u.startswith(_SZSITE)]
    PRESTOP_SZSITE_STATUS_URL = f'{_SZSITE}/status'  # /health sz:site-*
    PRESTOP_SZSITE_NOTICES = env('PRESTOP_SZSITE_NOTICES', default='on') == 'on'  # its list ahead of zamudil.si
    PRESTOP_SZSITE_WORKS = env('PRESTOP_SZSITE_WORKS', default='on') == 'on'  # its works ahead of zamudil.si's
    PRESTOP_SZSITE_CLASSES = env('PRESTOP_SZSITE_CLASSES', default='on') == 'on'  # its train sets ahead of zamudil.si's

# The nightly city timetable check's result (prestop-citytt-check.timer writes, /health reads).
PRESTOP_CITYTT_CHECK_FILE = '/var/lib/prestop/citytt-check.json'

# Reuse database connections between requests (peer auth over the local socket).
DATABASES['default']['CONN_MAX_AGE'] = 60
DATABASES['default']['CONN_HEALTH_CHECKS'] = True
