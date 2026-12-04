"""Estimated delays of live vehicles whose feed gives none (KG1 L5).

`apply` runs once at the end of `sources._load_vehicles` and adds three optional fields to each vehicle, never touching
`delaySeconds` (that stays the feed's own number, so boards, statistics and the late lists keep their meaning):

- `delayStatus`: `live` (a delay of the feed or of SŽ), `estimated`, or `none`;
- `estimatedDelaySeconds` and `delayEstimate` (the basis), only when `estimated`;
- `delayWhy`, only when `none`: `timetable` (placed by its timetable, no position of its own) or `no-feed-delay` (it reports
  a position, the feed says nothing of its delay).

Bases, best first (spec 2026-12-04 §0 item 7; never the usual delay):
- `gps`: the reported position projected onto the trip's shape, compared with the timetable at that point. Only vehicles
  with a position of their own (observed, inferred), a trip the shape of which is known, and the next stop the feed names;
- `carried`: the vehicle's own last live delay on this same trip, up to LAST_KEEP seconds old;
- `previous-trip`: a bus that has not got far on its trip, on a learned `sure` or `probably` stay: the delay the vehicle
  had at the end of the trip before, less the layover slack (as `predictions.predict_leg` and the planner do).

A train's delay carried from the train whose set it is, and SŽ's forecasts, come through `trainlive` with `delayKind:
predicted` (they cannot be told apart from the vehicle's row) and stay `live` here: `delaySeconds` holds their number and
the existing `delayKind` look applies. `estimatedDelaySeconds` is the number of an estimate made here only.

Nothing here waits for anything: trips come from a cache filled by one background worker (`_fill`, only for vehicles
that lack a delay, once per trip and 6 hours), the previous run of a stay by `predictions._background`.
"""
import logging
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Optional

from django.conf import settings
from django.db import connection

from . import geometry

logger = logging.getLogger(__name__)

OFF_SHAPE_M = 120      # a report this far from the trip's shape is a detour: no estimate (the map's rule, L2)
AT_STOP_M = 30         # within this of a stop it stands there: the timetable says [arrival, departure]
MAX_ESTIMATE = 2 * 3600  # s: a bigger gap is a wrong match of position and trip, not a delay
LAST_KEEP = 600        # s a vehicle's own last live delay is carried
PLAN_TTL = 6 * 3600
PARTIAL_TTL = 120      # a trip whose roads are still being routed is looked at again soon
RETRY = 300            # s before a trip that could not be loaded is asked for again
BATCH = 40
FIRST_LEGS = 1         # the previous trip's delay counts only up to the first leg (next stop index <= this)

_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='delay-estimate')
_lock = threading.Lock()
_plans: dict[str, tuple[float, Optional[dict]]] = {}  # trip id -> (valid until, plan | None for a failed load)
_asked: set[str] = set()
_last: dict[str, tuple[str, int, float]] = {}  # vehicle id -> (trip id, live delay, when seen)


# ---------------------------------------------------------------- the trip's plan (shape + timetable)

def plan_of(run: dict) -> Optional[dict]:
    """The estimator's view of a loaded trip (`trips.load_trips`' entry): its shape and each stop's distance along it and
    scheduled times (epoch s)."""
    static, times = run.get('static') or {}, run.get('times') or []
    coords = static.get('geometry') or []
    if len(coords) < 2 or not times:
        return None
    by_position = {t['stopPosition']: t for t in times if t.get('serviceDay') is not None}
    stops = []
    for s in static.get('stops') or []:
        t = by_position.get(s.get('position'))
        if t is None or s.get('distance') is None:
            continue
        arrival, departure = t['serviceDay'] + t['scheduledArrival'], t['serviceDay'] + t['scheduledDeparture']
        stops.append({'id': s['stopId'], 'd': float(s['distance']), 'arr': arrival, 'dep': max(arrival, departure)})
    if len(stops) < 2:
        return None
    first = by_position[min(by_position)]
    return {'coords': coords, 'cum': geometry.cumulative(coords), 'stops': stops, 'routeId': static.get('routeId'),
            'start': first['scheduledDeparture'], 'day': run.get('serviceDate'), 'complete': bool(static.get('complete', True))}


