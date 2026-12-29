"""Route variants (contract 4): the lines between the same two places by the same operator are one group.

IJPP publishes each way a bus can take as its own route: Tržič–Ljubljana via Kovor and via Duplje, Kropa–Kranj
via Strahinj and via Podnart. Routes form a group (`groupId`) when their operator and mode match and their
longest patterns run from the same place to the same place (end stop names normalised, in that direction: Ljubljana–
Jesenice and Jesenice–Ljubljana stay apart). Within a group, `via` names the stop on a variant the fewest others pass
by its whole name ("Kovor C", "Duplje/Trž."), then, when some share it, a stop that sets it apart from them ("Kovor C,
Naklo"); ties go to the stop nearest the middle of its way, where variants part. A route alone in its group, or one
with nothing of its own, has `via: null`.

A train's line is told differently (`train_runs`): by where the whole train runs from and to, abroad too, whatever
operator and however many routes the feed cuts it into ("IC 351" Ljubljana – Maribor here and Maribor – Budapest
there is one train Ljubljana – Budapest), both directions in one group and without `via`, a train being told by its
number.
"""
import hashlib
import threading
from collections import defaultdict
from typing import Optional

from . import abroad, mapping, sources, stopgroups
from .upstream import UpstreamError

_lock = threading.Lock()
_built: dict = {'key': None, 'value': None, 'runs': None}


def _place(name: str) -> str:
    """The place a stop is in or at, by its first word ("Kovor C" -> "Kovor", "Duplje/Trž." -> "Duplje")."""
    words = (name or '').replace(',', ' ').split()
    return words[0].split('/')[0].rstrip('.') if words else ''


