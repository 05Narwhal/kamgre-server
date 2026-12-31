"""The weather now at ARSO's automatic stations, for the 3D map (GET /api/v1/weather).

ARSO publishes one XML file of about a hundred stations, new every 10 minutes. It is read at most once in 10 minutes for
all workers together (the claim and the result are in the cache) and served as a short list. The app picks the stations
near what it shows by itself, so no person's place comes here. A field a station does not report stays empty and a code
that is not in ARSO's list is `none`: nothing is guessed. Source: Agencija RS za okolje, meteo.arso.gov.si (reuse with
the source named: meteo.arso.gov.si/uploads/meteo/help/en/notice.html).
"""
import logging
import math
import time
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from typing import Optional

import requests
from django.conf import settings
from django.core.cache import cache

from .upstream import session

logger = logging.getLogger(__name__)

EVERY = 10 * 60
OLD = 40 * 60  # a station's report older than this is no weather
LIMIT = 4 * 1024 * 1024  # the file is about 0.8 MB
KEY = 'prestop:weather:v1'
ASKED = 'prestop:weather:asked:v1'

# Present weather (`wwsyn_icon`): ARSO's list of codes, meteo.arso.gov.si/uploads/meteo/help/sl/xml_service.html.
PHENOMENA = {
    'FG': 'fog', 'DZ': 'drizzle', 'FZDZ': 'drizzle', 'RA': 'rain', 'FZRA': 'rain', 'SHRA': 'rain',
    'RASN': 'sleet', 'SHRASN': 'sleet', 'SHGR': 'sleet', 'SN': 'snow', 'SHSN': 'snow',
    'TS': 'storm', 'TSRA': 'storm', 'TSRASN': 'storm', 'TSSN': 'storm', 'TSGR': 'storm',
}
STRENGTHS = {'light': 1, 'mod': 2, 'heavy': 3}
# Cloud cover (`nn_icon`), from the same list.
SKIES = {
    'clear': 'clear', 'mostClear': 'clear', 'slightCloudy': 'clear',
    'partCloudy': 'cloudy', 'modCloudy': 'cloudy', 'prevCloudy': 'cloudy',
    'overcast': 'overcast', 'FG': 'fog',
}

_kept: Optional[list] = None  # this process's copy, for when the cache is down
_asked = 0.0


def phenomenon(code: str) -> Optional[tuple[str, int]]:
    """('rain', 1) for 'lightRA'; a phenomenon without a strength is moderate. None for a code ARSO does not list."""
    for word, strength in STRENGTHS.items():
        if code.startswith(word):
            kind = PHENOMENA.get(code[len(word):])
            return (kind, strength) if kind else None
    return (PHENOMENA[code], 2) if code in PHENOMENA else None


def condition(phenomena: str, combined: str) -> tuple[str, int]:
    """Kind and strength from a station's `wwsyn_icon` and `nn_icon-wwsyn_icon` ("overcast_lightRA"). What falls or
    hangs in the air counts before the clouds; one we don't know says nothing, not even that it is only cloudy."""
    sky, _, rest = combined.partition('_')
    code = phenomena or rest or ('' if sky in SKIES else sky)
    if code:
        known = phenomenon(code)
        return known or ('none', 0)
    kind = SKIES.get(sky)
    return (kind, 0) if kind else ('none', 0)


def _number(text: Optional[str], low: float, high: float) -> Optional[float]:
    try:
        value = float(text)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and low <= value <= high else None


def _reported(text: Optional[str]) -> Optional[float]:
    """"31 Dec 2026 01:40:00 +0000" as epoch seconds."""
    try:
        at = parsedate_to_datetime(text or '')
    except (TypeError, ValueError, IndexError):
        return None
    return at.timestamp() if at.tzinfo else None


def parse(xml: bytes) -> list[dict]:
    """The stations of ARSO's file, those with a place and a time; `at` (epoch seconds) is for leaving out old ones."""
    stations = []
    for node in ET.fromstring(xml).findall('metData'):
        def text(tag: str) -> str:
            return (node.findtext(tag) or '').strip()
        latitude, longitude = _number(text('domain_lat'), -90, 90), _number(text('domain_lon'), -180, 180)
        altitude, at = _number(text('domain_altitude'), -100, 5000), _reported(text('tsValid_issued_RFC822'))
        name = text('domain_longTitle') or text('domain_title')
        if latitude is None or longitude is None or altitude is None or at is None or not name:
            continue
        kind, strength = condition(text('wwsyn_icon'), text('nn_icon-wwsyn_icon'))
        temperature = _number(text('t'), -60, 60)
        if kind == 'none' and temperature is None:
            continue
        stations.append({'name': name, 'latitude': latitude, 'longitude': longitude, 'altitude': round(altitude),
                         'kind': kind, 'strength': strength, 'temperature': temperature,
                         'snow': _number(text('snow'), 0, 2000),  # cm on the ground
                         'visibility': _number(text('vis_val'), 0, 1000),  # km
                         'at': at})
    return stations


def _download() -> bytes:
    with session().get(settings.PRESTOP_WEATHER_URL, timeout=(5, 10), stream=True) as resp:
        resp.raise_for_status()
        size, chunks = 0, []
        for chunk in resp.iter_content(256 * 1024):
            size += len(chunk)
            if size > LIMIT:
                raise ValueError(f'more than {LIMIT} bytes')
            chunks.append(chunk)
    return b''.join(chunks)


def _claim(now: float) -> bool:
    """Whether this request is the one that reads ARSO: nobody has in the last 10 minutes."""
    global _asked
    try:
        return bool(cache.add(ASKED, 1, EVERY))
    except Exception:  # noqa: BLE001 - without the cache, once per 10 minutes per process
        if now - _asked < EVERY:
            return False
        _asked = now
        return True


def stations(now: Optional[float] = None) -> list[dict]:
    """The stations whose report is at most 40 minutes old; none when ARSO has given nothing that new."""
    global _kept
    if not settings.PRESTOP_WEATHER_URL:
        return []
    now = time.time() if now is None else now
    if _claim(now):
        try:
            found = parse(_download())
            if not found:
                raise ValueError('no stations in the file')
            _kept = found
            try:
                cache.set(KEY, found, OLD)
            except Exception:  # noqa: BLE001
                pass
        except (requests.RequestException, ET.ParseError, ValueError) as e:
            logger.warning('ARSO weather failed: %r', e)
    try:
        kept = cache.get(KEY) or _kept
    except Exception:  # noqa: BLE001
        kept = _kept
    return [s for s in kept or () if now - s['at'] <= OLD]