def project(plan: dict, lat: float, lon: float, low: float, high: float) -> tuple[float, float]:
    """(metres along the shape, metres from it) of the nearest point on the part of the shape from `low` to `high`
    metres, so a line that passes the same street twice cannot match its other pass."""
    coords, cum = plan['coords'], plan['cum']
    kx = geometry._kx(coords[0][1])
    px, py = lon * kx, lat * geometry.KY
    best = (math.inf, 0.0)
    for i in range(len(coords) - 1):
        if cum[i + 1] < low:
            continue
        if cum[i] > high:
            break
        ax, ay, bx, by = coords[i][0] * kx, coords[i][1] * geometry.KY, coords[i + 1][0] * kx, coords[i + 1][1] * geometry.KY
        dx, dy = bx - ax, by - ay
        length2 = dx * dx + dy * dy
        t = 0.0 if length2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length2))
        off = math.hypot(ax + t * dx - px, ay + t * dy - py)
        if off < best[0]:
            best = (off, cum[i] + t * math.sqrt(length2))
    return best[1], best[0]


# ---------------------------------------------------------------- the three estimates

def _against(interval: tuple[float, float], at: float) -> int:
    """How far `at` is outside the timetable's [arrival, departure] at a stop: 0 inside, negative before (early)."""
    arrival, departure = interval
    return 0 if arrival <= at <= departure else round(at - departure) if at > departure else round(at - arrival)


def gps_delay(plan: dict, next_stop_id: str, lat: float, lon: float, at: float) -> Optional[int]:
    """Seconds the vehicle is late (negative: early) by where it is: the timetable's time at the point of the trip's shape
    nearest its report, against the report's own time `at`. None when it cannot be told: the stop is not on the trip, the
    report is off the shape, the vehicle is still waiting at the first stop, or the gap is not believable."""
    stops, found = plan['stops'], None
    for i, s in enumerate(stops):
        if s['id'] != next_stop_id or i == 0:
            continue
        a, b = stops[i - 1], s
        if b['d'] - a['d'] <= 0:
            continue
        along, off = project(plan, lat, lon, a['d'] - AT_STOP_M, b['d'] + AT_STOP_M)
        if off > OFF_SHAPE_M:
            continue
        if along >= b['d'] - AT_STOP_M:  # at the stop it is heading to
            delay = _against((b['arr'], b['dep']), at)
        elif along <= a['d'] + AT_STOP_M:  # still at the stop it left (or has not left)
            if i - 1 == 0 and at <= a['dep']:
                continue  # waiting for its first departure: nothing to say yet
            delay = _against((a['arr'], a['dep']), at)
        else:
            f = (along - a['d']) / (b['d'] - a['d'])
            delay = round(at - (a['dep'] + f * (b['arr'] - a['dep'])))
        if abs(delay) <= MAX_ESTIMATE and (found is None or off < found[0]):
            found = (off, delay)
    return found[1] if found else None


def carried_delay(vehicle_id: str, trip_id: Optional[str], now: float) -> Optional[int]:
    """The delay this vehicle last showed live on this same trip, while it is at most LAST_KEEP s old."""
    got = _last.get(vehicle_id)
    return got[1] if got and trip_id and got[0] == trip_id and now - got[2] <= LAST_KEEP else None


def previous_trip_delay(plan: dict, next_index: Optional[int]) -> Optional[int]:
    """What the vehicle's trip before carries into this one (a learned `sure` or `probably` stay, the layover's share
    taken off, never below 0), for a bus on its first leg. Read in the background: None until it is known."""
    from . import predictions
    if not settings.PRESTOP_PREDICTIONS or not plan.get('routeId') or plan.get('day') is None or next_index is None or next_index > FIRST_LEGS:
        return None
    route, start, day = plan['routeId'], plan['start'], plan['day']
    learned = predictions.departure(route, start, day)
    if not learned or learned['origin'] != 'continues' or learned.get('certainty') not in ('sure', 'probably'):
        return None
    prev = predictions._background(('estimate-previous', route, start, day), lambda: predictions.previous_trip(route, start, day), ttl=45)
    if not prev or prev['delaySeconds'] is None:
        return None
    return max(0, prev['delaySeconds'] - max(0, prev['slack'] or 0))


