"""The lines that are no bus and no train (the coast boat, the castle funicular, the Pohorje cable car) and SŽ's car
train, as the app shows them: their way on the map, what their line page adds (fares, the operator's page, the boat's
timetable by days) and whether they run now (KG5 M4).

A line with no sailing or ride in the next stopservice.SERVICE_DAYS days is *out of season*: it and its piers are not
on the map, and `outOfSeason` ({'from', 'to'}: the days it ran, never a date nobody published) says so where it is
still found: search, its stop and its line page.
"""
import json
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path

from . import operators as companies
from . import mapping, pricing, stopservice, supplement

CAR_TRAIN_WAY = Path(__file__).resolve().parent / 'data' / 'car_train.json'


def _own():
    """(feed, route id, route) of every boat, funicular and cable car."""
    for feed in supplement.whole(supplement._feeds()).values():
        for rid, route in feed['routes'].items():
            if route.get('vehicle'):
                yield feed, rid, route


def _trips(feed: dict, route_id: str) -> list[dict]:
    return [t for t in supplement._all(feed) if t['routeId'] == route_id]


def _runs_soon(feed: dict, route_id: str, today: date) -> bool:
    services = {t['serviceId'] for t in _trips(feed, route_id)}
    return any(supplement.runs(feed, s, today + timedelta(days=i)) for s in services for i in range(stopservice.SERVICE_DAYS))


def _span(feed: dict, route_id: str) -> dict | None:
    """The route's season, else the first and last day its calendar names."""
    if season := feed['routes'][route_id].get('season'):
        return season
    services = {t['serviceId'] for t in _trips(feed, route_id)}
    days = [d for s in services if s in feed['calendar'] for d in feed['calendar'][s][:2]]
    days += [d for (s, d), runs in feed['exceptions'].items() if s in services and runs]
    return {'from': supplement._iso(min(days)), 'to': supplement._iso(max(days))} if days else None


def idle(today: date) -> tuple[dict[str, dict], dict[str, dict]]:
    """(route id -> {'from', 'to'}, stop id -> the same) of what is out of season on `today`. A stop is, when every
    line of its feed there is."""
    routes, running = {}, {}
    for feed, rid, _ in _own():
        if _runs_soon(feed, rid, today):
            running.setdefault(feed['feed'], set()).add(rid)
        elif span := _span(feed, rid):
            routes[rid] = span
    stops = {}
    for feed, rid, _ in _own():
        for sid, rids in feed['stopRoutes'].items():
            if rid in rids and rid in routes and not rids & running.get(feed['feed'], set()):
                stops[sid] = routes[rid]
    return routes, stops


def _once(shapes: list[list]) -> list[list]:
    """The shapes with every stretch once: a boat there and back (and Sunday's way over Monday's) would fill its own
    dashes' gaps."""
    seen, out = set(), []
    for shape in shapes:
        run: list = []
        for a, b in zip(shape, shape[1:]):
            edge = frozenset((tuple(a), tuple(b)))
            if edge in seen or len(edge) == 1:
                if len(run) > 1:
                    out.append(run)
                run = []
                continue
            seen.add(edge)
            run = run + [b] if run else [a, b]
        if len(run) > 1:
            out.append(run)
    return out


@lru_cache(maxsize=1)
def _car_train_way() -> list[list]:
    """Bohinjska Bistrica - Podbrdo - Most na Soči - Nova Gorica along the track (data/car_train.json)."""
    return json.loads(CAR_TRAIN_WAY.read_text(encoding='utf-8'))['geometry']


def _operator(route: dict) -> str:
    agency = route['agency']['gtfsId']
    return companies.canonical(agency, companies.table()['canonical']) or agency


def map_lines(today: date) -> list[dict]:
    """The lines to draw: those that run now, and the car train (a train: it runs all year)."""
    out = []
    for feed, rid, route in _own():
        if not _runs_soon(feed, rid, today):
            continue
        trips = _trips(feed, rid)
        shapes = [feed['shapes'][s] for s in sorted({t['shapeId'] for t in trips}) if feed['shapes'].get(s)]
        stops = [feed['stops'][s] for s in sorted({s['stopId'] for t in trips for s in t['stops']})]
        out.append({'id': rid, 'name': route['shortName'], 'vehicle': route['vehicle'], 'operatorId': _operator(route),
                    'geometry': _once(shapes),
                    'stops': [{'id': s['gtfsId'], 'name': s['name'], 'latitude': s['lat'], 'longitude': s['lon'],
                               **({'approximate': True} if s.get('approximate') else {})} for s in stops]})
    out.append({'id': 'IJPP:carTrain', 'name': 'AVT', 'vehicle': 'carTrain', 'operatorId': 'IJPP:1161',
                'geometry': [_car_train_way()], 'stops': []})
    return out


