"""POST /api/v1/journeys/chain: when a saved trip's rides next work, in that order (KG5 P3).

The chain says for each ride the line, the operator, the kind and the two stops. The answer is up to ANSWERS journeys
in the planner's shape, made from the stations' boards and the runs' own stops, never from the planner's gateway, so a
ride is only ever one the boards show. Nothing of the request is stored or logged."""
import hashlib
import json
import logging
import threading
import time
from datetime import datetime, timedelta
from typing import Iterator, Optional
from zoneinfo import ZoneInfo

from . import geometry, journeys as planner, leg_alerts, mapping, predictions, sources, supplement, tracks, transfer_walk, trips
from . import operators as companies
from .upstream import UpstreamError, otp

logger = logging.getLogger(__name__)
LOCAL = ZoneInfo('Europe/Ljubljana')

MAX_RIDES = 6
ANSWERS = 3
HORIZON = 86400          # s: the first ride leaves within this, else "does not run in this order today"
SEARCH_DAYS = 7          # ... and the next day it does is looked for this far
MAX_WAIT = 3 * 3600      # s: a longer wait at a change is not this trip any more
BOARDS = 40              # boards read for one request at most
SEARCH_SECONDS = 12      # ... and for no longer than this: the app gives up at 15
RUNS_AT_ONCE = 6         # runs whose stops are loaded together
FIRST_RUNS = 120         # departures of one ride tried at most: a bus every 10 minutes goes on while another line is out
SAME_PLACE = 30          # m: two ride ends this close need no walk
KEEP = 30                # s an answer is kept
KEEP_NEXT_DAY = 600      # s the next day a chain runs is kept: it takes several boards to find
KEPT, KEPT_DAYS = 100, 500  # answers (with their shapes) and next days kept at most
LONGEST_TRAIN = 4 * 3600  # s: a train leaving later than this before the service day's end may arrive after it
MODES = {'rail', 'bus'}
VEHICLES = {'ferry', 'funicular', 'cableCar', 'carTrain'}
ID_LENGTH, NAME_LENGTH = 100, 200

_answers: dict[str, tuple[float, dict]] = {}
_next_days: dict[str, tuple[float, Optional[str]]] = {}
_lock = threading.Lock()


def _bad(message: str):
    raise planner.RequestError('INVALID_REQUEST', message)


def _text(value, field: str, limit: int) -> str:
    if not isinstance(value, str) or not 0 < len(value) <= limit:
        _bad(f'{field} must be a text of up to {limit} characters')
    return value


def _id(value, field: str) -> str:
    if ':' not in _text(value, field, ID_LENGTH).strip(':'):
        _bad(f'{field} must be a feed id')
    return value


def _stop(value, field: str) -> dict:
    place = planner._place(value, field)
    return {'stopId': _id(place.get('stopId'), f'{field}.stopId'), 'name': _text(place['name'], f'{field}.name', NAME_LENGTH),
            'latitude': float(place['latitude']), 'longitude': float(place['longitude'])}


def _ride(value, i: int) -> dict:
    field = f'chain[{i}]'
    if not isinstance(value, dict):
        _bad(f'{field} must be a ride')
    mode, vehicle = value.get('mode'), value.get('vehicle')
    if not isinstance(mode, str) or mode not in MODES:
        _bad(f'{field}.mode must be rail or bus')
    if vehicle is not None and (not isinstance(vehicle, str) or vehicle not in VEHICLES):
        _bad(f'{field}.vehicle is unknown')
    return {'mode': mode, 'vehicle': vehicle, 'routeId': _id(value.get('routeId'), f'{field}.routeId'),
            'routeName': _text(value.get('routeName'), f'{field}.routeName', NAME_LENGTH),
            'operatorId': _id(value.get('operatorId'), f'{field}.operatorId'),
            'from': _stop(value.get('from'), f'{field}.from'), 'to': _stop(value.get('to'), f'{field}.to')}


def parse_request(body, now: float) -> dict:
    if not isinstance(body, dict):
        _bad('Expected a JSON object')
    chain = body.get('chain')
    if not isinstance(chain, list) or not 1 <= len(chain) <= MAX_RIDES:
        _bad(f'chain must have 1 to {MAX_RIDES} rides')
    at = now
    if body.get('at') is not None:
        try:
            when = datetime.fromisoformat(str(body['at']).replace('Z', '+00:00'))
        except ValueError:
            _bad('at must be an ISO timestamp with offset')
        if when.tzinfo is None:
            _bad('at must include a UTC offset')
        at = when.timestamp()
        if not now - 86400 <= at <= now + 30 * 86400:
            _bad('at must be between yesterday and 30 days ahead')
    slack = body.get('minTransferSeconds', 180)
    if not isinstance(slack, int) or isinstance(slack, bool) or not 0 <= slack <= 1800:
        _bad('minTransferSeconds must be 0–1800')
    return {'chain': [_ride(r, i) for i, r in enumerate(chain)], 'at': at, 'minTransferSeconds': slack,
            'priceProfile': planner._price_profile(body.get('priceProfile'))}


