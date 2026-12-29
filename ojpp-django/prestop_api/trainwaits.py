"""Who waits for whom on a single track (KG4 T2): a late train makes the one it was to cross wait at the passing place,
and that wait can move on to a third. Pure and stdlib only; raillayout.py says where the single track is, and
trainlive.py (live) and prestop_statistics/train_waits.py (the proof) feed it.

A *train* is {'key', 'calls': [(stop id, arrival, departure)] in order, 'reports': {call index: s late}}; times are
seconds on one clock. `reports` holds only what is measured or reported by the moment asked about, and a train that
should be on its way with none is left out by the caller: unknown is not on time.

The rule, one pass over every (train, single-track block) in the timetable's order:
- Opposite trains keep the timetable's order, so the one planned second waits at the passing place until the first is
  out. It goes first only when it can clear the whole block before the late one can enter it. When sending it first
  would have cost the late one UNCLEAR or less, nobody can say which the dispatcher picks: no prediction.
- A train behind another cannot overtake on single track, so it leaves the block no earlier; no headway is assumed.
  It is behind only when the one ahead still gets in first; when that is by UNCLEAR or less, nothing is said.
- A late train cuts no stop shorter than DWELL, and the rest of a longer stop takes some of its delay up.
- A wait moves on for at most HOPS trains, never back to one already in the chain.
Change the rule and bump RULE: what was proven about the old one says nothing about the new one.
"""
from typing import Optional

RULE = 1
CLEAR = 60          # s between the first train in and the other out of the block (times are whole minutes), at most the plan's own
UNCLEAR = 180       # s: the order is unknown when sending the waiting train first would cost the late one no more than this
BROKEN = 60         # s the plan itself may overlap; more, and nothing is said about that pair
HOPS = 4
DWELL = 60          # s of a stop a late train still needs
HORIZON = 3 * 3600  # s back in the timetable another train can still hold one up
DUE = 600           # s past its first departure a train without a report is one we know nothing about
TELL = 180          # s a wait must add to the train's own delay to be said: only such claims are proven


def absorbed(delay: float, calls: list, first: int, last: int) -> float:
    """`delay` after the stops calls[first:last] took up what they can of it."""
    for _, arrival, departure in calls[first:last]:
        delay = max(0, delay - max(0, departure - arrival - DWELL))
    return delay


def own_at(train: dict, j: int) -> float:
    """How late `train` arrives at call `j` by its reports alone, no wait counted."""
    last = max((r for r in train.get('reports', {}) if r <= j), default=None)
    return 0 if last is None else absorbed(train['reports'][last], train['calls'], last, j)


class _Train:
    def __init__(self, train: dict, uses: list):
        self.key, self.calls, self.uses = train['key'], train['calls'], uses
        self.reports = sorted(train.get('reports', {}).items())
        self.waits: list[dict] = []  # {'call': the leg it waits in, 'delay', 'chain', ...}, in order of 'call'

    def arriving(self, j: int) -> tuple[float, frozenset]:
        """(s late, the trains it comes from) on arrival at call `j`."""
        report = next(((r, d) for r, d in self.reports if r >= j), None)
        if report:  # it has been there: what it was like
            return report[1], frozenset()
        r, delay = self.reports[-1] if self.reports else (0, 0)
        delay, chain = absorbed(delay, self.calls, r, j), frozenset()
        for w in self.waits:
            if r <= w['call'] < j and (waited := absorbed(w['delay'], self.calls, w['call'] + 1, j)) > delay:
                delay, chain = waited, w['chain']
        return delay, chain

    def leaving(self, i: int) -> tuple[float, frozenset]:
        """The same on departure from call `i` (a report there may be of the arrival, so its stop counts too)."""
        delay, chain = self.arriving(i)
        delay = absorbed(delay, self.calls, i, i + 1)
        for w in self.waits:
            if w['call'] == i and w['delay'] > delay and not (self.reports and self.reports[-1][0] > i):
                delay, chain = w['delay'], w['chain']
        return delay, chain

    def reported_past(self, call: int) -> bool:
        return bool(self.reports) and self.reports[-1][0] > call


