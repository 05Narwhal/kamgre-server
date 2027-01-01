"""Check every bus line of the coming days against the roads (roadcheck.py), as it is drawn.

    manage.py road_check --roads ~/valhalla/bus-roads.bin             # the next 8 days
    manage.py road_check --roads ... --days 2 --routes IJPP:1123,LPP:6
    manage.py road_check --roads ... --json out.json                  # also every fault and line, to look into

The roads come from scripts/build-bus-roads.py, from the same extract as the router's tiles. Shapes not yet worked out
are routed and matched first, so the run writes the RoadLeg table. What OpenStreetMap lacks is named, with the reason,
in data/road_check_known.json; anything else is a fault and the command ends with an error."""
import json
import time
from datetime import timedelta
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from prestop_api import abroad, border, geometry, mapping, platforms, roadcheck, scheduled, supplement, trips
from prestop_api.trips import _corrected, road_shape
from prestop_api.upstream import otp

KNOWN = Path(roadcheck.__file__).resolve().parent / 'data' / 'road_check_known.json'
ROUTES_Q = '{ routes(transportModes: [BUS, COACH]) { gtfsId } }'
CHUNK = 60
WAIT = 900  # s a line's shape is waited for: here nobody is in a hurry
PRINTED = 60  # places printed, all wrong carriageways among them


def patterns_query(day, days: int) -> str:
    dates = ' '.join(f'd{n}: tripsForDate(serviceDate: "{day + timedelta(days=n):%Y%m%d}") '
                     '{ departureStoptime { serviceDay scheduledDeparture } }' for n in range(days))
    return ('query($ids: [String]) { routes(ids: $ids) { gtfsId shortName longName mode agency { gtfsId } patterns { code headsign '
            'stops { gtfsId name lat lon } patternGeometry { points } %s } } }' % dates)


def routes_of(route_ids: list[str], days: int):
    """(route, pattern, departures of the window) of every bus pattern that runs in it, as the app has them: OTP's with
    the corrections laid over them, and the city feeds' own in place of OTP's copies (trips.load_line)."""
    today = scheduled.service_day()
    ids = route_ids or [r['gtfsId'] for r in otp().query(ROUTES_Q, timeout=(5, 90))['routes']]
    for n in range(0, len(ids), CHUNK):
        for route in otp().query(patterns_query(today, days), {'ids': ids[n:n + CHUNK]}, timeout=(5, 180))['routes']:
            if not route or supplement.owns(route['gtfsId']):  # an id OTP does not know comes back as null
                continue
            running: dict[str, tuple] = {}  # pattern code -> (pattern, its departures)
            for d in range(days):
                one = {**route, 'patterns': [{**p, 'tripsForDate': p.get(f'd{d}') or []} for p in route.get('patterns') or []]}
                for p in supplement.corrected_route(one, today + timedelta(days=d)).get('patterns') or []:
                    if times := [t['departureStoptime'] for t in p.get('tripsForDate') or [] if t.get('departureStoptime')]:
                        running.setdefault(p['code'], (p, []))[1].extend(times)
            for p, times in running.values():
                yield route, p, times
    own = [rid for rid, r in supplement.routes().items()
           if mapping.mode_of(r.get('mode')) == 'bus' and (not route_ids or rid in route_ids)]
    for rid in own:
        seen = set()
        for d in range(days):
            route = supplement.otp_route(rid, today + timedelta(days=d))
            for p in (route or {}).get('patterns') or []:
                if p['code'] not in seen and p.get('tripsForDate'):
                    seen.add(p['code'])
                    yield route, p, [t['departureStoptime'] for t in p['tripsForDate'] if t.get('departureStoptime')]


def lines(route_ids: list[str], days: int):
    """(what it is, the line, its stops, the feed's line) of every bus line, as its trip and line screens draw it
    (trips.build_line)."""
    seen = set()
    for route, p, times in routes_of(route_ids, days):
        if mapping.mode_of(route.get('mode')) != 'bus' or mapping.vehicle_of(route) in mapping.OWN_WAY:
            continue
        replacement = mapping.is_replacement(route)
        stops = [s for s in _corrected(p.get('stops') or [], replacement) if s.get('lat') is not None]
        if len(stops) < 2 or not abroad.touches_slovenia(stops, lambda s: s.get('name'), lambda s: s.get('gtfsId')):
            continue
        raw = p.get('shapeCoordinates') or mapping.decode_polyline((p.get('patternGeometry') or {}).get('points') or '')
        first = min((t['serviceDay'] + t['scheduledDeparture'] for t in times
                     if t.get('serviceDay') is not None and t.get('scheduledDeparture') is not None), default=None)
        stops, bay = platforms.place(stops, first, stops[-1].get('name') or p.get('headsign') or '')
        key = (tuple((s['lat'], s['lon']) for s in stops), tuple(map(tuple, raw)))
        if key in seen:
            continue
        seen.add(key)
        line, complete = road_shape(raw, stops, 'bus', time.monotonic() + WAIT, replacement, from_bay=bool(bay))
        name = f'{route["gtfsId"]} {mapping.route_name(route)} {stops[0]["name"]} – {stops[-1]["name"]} [{p["code"]}]'
        yield name + ('' if complete else ' (not complete)'), line, stops, raw


