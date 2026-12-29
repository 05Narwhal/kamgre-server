"""Where Slovenia's railway has one track, where two, and where trains can pass (data/rail_layout.json, made by
scripts/build-rail-layout.py from the infrastructure manager's network statement and OpenStreetMap).

A *point* is a station or halt (all the feed's stop ids of it), or a junction; `passing` says whether two trains can
wait for each other there. A *stretch* joins two neighbouring points and has 1 or 2 tracks, or None: unknown, among
other reasons while works close one track. A *block* is what one train at a time can use: the single-track stretches
between two passing points. Unknown stays unknown: nothing here guesses, and a caller predicts nothing from None.

Times are seconds on any one clock (the service day's, or epoch). Stdlib only: the build script uses it too.
"""
import heapq
import json
from datetime import date
from functools import lru_cache
from pathlib import Path

DATA = Path(__file__).resolve().parent / 'data' / 'rail_layout.json'
# Another way between two stops this close to the shortest (times, plus km) makes the route unknown: Ljubljana -
# Sevnica goes by Zidani Most or by Trebnje.
ALIKE, ALIKE_KM = 1.25, 1.0
OVERLAP = 60     # s two opposite trains may share a block on paper (times are whole minutes)
MEET = 120       # s apart two opposite trains may stand at a station and still meet there
FASTEST = 100 / 3600  # km a second: no train is assumed to cover a leg faster, when telling where it may have waited


