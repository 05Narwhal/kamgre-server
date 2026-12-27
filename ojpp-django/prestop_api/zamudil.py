"""zamudil.si: SŽ's notices per service date, the class SŽ plans for each train, and works on the lines.

zamudil.si's author allowed us (2026-10-27) to read three endpoints of `PRESTOP_ZAMUDIL_URL`
(https://api.zamudil.si/api), with the source named and our app in the User-Agent (upstream.USER_AGENT); the API
may change, so every answer is checked and a wrong shape counts as a failing mirror, never as "no data":

- `notices?date=YYYY-MM-DD` {serviceDate, notices: [{summary, body, severity, source, trainNumbers}]}: the notices of
  the trains running that date. A replacement notice is two items with equal `trainNumbers`, the title with its dates
  and "Povezava: [Vozni red nadomestnega prevoza](….pdf)" (see `records`, which turns them into the records of SŽ's
  old notices feed that closures.py and szpdf_sync read).
- `rollingstock/assignments?date=` {serviceDate, rollingStock: [{name, features, tables, trainNumbers}]}: the class
  planned for each train, not the unit that runs.
- `map/maintenance` {works: [{id, relation, validFrom, validTo, title, body, geometry}]}: works up to 14 days ahead.

Light on their server: the polls (`poll`, from warm.py while the app is in use, and from szpdf_sync) follow
`interval`, and never ask before zamudil's CDN would have a newer copy: each answer says how long the CDN keeps it
(Cache-Control s-maxage, less Age; on 2026-10-27 an hour for notices and classes, 15 min for works), so asking sooner
only gets the same copy back (`cache_window`). That is about 110 requests a day in all, each copy as fresh as the CDN
has it. At most PER_POLL requests go per poll, a second apart, most needed first (today's, then the days after). The
last good copy of each endpoint and date is kept in `PRESTOP_ZAMUDIL_DIR` (written atomically, past dates pruned).
That directory is shared: the API's workers and the szpdf timer read each other's copies, one at a time under a lock,
and none asks again for a copy another has just brought. A failed poll keeps the copy and marks it stale (/health
`sz:zamudil-*`); the next try waits RETRY, doubling with each failure up to MAX_RETRY (or the answer's Retry-After).
"""
import hashlib
import html
import json
import logging
import os
import re
import unicodedata
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable, Optional
from zoneinfo import ZoneInfo

from django.conf import settings

from .mapping import fold, iso
from .upstream import Mirrors, UpstreamError

logger = logging.getLogger(__name__)

LOCAL = ZoneInfo('Europe/Ljubljana')
SOURCE_NAME = 'zamudil.si'
SOURCE_URL = 'https://zamudil.si'
NOTICES, CLASSES, WORKS = 'notices', 'assignments', 'maintenance'
PATHS = {NOTICES: '/notices', CLASSES: '/rollingstock/assignments', WORKS: '/map/maintenance'}
DAYS_AHEAD = 13        # notices of today … today + 13 (the planner's date window)
PAST_LISTS = 8         # days a past date's notices stay on disk: enough to have read every kind of day (notice_records)
ON_DEMAND_AGE = 6 * 3600  # s: a plan for another date asks for that date's notices when its copy is older
RETRY = 600            # s before the first new attempt at one copy after a failure (shared through the copy's `retryAt`)
MAX_RETRY = 3600       # s: … doubling with each failure in a row up to this
MAX_RETRY_AFTER = 6 * 3600  # s: the most of an answer's Retry-After that is followed
STALE_RECHECK = 60     # s: an answer the CDN served past its time is asked again this soon (it is fetching a new one)
PER_POLL = 4           # requests at most in one poll (warm.py ticks every 20 s, szpdf every 30 min)
PAUSE = 1.0            # s between the requests of one poll
STAT_EVERY = 10        # s between looks at one copy's file (stat is slow on the WSL /mnt drives)
LIMIT = 2 * 1024 * 1024
TIMEOUT = (4, 15)
DAYTIME = (5, 22)      # local hours with trains: today's notices every 10 min, else hourly

urls = Mirrors('PRESTOP_ZAMUDIL_URL')


def enabled() -> bool:
    return bool(urls.urls)


def today() -> date:
    from .trips import service_day
    return service_day()


# ---------------------------------------------------------------- checks (a wrong shape is a failing mirror)

def _items(data: Any, key: str) -> list:
    if not isinstance(data, dict) or not isinstance(data.get(key), list):
        raise ValueError(f'no {key} list')
    return data[key]


def _same_day(data: dict, day: Optional[date]):
    got = data.get('serviceDate')
    if day and got not in (None, '') and str(got)[:10] != day.isoformat():
        raise ValueError(f'serviceDate {got} for {day}')


def check_notices(data: Any, day: Optional[date] = None) -> dict:
    items = _items(data, 'notices')
    _same_day(data, day)
    notices = [n for n in items if isinstance(n, dict) and isinstance(n.get('summary'), str) and n['summary'].strip()]
    if items and not notices:
        raise ValueError('no readable notice')
    return {'serviceDate': (day or today()).isoformat(), 'notices': notices}


def check_classes(data: Any, day: Optional[date] = None) -> dict:
    items = _items(data, 'rollingStock')
    _same_day(data, day)
    stock = [r for r in items if isinstance(r, dict) and isinstance(r.get('name'), str) and isinstance(r.get('trainNumbers'), list)]
    if items and not stock:
        raise ValueError('no readable class')
    return {'serviceDate': (day or today()).isoformat(), 'rollingStock': stock}


def check_works(data: Any, day: Optional[date] = None) -> dict:
    items = _items(data, 'works')
    works = [w for w in items if isinstance(w, dict) and w.get('id') is not None and isinstance(w.get('geometry'), list)]
    if items and not works:
        raise ValueError('no readable work')
    return {'works': works}


CHECKS: dict[str, Callable[[Any, Optional[date]], dict]] = {NOTICES: check_notices, CLASSES: check_classes, WORKS: check_works}
LISTS = {NOTICES: 'notices', CLASSES: 'rollingStock', WORKS: 'works'}


