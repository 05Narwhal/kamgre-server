"""Vehicles that turn around into a line (spec 2026-12-04 L4): a vehicle now on another line's trip that, by a learned stay
(`stays.py` for buses, `train_stays.py` for trains), goes on as a trip of this line. `GET /vehicles?routeId=R&turnaround=1`
lists them after the line's own vehicles, each a copy of its live row with `continuesInto` (the line, the departure it
becomes, how sure, and the delay it would carry). Only `sure` and `probably` stays count; nothing is made up when no
stay is known. Read only: the learned tables and the recorder's rows are looked at, never changed.

`GET /vehicles?routeId=R&incoming=T` (KG4 R1) asks the other way round: which vehicle is coming to run trip T, which
no vehicle runs yet. It is followed back through several trips while every link is `sure`, and may be on this same
line (the other direction)."""
import logging
import time
from datetime import datetime
from typing import Optional

from . import abroad, mapping, predictions, sz

logger = logging.getLogger(__name__)

MEMO_TTL = 20  # s: the line page asks every 8 s, and a stay and a vehicle's trip change slowly
_memo: dict[object, tuple[float, list[dict]]] = {}  # line, or (line, trip) for `incoming`
LATE_START = 3600  # s: this long after its time, a trip no vehicle has begun is no longer waited for
WALK_BUDGET = 3.0  # s the whole walk back may take: a line not loaded yet is slow, and nothing is better than a wait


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


def _departures(route_id: str, day) -> list[tuple[str, int]]:
    """(trip id, start) of every departure of a line on a day; start in seconds, as the learned tables have it."""
    from . import trips
    line = trips.load_line(route_id, day) or {}
    began = _day_start(day)
    return [(d['tripId'], round(datetime.fromisoformat(d['departure']).timestamp() - began))
            for p in line.get('patterns') or [] for d in p.get('departures') or []]


def _same_stops(route_id: str, day, row: dict, previous_trip_id: str, next_trip: Optional[str] = None) -> Optional[str]:
    """The certainty to show for a learned bus stay, or None when the boards would refuse it (predictions.stay_info): both
    trips must still have the stops they were learned with, unless the row also holds across patterns (then 'probably').
    The next trip, unless the caller names it, is found in the line's own day (the page asking has just loaded it);
    a trip or pattern not known counts as a refusal."""
    next_trip = next_trip or next((trip for trip, start in _departures(route_id, day) if start == row['start']), None)
    if not next_trip:
        return None
    patterns = predictions.trip_patterns([next_trip, previous_trip_id])
    if None in patterns.values():
        return None
    across = patterns[next_trip] != row['pattern'] or patterns[previous_trip_id] != row['prev_pattern']
    if across and not row.get('across'):
        return None
    return 'probably' if across else _counts(row)


def _which(route_id: str, day, start: int, pattern: str) -> Optional[str]:
    """The one trip of a line at a time that a learned row speaks of. A line often leaves both ends at once, and the
    stops the row was learned with tell those apart. None when two buses of one pattern leave together (twins: the
    row, one per time, cannot say which), or when no trip is there."""
    at_once = [trip for trip, at in _departures(route_id, day) if at == start]
    if len(at_once) > 1:
        patterns = predictions.trip_patterns(at_once)
        at_once = [trip for trip in at_once if patterns.get(trip) in (pattern, None)]  # unknown stops may be the twin
    return at_once[0] if len(at_once) == 1 else None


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


def _copy(vehicle: dict, route_id: str, name: str, departs: float, certainty: str, delay: Optional[int], trip_id: Optional[str] = None) -> dict:
    """The live row with `continuesInto`; a new dict, the cached row is never touched."""
    into = {'routeId': route_id, 'name': name, 'departure': mapping.iso(departs), 'certainty': certainty}
    if trip_id:
        into['tripId'] = trip_id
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