def _held(u: _Train, mine: dict, v: _Train, theirs: dict) -> tuple[Optional[float], float, frozenset]:
    """(how late `u` gets for `v` in this block, or None: it does not wait; `v`'s delay; the chain it comes from).
    -1 for the first: the order is unknown."""
    late, chain = v.arriving(theirs['exit_call'])
    own = u.leaving(mine['call'])[0]
    if late <= 0:
        return None, late, chain
    if theirs['from'] == mine['to']:  # opposite ways
        slack = mine['latest_enter'] - theirs['earliest_exit']
        if slack < -BROKEN:
            return None, late, chain
        clear = max(0, min(slack, CLEAR))
        wait = theirs['earliest_exit'] + late + clear - (mine['latest_enter'] + own)
        if wait <= 0 or mine['exit'] + own + clear <= theirs['enter'] + late:
            return None, late, chain
        cost = mine['earliest_exit'] + own + clear - (theirs['latest_enter'] + late)
    else:  # one behind the other
        if mine['exit'] < theirs['exit'] - BROKEN:
            return None, late, chain
        wait = theirs['earliest_exit'] + late - (mine['exit'] + own)
        cost = mine['latest_enter'] + own - (theirs['enter'] + late)  # how far ahead of it `v` still gets in
        if wait <= 0 or cost <= 0:
            return None, late, chain
    return (-1 if cost <= UNCLEAR else own + wait), late, chain


def predict(layout, day, trains: list[dict], occupancy: Optional[dict] = None) -> tuple[dict, dict]:
    """(key -> its waits, key -> the blocks where the order is unknown). A wait: {'call' (the leg of its own calls it
    waits in, at or after that stop), 'stops_here', 'point' (where it waits), 'block', 'delay' (s late from there on),
    'own' (how late without this wait), 'for' (the train waited for), 'since' (when it was due to leave the passing
    place, its reported delay counted: the moment the proof asks at)}. `occupancy`: key -> layout.occupancy of its
    calls, when the caller has it."""
    made = {}
    for train in trains:
        uses = occupancy[train['key']] if occupancy and train['key'] in occupancy else layout.occupancy(train['calls'], day)
        made[train['key']] = _Train(train, uses)
    order = sorted(((use['enter'], str(key), n, key, use) for key, t in made.items() for n, use in enumerate(t.uses)), key=lambda x: x[:3])
    done: dict[str, list] = {}  # block -> [(train, its use)], in the order above
    unclear: dict = {}
    for enter, _, _, key, mine in order:
        u = made[key]
        worst = None
        for v, theirs in reversed(done.get(mine['id'], ())):
            if theirs['enter'] < enter - HORIZON:
                break
            if v is u:
                continue
            delay, _, chain = _held(u, mine, v, theirs)
            chain = chain | {v.key}
            if delay is None or u.key in chain or len(chain) > HOPS:
                continue
            if delay < 0:
                unclear.setdefault(key, set()).add(mine['id'])
            elif worst is None or delay > worst[0]:
                worst = (delay, v.key, chain, theirs['from'] == mine['from'])
        done.setdefault(mine['id'], []).append((u, mine))
        if not worst:
            continue
        delay, cause, chain, same_way = worst
        # An opposite train holds it at the block's start; one ahead of it the same way, at the block's end.
        call = mine['exit_call'] - 1 if same_way else mine['call']
        own = u.arriving(mine['exit_call'])[0] if same_way else u.leaving(mine['call'])[0]
        if delay > own and not u.reported_past(call):
            u.waits.append({'call': call, 'stops_here': mine['stops_here'] and not same_way, 'point': mine['from'], 'block': mine['id'],
                            'delay': delay, 'own': own, 'for': cause, 'chain': chain,
                            'since': mine['latest_enter'] + absorbed(own_at({'calls': u.calls, 'reports': dict(u.reports)}, mine['call']),
                                                                     u.calls, mine['call'], mine['call'] + 1)})
            u.waits.sort(key=lambda w: w['call'])
    return {key: t.waits for key, t in made.items() if t.waits}, unclear


def ahead(train: dict, waits: list[dict]) -> dict[int, tuple[float, dict]]:
    """{call index: (s late on arriving there, the wait it comes from)} of the stops after a wait and after the last
    report: a report from past the waiting place says what happened, and wins."""
    reports = train.get('reports', {})
    last = max(reports, default=-1)
    out: dict[int, tuple[float, dict]] = {}
    for w in waits:
        if last > w['call']:
            continue
        for j in range(w['call'] + 1, len(train['calls'])):
            delay = absorbed(w['delay'], train['calls'], w['call'] + 1, j)
            if delay > 0 and delay > out.get(j, (0, None))[0]:
                out[j] = (delay, w)
    return out


def claim(train: dict, wait: dict) -> Optional[dict[int, float]]:
    """{call index: s late on arriving there} of one wait, when it says something: at the stop after it, more than
    TELL over the train's own delay. None otherwise. The proof scores and riders are shown only such claims."""
    said = {j: d for j, (d, _) in ahead(train, [wait]).items()}
    after = wait['call'] + 1
    return said if after in said and said[after] - own_at(train, after) > TELL else None