# ---------------------------------------------------------------- copies (memory, and the shared directory)

_copies: dict[tuple[str, Optional[str]], dict] = {}  # (endpoint, date or None) -> {data, fetchedAt, checkedAt, error}
_looked: dict[tuple[str, Optional[str]], tuple[float, Optional[tuple]]] = {}  # -> (when, file stamp) last read
_lock = threading.Lock()


def directory() -> Optional[Path]:
    path = getattr(settings, 'PRESTOP_ZAMUDIL_DIR', '') or ''
    return Path(path) if path else None


def _file(endpoint: str, day: Optional[str]) -> Optional[Path]:
    where = directory()
    return where / (f'{endpoint}-{day}.json' if day else f'{endpoint}.json') if where else None


def _write(path: Path, copy: dict):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
        tmp.write_text(json.dumps(copy, ensure_ascii=False), encoding='utf-8')
        os.replace(tmp, path)
    except OSError as e:
        logger.warning('zamudil copy not saved to %s: %r', path, e)


def copy(endpoint: str, day: Optional[date] = None, now: Optional[float] = None, look: bool = False) -> Optional[dict]:
    """The last copy of an endpoint (and date): {'data', 'fetchedAt' (last good answer), 'checkedAt' (last try),
    'error'}; another process's newer copy on disk replaces ours (looked for at most every STAT_EVERY s, or now with
    `look`)."""
    key = (endpoint, day.isoformat() if day else None)
    path = _file(*key)
    now = time.time() if now is None else now
    if path is not None and (look or now - _looked.get(key, (0, None))[0] >= STAT_EVERY):
        try:
            info = os.stat(path)
            stamp = (info.st_mtime_ns, info.st_size)
        except OSError:
            stamp = None
        if stamp != _looked.get(key, (0, None))[1]:
            try:
                found = json.loads(path.read_text(encoding='utf-8')) if stamp else None
                if found and isinstance(found.get('data'), dict) and (found.get('checkedAt') or 0) >= (_copies.get(key) or {}).get('checkedAt', 0):
                    _copies[key] = found
            except (OSError, ValueError) as e:
                logger.warning('zamudil copy %s unreadable: %r', path, e)
        _looked[key] = (now, stamp)
    return _copies.get(key)


def _store(endpoint: str, day: Optional[str], value: dict):
    key = (endpoint, day)
    _copies[key] = value
    path = _file(endpoint, day)
    if path is not None:
        _write(path, value)
        _looked.pop(key, None)  # our own write: read back on the next look, not taken for another process's


def prune(now: Optional[float] = None):
    """Copies of dates before today go (from memory and the directory), notices and classes PAST_LISTS days later
    (notice_records; class_of's fallback to a train's last known class)."""
    first = today().isoformat()
    notices_from = (today() - timedelta(days=PAST_LISTS)).isoformat()
    for key in [k for k in _copies if k[1] and k[1] < (notices_from if k[0] in (NOTICES, CLASSES) else first)]:
        _copies.pop(key, None)
        _looked.pop(key, None)
    where = directory()
    if where is None or not where.exists():
        return
    for path in where.glob('*-????-??-??.json'):
        if path.stem[-10:] < (notices_from if path.stem[:-11] in (NOTICES, CLASSES) else first):
            try:
                path.unlink()
            except OSError:
                pass


class _Locked:
    """An exclusive lock on one copy across processes (fcntl; none where it is missing), so two workers whose copy
    expired at the same moment don't both ask."""

    def __init__(self, endpoint: str, day: Optional[str]):
        where = directory()
        self.path = where / f'.lock-{endpoint}-{day or "all"}' if where else None
        self.handle = None

    def __enter__(self) -> bool:
        if self.path is None:
            return True
        try:
            import fcntl
        except ImportError:
            return True
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.handle = open(self.path, 'a')
            fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            if self.handle:
                self.handle.close()
                self.handle = None
            return False

    def __exit__(self, *exc):
        if self.handle:
            self.handle.close()  # releases the lock


_SECONDS = {name: re.compile(rf'(?:^|[,\s]){name}\s*=\s*"?(\d+)', re.I) for name in ('s-maxage', 'max-age')}


def _int(value) -> Optional[int]:
    try:
        return max(0, int(str(value).strip()))
    except (TypeError, ValueError):
        return None


def cache_window(meta: Optional[dict], now: float) -> dict:
    """When an answer was made and until when zamudil's CDN keeps it (Cache-Control s-maxage, else max-age, less
    Age): {'madeAt', 'cdnUntil', 'cdnMaxAge'}. Asking before `cdnUntil` only gets the same copy back. An answer
    served past its time (stale-while-revalidate: the CDN is fetching a new one) is asked again after STALE_RECHECK.
    {} without those headers (the copy then follows `interval` alone)."""
    control = (meta or {}).get('cache-control') or ''
    found = next((m for m in (_SECONDS['s-maxage'].search(control), _SECONDS['max-age'].search(control)) if m), None)
    max_age = int(found.group(1)) if found else 0
    if not max_age or re.search(r'no-store|no-cache|private', control, re.I):
        return {}
    made = now - (_int((meta or {}).get('age')) or 0)
    until = made + max_age
    return {'madeAt': made, 'cdnUntil': until if until > now else now + STALE_RECHECK, 'cdnMaxAge': max_age, 'cdnStale': until <= now}