def replacement_lines(days: int):
    """The buses that stand in for trains: the feed's and the ones made up from notices."""
    today = scheduled.service_day()
    seen = set()
    for n in range(min(days, 2)):  # their plan is only made for today and tomorrow (the morning pass)
        day = today + timedelta(days=n)
        plan = scheduled.day_plan(day, wait=120)
        for bus in (plan or {}).get('synthetic') or []:
            stops = [s for s in bus['stops'] if s.get('lat') is not None]
            key = tuple((s['lat'], s['lon']) for s in stops)
            if len(stops) >= 2 and key not in seen:
                seen.add(key)
                line, complete = road_shape([], stops, 'bus', time.monotonic() + WAIT, True)
                yield f'replacement {stops[0].get("name")} – {stops[-1].get("name")}' + ('' if complete else ' (not complete)'), line, stops, []


def known(fault: dict, listed: list[dict]) -> str | None:
    """Why this fault is on the list: an entry holds its `kinds` within `within` metres of `at`."""
    for entry in listed:
        if fault['kind'] in entry['kinds'] and geometry.distance(entry['at'], fault['at']) <= entry['within']:
            return entry['reason']
    return None


class Command(BaseCommand):
    help = 'Check every bus line of the coming days against the roads.'

    def add_arguments(self, parser):
        parser.add_argument('--roads', required=True, help='bus-roads.bin (scripts/build-bus-roads.py)')
        parser.add_argument('--days', type=int, default=8)
        parser.add_argument('--routes', default='', help='comma-separated route ids')
        parser.add_argument('--json', default='', help='write every fault, with its lines, to this file')

    def handle(self, *args, roads='', days=8, routes='', **options):
        route_ids = [r for r in routes.split(',') if r]
        listed = json.loads(KNOWN.read_text(encoding='utf-8')) if KNOWN.exists() else []
        started = time.monotonic()
        found = list(lines(route_ids, days))
        if not route_ids:
            found += replacement_lines(days)
        incomplete = [name for name, *_ in found if name.endswith('(not complete)')]
        self.stdout.write(f'{len(found)} bus lines drawn in {time.monotonic() - started:.0f} s, {len(incomplete)} not complete')
        index = roadcheck.Roads.load(Path(roads).expanduser(), [line for _, line, *_ in found])
        places: dict = {}  # (kind, rounded place) -> (fault, its lines): many lines share a fault
        faulty: set = set()
        turns: set = set()  # places where the line turns back as the feed's does: counted, not failed
        for name, line, stops, feed in found:
            for fault in roadcheck.check(index, line, stops, border.contains, feed):
                if known(fault, listed):
                    continue
                if fault.get('own'):
                    turns.add((round(fault['at'][1], 3), round(fault['at'][0], 3)))
                    continue
                faulty.add(name)
                place = (fault['kind'], round(fault['at'][1], 3), round(fault['at'][0], 3))
                kept, names = places.setdefault(place, (fault, []))
                names.append(name)
                if fault['value'] > kept['value']:
                    places[place] = fault, names
        length = sum(geometry.cumulative(line)[-1] for _, line, *_ in found if len(line) > 1)
        self.stdout.write(f'{len(found)} lines, {length / 1000:.0f} km, checked in {time.monotonic() - started:.0f} s')
        # Every wrong carriageway first: a few of them drown among the rest. Then the worst of the others.
        order = ('wrong', 'off', 'back')
        worst = sorted(places.values(), key=lambda p: (order.index(p[0]['kind']), -len(p[1]), -p[0]['value']))
        shown = worst[:max(PRINTED, sum(f['kind'] == 'wrong' for f, _ in worst))]
        for fault, names in shown:
            self.stdout.write(f'{fault["kind"]} {fault["value"]:.0f} for {fault["length"]} m at {fault["at"][1]:.4f},{fault["at"][0]:.4f} '
                              f'(way {fault["way"]}): {len(names)} lines, {names[0]}')
        if len(worst) > len(shown):
            self.stdout.write(f'and {len(worst) - len(shown)} more places not printed (--json writes them all)')
        count = {kind: sum(1 for f, _ in places.values() if f['kind'] == kind) for kind in order}
        self.stdout.write(f'{len(places)} places on {len(faulty)} lines: {count}; and {len(turns)} turns back that the feed makes too')
        if options.get('json'):
            Path(options['json']).write_text(json.dumps(
                {'faults': [{**f, 'lines': names} for f, names in places.values()],
                 'lines': {name: line for name, line, *_ in found if name in faulty},
                 'feeds': {name: feed for name, _, _, feed in found if name in faulty},
                 'stops': {name: [[s['lon'], s['lat'], s.get('name')] for s in stops] for name, _, stops, _ in found if name in faulty}}),
                encoding='utf-8')
        if not found or incomplete:
            raise CommandError(f'{len(found)} lines drawn, {len(incomplete)} of them not complete: not all were checked')
        if places:
            raise CommandError(f'{len(places)} places where a bus is not drawn on its road')