def _timetable(feed: dict, route_id: str) -> list[dict]:
    """The season's runs by the weekdays they sail (1 Monday): {'days', 'stops': [{'stopId', 'name'}], 'runs': [[{
    'arrival', 'departure'}, ...], ...]}; a run shorter than the longest ends early."""
    clock = lambda s: f'{s // 3600 % 24:02d}:{s % 3600 // 60:02d}'  # noqa: E731
    by_days: dict[tuple, list] = {}
    for t in sorted(_trips(feed, route_id), key=lambda t: t['stops'][0]['departure']):
        cal = feed['calendar'].get(t['serviceId'])
        if not cal:
            continue
        days = tuple(i + 1 for i, on in enumerate(cal[2]) if on)
        calls = [s['stopId'] for s in t['stops']]
        for group in by_days.setdefault(days, []):
            short = min(len(calls), len(group['calls']))
            if calls[:short] == group['calls'][:short]:
                break
        else:
            group = {'calls': [], 'runs': []}
            by_days[days].append(group)
        group['calls'] = max(group['calls'], calls, key=len)
        group['runs'].append([{'arrival': clock(s['arrival']), 'departure': clock(s['departure'])} for s in t['stops']])
    return [{'days': list(days), 'stops': [{'stopId': s, 'name': feed['stops'][s]['name']} for s in g['calls']], 'runs': g['runs']}
            for days, groups in sorted(by_days.items()) for g in groups]


def _fares(route_id: str, feed: dict) -> dict | None:
    line = pricing.tariffs()['transit']['lines'].get(route_id)
    if not line or 'fares' not in line:
        return None
    name = lambda sid: (feed['stops'].get(sid) or {}).get('name', sid)  # noqa: E731
    rows = [{'from': name(f['between'][0]), 'to': name(f['between'][1]),
             **{k: f[k] for k in ('oneWayCents', 'returnCents', 'reducedOneWayCents', 'reducedReturnCents')}} for f in line['fares']]
    return {'rows': rows, 'reduced': line['reduced'], 'extra': line['extra'], 'sourceUrl': line['sourceUrl'], 'checked': line['checked']}


def _car_train_fares(stations: set[str]) -> dict:
    listed = pricing.tariffs()['transit']['sz']['carTrain']
    rows = [{'from': f['between'][0], 'to': f['between'][1], 'oneWayCents': f['passengerCents'], 'carCents': f['carCents']}
            for f in listed['fares'] if set(f['between']) <= stations]
    return {'rows': rows, 'sourceUrl': listed['sourceUrl'], 'checked': listed['checked']}


def health(today: date) -> list[dict]:
    """A /health source per line running on its regular hours: stale once its calendar is overdue, so it is read again.
    And one per lift with its calendar: stale two weeks before it ends, when next year's is to be typed in."""
    out = []
    for feed, rid, route in _own():
        if span := feed['regular'].get(rid):
            name, live = 'regular hours, calendar not published', today.isoformat() <= span['remindAfter']
        elif route['vehicle'] in mapping.LIFTS and (ran := _span(feed, rid)):
            name, live = f'calendar ends {ran["to"]}', today < date.fromisoformat(ran['to']) - timedelta(days=14)
        else:
            continue
        out.append({'id': f'city-timetables:{feed["feed"]}', 'name': f'{route["longName"]} ({name})',
                    'status': 'live' if live else 'stale', 'updatedAt': None, 'capabilities': ['boards']})
    return out


def line_extra(line: dict, today: date, day: date | None = None) -> dict:
    """What a boat's, funicular's, cable car's or car train's line page adds to trips.load_line's answer, else {}."""
    if line.get('vehicle') == 'carTrain':
        fares = _car_train_fares({s['name'] for p in line.get('patterns') or [] for s in p.get('stops') or []})
        return {'fares': fares, 'operatorUrl': fares['sourceUrl']}
    found = next(((feed, route) for feed, rid, route in _own() if rid == line['id']), None)
    if not found:
        return {}
    feed, route = found
    extra = {}
    if fares := _fares(line['id'], feed):
        extra['fares'] = fares
    if route['agency'].get('url'):
        extra['operatorUrl'] = route['agency']['url']
    if route['vehicle'] == 'ferry':
        extra['timetable'] = _timetable(feed, line['id'])
    if year := supplement.regular_hours([line['id']], day or today):
        extra['regularHours'] = year
    if span := idle(today)[0].get(line['id']):
        extra['outOfSeason'] = span
    return extra