def fetch(endpoint: str, day: Optional[date] = None, now: Optional[float] = None, every: Optional[float] = None) -> Optional[dict]:
    """Asks zamudil for one copy now; returns the copy in use afterwards. A failure, a wrong shape, or an empty list
    where the last copy had items keeps the last copy (with `error` set). `every`: the copy's interval, looked at
    again under the lock, so a copy another process brought while this one waited is not asked for twice."""
    if not enabled():
        return None
    now = time.time() if now is None else now
    key = day.isoformat() if day else None
    with _Locked(endpoint, key) as mine:
        if not mine:
            return copy(endpoint, day, now)
        old = copy(endpoint, day, now, look=True)  # what another process stored meanwhile
        if every is not None and old and not _due(endpoint, day, every, now):
            return old
        kept = old if old and isinstance(old.get('data'), dict) else None
        params = {'date': key} if key else None
        meta: dict = {}
        try:
            data = urls.get_json(PATHS[endpoint], check=lambda raw: CHECKS[endpoint](raw, day), params=params, limit=LIMIT, timeout=TIMEOUT, meta=meta)
            if not data[LISTS[endpoint]] and kept and kept['data'].get(LISTS[endpoint]):
                raise UpstreamError(f'zamudil {endpoint}: empty answer (the last copy had {len(kept["data"][LISTS[endpoint]])})')
        except UpstreamError as e:
            logger.warning('zamudil %s %s: %s', endpoint, key or '', e)
            failed = _failure(old, meta, now, str(e))
            if kept:
                _store(endpoint, key, {**kept, **failed})
                return copy(endpoint, day, now)
            _copies[(endpoint, key)] = {'data': None, 'fetchedAt': None, **failed}  # remembered so the retry waits, never written
            return None
        _store(endpoint, key, {'data': data, 'fetchedAt': now, 'checkedAt': now, 'error': None, **cache_window(meta, now)})
        return _copies[(endpoint, key)]


def _failure(old: Optional[dict], meta: dict, now: float, error: str) -> dict:
    """A failed try: when to try again (RETRY, doubling with each failure in a row up to MAX_RETRY, or longer when
    the answer said Retry-After)."""
    failures = ((old or {}).get('failures') or 0) + 1
    wait = max(min(RETRY * 2 ** (failures - 1), MAX_RETRY), min(_int(meta.get('retry-after')) or 0, MAX_RETRY_AFTER))
    return {'checkedAt': now, 'error': error[:300], 'failures': failures, 'retryAt': now + wait}


def interval(endpoint: str, day: Optional[date], first: date, now: float) -> Optional[float]:
    """The oldest a copy should get before the next poll (s); None: not polled (asked for on demand only). Never
    sooner than the CDN has a new copy (`_due`): today's notices every 10 min only if the CDN ever keeps them that
    short."""
    hour = datetime.fromtimestamp(now, LOCAL).hour
    day_time = DAYTIME[0] <= hour < DAYTIME[1]
    if endpoint == WORKS:  # planned days ahead
        return 3 * 3600
    ahead = (day - first).days if day else 0
    if endpoint == NOTICES:
        if ahead == 0:
            return 600 if day_time else 3600
        if ahead == 1:
            return 3600
        # the dates further on once a night (and on demand, `ensure`)
        return 20 * 3600 if 0 < ahead <= DAYS_AHEAD and hour < DAYTIME[0] else None
    if endpoint == CLASSES:  # planned the day before; changes within the day are rare
        if ahead == 0:
            return 3600
        return 20 * 3600 if ahead == 1 and hour < DAYTIME[0] else None
    return None


def _due(endpoint: str, day: Optional[date], every: float, now: float) -> bool:
    """Whether a copy is to be asked for: none yet; a failed try's wait is over; or it is `every` old (from when
    zamudil made it) and the CDN may have a newer one."""
    found = copy(endpoint, day, now)
    if not found:
        return True
    if found.get('error') or not found.get('fetchedAt'):
        return now >= (found.get('retryAt') or (found.get('checkedAt') or 0) + RETRY)
    made = found.get('madeAt') or found['fetchedAt']
    until = found.get('cdnUntil') or 0
    if found.get('cdnStale') and every >= (found.get('cdnMaxAge') or 0):
        # Served stale: a copy polled no oftener than the CDN keeps it takes it, rather than ask again in a minute.
        until = found['fetchedAt'] + found['cdnMaxAge']
    return now >= max(made + every, until)


def wanted(now: float) -> list[tuple[str, Optional[date], float]]:
    """(endpoint, date, interval) of every copy the schedule keeps."""
    first = today()
    out: list[tuple[str, Optional[date], float]] = [(WORKS, None, interval(WORKS, None, first, now))]
    for ahead in range(DAYS_AHEAD + 1):
        day = first + timedelta(days=ahead)
        for endpoint in (NOTICES, CLASSES):
            every = interval(endpoint, day, first, now)
            if every is not None:
                out.append((endpoint, day, every))
    return out


_polling = threading.Lock()


def poll(now: Optional[float] = None, endpoints: Iterable[str] = (NOTICES, CLASSES, WORKS)) -> int:
    """Asks for the copies that are due (warm.py's tick, szpdf_sync), at most PER_POLL, PAUSE apart, in `wanted`'s
    order (works, then today on); the rest wait for the next poll. Returns how many were asked for."""
    if not enabled() or not _polling.acquire(blocking=False):
        return 0
    try:
        real = now is None
        now = time.time() if now is None else now
        asked = 0
        for endpoint, day, every in wanted(now):
            if asked >= PER_POLL:
                break
            if endpoint in endpoints and _due(endpoint, day, every, now):
                if asked and real:
                    time.sleep(PAUSE)
                fetch(endpoint, day, now, every=every)
                asked += 1
        prune(now)
        return asked
    finally:
        _polling.release()


def ensure(endpoint: str, day: date, max_age: float = ON_DEMAND_AGE, now: Optional[float] = None) -> bool:
    """On demand (a plan for a date the schedule doesn't keep fresh): asks for the date's copy when it is older than
    `max_age` (and the last try is RETRY s past). True when a new copy came."""
    if not enabled() or not (0 <= (day - today()).days <= DAYS_AHEAD):
        return False
    now = time.time() if now is None else now
    if not _due(endpoint, day, max_age, now):
        return False
    before = (copy(endpoint, day, now) or {}).get('fetchedAt')
    after = (fetch(endpoint, day, now, every=max_age) or {}).get('fetchedAt')
    return bool(after and after != before)