# ---------------------------------------------------------------- the trips (background)

def _fill(ids: list[str]) -> None:
    from . import trips
    now = time.time()
    try:
        found = trips.load_trips(ids)
    except Exception as e:  # noqa: BLE001 - an estimate is optional
        logger.warning('Trips for delay estimates unavailable: %r', e)
        found = {}
    finally:
        connection.close()
    with _lock:
        if len(_plans) > 5000:
            for k in [k for k, v in _plans.items() if v[0] <= now]:
                del _plans[k]
        for t in ids:
            try:
                plan = plan_of(found[t]) if t in found else None
            except Exception as e:  # noqa: BLE001
                logger.warning('Plan of %s for delay estimates failed: %r', t, e)
                plan = None
            _plans[t] = (now + (PLAN_TTL if plan and plan['complete'] else PARTIAL_TTL if plan else RETRY), plan)
            _asked.discard(t)


def _plan(trip_id: str, want: list[str]) -> Optional[dict]:
    got = _plans.get(trip_id)
    if got and got[0] > time.time():
        return got[1]
    if trip_id not in _asked:
        _asked.add(trip_id)
        want.append(trip_id)
    return None


# ---------------------------------------------------------------- the hook

def apply(vehicles: list[dict], now: Optional[float] = None) -> None:
    """Add `delayStatus` (and the estimate or the reason) to each vehicle, in place. Never raises, never waits."""
    try:
        _apply(vehicles, time.time() if now is None else now)
    except Exception as e:  # noqa: BLE001 - an estimate is optional, the vehicles are not
        logger.warning('Delay estimates failed: %r', e)


def _apply(vehicles: list[dict], now: float) -> None:
    want: list[str] = []
    for v in vehicles:
        if v.get('delaySeconds') is not None:
            v['delayStatus'] = 'live'
            if v.get('delayKind') != 'predicted':  # a carried or forecast delay is not this vehicle's own reading
                _last[v['id']] = (v.get('tripId') or '', v['delaySeconds'], now)
            continue
        found = _estimate(v, now, want)
        if found:
            v.update(delayStatus='estimated', estimatedDelaySeconds=found[0], delayEstimate=found[1])
        else:
            v.update(delayStatus='none', delayWhy='timetable' if v.get('quality') == 'scheduled' else 'no-feed-delay')
    if len(_last) > 4000:
        for k in [k for k, g in _last.items() if now - g[2] > LAST_KEEP]:
            del _last[k]
    if want:
        _pool.submit(_fill, want[:BATCH])
        for t in want[BATCH:]:
            _asked.discard(t)


def _estimate(v: dict, now: float, want: list[str]) -> Optional[tuple[int, str]]:
    trip_id = v.get('tripId')
    bus = v.get('mode') == 'bus' and not v.get('replacement')
    plan = _plan(trip_id, want) if trip_id and bus else None
    if plan and v.get('quality') in ('observed', 'inferred') and v.get('nextStopId'):
        at = _timestamp(v.get('updatedAt'))
        if at is not None:
            gps = gps_delay(plan, v['nextStopId'], v['latitude'], v['longitude'], at)
            if gps is not None:
                return gps, 'gps'
    own = carried_delay(v['id'], trip_id, now)
    if own is not None:
        return own, 'carried'
    if plan:
        index = next((i for i, s in enumerate(plan['stops']) if s['id'] == v.get('nextStopId')), None)
        prev = previous_trip_delay(plan, index)
        if prev is not None:
            return prev, 'previous-trip'
    return None


def _timestamp(iso: Optional[str]) -> Optional[float]:
    try:
        return datetime.fromisoformat(iso.replace('Z', '+00:00')).timestamp() if iso else None
    except ValueError:
        return None
