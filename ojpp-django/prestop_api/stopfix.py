"""Stop positions we correct on top of the feeds.

Feeds misplace stops: Koper's intercity station sat ~170 m south of the bus station, and
GPS-surveyed stops drift off the road. Two corrections apply, in this order of trust:

1. `data/stop_overrides.csv` (hand-maintained, version-controlled) wins over everything.
   Row types: `stop` moves one stop (with `merge_into` joins it to another stop's station, and
   with `label` renames it: LPP calls Aleja's pole "Avtomontaža"), `station` pins the marker of the merged station the stop belongs to, and
   `replacement` adds the stop where SŽ's replacement buses leave from (next to the station,
   not at it) — see replacement.py, and `keep` keeps a stop on the map and in search though it
   has no trip in the next days (stopservice.py hides those).
2. Placement on the road its lines use (`stopplace.py`, `manage.py place_stops`, cached in
   `data/stop_places.json` by stop id and feed position): moves of 8-60 m to the right-hand kerb.
3. Automatic snapping: a stop more than SNAP_METERS from a road buses can use moves to the
   nearest road point (Valhalla `locate`, cached in `data/stop_snaps.json` by stop id and
   position). A stop that would move more than MAX_SNAP_METERS stays put and is listed in the
   report for a person to check. `manage.py snap_stops` fills the cache and writes the report;
   serving never calls Valhalla for snaps.

Both are pure functions of the feed and these files, so applying them twice changes nothing.
"""
import csv
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Iterable, Optional

from . import geometry, stopgroups

logger = logging.getLogger(__name__)

DATA = Path(__file__).resolve().parent / 'data'
OVERRIDES = DATA / 'stop_overrides.csv'
SNAPS = DATA / 'stop_snaps.json'
REPORT = DATA / 'stop_report.csv'
PLACES = DATA / 'stop_places.json'  # manage.py place_stops: stops moved onto the road their lines use (stopplace.py)
PLACED = '@places'  # the snaps entry holding PLACES (snap keys always contain a stop id before the '@')
SNAP_METERS = 40       # a stop further than this from a bus road is snapped onto it
MAX_SNAP_METERS = 150  # ... unless the road is further than this: then a person checks it
TYPES = {'stop', 'station', 'replacement', 'keep'}


def _float(value) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def read_overrides(path: Path = OVERRIDES) -> dict:
    """{'stops': id -> (lat, lon), 'stations': id -> (lat, lon), 'merge': id -> target id, 'names': id -> name,
    'replacement': station id -> [{'lat', 'lon', 'label', 'toward'}], 'keep': stop ids}. Bad rows are logged and skipped."""
    out = {'stops': {}, 'stations': {}, 'merge': {}, 'names': {}, 'replacement': {}, 'keep': set()}
    if not path.exists():
        return out
    with open(path, newline='', encoding='utf-8') as handle:
        for n, row in enumerate(csv.DictReader(line for line in handle if not line.startswith('#')), start=2):
            stop_id = (row.get('stop_id') or '').strip()
            kind = (row.get('type') or 'stop').strip() or 'stop'
            lat, lon = _float(row.get('lat')), _float(row.get('lon'))
            if not stop_id or kind not in TYPES or (lat is None) != (lon is None):
                logger.warning('stop_overrides.csv line %s skipped: %s', n, row)
                continue
            if kind == 'replacement':
                if lat is not None:
                    out['replacement'].setdefault(stop_id, []).append({'lat': lat, 'lon': lon, 'label': (row.get('label') or '').strip(),
                                                                      'toward': (row.get('toward') or '').strip()})
                continue
            if kind == 'keep':
                out['keep'].add(stop_id)
                continue
            if lat is not None:
                out['stations' if kind == 'station' else 'stops'][stop_id] = (lat, lon)
            target = (row.get('merge_into') or '').strip()
            if target and target != stop_id:
                out['merge'][stop_id] = target
            if kind == 'stop' and (row.get('label') or '').strip():
                out['names'][stop_id] = row['label'].strip()
    return out


def snap_key(stop_id: str, lat: float, lon: float) -> str:
    return f'{stop_id}@{lat:.5f},{lon:.5f}'


def read_snaps(path: Path = SNAPS) -> dict:
    """snap key -> [road lat, road lon, metres off the road]."""
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def read_places(path: Path = PLACES) -> dict:
    """snap key -> [lat, lon, metres moved, why] for the stops `manage.py place_stops` moves onto their lines' road."""
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def snapped(stop_id: str, lat: float, lon: float, snaps: dict) -> Optional[tuple[float, float]]:
    """The place on its lines' road (`stopplace`, the PLACED entry of `snaps`), else the road position for a stop
    that is off the road by more than SNAP_METERS but not MAX_SNAP_METERS."""
    key = snap_key(stop_id, lat, lon)
    placed = (snaps.get(PLACED) or {}).get(key)
    if placed:
        return placed[0], placed[1]
    hit = snaps.get(key)
    if hit and SNAP_METERS < hit[2] <= MAX_SNAP_METERS:
        return hit[0], hit[1]
    return None


def placed_ids(raw_stops: Iterable[dict], overrides: dict, snaps: dict) -> set[str]:
    """Ids of the raw (feed-position) stops that `correct` puts at their place on their lines' road (not overridden):
    their lines know the side, so `stopgroups.merge` puts their marker there and `place_sides` leaves it."""
    places = snaps.get(PLACED) or {}
    return {s['gtfsId'] for s in raw_stops if s.get('lat') is not None and s.get('lon') is not None
            and s['gtfsId'] not in overrides['stops'] and snap_key(s['gtfsId'], s['lat'], s['lon']) in places}