def copies(endpoint: str, now: Optional[float] = None) -> list[tuple[date, dict]]:
    """(date, data) of every copy of a dated endpoint from today on that has data, by date."""
    first = today()
    out = []
    for ahead in range(DAYS_AHEAD + 1):
        day = first + timedelta(days=ahead)
        found = copy(endpoint, day, now)
        if found and isinstance(found.get('data'), dict):
            out.append((day, found['data']))
    return out


def past_lists(now: Optional[float] = None) -> list[tuple[date, dict]]:
    """(date, data) of the notice lists read on the PAST_LISTS days before today, oldest first; empty lists left out."""
    first = today()
    out = []
    for back in range(PAST_LISTS, 0, -1):
        day = first - timedelta(days=back)
        found = copy(NOTICES, day, now)
        if found and isinstance(found.get('data'), dict) and found['data'].get('notices'):
            out.append((day, found['data']))
    return out


def version(endpoint: str = NOTICES) -> tuple:
    """Changes whenever a copy of the endpoint changes (each date's last good answer)."""
    return tuple((d.isoformat(), (copy(endpoint, d) or {}).get('fetchedAt')) for d, _ in copies(endpoint))


# ---------------------------------------------------------------- /health

NAMES = {NOTICES: ('sz:zamudil-notices', 'SŽ notices and replacement buses per date (zamudil.si)', ['alerts']),
         CLASSES: ('sz:zamudil-classes', 'Planned train classes (zamudil.si)', ['vehicles']),
         WORKS: ('sz:zamudil-works', 'Works on railway lines (zamudil.si)', ['alerts'])}


def health(now: Optional[float] = None) -> list[dict]:
    """One /health source per endpoint, by today's copy (the works' one copy): live while it is fresh, stale while
    a failed or late poll leaves the last good copy, unavailable with none. Left out when zamudil is off."""
    if not enabled():
        return []
    now = time.time() if now is None else now
    first = today()
    out = []
    for endpoint, (id_, name, capabilities) in NAMES.items():
        day = None if endpoint == WORKS else first
        found = copy(endpoint, day, now) or {}
        # As old as the polls let it get: its interval, or the CDN's time when that is longer.
        every = max(interval(endpoint, day, first, now) or 3600, found.get('cdnMaxAge') or 0)
        at = found.get('fetchedAt')
        if not at:
            status = 'unavailable'
        elif found.get('error') or now - (found.get('madeAt') or at) > 2 * every + 120:
            status = 'stale'
        else:
            status = 'live'
        stamp = iso(at) if at else None
        out.append({'id': id_, 'name': name, 'status': status, 'updatedAt': stamp, 'capabilities': capabilities, 'since': stamp})
    return out


# ---------------------------------------------------------------- notices → SŽ's notices feed records (G2)

MONTHS = ('jan', 'feb', 'mar', 'apr', 'maj', 'jun', 'jul', 'avg', 'sep', 'okt', 'nov', 'dec')
_MONTH_WORD = re.compile(r'(\d{1,2})\.?\s*(' + '|'.join(MONTHS) + r'|may|aug|oct)[a-z]*\.?')
_GROUP = re.compile(r'\(([^()]*\d[^()]*)\)')
_FOOTNOTE_MARK = re.compile(r'\(\s*[!*]+\s*\)')  # SŽ's "((!*)2. - 6. november)": a footnote mark inside the dates' brackets
PDF_LINK = re.compile(r'\[([^\]]*)\]\((https?://[^)\s]+?\.pdf)\)', re.I)
MD_LINK = re.compile(r'\[([^\]]*)\]\((https?://[^)\s]+)\)')
REPLACEMENT_TITLE = re.compile(r'nadomest(?:n\w*|\.)\s+prevoz|avtobusn\w*\s+(?:\w+\s+)?prevoz\s+na\s+relaciji')
# Extra buses joining two lines past a closure, beside the trains ("DODATNO: Avtobusni prevoz za vezo (NG - LJ): Lesce Bled -
# Bled Jezero in obratno", OTP's English "ADDITIONAL: Connecting bus service"); their PDF is a timetable too (closures.is_connecting).
CONNECTING_TITLE = re.compile(r'prevoz\w*\s+za\s+vezo|povezovaln\w*\s+(?:avtobusn\w*\s+)?(?:prevoz|lini)|connecting\s+bus')
_RELATION = re.compile(r'(?:.*:\s*|.*\bna relaciji\s+)?(.+?)\s+in obratno', re.I)


def _month(word: str) -> int:
    word = {'may': 'maj', 'aug': 'avg', 'oct': 'okt'}.get(word, word)
    return MONTHS.index(word[:3]) + 1


def title_spans(title: str, seen: date) -> Optional[list[tuple[date, date]]]:
    """The days a notice title gives, as (first, last) spans, its year from `seen` (the service date it was listed
    on; a date more than half a year before it is next year's):
    "(24. 10. - 1. 11.)", "(26. - 30. oktober)", "(26. in 27. oktober)" (two one-day spans), "(26. - 30. 10. in
    3. - 6. 11.)" (two spans: not 31. 10. - 2. 11.), "(do 12. decembra)" (from `seen`). None when unreadable."""
    groups = _GROUP.findall(_FOOTNOTE_MARK.sub('', title or ''))
    if not groups:
        return None
    text = _MONTH_WORD.sub(lambda m: f'{m.group(1)}. {_month(m.group(2))}.', fold(groups[-1]))
    until = bool(re.match(r'\s*do\b', text))
    text = re.sub(r'^\s*do\b', '', text)
    spans: list[list[list[int]]] = []
    for part in re.split(r',|;|\bin\b|\bter\b|\band\b', text):
        if not part.strip():
            continue
        ends = [re.findall(r'\d+', e) for e in re.split(r'[-–]', part)]
        if not 1 <= len(ends) <= 2 or any(not e or len(e) > 3 or len(e[0]) > 2 for e in ends) or re.search(r'[a-z]', part):
            return None
        spans.append([[int(x) for x in e] for e in ends])
    if not spans or (until and (len(spans) > 1 or len(spans[0]) > 1)):
        return None
    month = year = None
    for span in reversed(spans):  # "26. - 30. 10.": the first day has the month of the last
        for end in reversed(span):
            if len(end) >= 2:
                month, year = end[1], (end[2] if len(end) == 3 else year)
            elif month is None:
                return None
            else:
                end.extend([month] + ([year] if year else []))

    def day_of(end: list[int], after: date) -> date:
        d, m = end[0], end[1]
        y = end[2] if len(end) == 3 else after.year
        if y < 100:
            y += 2000
        found = date(y, m, d)
        if len(end) < 3 and found < after - timedelta(days=183):
            found = date(y + 1, m, d)
        return found
    try:
        if until:
            return [(seen, day_of(spans[0][0], seen))]
        out = []
        for span in spans:
            a = day_of(span[0], seen)
            b = day_of(span[-1], a) if len(span) > 1 else a
            if b < a:
                return None
            out.append((a, b))
        return out
    except ValueError:
        return None