def _coming_bus(route_id: str, name: str, day, trip_id: str, start: int, live: dict[str, dict], now: float) -> Optional[dict]:
    """The bus that will run trip `trip_id`: on the previous trip of its learned stay, or (every link `sure`) on one
    further back. Each link must still have the stops it was learned with. None when a link is unknown, when it cannot
    be said which trip a learned row speaks of (_which), when the bus found has moved elsewhere, or when the walk takes
    too long."""
    from prestop_statistics.blocks import LIVE_AGE
    from prestop_statistics.models import VehicleTrip
    until = time.monotonic() + WALK_BUDGET
    key, next_trip, certainty, slacks = (route_id, start), trip_id, 'sure', []
    for _ in range(predictions.CHAIN_HOPS):
        row = predictions.departure(*key, day)
        if not row or row['origin'] != 'continues' or not row['prev_route_id'] or not _counts(row) or time.monotonic() > until:
            return None
        # the trip asked about, at the first link: its twin, or the other end's departure, is not what the row says
        if _which(key[0], day, key[1], row['pattern']) != next_trip:
            return None
        before = (row['prev_route_id'], row['prev_start'])
        previous_trip = _which(before[0], day, before[1], row['prev_pattern'])
        if not previous_trip:
            return None
        run = VehicleTrip.objects.filter(service_date=day, route_id=before[0], trip_id=previous_trip) \
            .order_by('-last_seen').values('trip_id', 'vehicle_id', 'last_seen').first()
        shown = _same_stops(key[0], day, row, previous_trip, next_trip)
        if not shown or (slacks and shown != 'sure'):  # past the previous trip, every link must be `sure`
            return None
        if shown != 'sure':
            certainty = 'probably'
        slacks.append(row['absorb'] if row['absorb'] is not None else key[1] - (row['prev_end'] or key[1]))
        if run:
            v = live.get(run['vehicle_id'])
            if run['last_seen'].timestamp() < now - LIVE_AGE or not v or v.get('tripId') != run['trip_id']:
                return None
            delay = v.get('delaySeconds')
            if delay is not None:
                for slack in reversed(slacks):  # each layover takes up its share, the one nearest the bus first
                    delay = max(0, delay - max(0, slack or 0))
            return _copy(v, route_id, name, _day_start(day) + start, certainty, delay, trip_id)
        if certainty != 'sure':  # a `probably` link says nothing about where the bus was before it
            return None
        key, next_trip = before, previous_trip
    return None


def _coming_train(route_id: str, name: str, day, trip_id: str, departs: float, live: dict[str, dict]) -> Optional[dict]:
    """The train whose set goes on as this one: trains_into's, when the stay is `sure` and it is this very departure."""
    for v in trains_into(route_id, name, day, live):
        into = v['continuesInto']
        if into['certainty'] == 'sure' and abs(datetime.fromisoformat(into['departure'].replace('Z', '+00:00')).timestamp() - departs) < 60:
            return {**v, 'continuesInto': {**into, 'tripId': trip_id}}
    return None


def coming_for(route_id: str, trip_id: str, now: Optional[float] = None) -> list[dict]:
    """[the vehicle coming to run trip `trip_id` of line `route_id`], or [] when none is known: the trip is not today's,
    it is more than PREVIOUS_AHEAD off or LATE_START past, a vehicle is on it already (it shows as itself), or nothing
    learned says which vehicle comes."""
    now = now or time.time()
    hit = _memo.get((route_id, trip_id))
    if hit and now - hit[0] < MEMO_TTL:
        return hit[1]
    from . import sources
    out: list[dict] = []
    try:
        route = sources.routes.get().value.get(route_id)
        if route:
            day = predictions._service_day(now)
            start = dict(_departures(route_id, day)).get(trip_id)
            departs = None if start is None else _day_start(day) + start
            if departs is not None and -LATE_START <= departs - now <= predictions.PREVIOUS_AHEAD:
                live = _live()
                if not any(v.get('tripId') == trip_id for v in live.values()):
                    name = mapping.route_name(route) or ''
                    found = _coming_train(route_id, name, day, trip_id, departs, live) if route.get('mode') == 'RAIL' \
                        else _coming_bus(route_id, name, day, trip_id, start, live, now)
                    out = [found] if found and mapping.fits_contract(found) else []
    except Exception as e:  # noqa: BLE001 - optional: the page stands without it
        logger.warning('Coming vehicle of %s unavailable: %r', trip_id, e)
    if len(_memo) > 500:
        _memo.clear()
    _memo[(route_id, trip_id)] = (now, out)
    return out