def _key(req: dict, language: str) -> str:
    return hashlib.sha256(json.dumps([req['chain'], int(req['at']) // KEEP, req['minTransferSeconds'], req['priceProfile'], language],
                                     sort_keys=True).encode()).hexdigest()


def cached(req: dict, language: str) -> Optional[dict]:
    hit = _answers.get(_key(req, language))
    return hit[1] if hit and time.monotonic() - hit[0] < KEEP else None


def _keep(store: dict, key: str, value, ttl: float, most: int) -> None:
    with _lock:
        now = time.monotonic()
        for old in [k for k, (kept, _) in store.items() if now - kept >= ttl]:
            del store[old]
        if len(store) >= most:
            store.clear()
        store[key] = (now, value)


# ---------------------------------------------------------------- the boards

CALLS_Q = ('s%d: stop(id: %s) { stoptimesForPatterns(startTime: %d, timeRange: %d, numberOfDepartures: 1, omitNonPickups: true) '
           '{ pattern { route { gtfsId shortName longName } } stoptimes { serviceDay scheduledDeparture } } }')


def next_call(ride: dict, after: float) -> Optional[float]:
    """When a bus line next leaves the ride's first stop by the timetable, within the coming week (inf: not at all), so
    no board has to be read through to learn that it does not. None when that cannot be said: a train (its line is
    every train between the two stops), a supplementary feed's stop, or no answer."""
    if ride['mode'] == 'rail' and not ride['vehicle']:
        return None
    members = sources.stop_group(ride['from']['stopId'])
    stops = list(dict.fromkeys(m for pole in sources.board_poles(ride['from']['stopId']) for m in sources.stop_group(pole))) or members
    if any(supplement.owns(s) for s in stops):
        return None
    parts = ' '.join(CALLS_Q % (n, json.dumps(s), int(after), (SEARCH_DAYS + 1) * 86400) for n, s in enumerate(stops))
    try:
        data = otp().query('{ ' + parts + ' }', timeout=(5, 8))
    except UpstreamError as e:
        logger.warning('Next call of a saved line unknown: %r', e)
        return None
    if not any(data.values()):
        return None  # none of the stops is known: a feed renumbered them
    calls = [st['serviceDay'] + st['scheduledDeparture']
             for stop in data.values() if stop for pattern in stop.get('stoptimesForPatterns') or []
             if (route := (pattern.get('pattern') or {}).get('route') or {}).get('gtfsId') == ride['routeId']
             or mapping.route_name(route) == ride['routeName']
             for st in pattern.get('stoptimes') or []]
    return min(calls, default=float('inf'))


def _ts(stamp: str) -> float:
    return datetime.fromisoformat(stamp.replace('Z', '+00:00')).timestamp()


def _leaves(row: dict) -> float:
    return _ts(row['effectiveAt'] or row['scheduledAt'])


def next_service_day(at: float) -> float:
    """The next 04:00 in Ljubljana after `at`, where the next service day's boards begin."""
    local = datetime.fromtimestamp(at, LOCAL)
    four = local.replace(hour=sources.SERVICE_DAY_ENDS_HOUR, minute=0, second=0, microsecond=0)
    return (four if local < four else four + timedelta(days=1)).timestamp()


def same_line(row: dict, ride: dict) -> bool:
    """Whether a board's row is the saved ride's line. A train is its own route in the feed (one a train number), so
    any train of that railway will do, and the bus that runs for one; its own stops then say whether it goes there."""
    if ride['mode'] == 'rail' and not ride['vehicle']:
        if row.get('replacement'):
            return bool(row.get('replacesTrain'))
        return row['mode'] == 'rail' and not row.get('vehicle') and companies.canonical(row['operatorId']) == companies.canonical(ride['operatorId'])
    if row.get('replacement') or row.get('vehicle') != ride['vehicle'] or (row['mode'] != ride['mode'] and not ride['vehicle']):
        return False
    return row['routeId'] == ride['routeId'] or (row['routeName'] == ride['routeName']
                                                 and companies.canonical(row['operatorId']) == companies.canonical(ride['operatorId']))


class Search:
    """One request's reading: boards and runs, each read once."""

    def __init__(self, language: str, deadline: float = float('inf')):
        self.language, self.deadline = language, deadline
        self.calls: dict[tuple, tuple[float, Optional[float]]] = {}  # (line, stop) -> (asked from, next_call)
        self.boards: dict[tuple, list] = {}  # (stop, kind) -> [(from, rows)]
        self.read = 0
        self.runs: dict[tuple, Optional[dict]] = {}
        self.cut = False  # something was left unread, so "it does not run" cannot be said

    def late(self) -> bool:
        if time.monotonic() <= self.deadline:
            return False
        self.cut = True
        return True

    def board(self, stop_id: str, start: int, kind: str = 'departure') -> Optional[list]:
        """A stop's board from `start`, or one already read that covers that time. None when it cannot be had: the
        request's boards or time are used up, or the stop is not known. Only departures are needed for an answer."""
        pages = self.boards.setdefault((stop_id, kind), [])
        for since, rows in pages:
            if since == start:
                return rows
            if rows is not None and since < start:
                until = max(_ts(r['scheduledAt']) for r in rows) if len(rows) >= sources.BOARD_MAX else next_service_day(since)
                if start < until:
                    return rows
        rows = None
        if self.read < BOARDS and not self.late():
            self.read += 1
            rows = sources.board(stop_id, kind, start, self.language)
            pages.append((start, rows))
        if rows is None and kind == 'departure':
            self.cut = True
        return rows

    def next_call(self, ride: dict, after: float) -> Optional[float]:
        """next_call, asked once: what was found from an earlier time stands until it has passed."""
        key = (ride['routeId'], ride['from']['stopId'])
        asked, call = self.calls.get(key, (None, None))
        if asked is None or not (after >= asked and (call is None or after <= call)):
            if self.late():
                return None
            asked, call = self.calls[key] = after, next_call(ride, after)
        return call

    def reaching(self, ride: dict, start: int) -> Optional[set]:
        """The trains that arrive at the ride's end stop from `start`, so a station's many other trains are not opened
        one by one. None when the end's board cannot say: not had, empty or cut short."""
        rows = self.board(ride['to']['stopId'], start, 'arrival')
        return {r['tripId'] for r in rows} if rows and len(rows) < sources.BOARD_MAX else None

    def departures(self, ride: dict, earliest: float, latest: float) -> Iterator[dict]:
        """The line's departures at the ride's first stop from `earliest` to `latest`, in the order they leave."""
        stop, start, seen = ride['from']['stopId'], int(earliest) // 60 * 60, set()
        train = ride['mode'] == 'rail' and not ride['vehicle']
        # An hour back: a late one is still to come.
        if (call := self.next_call(ride, start - 3600)) is not None:
            if call > latest:
                return
            start = max(start, int(call) // 60 * 60)
        while start <= latest:
            rows = self.board(stop, start)
            if rows is None:
                return
            due = [r for r in rows if r['id'] not in seen and not r['canceled'] and same_line(r, ride)
                   and earliest <= _leaves(r) <= latest]
            if train and due and (there := self.reaching(ride, start)) is not None:
                over = next_service_day(start) - LONGEST_TRAIN
                due = [r for r in due if r.get('replacement') or r['tripId'] in there or _ts(r['scheduledAt']) > over]
            yield from sorted(due, key=_leaves)
            seen.update(r['id'] for r in rows)
            if len(rows) >= sources.BOARD_MAX:  # a cut board goes on from its last row's time
                start = max(start + 60, int(max(_ts(r['scheduledAt']) for r in rows)) // 60 * 60)
            else:
                start = int(next_service_day(start))

    def load(self, rows: list[dict]) -> None:
        by_day: dict = {}
        for row in rows:
            day = sources._row_day(row)
            if (row['tripId'], day) not in self.runs:
                by_day.setdefault(day, []).append(row['tripId'])
        for day, ids in by_day.items():
            found = trips.load_trips(list(dict.fromkeys(ids)), day)
            for trip_id in ids:
                entry = found.get(trip_id)
                self.runs[(trip_id, day)] = trips.build_trip(entry, {}) if entry else None

    def section(self, row: dict, ride: dict) -> Optional[tuple[dict, int, int]]:
        """(the run, where it is boarded, where it is left) when the row's run goes on to the ride's end stop."""
        run = self.runs.get((row['tripId'], sources._row_day(row)))
        if not run:
            return None
        stops, scheduled = run['stops'], _ts(row['scheduledAt'])
        here = set(sources.stop_group(row['stopId']))
        at_time = [i for i, s in enumerate(stops) if abs(_ts(s['scheduledDeparture']) - scheduled) <= 60]
        start = next((i for i in at_time if stops[i]['stopId'] in here), at_time[0] if at_time else None)
        if start is None:
            start = next((i for i, s in enumerate(stops) if s['stopId'] in here), None)
        if start is None or stops[start]['canceled']:
            return None
        end_id, name = ride['to']['stopId'], mapping.fold(ride['to']['name'])
        there = {m for pole in sources.board_poles(end_id) for m in sources.stop_group(pole)} | {end_id}
        end = next((i for i in range(start + 1, len(stops)) if stops[i]['stopId'] in there), None)
        if end is None:  # the feed renumbered its stops since the trip was saved
            end = next((i for i in range(start + 1, len(stops)) if mapping.fold(stops[i]['name']) == name), None)
        return None if end is None or stops[end]['canceled'] else (run, start, end)

    def fitting(self, ride: dict, earliest: float, latest: float) -> Iterator[tuple]:
        """(row, run, board, leave) of the departures that go where the ride goes, in the order they leave."""
        tried = 0
        rows = self.departures(ride, earliest, latest)
        while True:
            batch = [row for _, row in zip(range(RUNS_AT_ONCE), rows)]
            if not batch:
                return
            if tried >= FIRST_RUNS or self.late():
                self.cut = True
                return
            tried += len(batch)
            self.load(batch)
            for row in batch:
                if found := self.section(row, ride):
                    yield (row, *found)


# ---------------------------------------------------------------- the journey

def _shifted(stamp: str, seconds: float) -> str:
    return mapping.iso(_ts(stamp) + seconds)


def _place(stop: dict, stop_id: str) -> dict:
    return {'name': stop['name'], 'latitude': stop['latitude'], 'longitude': stop['longitude'], 'kind': 'station',
            'stopId': stop_id, 'id': stop_id}


def _leg(leg_id: str, row: dict, run: dict, i: int, j: int) -> dict:
    a, b = run['stops'][i], run['stops'][j]
    live = row['effectiveAt'] is not None
    departs = row['effectiveAt'] or row['scheduledAt']
    delay = round(_ts(departs) - _ts(row['scheduledAt'])) if live else None
    arrives = b['effectiveArrival'] or (_shifted(b['scheduledArrival'], delay) if delay else b['scheduledArrival'])
    if _ts(arrives) < _ts(departs):
        arrives = departs
    line = run['geometry']
    shape = geometry.slice_between(line, geometry.cumulative(line), a['distance'], b['distance']) if len(line) > 1 else []
    thin = geometry.bus_line if row['mode'] == 'bus' else mapping.thin
    shape = thin(shape) if len(shape) > 1 else [[a['longitude'], a['latitude']], [b['longitude'], b['latitude']]]
    return {'id': leg_id, 'mode': row['mode'], 'operatorId': row['operatorId'], 'routeId': row['routeId'], 'tripId': row['tripId'],
            'routeName': row['routeName'], 'headsign': row['destination'] or None,
            **({'city': row['city']} if row.get('city') else {}), **({'vehicle': row['vehicle']} if row.get('vehicle') else {}),
            'origin': _place(a, row['stopId']), 'destination': _place(b, b['stopId']),
            'scheduledDeparture': row['scheduledAt'], 'scheduledArrival': b['scheduledArrival'],
            'effectiveDeparture': departs, 'effectiveArrival': arrives, 'geometry': shape,
            'delaySeconds': delay, 'delayProvenance': row['quality'] if live else None, 'canceled': False,
            'alertIds': list(row['alertIds']), 'stopCount': j - i,
            **{k: row[k] for k in ('platform', 'platformUsual', 'replacement', 'replacesTrain', 'oftenMissing') if row.get(k)},
            **({'waitsFor': row['waitsFor']} if row.get('waitsFor') else {})}


def _trip_start(run: dict) -> int:
    local = datetime.fromtimestamp(_ts(run['stops'][0]['scheduledDeparture']), LOCAL)
    return local.hour * 3600 + local.minute * 60 + local.second


def _walking(before: dict, origin: dict) -> float:
    meters = transfer_walk._meters(before, origin)
    return transfer_walk._on_foot(meters) if meters > SAME_PLACE else 0.0


def _held(previous: dict, leg: dict) -> bool:
    """A train and the bus running for it: SŽ holds one for the other, as the planner's journeys say."""
    bus, train = (previous, leg) if previous.get('replacement') else (leg, previous)
    return (bool(bus.get('replacement')) and not train.get('replacement') and train['mode'] == 'rail'
            and bus.get('replacesTrain') == train['routeName'])


def _change(previous: dict, previous_start: int, leg: dict, run: dict, slack: int) -> Optional[tuple[dict, float]]:
    """(the transfer, s of walking) from `previous` onto `leg`, or None when there is not the time for it."""
    walking = _walking(previous['destination'], leg['origin'])
    level = predictions.stay_info(previous, {'tripStart': previous_start}, leg, {'tripStart': _trip_start(run)}, walking)
    available = _ts(leg['effectiveDeparture']) - _ts(previous['effectiveArrival'])
    # The same run goes on (a train saved in the pieces a replaced stretch cut it into), or a learned stay.
    if previous['tripId'] == leg['tripId'] or (level and level[0] == 'sure'):  # the same vehicle: nothing to change
        leg['stayLevel'], leg['staysOnVehicle'] = 'sure', True
        return None if available < 0 else ({}, 0.0)
    track = tracks.tracks.track(previous['routeName'], previous['destination']['stopId'],
                                _ts(previous['scheduledArrival']))[0] if previous['mode'] == 'rail' else None
    required, kind = transfer_walk.walk(previous, leg, walking, track)
    held = _held(previous, leg)
    if held:  # waited for, so any time that is not already past will do
        status, meets, rating = ('safe', True, transfer_walk.rating_of('safe')) if available >= 0 else ('missed', False, None)
    else:
        status, meets, rating = transfer_walk.rate(available, required, slack)
    if status != 'safe':
        return None
    leg['stayLevel'] = level[0] if level else None
    return ({'requiredSeconds': required, 'safetySeconds': slack, 'availableSeconds': round(available), 'platform': leg.get('platform'),
             'meetsSafetyMargin': meets, 'status': status, 'legId': leg['id'], 'walkSeconds': required, 'walkKind': kind,
             'rating': rating, **({'held': True} if held else {})}, walking)


def journey(search: Search, chain: list[dict], first: tuple, slack: int) -> Optional[dict]:
    """The whole chain from a first departure (Search.fitting), each later ride the first that can still be caught."""
    row, run, i, j = first
    key = hashlib.sha1(f'{row["tripId"]}@{row["scheduledAt"]}'.encode()).hexdigest()[:8]
    legs, rides, transfers = [_leg(f'leg:{key}-0', row, run, i, j)], [], []
    rides.append(legs[0])
    start = _trip_start(run)
    for n, ride in enumerate(chain[1:], 1):
        previous = rides[-1]
        arrival = _ts(previous['effectiveArrival'])
        for row, run, i, j in search.fitting(ride, arrival, arrival + MAX_WAIT):
            leg = _leg(f'leg:{key}-{n}', row, run, i, j)
            if found := _change(previous, start, leg, run, slack):
                break
        else:
            return None
        transfer, walking = found
        if walking >= 60:
            legs.append(planner._walk_leg(f'leg:{key}-w{n}', previous['destination'], leg['origin'], previous['effectiveArrival'], walking))
        if transfer:
            transfers.append(transfer)
        legs.append(leg)
        rides.append(leg)
        start = _trip_start(run)
    ident = hashlib.sha1('|'.join(f'{l["tripId"]}@{l["scheduledDeparture"]}>{l["destination"]["stopId"]}' for l in rides).encode()).hexdigest()[:16]
    return {'id': f'chain:{ident}', 'legs': legs,
            'scheduledDeparture': legs[0]['scheduledDeparture'], 'scheduledArrival': legs[-1]['scheduledArrival'],
            'effectiveDeparture': legs[0]['effectiveDeparture'], 'effectiveArrival': legs[-1]['effectiveArrival'],
            'walkSeconds': round(sum(_ts(l['effectiveArrival']) - _ts(l['effectiveDeparture']) for l in legs if l['mode'] == 'walk')),
            'transferCount': sum(1 for t in transfers if not t.get('held')), 'transfers': transfers, 'notices': [],
            'freshness': 'live' if any(l['delaySeconds'] is not None for l in rides) else 'scheduled'}


def journeys_from(search: Search, chain: list[dict], at: float, until: float, slack: int, most: int = ANSWERS) -> list[dict]:
    """Up to `most` journeys leaving between `at` and `until`. Of two that arrive together, the later departure stays."""
    found: list[dict] = []
    for first in search.fitting(chain[0], at, until):
        made = journey(search, chain, first, slack)
        if made is None:
            continue  # the rides after it cannot be caught from this one; a later one may still, tomorrow's for one
        if found and _ts(made['effectiveArrival']) <= _ts(found[-1]['effectiveArrival']):
            found[-1] = made
        elif len(found) == most:
            break
        else:
            found.append(made)
    return found


def next_day(chain: list[dict], at: float, slack: int, language: str, deadline: float = float('inf')) -> Optional[str]:
    """The first day (Ljubljana, "YYYY-MM-DD") of the coming week, after the next HORIZON, when the chain runs."""
    key = hashlib.sha256(json.dumps([chain, datetime.fromtimestamp(at, LOCAL).date().isoformat(), slack], sort_keys=True).encode()).hexdigest()
    hit = _next_days.get(key)
    if hit and time.monotonic() - hit[0] < KEEP_NEXT_DAY:
        return hit[1]
    search, start, day = Search(language, deadline), at + HORIZON, None
    if search.next_call(chain[0], start - 3600) == float('inf'):
        start = at + SEARCH_DAYS * 86400  # the first line does not call there all week
    while start < at + SEARCH_DAYS * 86400 and day is None and not search.late():
        until = next_service_day(start)
        if found := journeys_from(search, chain, start, until - 1, slack, most=1):
            day = datetime.fromtimestamp(_ts(found[0]['effectiveDeparture']), LOCAL).date().isoformat()
        elif search.cut:
            break  # a later day found now could skip one that was not read through
        start = until
    if day is not None or not search.cut:  # only a search that was seen through is kept
        _keep(_next_days, key, day, KEEP_NEXT_DAY, KEPT_DAYS)
    return day


def _dressed(found: list[dict], profile: dict, language: str) -> list[dict]:
    """Notices, usual delays, works and prices, as the planner's journeys carry them. Each is an extra: without it the
    times still stand."""
    try:
        alert_list = sources.alerts(language)
    except UpstreamError:
        alert_list = []
    by_id = {a['id']: a for a in alert_list}
    for made in found:
        for leg in made['legs']:
            leg['alertIds'] = [i for i in dict.fromkeys(leg['alertIds']) if i in by_id]
        used = [by_id[i] for i in dict.fromkeys(i for leg in made['legs'] for i in leg['alertIds'])]
        made['alerts'] = [mapping.public_alert(a) for a in used]
        made['notices'] = list(dict.fromkeys(a['title'] for a in used if a.get('title')))[:3]
    try:
        for made in found:
            predictions.annotate(made['legs'], [None] * len(made['legs']))
    except Exception as e:  # noqa: BLE001
        logger.warning('Usual delays of a saved trip failed: %r', e)
    found = leg_alerts.add_notices(found, alert_list, language)
    try:
        from . import zamudil
        days = [datetime.fromtimestamp(_ts(l['scheduledDeparture']), LOCAL).date() for j in found for l in j['legs'] if l['mode'] == 'rail']
        if days:
            found = leg_alerts.add_work_notices(found, zamudil.works_between(min(days) - timedelta(days=1), max(days) + timedelta(days=1)), language)
    except Exception as e:  # noqa: BLE001
        logger.warning('Works on the line failed: %r', e)
    try:
        from . import pricing
        found = [pricing.price_journey(j, profile, language) for j in found]
    except Exception as e:  # noqa: BLE001
        logger.warning('Pricing a saved trip failed: %r', e)
    return found


def answer(req: dict, language: str) -> dict:
    """{'data': journeys, 'nextDay'?: the next day it runs, when nothing leaves within HORIZON}."""
    at, chain, slack = req['at'], req['chain'], req['minTransferSeconds']
    deadline = time.monotonic() + SEARCH_SECONDS
    search = Search(language, deadline)
    found = journeys_from(search, chain, at, at + HORIZON, slack)
    if not found and search.cut:  # something was left unread: "not today" would be a guess
        raise UpstreamError('The saved trip could not be looked up to the end')
    out = {'data': _dressed(found, req['priceProfile'], language) if found else []}
    if not found and (day := next_day(chain, at, slack, language, deadline)):
        out['nextDay'] = day
    _keep(_answers, _key(req, language), out, KEEP, KEPT)
    return out