def relation(title: str) -> str:
    """"Vozni red nadomestnega prevoza: Ljubljana - Jesenice / Beljak in obratno (…)" → "Ljubljana - Jesenice / Beljak"."""
    m = _RELATION.match(re.sub(r'\([^()]*\d[^()]*\)\.?\s*$', '', title or '').strip())
    return m.group(1).strip() if m else ''


def notice_number(pdf_url: str, line: str) -> str:
    """A stable notice number (digits, like SŽ's own `ID_ovire`) from the timetable's address and the line: two
    notices sharing one PDF (Ljubljana - Jesenice and Lesce Bled - Jesenice) stay two notices."""
    # Not mapping.fold: the numbers were made when it dropped đ, and a notice keeps its number.
    plain = unicodedata.normalize('NFD', line).encode('ascii', 'ignore').decode().lower()
    key = f'{pdf_url.strip()}\n{" ".join(re.findall(r"[a-z0-9]+", plain))}'
    return str(10 ** 9 + int(hashlib.sha256(key.encode()).hexdigest()[:12], 16) % (9 * 10 ** 9))


def markdown_html(text: str) -> str:
    """zamudil's Markdown links and paragraphs as the HTML SŽ's old feed had (closures reads `href="…"`)."""
    out = html.escape(text or '', quote=False)
    out = MD_LINK.sub(lambda m: f'<a href="{html.escape(m.group(2))}">{m.group(1)}</a>', out)
    return ''.join(f'<p>{p.strip()}</p>' for p in re.split(r'\n{2,}', out) if p.strip())


def markdown_text(text: str) -> tuple[str, Optional[str]]:
    """(plain text with Markdown links as their words, the first link's address) for an alert."""
    first = MD_LINK.search(text or '')
    return MD_LINK.sub(lambda m: m.group(1), text or '').strip(), first.group(2) if first else None


def _numbers(item: dict) -> tuple[int, ...]:
    out = []
    for n in item.get('trainNumbers') or []:
        try:
            out.append(int(n))
        except (TypeError, ValueError):
            continue
    return tuple(sorted(set(out)))


def _pdf_of(item: dict) -> Optional[tuple[str, str]]:
    for text in (item.get('summary') or '', item.get('body') or ''):
        m = PDF_LINK.search(text)
        if m:
            return m.group(1), m.group(2)
    return None


def replacement_pairs(notices: list[dict]) -> tuple[list[tuple[dict, Optional[dict]]], list[dict]]:
    """A date's list as (title item, its "Povezava: …pdf" item or None) per replacement notice, and the other
    notices. A link item belongs to the closest item before it with the same trains that is no link itself."""
    pairs: list[tuple[dict, Optional[dict]]] = []
    paired: set[int] = set()
    for i, item in enumerate(notices):
        summary = fold(item.get('summary') or '').strip()
        if not summary.startswith('povezava') or not _pdf_of(item):
            continue
        for j in range(i - 1, max(-1, i - 4), -1):
            other = notices[j]
            if j in paired or _numbers(other) != _numbers(item) or fold(other.get('summary') or '').strip().startswith('povezava'):
                continue
            pairs.append((other, item))
            paired |= {i, j}
            break
    for i, item in enumerate(notices):
        title = fold(item.get('summary') or '')
        # A link left without a title (its trains differ from every title's) is no notice: "Povezava: [Vozni red nadomestnega
        # prevoza](…)" would pass for a title; SŽ's own list (sz_list.records) then gives that timetable its notice.
        if i in paired or not REPLACEMENT_TITLE.search(title) or title.startswith('dodatno'):
            continue
        if not title.startswith('povezava'):
            pairs.append((item, None))
        paired.add(i)  # a leftover link is in neither list: not a notice, and no train notice of its own
    others = [n for i, n in enumerate(notices) if i not in paired]
    return pairs, others


def _cas(spans: list[tuple[date, date]]) -> str:
    return ', '.join(f'{a:%d.%m.%Y}-{b:%d.%m.%Y}' for a, b in spans)


def _merged_days(days: list[date]) -> list[tuple[date, date]]:
    out: list[list[date]] = []
    for d in sorted(set(days)):
        if out and d == out[-1][1] + timedelta(days=1):
            out[-1][1] = d
        else:
            out.append([d, d])
    return [(a, b) for a, b in out]


