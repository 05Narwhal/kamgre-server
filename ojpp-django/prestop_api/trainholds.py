"""Two trains are never drawn through each other on a single track (KG4 T3): a train whose place is only estimated
stands at the passing place until the other one is out. Unlike the waiting *delay* (trainwaits.py), this needs no proof:
two trains through each other on one track is wrong in any case. It moves the drawing only, never a delay said of a
train. Pure and stdlib only; scheduled.py gives it every train as it would be drawn.

A *path* is a train's drawn way in time: points (time, x), where x is the index of a stop plus the share of the leg
after it. Two points at one x are a stand.

The rule, over every train's single-track blocks (raillayout.occupancy):
- A train that is measured there, or was already drawn into a block (`pinned`), is never held: it is placed first.
- The rest go in the timetable's order. One that would be in a block with a train already placed, coming the other way,
  is held at the block's start until that one is out; if it can be through before that one enters, it goes.
- One behind another the same way may share the block, and may not come out, or go in, ahead of it.
- Where the timetable itself has both there however they wait, or one passing the other, nothing is done.
"""
from bisect import bisect_left, bisect_right
from typing import Optional

from . import trainwaits



class Path:
    def __init__(self, calls: list):
        """`calls`: [(arrival, departure)] per stop, in order."""
        self.points, latest = [], float('-inf')
        for i, (arrival, departure) in enumerate(calls):
            for t in (arrival, departure):
                latest = max(latest, t)  # delays of neighbouring stations need not agree: it never runs back in time
                self.points.append((latest, float(i)))
        self._index()

    def _index(self) -> None:
        self.times, self.xs = [p[0] for p in self.points], [p[1] for p in self.points]

    def reach(self, x: float) -> float:
        """The first time it is at `x`."""
        xs = self.xs
        i = bisect_left(xs, x)
        if i >= len(xs):
            return self.points[-1][0]
        if i == 0 or xs[i] == x:
            return self.points[i][0]
        (t0, x0), (t1, x1) = self.points[i - 1], self.points[i]
        return t0 + (t1 - t0) * (x - x0) / (x1 - x0)

    def leave(self, x: float) -> float:
        """The last time it is at `x`."""
        xs = self.xs
        i = bisect_right(xs, x)
        if i == 0:
            return self.points[0][0]
        if i >= len(xs) or xs[i - 1] == x:
            return self.points[i - 1][0]
        (t0, x0), (t1, x1) = self.points[i - 1], self.points[i]
        return t0 + (t1 - t0) * (x - x0) / (x1 - x0)

    def at(self, t: float) -> tuple[float, bool, float]:
        """(x at time `t`, whether it stands there, x made a second)."""
        i = bisect_right(self.times, t)
        if i == 0:
            return self.points[0][1], True, 0.0
        if i >= len(self.times):
            return self.points[-1][1], True, 0.0
        (t0, x0), (t1, x1) = self.points[i - 1], self.points[i]
        if x1 == x0:
            return x0, True, 0.0
        return x0 + (x1 - x0) * (t - t0) / (t1 - t0), False, (x1 - x0) / (t1 - t0)

    @property
    def start(self) -> float:
        return self.points[0][0]

    @property
    def end(self) -> float:
        return self.points[-1][0]

    def move(self, x: float, now: float) -> None:
        """Make the path say what is drawn: it is at `x` now. What is ahead moves by as much."""
        first, last = self.reach(x), self.leave(x)
        if first <= now <= last:
            return
        offset = now - (last if now > last else first)
        before = [(min(t, now), px) for t, px in self.points if px < x]
        here = [(first + offset, x)] + ([(last + offset, x)] if last > first else [])
        self.points = before + here + [(t + offset, px) for t, px in self.points if px > x]
        self._index()

    def hold(self, x: float, until: float) -> None:
        """It stands at `x` until `until`; what is ahead moves by as much, less what its longer stops take up."""
        leaves = self.leave(x)
        late = until - leaves
        if late <= 0:
            return
        out = [p for p in self.points if p[1] < x] + [(self.reach(x), x), (until, x)]
        previous = None
        for t, px in self.points:
            if px <= x:
                continue
            if previous and previous[1] == px:  # leaving a stop it arrives at later: a long stand gives some back
                late = max(0, late - max(0, t - previous[0] - trainwaits.DWELL))
            previous = (t, px)
            out.append((t + late, px))
        self.points = out
        self._index()


