"""Read a bus station's bays from OpenStreetMap into data/platform_bays.json (see platforms.py).

    manage.py platform_bays                      # every station in platforms.STATIONS
    manage.py platform_bays --station ljubljana-ap    # a station's key (or its feed stop)

For each platform with a bay number riders see (a node's `local_ref`, or a platform way's
`local_ref` or `ref`; never a railway platform or a shared "2;3") the command finds where a bus
stands at it. A platform way is the bay itself: the bus stands along it, facing the nearer road. At a node: a bay with a short driveway of its own (sawtooth bays, like bays 1-29 at
Ljubljana AP) has the bus on that driveway, facing the way it is drawn (one-way, entry to exit);
a bay along an aisle has the bus on the aisle beside it. Each bay keeps the points of its piece of
road, so a departing bus's line starts in the bay. The file is checked in: re-run when the station
changes in OSM, and correct a bay by hand there if OSM is wrong.
"""
import itertools
import json
import math

import requests
from django.core.management.base import BaseCommand, CommandError

from prestop_api import geometry, platforms
from prestop_api.upstream import USER_AGENT

OVERPASS = ['https://overpass-api.de/api/interpreter', 'https://overpass.private.coffee/api/interpreter', 'https://maps.mail.ru/osm/tools/overpass/api/interpreter']
QUERY = '''[out:json][timeout:90];
(node["public_transport"="platform"]["local_ref"](around:{r},{lat},{lon});
 way["public_transport"="platform"](around:{r},{lat},{lon});
 way["highway"="platform"](around:{r},{lat},{lon});
 way["highway"~"^(service|bus_guideway|unclassified|residential|tertiary)$"](around:{r},{lat},{lon}););
out geom tags;'''
NEAR = 15         # m: the bus stands on a road this close to the bay's platform
OWN_WAY = 45      # m: a road piece shorter than this is the bay's own driveway
BUS = 12          # m of road kept around a bay along an aisle
SWAP_GAIN = 0.5   # m two bays must gain together to trade driveways
# Bays that stand on another bay's driveway, by station: OSM has 28 driveways for Ljubljana AP's sawtooth bays 1-29, so the
# one left over (5) took a 6 m piece of the entry road, crosswise to every bay (L3, 2026-12-04). Which neighbour is a guess
# (its platform lies between the driveways of 4 and 6): check it at the station.
SHARE = {'ljubljana-ap': {'5': '4'}}


class Command(BaseCommand):
    help = "Read bus station bays (platform local_ref) from OSM into data/platform_bays.json."

    def add_arguments(self, parser):
        parser.add_argument('--station', default='', help='only this station (key in platforms.STATIONS, or its feed stop)')
        parser.add_argument('--force', action='store_true', help='take an answer with fewer bays than the file has')

    def handle(self, *args, station='', force=False, **options):
        out = platforms.read_bays()
        only = platforms.station_key(station) if station else None
        if station and not only:
            raise CommandError(f'No station with bays: {station}')
        for key, spec in platforms.STATIONS.items():
            if only and key != only:
                continue
            data = self._overpass(QUERY.format(r=spec['radius'], lat=spec['lat'], lon=spec['lon']))
            bays = share_driveways(bays_from(data['elements']), SHARE.get(key, {}))
            on_file = len(out.get(key, {}).get('bays') or {})
            if len(bays) < on_file and not force:  # a server with old or partial data (seen: 1 of Kranj's 9)
                self.stderr.write(f'{spec["name"]}: {len(bays)} bays in this answer, kept the {on_file} on file (--force to take it)')
                continue
            out[key] = {'name': spec['name'], 'bays': bays}
            self.stdout.write(f'{spec["name"]}: {len(bays)} bays ({", ".join(sorted(bays, key=_num))})')
        platforms.BAYS.write_text(json.dumps(out, ensure_ascii=False, indent=1, sort_keys=True), encoding='utf-8')

    def _overpass(self, query: str) -> dict:
        for url in OVERPASS:
            try:
                resp = requests.post(url, data={'data': query}, timeout=120, headers={'User-Agent': USER_AGENT})
                resp.raise_for_status()
                return resp.json()
            except (requests.RequestException, ValueError) as e:
                self.stderr.write(f'{url}: {e}')
        raise CommandError('No Overpass server answered.')


def share_driveways(bays: dict, share: dict) -> dict:
    """`bays` with each bay in `share` ({bay: the bay whose stand it takes}) standing where that one does; a bay or a
    neighbour the answer lacks is left alone."""
    return {ref: {**bays[share[ref]], 'path': [p[:] for p in bays[share[ref]]['path']]} if share.get(ref) in bays else bay for ref, bay in bays.items()}


def _num(ref: str):
    return (int(ref), ref) if ref.isdigit() else (10_000, ref)


def bearing(a: list, b: list) -> float:
    kx = math.cos(math.radians(a[1]))
    return (math.degrees(math.atan2((b[0] - a[0]) * kx, b[1] - a[1])) + 360) % 360


def is_platform(e: dict) -> bool:
    tags = e.get('tags') or {}
    return tags.get('public_transport') == 'platform' or tags.get('highway') == 'platform' or 'railway' in tags


def platform_ref(e: dict) -> str:
    """The bay number on a platform, or '': a node's `local_ref`, a way's `local_ref` or `ref`."""
    tags = e.get('tags') or {}
    if e['type'] == 'way' and not (is_platform(e) and e.get('geometry')):
        return ''
    ref = (tags.get('local_ref') or (tags.get('ref') if e['type'] == 'way' else '') or '').strip()
    return '' if ';' in ref or 'railway' in tags else ref