def records(lists: list[tuple[date, dict]]) -> list[dict]:
    """The replacement notices of each date's list (zamudil's notices, by date) as records of SŽ's notices feed:
    `ID_ovire` (notice_number), `Naslov`, `Relacija`, `Cas` ("dd.mm.yyyy-dd.mm.yyyy", several spans comma-
    separated), `Opis` (HTML with the PDF link), and our own `Vlaki` (the trains, all dates), `VlakiPoDnevih` (the
    trains each date's list names), `CasVir` ('title', or 'listed': the title's dates were unreadable, so the dates
    it was listed on). One notice listed on several dates is one record."""
    found: dict[str, dict] = {}
    for day, data in sorted(lists, key=lambda x: x[0]):
        pairs, _ = replacement_pairs([n for n in (data or {}).get('notices') or [] if isinstance(n, dict)])
        for head, link in pairs:
            title = (head.get('summary') or '').strip()
            pdf = _pdf_of(link) if link else None
            line = relation(title)
            number = notice_number(pdf[1] if pdf else title, line or title)
            entry = found.setdefault(number, {'title': title, 'line': line, 'pdf': pdf, 'first': day, 'days': {}, 'body': '',
                                              'source': head.get('source') or 'sz'})
            entry['days'][day.isoformat()] = sorted(set(_numbers(head)) | set(_numbers(link or {})))
            body = '\n\n'.join(t for t in ((head.get('body') or '').strip(), (link or {}).get('body') or '') if t and t.strip())
            if body and day == entry['first']:
                entry['body'] = body
    out = []
    for number, entry in found.items():
        spans = title_spans(entry['title'], entry['first'])
        how = 'title'
        if not spans:
            logger.warning('zamudil notice "%s": dates unreadable; in effect on the dates it is listed on', entry['title'][:120])
            spans, how = _merged_days([date.fromisoformat(d) for d in entry['days']]), 'listed'
        text = markdown_html(entry['body'])
        if entry['pdf']:
            text += f'<p><a href="{html.escape(entry["pdf"][1])}">{html.escape(entry["pdf"][0] or "Vozni red nadomestnega prevoza")}</a></p>'
        trains = sorted({n for numbers in entry['days'].values() for n in numbers})
        out.append({'ID_ovire': [number], 'Naslov': [entry['title']], 'Relacija': [entry['line']], 'Cas': [_cas(spans)],
                    'Opis': [text], 'Vlaki': [trains], 'VlakiPoDnevih': [entry['days']], 'CasVir': [how],
                    'Vir': [SOURCE_NAME]})
    return sorted(out, key=lambda r: r['ID_ovire'][0])


def train_notices(lists: list[tuple[date, dict]]) -> list[dict]:
    """The other notices of each date's list (not replacement timetables, G4), one per notice however many dates list
    it: {'number', 'title' (plain), 'text', 'url' (its first link), 'source' ('sz' | 'oebb'), 'trains' (numbers as
    text), 'days'}. An item right after one with the same trains continues it ("OBVESTILO: Združeni vlaki iz/do
    Zidanega Mosta" + "ZIDANI MOST - LJUBLJANA:" with the details)."""
    found: dict[str, dict] = {}
    for day, data in sorted(lists, key=lambda x: x[0]):
        _, others = replacement_pairs([n for n in (data or {}).get('notices') or [] if isinstance(n, dict)])
        groups: list[list[dict]] = []
        for item in others:
            if groups and _numbers(groups[-1][-1]) == _numbers(item) and _numbers(item):
                groups[-1].append(item)
            else:
                groups.append([item])
        for group in groups:
            head = group[0]
            title, url = markdown_text(head.get('summary') or '')
            parts = [markdown_text(head.get('body') or '')] + [markdown_text(f'{n.get("summary") or ""}\n\n{n.get("body") or ""}') for n in group[1:]]
            text = '\n\n'.join(t for t, _ in parts if t)
            url = url or next((u for _, u in parts if u), None)
            number = notice_number('', title)
            entry = found.setdefault(number, {'number': number, 'title': title, 'text': text, 'url': url, 'source': head.get('source') or 'sz',
                                              'trains': [], 'days': []})
            entry['trains'] = sorted(set(entry['trains']) | {str(n) for item in group for n in _numbers(item)}, key=int)
            entry['days'].append(day)
    return list(found.values())


# ---------------------------------------------------------------- joined trains (spec 2026-10-31 H7)

TRAIN_REF = re.compile(r'\b(?:ics|ic|ec|en|mv|rg|lpv|lp|avt)\s*(\d{1,5})\b')
SET_PLACE = re.compile(r'\b(prva|druga|tretja|zadnja)\s+garnitura\s*:?\s*(?:v\s+)?smer\w*\s+([a-z ]+?)\s*(?=[,;.)]|$)')
SET_POSITION = {'prva': 1, 'druga': 2, 'tretja': 3, 'zadnja': 'last'}


def joined_trains(day: date) -> list[dict]:
    """zamudil's notices of trains run joined on `day` ("Združeni vlaki iz/do Zidanega Mosta"): one per paragraph that
    names exactly two trains and says they run joined (združi, združeno): {'trains' (the two numbers as text, in the
    order named), 'sets' ({place: 1 | 2 | 3 | 'last'}, only where the notice says which set goes where: "prva
    garnitura: Smer Dobova"), 'notice' (its number)}. Which station and which way the timetable tells
    (train_stays.notice_links); a paragraph naming one train or three is left out, never guessed. A date after today
    also takes today's notices that hold "do nadaljnjega" (until further notice): zamudil lists a date only on the day."""
    if not enabled():
        return []
    data = (copy(NOTICES, day) or {}).get('data')
    notices = train_notices([(day, data)]) if isinstance(data, dict) else []
    if day > today():
        # zamudil fills a date's list only on that day: a later date takes today's notices "until further notice"
        now = (copy(NOTICES, today()) or {}).get('data')
        notices += [n for n in (train_notices([(today(), now)]) if isinstance(now, dict) else [])
                    if 'do nadaljnjega' in fold(n['title']) and n['number'] not in {m['number'] for m in notices}]
    out = []
    for n in notices:
        for paragraph in re.split(r'\n\s*\n', n['text'] or ''):
            folded = fold(paragraph)
            if 'zdruz' not in folded:
                continue
            numbers = list(dict.fromkeys(str(int(m)) for m in TRAIN_REF.findall(folded)))
            if len(numbers) != 2:
                continue
            sets = {m.group(2).strip(): SET_POSITION[m.group(1)] for m in SET_PLACE.finditer(folded)}
            out.append({'trains': tuple(numbers), 'sets': sets, 'notice': n['number']})
    return out


