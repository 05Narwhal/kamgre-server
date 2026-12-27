"""Vehicles that turn around into a line (spec 2026-12-04 L4): a vehicle now on another line's trip that, by a learned stay
(`stays.py` for buses, `train_stays.py` for trains), goes on as a trip of this line. `GET /vehicles?routeId=R&turnaround=1`
lists them after the line's own vehicles, each a copy of its live row with `continuesInto` (the line, the departure it
becomes, how sure, and the delay it would carry). Only `sure` and `probably` stays count; nothing is made up when no
stay is known. Read only: the learned tables and the recorder's rows are looked at, never changed."""
import logging
import time
from datetime import datetime
from typing import Optional

from . import abroad, mapping, predictions, sz

logger = logging.getLogger(__name__)

MEMO_TTL = 20  # s: the line page asks every 8 s, and a stay and a vehicle's trip change slowly
_memo: dict[str, tuple[float, list[dict]]] = {}


def _counts(row: dict) -> Optional[str]:
    """How sure a learned stay is when it is shown at all: 'sure' or 'probably'; an uncalibrated `likely` is left out."""
    if row.get('level') == 'sure' or row.get('certainty') == 'sure':
        return 'sure'
    return 'probably' if row.get('certainty') == 'probably' else None


def _day_start(day) -> float:
    """Where a service day's times count from: local noon less 12 h, as GTFS has it."""
    return abroad.service_day_of(day)


def _live() -> dict[str, dict]:
    from . import sources
    return {v['id']: v for v in sources.vehicles.get().value}


def buses_into(route_id: str, name: str, day, now: float, live: dict[str, dict]) -> list[dict]:
    """Buses (any mode the recorder follows) now on the previous trip of a learned departure of `route_id`."""
    from prestop_statistics.aggregation import day_kind
    from prestop_statistics.blocks import LIVE_AGE
    from prestop_statistics.models import VehicleTrip
    ahead = {r['start']: r for r in predictions.learned_table().get((route_id, day_kind(day)), {}).values() if r['origin'] == 'continues'
             and r['prev_route_id'] and r['prev_route_id'] != route_id and _counts(r) and 0 <= _day_start(day) + r['start'] - now <= predictions.PREVIOUS_AHEAD}
    if not ahead:
        return []
    wanted = {(r['prev_route_id'], r['prev_start']): r for r in ahead.values()}
    # one query for every route that feeds this line, then the pairs are picked here
    running = VehicleTrip.objects.filter(service_date=day, route_id__in={route for route, _ in wanted}, last_seen__gte=_aware(now - LIVE_AGE)) \
        .values('route_id', 'start', 'trip_id', 'vehicle_id')
    out = []
    for run in running:
        row = wanted.get((run['route_id'], run['start']))
        v = live.get(run['vehicle_id'])
        # the vehicle must be on that very trip now (a vehicle already past it, or on another trip, is not turning around)
        if not row or not v or v.get('tripId') != run['trip_id'] or v['routeId'] == route_id:
            continue
        certainty = _same_stops(route_id, day, row, run['trip_id'])
        if not certainty:
            continue
        slack = row['absorb'] if row['absorb'] is not None else row['start'] - (row['prev_end'] or row['start'])
        delay = None if v.get('delaySeconds') is None else max(0, v['delaySeconds'] - max(0, slack or 0))
        out.append(_copy(v, route_id, name, _day_start(day) + row['start'], certainty, delay))
    return out


def _same_stops(route_id: str, day, row: dict, previous_trip_id: str) -> Optional[str]:
    """The certainty to show for a learned bus stay, or None when the boards would refuse it (predictions.stay_info): both
    trips must still have the stops they were learned with, unless the row also holds across patterns (then 'probably').
    The next trip is found in the line's own day (the page asking has just loaded it); a trip or pattern not known
    counts as a refusal."""
    from . import trips
    line = trips.load_line(route_id, day) or {}
    began = _day_start(day)
    next_trip = next((d['tripId'] for p in line.get('patterns') or [] for d in p.get('departures') or []
                      if round(datetime.fromisoformat(d['departure']).timestamp() - began) == row['start']), None)
    if not next_trip:
        return None
    patterns = predictions.trip_patterns([next_trip, previous_trip_id])
    if None in patterns.values():
        return None
    across = patterns[next_trip] != row['pattern'] or patterns[previous_trip_id] != row['prev_pattern']
    if across and not row.get('across'):
        return None
    return 'probably' if across else _counts(row)


def trains_into(route_id: str, name: str, day, live: dict[str, dict]) -> list[dict]:
    """The train whose set goes on as this line's train (train_stays), when it runs and the stay still fits the day."""
    from prestop_statistics import train_stays
    from . import sources, trainlive
    number = sz.train_parts(name)[1]
    stay = train_stays.comes_from(number)
    if not stay or stay['kind'] != 'continues' or not _counts(stay) or not train_stays.holds(stay, day):
        return []
    v = next((v for v in live.values() if v['mode'] == 'rail' and not v.get('replacement') and v.get('trainNumber') == stay['from_number']), None)
    if not v or v['routeId'] == route_id:
        return []
    at = _day_start(day) + stay['departure']
    run = train_stays._runs(day).get(stay['to_number'])
    came = trainlive.carried_for_trip(run['trip'], at) if run and stay.get('level') == 'sure' else None
    return [_copy(v, route_id, name, at, _counts(stay), came['delay'] if came else None)]


def _aware(epoch: float):
    from datetime import timezone
    return datetime.fromtimestamp(epoch, timezone.utc)


def _copy(vehicle: dict, route_id: str, name: str, departs: float, certainty: str, delay: Optional[int]) -> dict:
    """The live row with `continuesInto`; a new dict, the cached row is never touched."""
    into = {'routeId': route_id, 'name': name, 'departure': mapping.iso(departs), 'certainty': certainty}
    if delay is not None:
        into['delaySeconds'] = int(delay)
    return {**vehicle, 'continuesInto': into}


def vehicles_into(route_id: str, now: Optional[float] = None) -> list[dict]:
    """Every vehicle turning around into line `route_id` (nearest departure first); [] when none or when a learned table
    cannot be read: the line's own list stands without them."""
    now = now or time.time()
    hit = _memo.get(route_id)
    if hit and now - hit[0] < MEMO_TTL:
        return hit[1]
    from . import sources
    out: list[dict] = []
    try:
        route = sources.routes.get().value.get(route_id)
        if route:
            name = mapping.route_name(route) or ''
            day, live = predictions._service_day(now), _live()
            out = buses_into(route_id, name, day, now, live) if route.get('mode') != 'RAIL' else trains_into(route_id, name, day, live)
            out = sorted((v for v in out if mapping.fits_contract(v)), key=lambda v: v['continuesInto']['departure'])
    except Exception as e:  # noqa: BLE001 - optional: the line's own vehicles stand without them
        logger.warning('Turnaround vehicles of %s unavailable: %r', route_id, e)
    if len(_memo) > 500:
        _memo.clear()
    _memo[route_id] = (now, out)
    return out
