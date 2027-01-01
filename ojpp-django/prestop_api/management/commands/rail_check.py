"""Check every train line of the coming days against the track (linecheck.py), as it is drawn: each pattern's, each
run over a border and the map of lines.

    manage.py rail_check              # the next 8 days
    manage.py rail_check --days 2
    manage.py rail_check --json out.json   # also every fault and line, to look into

Works the lines out first where the shapes pass has not (railtrack.computing, so it writes the RoadLeg table). What the
track files lack is named, with the reason, in data/rail_check_known.json; anything else is a fault and the command
ends with an error."""
import json
from datetime import timedelta
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from prestop_api import geometry, linecheck, mapping, raillines, railtrack, scheduled, tracks, trips
from prestop_api.trips import _corrected, rail_shape
from prestop_api.upstream import otp

MAP = 'map of lines'
KNOWN = Path(railtrack.__file__).resolve().parent / 'data' / 'rail_check_known.json'


def query(day, days: int) -> str:
    dates = ' '.join(f'd{n}: tripsForDate(serviceDate: "{day + timedelta(days=n):%Y%m%d}") {{ gtfsId }}' for n in range(days))
    return ('{ routes(transportModes: [RAIL]) { gtfsId shortName longName mode agency { gtfsId } patterns { code '
            'stops { gtfsId name lat lon } patternGeometry { points } %s } } }' % dates)


def lines(days: int):
    """(what it is, the line, its stops) of every train of the next `days`, as its screens draw it."""
    today = scheduled.service_day()
    raillines.feed_shapes.get()
    for route in otp().query(query(today, days), timeout=(5, 120))['routes']:
        if mapping.is_replacement(route):
            continue
        for p in route.get('patterns') or []:
            stops = [s for s in _corrected(p.get('stops') or []) if s.get('lat') is not None]
            if len(stops) < 2 or not any(p.get(f'd{n}') for n in range(days)):
                continue
            coords = mapping.decode_polyline((p.get('patternGeometry') or {}).get('points') or '')
            wanted = tracks.tracks.usual_along(mapping.route_name(route), stops)
            for platforms in [None, wanted] if wanted else [None]:
                line, _ = rail_shape(coords, stops, platforms)
                if line:
                    yield f'{mapping.route_name(route)} {stops[0]["name"]} – {stops[-1]["name"]}', line, stops
    scheduled.shapes.get()
    seen = set()
    for n in range(days):
        day = today + timedelta(days=n)
        timetable = (scheduled.timetable if n == 0 else scheduled.day_timetable(day)).get().value
        ids = sorted({t['id'] for t in timetable
                      if mapping.mode_of(t['route'].get('mode')) == 'rail' and not mapping.is_replacement(t['route'])})
        for entry in trips.load_trips(ids, day).values():
            trip = trips.whole_trip(trips.build_trip(entry, {}))
            stops = [{'lat': s['latitude'], 'lon': s['longitude'], 'name': s.get('name')} for s in trip['stops'] if s.get('latitude') is not None]
            key = tuple((s['lat'], s['lon']) for s in stops)
            if key not in seen and len(trip['geometry']) > 1:
                seen.add(key)
                yield f'{trip["routeName"]} {stops[0]["name"]} – {stops[-1]["name"]} (run)', trip['geometry'], stops
    for line in raillines.network.get().value:
        yield f'{MAP} {line["id"]}', line['geometry'], []


def known(fault: dict, name: str, listed: list[dict]) -> str | None:
    """Why this fault of the line `name` is on the list. An entry holds at its place (`at`, `within` metres) or, with
    none, anywhere up to `max`; one for the map of lines (`lines`) never excuses a train's own line."""
    for entry in listed:
        if fault['kind'] not in entry['kinds'] or entry.get('lines') == 'map' and not name.startswith(MAP):
            continue
        if 'at' in entry:
            if geometry.distance(entry['at'], fault['at']) <= entry['within']:
                return entry['reason']
        elif fault['value'] <= entry['max']:
            return entry['reason']
    return None


class Command(BaseCommand):
    help = "Check every train line of the coming days against the track."

    def add_arguments(self, parser):
        parser.add_argument('--days', type=int, default=8)
        parser.add_argument('--json', default='', help='write every fault, with its line, to this file')

    def handle(self, *args, days=8, json_path='', **options):
        json_path = options.get('json') or json_path
        listed = json.loads(KNOWN.read_text(encoding='utf-8')) if KNOWN.exists() else []
        track = railtrack.load()
        checked: set = set()
        places: dict = {}  # (kind, rounded place) -> (fault, its line's name): many trains share a fault
        total = {'length': 0.0, 'double': 0.0, 'wrong': 0.0}
        found = []
        with railtrack.computing():
            for name, line, stops in lines(days):
                key = (hash(tuple(map(tuple, line))), tuple((s['lat'], s['lon']) for s in stops))
                if key in checked:
                    continue
                checked.add(key)
                faults, stats = linecheck.check(track, line, stops)
                if not stops:  # the map of lines is every track once, not one train's way: no side, no switches
                    faults, stats = [f for f in faults if f['kind'] in ('off', 'turn')], {}
                for k, v in stats.items():
                    total[k] += v
                if faults and json_path:
                    found.append({'name': name, 'faults': faults, 'line': line, 'stops': stops})
                for fault in faults:
                    place = (fault['kind'], round(fault['at'][0], 3), round(fault['at'][1], 3))
                    held = places.get(place)
                    if not held or (held[1].startswith(MAP), -held[0]['value']) > (name.startswith(MAP), -fault['value']):
                        places[place] = (fault, name)
        if json_path:
            Path(json_path).write_text(json.dumps(found, ensure_ascii=False), encoding='utf-8')
        new = []
        for fault, name in sorted(places.values(), key=lambda p: (p[0]['kind'], -p[0]['value'])):
            reason = known(fault, name, listed)
            if reason is None:
                new.append(fault)
                self.stdout.write(f'{fault["kind"]:5} {fault["value"]:>8} at {fault["at"][1]:.5f},{fault["at"][0]:.5f}  {name}')
        share = total['wrong'] / total['double'] if total['double'] else 0.0
        self.stdout.write(f'{len(checked)} lines, {total["length"] / 1000:.0f} km; of {total["double"] / 1000:.0f} km of double track '
                          f'{share:.2%} on the other side; {len(new)} places wrong, {len(places) - len(new)} known')
        if new:
            raise CommandError(f'{len(new)} places where a train is not drawn as a train runs')