# ---------------------------------------------------------------- planned classes (G6)

# zamudil's class name → the series the app draws (src/lib/trains.ts TrainSeries), first match
SERIES = [(re.compile(r'avtovlak'), 'avt'), (re.compile(r'\bbzmot\b'), 'mav-117'), (re.compile(r'razlicnih sestavah'), '541'),
          *((re.compile(rf'\b{n}\b'), n) for n in ('310', '312', '313', '510', '610', '713', '813', '7122'))]
CARS = {'dvoclen': 2, 'troclen': 3, 'stiriclen': 4}
FEATURES = {'first_class': 'first-class', 'accessibility': 'accessible', 'bicycle_space': 'bikes', 'air_conditioning': 'air-conditioning',
            'power_outlets': 'power-outlets', 'wifi': 'wifi', 'cctv': 'cctv', 'food_service': 'food', 'sleeping': 'sleeping'}
_classes: dict[str, tuple] = {}  # date -> (copy data it was made from, number -> class)
_unknown: set[str] = set()


def train_class(item: dict) -> dict:
    """One class of the assignments as the contract's trainClass: {series, name, cars (when the name says it),
    features, planned, source}. A name no series matches is 'unknown' (logged once)."""
    name = ' '.join(str(item.get('name') or '').replace('*', ' ').split())
    folded = fold(name)
    series = next((s for pattern, s in SERIES if pattern.search(folded)), 'unknown')
    if series == 'unknown' and name not in _unknown:
        _unknown.add(name)
        logger.warning('zamudil class "%s": no series matches; shown as unknown', name)
    features = [ours for theirs, ours in FEATURES.items() if (item.get('features') or {}).get(theirs) is True]
    if item.get('tables'):  # where the tables are ("first_class"); none: null
        features.append('tables')
    out = {'series': series, 'name': name, 'features': features, 'planned': True, 'source': SOURCE_NAME}
    cars = next((n for word, n in CARS.items() if word in folded), None)
    if cars:
        out['cars'] = cars
    return out


def merged_class(ours: dict, theirs: Optional[dict]) -> dict:
    """Our reader's class of a train (szsite/sets.py) over zamudil's: SŽ's set, cars and the features its page states
    lead; the features SŽ does not state come from zamudil's record when it names the same series."""
    reported = set(ours.get('reported') or ())
    out = {k: v for k, v in ours.items() if k != 'reported'}
    if theirs is not None and theirs['series'] == ours['series']:
        out['features'] = [*ours['features'], *(f for f in theirs['features'] if f not in reported and f not in ours['features'])]
    return out


def classes(day: date) -> dict[str, dict]:
    """Train number (text) → the class SŽ plans for it on `day`; empty without that date's copy. Our reader's sets
    of that day lead (szsite/sets.py, merged_class); zamudil keeps a train only where the reader names no series it
    knows, and alone covers the trains the reader did not reach, or every train while the reader has no list."""
    from .szsite import sets
    found = copy(CLASSES, day) if enabled() else None
    data = (found or {}).get('data')
    ours = sets.classes(day)
    key = day.isoformat()
    hit = _classes.get(key)
    if hit and hit[0] is data and hit[2] is ours:
        return hit[1]
    out: dict[str, dict] = {}
    for item in (data or {}).get('rollingStock') or []:
        made = train_class(item)
        for n in item.get('trainNumbers') or []:
            if str(n).isdigit():
                out.setdefault(str(int(n)), made)
    for n, made in ours.items():
        theirs = out.get(n)
        if theirs is None or made['series'] != 'unknown':
            out[n] = merged_class(made, theirs)
    if len(_classes) > 16:
        _classes.clear()
    _classes[key] = (data, out, ours)
    return out


def class_sources(day: date) -> dict:
    """Where `day`'s planned classes come from (for /health): {'lead': our reader's site while it has that day's list,
    else zamudil.si, 'trains': {source: number of trains}}."""
    from .szsite import sets
    counts: dict[str, int] = {}
    for made in classes(day).values():
        counts[made['source']] = counts.get(made['source'], 0) + 1
    return {'lead': sets.SOURCE_NAME if sets.classes(day) else SOURCE_NAME, 'trains': counts}


def class_of(number: Optional[str], day: date) -> Optional[dict]:
    """The planned class of train `number` on service day `day` (a copy of it), or None. zamudil fills a day's list
    through the day (35 of ~550 trains at midnight, 7 Nov) and has none for later dates: a train missing from it takes
    its class from the latest earlier day's list that has it (up to PAST_LISTS days back; a train's set rarely changes)."""
    if not number:
        return None
    key = str(number).lstrip('0')
    found = classes(day).get(key)
    start = min(day, today())
    for back in range(0 if start < day else 1, PAST_LISTS + 1):
        if found:
            break
        found = classes(start - timedelta(days=back)).get(key)
    return {**found, 'features': list(found['features'])} if found else None


# ---------------------------------------------------------------- works on the lines (G5)

WORKS_AHEAD = 14       # days: zamudil's maintenance covers this far
NEAR_WORK = 30.0       # m: a leg this close to a work's line runs along it
ALONG_WORK = 300.0     # m: … for at least this long,
WORK_SHARE = 0.2       # and for this share of the work's line (at most PART_OF_WORK): a Kranj train shares the first
PART_OF_WORK = 2000.0  # 1 km out of Ljubljana with the Ljubljana - Borovnica works, which are not on its way
_works: dict = {'stamp': None, 'value': []}


def _iso_day(value) -> Optional[str]:
    try:
        return date.fromisoformat(str(value)[:10]).isoformat()
    except ValueError:
        return None