class Layout:
    def __init__(self, data: dict):
        self.points: dict[str, dict] = {p['id']: p for p in data['points']}
        self.stretches: dict[str, dict] = {s['id']: s for s in data['stretches']}
        self.by_stop = {stop: p['id'] for p in data['points'] for stop in p.get('stops', ())}
        self.next: dict[str, list[tuple[str, str, float]]] = {}  # point -> (point, stretch id, km)
        for s in data['stretches']:
            self.next.setdefault(s['a'], []).append((s['b'], s['id'], s['km']))
            self.next.setdefault(s['b'], []).append((s['a'], s['id'], s['km']))
        self._ways: dict[tuple[str, str], list | None] = {}

    def tracks(self, stretch: str, day: date | None = None) -> int | None:
        """1 or 2 on service day `day`; None when unknown, or while works may close a track."""
        s = self.stretches[stretch]
        works = s.get('works')
        if works and (day is None or (works.get('from') or '') <= day.isoformat() <= (works.get('to') or '9999')):
            return None
        return s['tracks']

    def _shortest(self, a: str, b: str, without: str | None = None) -> tuple[float, list] | None:
        best, queue = {a: 0.0}, [(0.0, a, [])]
        while queue:
            km, p, path = heapq.heappop(queue)
            if p == b:
                return km, path
            if km > best.get(p, 1e9):
                continue
            for q, stretch, length in self.next.get(p, ()):
                if stretch != without and km + length < best.get(q, 1e9):
                    best[q] = km + length
                    heapq.heappush(queue, (km + length, q, [*path, (stretch, p, q)]))
        return None

    def way(self, a: str, b: str) -> list | None:
        """The stretches from point `a` to point `b`, each as (stretch id, from, to); None when there is no way, or
        another one about as long."""
        if (a, b) not in self._ways:
            found = self._shortest(a, b)
            if found:
                limit = found[0] * ALIKE + ALIKE_KM
                if any((other := self._shortest(a, b, without=stretch)) and other[0] <= limit for stretch, _, _ in found[1]):
                    found = None
            self._ways[(a, b)] = found[1] if found else None
        return self._ways[(a, b)]

    def blocks(self, way: list, day: date | None = None) -> list[dict]:
        """The single-track blocks along `way`: {'id' (the same in both directions), 'from', 'to' (the points it is
        entered and left at), 'first', 'last' (indexes into `way`)}. A run that meets an unknown stretch or an unknown
        passing place is no block, and neither is one cut off by the ends of `way` short of a passing place."""
        out, i = [], 0
        while i < len(way):
            if self.tracks(way[i][0], day) != 1:
                i += 1
                continue
            j = i
            while j + 1 < len(way) and self.points[way[j][2]]['passing'] is False and self.tracks(way[j + 1][0], day) == 1:
                j += 1
            start, end = way[i][1], way[j][2]
            if self.points[start]['passing'] and self.points[end]['passing']:
                out.append({'id': '|'.join(sorted(w[0] for w in way[i:j + 1])), 'from': start, 'to': end, 'first': i, 'last': j})
            i = j + 1
        return out

    def occupancy(self, calls: list, day: date | None = None) -> list[dict]:
        """When a train is in which block. `calls`: its stops as (stop id, arrival, departure), in order. Each entry is a
        block of `blocks` with 'enter' and 'exit' (by distance through a point it does not stop at), and since it may
        wait at such a point, 'latest_enter' and 'earliest_exit': how late it can still go in and how soon be out.
        Legs with a stop that is no point, or with no certain way, are left out. 'call' is the index in `calls` of the
        stop the leg into the block starts from ('stops_here': the block is entered at that very stop), 'exit_call' of
        the first stop at or after the block's end; 'x' and 'exit_x' say where its two ends are along `calls` (the index of
        a stop, plus the share of the leg after it)."""
        legs: list = []  # legs[i]: (index in `calls` of the stop before point i of the way, point i is that stop)
        xs: list = []  # xs[i]: where points i and i + 1 of the way are along `calls`
        way, times = [], []  # times[i]: ((leaving point i of the way, the latest), (arriving at point i + 1, the soonest))
        out: list = []

        def close() -> None:
            out.extend({**b, 'enter': times[b['first']][0][0], 'latest_enter': times[b['first']][0][1],
                        'exit': times[b['last']][1][0], 'earliest_exit': times[b['last']][1][1],
                        'call': legs[b['first']][0], 'stops_here': legs[b['first']][1], 'exit_call': legs[b['last']][0] + 1,
                        'x': xs[b['first']][0], 'exit_x': xs[b['last']][1]}
                       for b in self.blocks(way, day))
            way.clear()
            times.clear()
            legs.clear()
            xs.clear()

        for i, ((s1, _, departure), (s2, arrival, _)) in enumerate(zip(calls, calls[1:])):
            a, b = self.by_stop.get(s1), self.by_stop.get(s2)
            if a and a == b:
                continue
            leg = self.way(a, b) if a and b else None
            if not leg:
                close()
                continue
            total = sum(self.stretches[s]['km'] for s, _, _ in leg) or 1.0
            run = min(total / FASTEST, arrival - departure)  # the least time the leg takes; the rest may be a wait anywhere in it
            done = 0.0
            for stretch, p, q in leg:
                before = done / total
                done += self.stretches[stretch]['km']
                after = done / total
                way.append((stretch, p, q))
                legs.append((i, not before))
                xs.append((round(i + before, 6), round(i + after, 6)))
                left, reached = departure + (arrival - departure) * before, departure + (arrival - departure) * after
                times.append(((left, departure if not before else arrival - run * (1 - before)),
                              (reached, arrival if after >= 0.999 else departure + run * after)))
        close()
        return out

    def conflicts(self, trains: list, day: date | None = None) -> list[dict]:
        """Two opposite trains that cannot both use a block one after the other, however they wait: a wrong track count,
        passing place or route. `trains`: (name, calls) as for `occupancy`."""
        seen: dict[str, list] = {}
        for name, calls in trains:
            for o in self.occupancy(calls, day):
                seen.setdefault(o['id'], []).append((name, o))
        out = []
        for block, uses in seen.items():
            uses.sort(key=lambda u: u[1]['enter'])
            for i, (name, o) in enumerate(uses):
                for other, p in uses[i + 1:]:
                    if p['enter'] >= o['exit'] + MEET:
                        break
                    if (p['from'] == o['to'] and p['to'] == o['from'] and o['earliest_exit'] > p['latest_enter'] + OVERLAP
                            and p['earliest_exit'] > o['latest_enter'] + OVERLAP):
                        out.append({'block': block, 'from': o['from'], 'to': o['to'], 'trains': (name, other),
                                    'times': (o['enter'], o['exit'], p['enter'], p['exit'])})
        return out

    def meets(self, trains: list) -> dict[str, int]:
        """How often two trains of opposite directions stand at a passing point at about the same time, per point."""
        at: dict[str, list] = {}
        for name, calls in trains:
            points = [(self.by_stop.get(s), arrival, departure) for s, arrival, departure in calls]
            for i, (p, arrival, departure) in enumerate(points):
                if p and self.points[p]['passing']:
                    before = points[i - 1][0] if i else None
                    after = points[i + 1][0] if i + 1 < len(points) else None
                    # The neighbouring point it comes from and goes to, along the way, not the next stop.
                    into = (self.way(before, p) or [(None, None, None)])[-1][1] if before and before != p else None
                    onto = (self.way(p, after) or [(None, None, None)])[0][2] if after and after != p else None
                    at.setdefault(p, []).append((arrival, departure, into, onto))
        count: dict[str, int] = {}
        for p, calls in at.items():
            calls.sort(key=lambda c: c[0])
            for i, (arrival, departure, into, onto) in enumerate(calls):
                for other in calls[i + 1:]:
                    if other[0] > departure + MEET:
                        break
                    if into and other[2] and other[2] != into and (other[3] == into or onto == other[2]):
                        count[p] = count.get(p, 0) + 1
        return count


@lru_cache(maxsize=1)
def layout() -> Layout | None:
    """The layout from the file; None when it cannot be read, and then nothing is predicted."""
    try:
        return Layout(json.loads(DATA.read_text(encoding='utf-8')))
    except (OSError, ValueError, KeyError):
        return None