def _longest(routes: dict, patterns: list[dict]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for p in patterns:
        rid = p.get('routeId')
        if rid in routes and p['stops'] and len(p['stops']) > len(out.get(rid, [])):
            out[rid] = p['stops']
    return out


def train_runs(routes: dict, patterns: list[dict], names: dict[str, str]) -> dict[str, dict]:
    """routeId -> {'from', 'to', 'head', 'stops'} of every train route: the places its whole train runs between, abroad
    ones as riders read them ('Budimpešta / Budapest'), from every route of its number (a foreign feed's leg names the
    end abroad) and abroad.train_ends. 'head' is the route that stands for the train: SŽ's own, else (a train only a
    foreign feed lists) its longest; a foreign feed's leg follows it. 'stops': how many the head calls at."""
    longest = _longest(routes, patterns)
    rail = {rid: abroad._number(mapping.route_name(r)) for rid, r in routes.items() if rid in longest and mapping.mode_of(r.get('mode')) == 'rail'}
    own = lambda rid: 'INTL' not in rid and routes[rid].get('agencyId') == abroad.SZ_AGENCY  # noqa: E731
    heads: dict[str, str] = {}
    legs: dict[str, list[str]] = defaultdict(list)
    for rid in sorted(rail):
        number = rail[rid]
        if not number:
            continue
        legs[number].append(rid)
        best = heads.get(number)
        if best is None or (own(rid), len(longest[rid])) > (own(best), len(longest[best])):
            heads[number] = rid
    name = lambda stop: names.get(stop, stop)  # noqa: E731
    others: dict[str, list] = defaultdict(list)  # routeId -> its patterns
    for p in patterns:
        if p.get('routeId') in rail and p['stops']:
            others[p['routeId']].append(p['stops'])
    out = {}
    for rid, number in rail.items():
        # Two SŽ routes of one number are two trains; only a foreign leg is someone else's.
        head = heads[number] if number and 'INTL' in rid else rid
        first, last = name(longest[head][0]), name(longest[head][-1])
        comes, goes = abroad.train_ends(mapping.route_name(routes[head]), first, last)
        if number and (head == heads[number]):
            # Each leg's longest pattern first, then its others: a leg route also lists the stretch beyond the far
            # border (EC 114: Jesenice – München, and the shorter Zagreb – Dobova).
            ways = [longest[r] for r in legs[number]] + [stops for r in legs[number] for stops in others[r]]
            comes = comes or next((e for w in ways if (e := abroad.end_text(name(w[0]), w[0]))), None)
            goes = goes or next((e for w in ways if (e := abroad.end_text(name(w[-1]), w[-1]))), None)
        out[rid] = {'from': comes or abroad.end_text(first, longest[head][0]) or first,
                    'to': goes or abroad.end_text(last, longest[head][-1]) or last, 'head': head, 'stops': len(longest[head])}
    return out


def build(routes: dict, patterns: list[dict], names: dict[str, str], operator_of=lambda r: r.get('agencyId'),
          runs: Optional[dict] = None) -> dict[str, dict]:
    """routeId -> {'groupId', 'via'} for every route. `patterns`: [{'routeId', 'stops': [stop ids]}];
    `names`: stop id -> name; `runs`: train_runs of them, when already worked out."""
    runs = train_runs(routes, patterns, names) if runs is None else runs
    longest = _longest(routes, patterns)
    served_ids: dict[str, set[str]] = defaultdict(set)
    for p in patterns:
        if p.get('routeId') in routes:
            served_ids[p['routeId']].update(p['stops'])
    groups: dict[str, list[str]] = defaultdict(list)
    out = {}
    for rid, r in routes.items():
        stops = longest.get(rid)
        if rid in runs:
            key = 'rail|' + '|'.join(sorted(stopgroups.normalize(runs[rid][end]) for end in ('from', 'to')))
        elif stops:
            ends = [stopgroups.normalize(names.get(s, s)) for s in (stops[0], stops[-1])]
            key = f'{operator_of(r) or rid.split(":", 1)[0]}|{r.get("mode")}|{ends[0]}|{ends[1]}'
        else:
            key = f'route|{rid}'
        group = 'g:' + hashlib.sha1(key.encode()).hexdigest()[:12]
        groups[group].append(rid)
        out[rid] = {'groupId': group, 'via': None}
    for members in groups.values():
        if len(members) < 2 or members[0] in runs:
            continue
        # Towns every variant passes: their stops name a way last (a village names it better than a city street).
        towns = frozenset.intersection(*(frozenset(_place(names.get(x, x)) for x in served_ids[rid]) for rid in members))
        place_of = lambda name: (name or '').strip()
        places = {rid: {place_of(names.get(x, x)) for x in served_ids[rid]} for rid in members}
        # Variants by the places they serve: a route listed once per direction is one variant.
        kinds = {frozenset(places[rid]) for rid in members}
        holders = lambda place: frozenset(k for k in kinds if place in k)
        for rid in members if len(kinds) > 1 else []:
            mine = frozenset(places[rid])
            stops = longest.get(rid) or []
            middle = {}  # place -> (inside a shared town, distance from the middle of the way)
            for i, s in enumerate(stops):
                name = names.get(s, s)
                middle.setdefault(place_of(name), (_place(name) in towns, abs(i - (len(stops) - 1) / 2) / max(1, len(stops))))
            cands = [p for p in mine if p and p in middle and holders(p) != kinds]
            if not cands:
                continue
            # The place the fewest other variants pass (Duplje, Kovor), nearest the middle; when some variants share
            # it, a place that sets this one apart from them (Naklo).
            # Places outside the towns every variant passes come first: a village names a way better than a city street.
            first = min(cands, key=lambda p: (middle[p][0], len(holders(p)), middle[p][1], p))
            way = holders(first)
            inner = [p for p in cands if way & holders(p) < way and middle[p][0] <= middle[first][0]]
            second = min(inner, key=lambda p: (middle[p][0], len(way & holders(p)), middle[p][1], p), default=None)
            out[rid]['via'] = f'{first}, {second}' if second else first
        _distinct(members, out, places, {rid: frozenset(names.get(x, x) for x in served_ids[rid]) for rid in members})
    return out


def _distinct(members: list[str], out: dict, places: dict[str, set[str]], stops: dict[str, frozenset[str]]) -> None:
    """Variants that serve different stops get different labels: while some share one, each adds what sets it apart
    from the others sharing it, a place first, else a stop of its own ("Meja" and "Meja, Bohinjska Bistrica OŠ").
    Routes serving the same stops are one variant (IJPP lists a line twice) and keep one label."""
    by_stops: dict[frozenset, list[str]] = defaultdict(list)
    for rid in members:
        by_stops[stops[rid]].append(rid)
    if len(by_stops) < 2:
        return
    label = {kind: out[rids[0]]['via'] for kind, rids in by_stops.items()}
    place_set = {kind: frozenset(places[rids[0]]) for kind, rids in by_stops.items()}
    for _ in range(4):
        shared: dict = defaultdict(list)
        for kind, text in label.items():
            shared[text].append(kind)
        clashes = [kinds for kinds in shared.values() if len(kinds) > 1]
        if not clashes:
            break
        for kinds in clashes:
            for kind in kinds:
                others = [k for k in kinds if k != kind]
                text = label[kind]
                used = set((text or '').split(', '))
                own_places = [p for p in place_set[kind] - used if p and any(p not in place_set[k] for k in others)]
                own_stops = [s for s in kind - used if any(s not in k for k in others)]
                pick = min(own_places, key=lambda p: (sum(p in place_set[k] for k in others), p), default=None) \
                    or min(own_stops, key=lambda s: (sum(s in k for k in others), s), default=None)
                if pick:
                    label[kind] = f'{text}, {pick}' if text else pick
    for kind, rids in by_stops.items():
        for rid in rids:
            out[rid]['via'] = label[kind]


def table() -> dict[str, dict]:
    """routeId -> {'groupId', 'via'}, rebuilt when the routes or the patterns are reloaded."""
    try:
        routes, pats = sources.routes.get(), sources.patterns.get()
        stops = sources.stops.get()
    except UpstreamError:
        return _built['value'] or {}
    key = (id(routes.value), id(pats.value), id(stops.value), abroad.learned())
    with _lock:
        if _built['key'] != key:
            from . import operators as companies
            ids = companies.table()['canonical']
            names = sources.stop_names()
            runs = train_runs(routes.value, pats.value['patterns'], names)
            _built.update(key=key, runs=runs, value=build(routes.value, pats.value['patterns'], names,
                                                          lambda r: companies.canonical(r.get('agencyId'), ids), runs))
        return _built['value']


def runs() -> dict[str, dict]:
    """train_runs of the timetable table() was built from."""
    table()
    return _built['runs'] or {}


def _way(run: dict) -> tuple[str, str]:
    return stopgroups.normalize(run['from']), stopgroups.normalize(run['to'])


def one_way(run: dict, patterns: list[dict]) -> list[dict]:
    """A route's `patterns` (trips.build_line) as the line shows them. An international train's are stretches of one
    run, not ways to choose from: the feed cuts it at the border, and through coaches ride part of the way in another
    train (EN 40465: Zürich – Jesenice and Dobova – Zagreb). One pattern stands for them all, the longest one running,
    and holds every stretch's departures. A later stretch's departure is marked `continued` when a first stretch's is
    listed before it, being the same train; one with none before it is another train (a night train's morning stretch
    left yesterday). A train that stays in Slovenia, or one going the other way, keeps what it has."""
    international = any(p.get('goesTo') or any(abroad.is_abroad_stop(s['name'], s['stopId']) for s in p['stops']) for p in patterns)
    if len(patterns) < 2 or not international:
        return patterns
    start, end = _way(run)
    place = lambda stop: stopgroups.normalize(abroad.end_text(stop['name'], stop['stopId']) or stop['name'])  # noqa: E731
    back = [p for p in patterns if p['stops'] and (place(p['stops'][0]) == end or place(p['stops'][-1]) == start)]
    ours = [p for p in patterns if p['stops'] and p not in back]
    if len(ours) < 2:
        return patterns
    first = [p for p in ours if place(p['stops'][0]) == start]
    main = max(ours, key=lambda p: (p['tripCount'] > 0, len(p['stops']), p in first))
    began = min((d['departure'] for p in first for d in p['departures']), default=None)
    departures = sorted((d if p in first or began is None or d['departure'] < began else {**d, 'continued': True}
                         for p in ours for d in p['departures']), key=lambda d: d['departure'])
    on = {'goesTo': run['to'], 'headsign': run['to']} if place(main['stops'][-1]) != end else {}  # it goes on past `main`
    return [{**main, **on, 'departures': departures, 'tripCount': sum(not d.get('continued') for d in departures)}, *back]


def _trains_of_line(route_id: str) -> tuple[Optional[dict], list[tuple[str, dict]]]:
    """The route's run and the other trains of its line, one route each: [(head routeId, run)]. Its own train's other
    routes and foreign legs that follow another route are left out."""
    t, found = table(), runs()
    mine = found.get(route_id)
    if not mine or route_id not in t:
        return None, []
    group = t[route_id]['groupId']
    return mine, [(rid, run) for rid, run in sorted(found.items())
                  if run['head'] == rid and rid not in (route_id, mine['head']) and t.get(rid, {}).get('groupId') == group]


def same_way(route_id: str) -> list[str]:
    """The other trains of a train's line that go its way."""
    mine, others = _trains_of_line(route_id)
    return [rid for rid, run in others if _way(run) == _way(mine)]


def way_back(route_id: str) -> Optional[dict]:
    """{'routeId', 'destination'} of a train of the line going the other way (the one that calls most often, so
    likely the one that runs any day); None when there is none."""
    mine, others = _trains_of_line(route_id)
    back = [(run['stops'], rid, run) for rid, run in others if _way(run) == _way(mine)[::-1]]
    if not back:
        return None
    _, rid, run = max(back, key=lambda item: item[:2])
    return {'routeId': rid, 'destination': run['to']}


def of(route_id: str) -> dict:
    """{'groupId', 'via'} of one route (its own group when unknown)."""
    return table().get(route_id) or {'groupId': 'g:' + hashlib.sha1(f'route|{route_id}'.encode()).hexdigest()[:12], 'via': None}


def siblings(route_id: str) -> list[dict]:
    """The route's group, itself included: [{'routeId', 'via', 'name'}], busiest-named first."""
    t = table()
    mine = t.get(route_id)
    if not mine:
        return []
    routes = sources.routes.peek()
    names = routes.value if routes else {}
    members = [rid for rid, v in t.items() if v['groupId'] == mine['groupId']]
    return [{'routeId': rid, 'via': t[rid]['via'], 'name': mapping.route_name(names.get(rid) or {}) or rid} for rid in sorted(members)]