def line_works() -> list[dict]:
    """Every work in the maintenance copy as a lineWork (contract): {id, title, message, relation, validFrom,
    validTo, geometry, sourceUrl}; works without dates or a line of two points are left out. Worked out once per
    copy (polled hourly). SŽ's own list leads while our reader keeps it fresh (szsite/works.py, PRESTOP_SZSITE_WORKS)."""
    from .szsite import works as sz_works
    ours = sz_works.line_works()
    if ours is not None:
        return ours
    found = copy(WORKS) if enabled() else None
    data = (found or {}).get('data') or {}
    stamp = (found or {}).get('fetchedAt'), id(data)
    if _works['stamp'] == stamp:
        return _works['value']
    out = []
    for w in data.get('works') or []:
        start, end = _iso_day(w.get('validFrom')), _iso_day(w.get('validTo'))
        line = [[round(float(p[0]), 6), round(float(p[1]), 6)] for p in w.get('geometry') or []
                if isinstance(p, (list, tuple)) and len(p) >= 2 and all(isinstance(x, (int, float)) for x in p[:2])
                and 13 < p[0] < 17 and 45 < p[1] < 47.5]  # [lon, lat] in and around Slovenia
        if not start or not end or len(line) < 2:
            continue
        text, url = markdown_text(w.get('body') or '')
        title, _ = markdown_text(w.get('title') or '')
        out.append({'id': str(w['id']), 'title': title or (w.get('relation') or ''), 'message': text, 'relation': str(w.get('relation') or ''),
                    'validFrom': start, 'validTo': end, 'geometry': line, 'sourceUrl': url})
    _works.update(stamp=stamp, value=out)
    return out


def works_source() -> str:
    """The /health id of the works `line_works` gives now."""
    from .szsite import works as sz_works
    return 'sz:site-works' if sz_works.copy() is not None else 'sz:zamudil-works'


def works_between(first: date, last: date) -> list[dict]:
    """The works in effect on any day from `first` to `last`."""
    a, b = first.isoformat(), last.isoformat()
    return [w for w in line_works() if w['validFrom'] <= b and w['validTo'] >= a]


def runs_along(leg: list, work: list, near: float = NEAR_WORK, along: float = ALONG_WORK) -> bool:
    """Whether a leg's line ([lon, lat]) runs within `near` m of a work's line for at least `along` m and a fair part
    of the work (WORK_SHARE of its length, at most PART_OF_WORK)."""
    from . import geometry
    if len(leg) < 2 or len(work) < 2:
        return False
    lat0 = work[0][1]
    pad_x, pad_y = near / geometry._kx(lat0), near / geometry.KY
    lo_x, hi_x = min(p[0] for p in work) - pad_x, max(p[0] for p in work) + pad_x
    lo_y, hi_y = min(p[1] for p in work) - pad_y, max(p[1] for p in work) + pad_y
    if max(p[0] for p in leg) < lo_x or min(p[0] for p in leg) > hi_x or max(p[1] for p in leg) < lo_y or min(p[1] for p in leg) > hi_y:
        return False
    segments = list(zip(geometry._local(work, lat0), geometry._local(work, lat0)[1:]))

    def close(p) -> bool:
        if not (lo_x <= p[0] <= hi_x and lo_y <= p[1] <= hi_y):
            return False
        [(x, y)] = geometry._local([p], lat0)
        for (ax, ay), (bx, by) in segments:
            dx, dy = bx - ax, by - ay
            t = max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / (dx * dx + dy * dy))) if dx or dy else 0.0
            if (x - ax - t * dx) ** 2 + (y - ay - t * dy) ** 2 <= near * near:
                return True
        return False
    points = geometry.densify(leg, near / 2)
    flags = [close(p) for p in points]
    length = sum(geometry.distance(a, b) for a, b, fa, fb in zip(points, points[1:], flags, flags[1:]) if fa and fb)
    return length >= max(along, min(WORK_SHARE * geometry.cumulative(work)[-1], PART_OF_WORK))


_records: dict = {'version': None, 'value': None}


def notice_records() -> Optional[list[dict]]:
    """`records` of every date's copy from today on, worked out again only when a copy changed; None when zamudil is
    off or no copy has data. Past lists (`past_lists`) add what today's cannot say: see `_with_past`."""
    if not enabled():
        return None
    lists, past = copies(NOTICES), past_lists()
    if not lists and not past:
        return None
    stamp = tuple((d.isoformat(), id(data)) for d, data in past + lists)
    if _records['version'] != stamp:
        _records.update(version=stamp, value=_with_past(lists, past))
    return _records['value']


def _with_past(lists: list[tuple[date, dict]], past: list[tuple[date, dict]]) -> list[dict]:
    """`records(lists)` and the past lists' readings. Each record keeps the trains its notice named on past dates, so
    closures.trains_of knows which kinds of day were read. zamudil's day turns at midnight with an empty list and fills
    later (00:06 on 2026-11-02 answered `{"notices": []}`): until today's list has notices, notices of the past lists
    whose days still run stay too, or every SŽ replacement would be gone overnight. Once it has them it decides which
    notices there are, as a notice SŽ took back is simply no longer listed."""
    current = records(lists)
    if not past:
        return current
    first = today()
    earlier = {r['ID_ovire'][0]: r for r in records(past)}
    for record in current:
        old = earlier.pop(record['ID_ovire'][0], None)
        if old:
            record['VlakiPoDnevih'] = [{**old['VlakiPoDnevih'][0], **record['VlakiPoDnevih'][0]}]
            record['Vlaki'] = [sorted({*old['Vlaki'][0], *record['Vlaki'][0]})]
    if any(d == first and (data or {}).get('notices') for d, data in lists):
        return current
    return sorted(current + [r for r in earlier.values() if _still_runs(r, first)], key=lambda r: r['ID_ovire'][0])


def _still_runs(record: dict, first: date) -> bool:
    """A record whose title's dates reach `first`; unreadable dates ('listed') stay, as its timetable may give them."""
    if record['CasVir'][0] == 'listed':
        return True
    return any(date(int(y), int(m), int(d)) >= first for d, m, y in re.findall(r'(\d{2})\.(\d{2})\.(\d{4})', record['Cas'][0]))