class Train:
    """`plan`, `path`: its timetable's way and the one it is drawn by (moved by its live delay, before any hold).
    `uses`: raillayout.occupancy of its timetable calls. It cannot be held where `fixed` (its place is measured), before
    the stop `past` (it has been reported there or beyond), or at a block in `entered` (it was already drawn into it; the
    value is when it left after standing there, or None where it did not stand)."""

    def __init__(self, key, plan: Path, path: Path, uses: list, past: float = 0, fixed: bool = False, entered: Optional[dict] = None):
        self.key, self.plan, self.path, self.uses = key, plan, path, uses
        self.past, self.fixed, self.entered = past, fixed, entered or {}
        self.holds: list[dict] = []  # {'x', 'from', 'until', 'for' (the key waited for), 'point', 'block'}

    def pinned(self, use: dict) -> bool:
        return self.fixed or use['x'] < self.past or use['id'] in self.entered

    def inside(self, use: dict) -> tuple[float, float]:
        """When it goes into a block and when it is out, as drawn."""
        return self.path.leave(use['x']), self.path.reach(use['exit_x'])


def _until(u: Train, use: dict, v: Train, theirs: dict) -> Optional[float]:
    """Until when `u` has to stand at the start of the block because of `v`, or None."""
    start, end = u.inside(use)
    their_start, their_end = v.inside(theirs)
    if end <= their_start:
        return None  # through before the other goes in
    if theirs['from'] != use['from']:
        # Also where the timetable itself has both inside (the feed's fault): one is drawn waiting, never one through the other.
        return their_end if start < their_end else None
    mine, other = (u.plan.leave(use['x']), u.plan.reach(use['exit_x'])), (v.plan.leave(theirs['x']), v.plan.reach(theirs['exit_x']))
    if (mine[0] - other[0]) * (mine[1] - other[1]) < 0 or (start >= their_start and end >= their_end):
        return None  # the timetable has one pass the other here, or it is behind it already
    until = max(their_start, start + their_end - end)
    return until if until > start else None


def hold(trains: list[Train]) -> list[tuple]:
    """Hold what must be held (the trains' `path` and `holds` change). Returns the clashes nothing can undo, as
    (key, key, block): two pinned trains coming at each other in one block."""
    for u in trains:  # where it was drawn standing, it stood: the way it is drawn by does not change once it has left
        for use in u.uses:
            left = u.entered.get(use['id'])
            if left is None or u.fixed or use['x'] < u.past or left <= (leaves := u.path.leave(use['x'])):
                continue
            u.path.hold(use['x'], left)
            u.holds.append({'x': use['x'], 'from': u.path.reach(use['x']), 'until': left, 'for': None,
                            'point': use['from'], 'block': use['id'], 'late': left - leaves})
    placed: dict[str, list] = {}
    clashes, free = [], []
    for u in trains:
        for use in u.uses:
            if not u.pinned(use):
                free.append((u.plan.leave(use['x']), str(u.key), use['x'], u, use))
                continue
            start, end = u.inside(use)
            for v, theirs in placed.get(use['id'], ()):
                their_start, their_end = v.inside(theirs)
                if v is not u and theirs['from'] != use['from'] and start < their_end and their_start < end:
                    clashes.append((v.key, u.key, use['id']))
            placed.setdefault(use['id'], []).append((u, use))
    for _, _, _, u, use in sorted(free, key=lambda f: f[:3]):
        cause, leaves = None, u.path.leave(use['x'])
        for _ in range(len(placed.get(use['id'], ())) * 2 + 1):  # each pass puts it behind one more train
            found = [(until, v) for v, theirs in placed.get(use['id'], ()) if v is not u and (until := _until(u, use, v, theirs)) is not None]
            until, v = max(found, key=lambda f: f[0], default=(leaves, None))
            if v is None or until <= u.path.leave(use['x']):
                break
            u.path.hold(use['x'], until)
            cause = v
        if cause:
            u.holds.append({'x': use['x'], 'from': u.path.reach(use['x']), 'until': u.path.leave(use['x']), 'for': cause.key,
                            'point': use['from'], 'block': use['id'], 'late': u.path.leave(use['x']) - leaves})
        placed.setdefault(use['id'], []).append((u, use))
    return clashes