def platform_line(e: dict) -> list:
    """The line a bus stands along at a platform way ([lon, lat]): the way itself, or for a bay drawn as an outline
    the line through its middle along its long side."""
    line = [[p['lon'], p['lat']] for p in e['geometry']]
    if len(line) < 4 or line[0] != line[-1]:
        return line
    a, b = max(zip(line, line[1:]), key=lambda side: geometry.cumulative(list(side))[-1])
    corners = line[:-1]
    x, y = sum(c[0] for c in corners) / len(corners), sum(c[1] for c in corners) / len(corners)
    dx, dy = (b[0] - a[0]) / 2, (b[1] - a[1]) / 2
    return [[x - dx, y - dy], [x + dx, y + dy]]


def stands_along(line: list, roads: list) -> dict:
    """A bay mapped as a way is where the bus stands, whatever the mapped roads do (they often stop short of the bays):
    along it, facing the road it drives out to."""
    def to_road(point: list) -> float:
        return min((geometry.project_stops(r, [{'lat': point[1], 'lon': point[0]}])[0][1] for r in roads), default=0.0)
    if to_road(line[0]) < to_road(line[-1]):
        line = line[::-1]
    cum = geometry.cumulative(line)
    at = geometry.point_at(line, cum, cum[-1] / 2)
    return {'lat': round(at[1], 7), 'lon': round(at[0], 7), 'heading': round(bearing(line[0], line[-1]), 1),
            'path': [[round(x, 7), round(y, 7)] for x, y in line]}


def same_way_round(bays: dict) -> dict:
    """Bays side by side have their buses facing the same way: one against most of them is turned round (which end of a
    bay is nearer a road differs along a row)."""
    x = sum(math.sin(math.radians(b['heading'])) for b in bays.values())
    y = sum(math.cos(math.radians(b['heading'])) for b in bays.values())
    out = {}
    for ref, bay in bays.items():
        against = math.sin(math.radians(bay['heading'])) * x + math.cos(math.radians(bay['heading'])) * y < 0
        out[ref] = {**bay, 'heading': round((bay['heading'] + 180) % 360, 1), 'path': bay['path'][::-1]} if against else bay
    return out


def bays_from(elements: list) -> dict:
    """ref -> {'lat', 'lon', 'heading', 'path'}: where a bus stands at each bay, facing which way,
    and the piece of road it stands on ([lon, lat] in driving order)."""
    roads = []
    for e in elements:
        if e['type'] == 'way' and e.get('geometry') and not is_platform(e):
            line = [[p['lon'], p['lat']] for p in e['geometry']]
            if (e.get('tags') or {}).get('oneway') == '-1':
                line.reverse()
            roads.append(line)
    # Every (bay, road) pair within reach, closest first. A bay's platform often sits between two
    # sawtooth driveways, so each driveway goes to one bay only; an aisle serves any number.
    pairs = []
    for e in elements:
        ref = platform_ref(e) if e['type'] == 'node' else ''
        if not ref:
            continue
        for k, line in enumerate(roads):
            (along, off), = geometry.project_stops(line, [{'lat': e['lat'], 'lon': e['lon']}])
            if off <= NEAR:
                pairs.append((off, ref, k, along))
    chosen: dict[str, tuple[int, float]] = {}
    taken: set[int] = set()
    for off, ref, k, along in sorted(pairs, key=lambda p: (p[0], _num(p[1]))):
        own = geometry.cumulative(roads[k])[-1] <= OWN_WAY
        if ref in chosen or (own and k in taken):
            continue
        chosen[ref] = (k, along)
        if own:
            taken.add(k)
    # Closest-first can leave two neighbours crossed when one platform is nearly as near both driveways (Ljubljana AP's 8/9
    # and 18/19: 2.6 + 8.1 m against 2.7 + 2.7 m): two bays swap driveways when that shortens their two distances by SWAP_GAIN.
    reach = {(ref, k): (off, along) for off, ref, k, along in pairs}
    own_roads = {k for _, _, k, _ in pairs if geometry.cumulative(roads[k])[-1] <= OWN_WAY}
    movable = sorted((r for r, (k, _) in chosen.items() if k in own_roads), key=_num)
    for a, b in itertools.combinations(movable, 2):
        (ka, _), (kb, _) = chosen[a], chosen[b]
        if (a, kb) in reach and (b, ka) in reach and reach[(a, kb)][0] + reach[(b, ka)][0] + SWAP_GAIN < reach[(a, ka)][0] + reach[(b, kb)][0]:
            chosen[a], chosen[b] = (kb, reach[(a, kb)][1]), (ka, reach[(b, ka)][1])
    out = {}
    for ref, (k, along) in chosen.items():
        line = roads[k]
        cum = geometry.cumulative(line)
        if cum[-1] <= OWN_WAY:  # the bay's own driveway: the bus stands on all of it
            path, middle = line, cum[-1] / 2
        else:  # an aisle: the bus stands beside the platform
            start, end = max(0.0, along - BUS / 2), min(cum[-1], along + BUS / 2)
            path, middle = geometry.slice_between(line, cum, start, end), along
        at = geometry.point_at(line, cum, middle)
        ahead = geometry.point_at(line, cum, min(cum[-1], middle + 2))
        behind = geometry.point_at(line, cum, max(0.0, middle - 2))
        out[ref] = {'lat': round(at[1], 7), 'lon': round(at[0], 7), 'heading': round(bearing(behind, ahead), 1),
                    'path': [[round(x, 7), round(y, 7)] for x, y in path]}
    ways = {platform_ref(e): stands_along(platform_line(e), roads) for e in elements if e['type'] == 'way' and platform_ref(e)}
    return {**out, **same_way_round(ways)}