def corrected(stop_id: str, lat: float, lon: float, overrides: dict, snaps: dict) -> tuple[float, float]:
    """A stop's position after the override table, then the road snap."""
    if stop_id in overrides['stops']:
        return overrides['stops'][stop_id]
    return snapped(stop_id, lat, lon, snaps) or (lat, lon)


def correct(raw_stops: Iterable[dict], overrides: dict, snaps: dict) -> list[dict]:
    """OTP stops with corrected `lat`/`lon` (copies; the feed's position kept as `feedLat`/`feedLon`) and names."""
    out = []
    names = overrides.get('names') or {}
    for s in raw_stops:
        if s.get('gtfsId') in names:
            s = {**s, 'name': names[s['gtfsId']]}
        if s.get('lat') is None or s.get('lon') is None:
            out.append(s)
            continue
        lat, lon = corrected(s['gtfsId'], s['lat'], s['lon'], overrides, snaps)
        out.append(s if (lat, lon) == (s['lat'], s['lon']) else {**s, 'lat': lat, 'lon': lon, 'feedLat': s['lat'], 'feedLon': s['lon']})
    return out


# ---------------------------------------------------------------- serving-time lookup

_lock = threading.Lock()
_loaded: dict = {'stamp': None, 'overrides': None, 'snaps': None, 'checked': 0.0}
STAMP_EVERY = 10  # s between checks for an edited file (a stat per stop was most of a 10 s rebuild)


def _stamp():
    return tuple(os.stat(p).st_mtime if p.exists() else None for p in (OVERRIDES, SNAPS, PLACES))


def tables() -> tuple[dict, dict]:
    """(overrides, snaps), re-read when either file changes (checked every STAMP_EVERY s)."""
    now = time.monotonic()
    if _loaded['overrides'] is not None and now - _loaded['checked'] < STAMP_EVERY:
        return _loaded['overrides'], _loaded['snaps']
    stamp = _stamp()
    with _lock:
        _loaded['checked'] = now
        if _loaded['stamp'] != stamp:
            _loaded.update(stamp=stamp, overrides=read_overrides(), snaps={**read_snaps(), PLACED: read_places()})
        return _loaded['overrides'], _loaded['snaps']


def position(stop_id: Optional[str], lat: float, lon: float) -> tuple[float, float]:
    """Corrected position for a stop seen in a trip or journey (the feed's when there is no correction)."""
    if not stop_id:
        return lat, lon
    overrides, snaps = tables()
    return corrected(stop_id, lat, lon, overrides, snaps)


def renamed(stop_id: Optional[str], name):
    """A stop's name after the override table (trip and line views read names from OTP directly)."""
    return (tables()[0].get('names') or {}).get(stop_id) or name if stop_id else name


OSM_STOPS = DATA / 'osm_bus_stops.json'
_osm: dict = {'poles': None}


def osm_poles() -> list[tuple[float, float]]:
    """OpenStreetMap's bus stop poles (scripts/build-osm-points.py), read once; none when the file is missing."""
    if _osm['poles'] is None:
        try:
            _osm['poles'] = [tuple(p) for p in json.loads(OSM_STOPS.read_text(encoding='utf-8'))['stops']]
        except (OSError, ValueError, KeyError):
            _osm['poles'] = []
    return _osm['poles']


BARRIERS = DATA / 'stop_barriers.json'
_barriers: dict = {'index': None}


def barriers() -> dict:
    """Rivers and motorways between stops (scripts/build-stop-barriers.py), indexed for stopgroups.crosses, read once;
    none when the file is missing."""
    if _barriers['index'] is None:
        try:
            _barriers['index'] = stopgroups.barrier_index(json.loads(BARRIERS.read_text(encoding='utf-8'))['lines'])
        except (OSError, ValueError, KeyError):
            _barriers['index'] = {}
    return _barriers['index']


def replacement_stops(station_ids: Iterable[str]) -> list[dict]:
    overrides, _ = tables()
    return [{**r, 'stationId': sid} for sid in station_ids for r in overrides['replacement'].get(sid, [])]


# ---------------------------------------------------------------- Valhalla locate (snap_stops command)

def road_point(answer: dict) -> Optional[tuple[float, float, float]]:
    """Nearest correlated road point of one `locate` answer and its distance from the input."""
    best = None
    for edge in answer.get('edges') or []:
        lat, lon = edge.get('correlated_lat'), edge.get('correlated_lon')
        if lat is None or lon is None:
            continue
        d = geometry.distance([answer['input_lon'], answer['input_lat']], [lon, lat])
        if best is None or d < best[2]:
            best = (round(lat, 6), round(lon, 6), round(d, 1))
    return best


def stop_name(label: str, station: str) -> str:
    """What to call a replacement-bus stop: SŽ's description where it names the place ("Avtobusna postaja
    Ljubljana (peroni 37, 38 in 39)", "Avtobusno postajališče SŽ Šiška"), with the station put first where
    it doesn't ("Zunanja stran železniške postaje" → "Črnomelj · Zunanja stran železniške postaje")."""
    from .mapping import fold
    label, station = (label or '').strip(), (station or '').strip()
    if not label:
        return station
    words = [w for w in fold(station).replace('-', ' ').split() if len(w) > 2]
    if not station or any(w in fold(label) for w in words):
        return label
    return f'{station} · {label}'
