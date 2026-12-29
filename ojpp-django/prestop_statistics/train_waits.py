"""The proof of the waiting rule (prestop_api/trainwaits.py, KG4 T2): nothing of it is shown until it has been right
often enough on recorded days.

A *case* is a train B the rule, asked at B's planned departure from the passing place plus its own delay then and
knowing only what had been reported by that moment, says will leave more than TOLERANCE later than its own delay. It
is right when the delay reported at B's first reported stop of the next NEAR is within TOLERANCE of the rule's (later
than said is wrong too). One case per train and day, its first wait; a train not reported afterwards is `unscored`.
The gate opens at PRECISION of at least MIN_CASES cases on at least MIN_DAYS days of the last KEEP_DAYS, all under
the rule's current version.

The collector runs `nightly` after the rollups (beside train_stays.py), `manage.py train_waits --status` says where it
stands, and `--backtest` replays the stored days without storing anything.
"""
import logging
import time
from datetime import date, datetime, timedelta
from typing import Optional

from prestop_api import raillayout, trainwaits
from prestop_statistics import blocks, train_stays

logger = logging.getLogger(__name__)
MIN_CASES, MIN_DAYS, PRECISION = 100, 14, 0.9
TOLERANCE = 180      # s: SŽ reports whole minutes, and "on time" is under 3 min
NEAR = 3             # stops after the passing place whose first report scores a case
KEEP_DAYS = blocks.KEEP_DAYS
BACKFILL = 7         # stored days not judged yet, per night
CHECK = 600          # s a look at the gate is reused
_nightly: dict = {'day': None, 'todo': []}
_gate: dict = {'open': False, 'checked': None}


# ---------------------------------------------------------------- one day

def trains_of(runs: dict[str, dict], rows: dict[str, dict]) -> list[dict]:
    """The day's trains for the rule: the timetable's (train_stays.timetable) with what was reported of them that day
    (train_stays.rollups). One canceled, or run by buses for any part of it, is left out."""
    out = []
    for number, run in runs.items():
        row = rows.get(number) or {}
        if row.get('canceled') or row.get('replaced') in ('part', 'whole'):
            continue
        reports, i = {}, 0
        ids = [s['id'] for s in run['stops']]
        for stop in row.get('stops') or []:
            if stop.get('id') in ids[i:]:
                i = ids.index(stop['id'], i)
                if stop.get('delay') is not None:
                    reports[i] = max(0, stop['delay'])
        out.append({'key': number, 'calls': [(s['id'], s['arr'], s['dep']) for s in run['stops']], 'reports': reports})
    return out


def known_at(train: dict, moment: float) -> Optional[dict]:
    """`train` with only the reports made by `moment` (a report's time is the timetable's plus the delay); None for a
    train that should be on its way and has none."""
    calls = train['calls']
    reports = {j: d for j, d in train['reports'].items() if calls[j][1] + d <= moment}
    if not reports and calls[0][2] + trainwaits.DUE <= moment:
        return None
    return {**train, 'reports': reports}


def cases(layout, day: date, trains: list[dict]) -> tuple[list[dict], int]:
    """(the day's cases, unclear): each case {'train', 'for', 'point', 'predicted', 'measured' (None: unscored),
    'right'}; `unclear` counts the (train, block) pairs whose order the rule could not tell."""
    occupancy = {t['key']: layout.occupancy(t['calls'], day) for t in trains}
    found, unclear = [], 0
    for train in trains:
        key, calls, reports = train['key'], train['calls'], train['reports']
        for n, use in enumerate(occupancy[key]):
            call = use['call']
            own = max((r for r in reports if r <= call), default=None)
            delay = 0 if own is None else trainwaits.absorbed(reports[own], calls, own, call + 1)
            moment = use['latest_enter'] + delay
            mine = known_at(train, moment)
            if not mine:
                continue
            near, uses = [mine], {key: occupancy[key][:n + 1]}
            for other in trains:
                if other is train:
                    continue
                theirs = [u for u in occupancy[other['key']] if use['enter'] - trainwaits.HORIZON <= u['enter'] <= use['enter']]
                if theirs and (known := known_at(other, moment)):
                    near.append(known)
                    uses[other['key']] = theirs
            waits, unknown = trainwaits.predict(layout, day, near, uses)
            unclear += use['id'] in unknown.get(key, ())
            wait = next((w for w in waits.get(key, ()) if w['block'] == use['id']), None)
            if not wait:
                continue
            predicted = trainwaits.claim(mine, wait)
            if not predicted:
                continue
            after = wait['call'] + 1
            j = next((j for j in range(after, min(after + NEAR, len(calls))) if j in reports), None)
            said = predicted[after]
            if j is not None:  # its stops may have taken the delay up, by the rule
                said = max(predicted.get(j, 0), trainwaits.own_at(mine, j))
            found.append({'train': key, 'for': wait['for'], 'point': wait['point'], 'predicted': round(said),
                          'measured': None if j is None else reports[j], 'right': None if j is None else abs(reports[j] - said) <= TOLERANCE})
            break  # one case a train and day
    return found, unclear


def judge(layout, day: date, trains: list[dict]) -> dict:
    """TrainWaitDay's fields of one day."""
    found, unclear = cases(layout, day, trains)
    scored = [c for c in found if c['measured'] is not None]
    return {'cases': len(scored), 'hits': sum(c['right'] for c in scored), 'unscored': len(found) - len(scored), 'unclear': unclear, 'detail': found}


def record(day: date, runs: Optional[dict] = None, rows: Optional[dict] = None) -> Optional[dict]:
    """Judge the rule on service day `day` and store it. None, storing nothing, when the timetable of that day is not to
    be had (OTP drops old days); a day whose rollups do not say which trains buses ran counts for nothing."""
    from prestop_statistics.models import TrainWaitDay
    layout = raillayout.layout()
    rows = train_stays.rollups(day) if rows is None else rows
    if not layout or not rows:
        return None
    if any(r.get('replaced') is None for r in rows.values()):
        got = {'cases': 0, 'hits': 0, 'unscored': 0, 'unclear': 0, 'detail': []}
    else:
        runs = train_stays.timetable(day) if runs is None else runs
        if len(runs.keys() & rows.keys()) * 2 < len(rows):
            return None
        got = judge(layout, day, trains_of(runs, rows))
    TrainWaitDay.objects.update_or_create(day=day, defaults={**got, 'version': trainwaits.RULE})
    return got


# ---------------------------------------------------------------- nightly and the gate

def nightly(now: Optional[float] = None) -> Optional[dict]:
    """After train_stays.NIGHTLY_HOUR (the rollups ran at 02:05): judge yesterday and up to BACKFILL stored days not
    judged under this rule yet, newest first. Called on every collector poll and judges one day a call, so a slow OTP
    holds one poll up, not all of them; a day that fails is left until the next night."""
    from prestop_statistics.models import TrainDay, TrainWaitDay
    local = datetime.fromtimestamp(now or time.time(), blocks._tz())
    if local.hour + local.minute / 60 < train_stays.NIGHTLY_HOUR:
        return None
    today = local.date()
    if _nightly['day'] != today:
        since = today - timedelta(days=KEEP_DAYS)
        rolled = set(TrainDay.objects.filter(service_date__gte=since, service_date__lt=today).values_list('service_date', flat=True).distinct())
        done = set(TrainWaitDay.objects.filter(version=trainwaits.RULE, day__gte=since).values_list('day', flat=True))
        TrainWaitDay.objects.filter(day__lt=since).delete()
        _nightly.update(day=today, todo=sorted(rolled - done, reverse=True)[:1 + BACKFILL])
    if not _nightly['todo']:
        return None
    day = _nightly['todo'].pop(0)
    try:
        got = record(day)
    except Exception as e:  # noqa: BLE001 - one day must not stop the others
        logger.info('Train waits of %s not judged: %r', day, e)
        return None
    _gate['checked'] = None
    return {day.isoformat(): {k: got[k] for k in ('cases', 'hits', 'unscored', 'unclear')}} if got else None


def gate(today: date) -> dict:
    """{'open', 'cases', 'hits', 'days' (with a case), 'unscored', 'unclear', 'lower' (95 % lower bound of the share)}
    of the days of the last KEEP_DAYS judged under this rule."""
    from prestop_statistics.models import TrainWaitDay
    rows = list(TrainWaitDay.objects.filter(version=trainwaits.RULE, day__gte=today - timedelta(days=KEEP_DAYS), day__lt=today)
                .values('cases', 'hits', 'unscored', 'unclear'))
    total = {k: sum(r[k] for r in rows) for k in ('cases', 'hits', 'unscored', 'unclear')}
    days = sum(1 for r in rows if r['cases'])
    return {**total, 'days': days, 'lower': train_stays._wilson_lower(total['hits'], total['cases']),
            'open': total['cases'] >= MIN_CASES and days >= MIN_DAYS and total['hits'] >= PRECISION * total['cases']}


def is_open(now: Optional[float] = None) -> bool:
    """Whether the rule's waits are shown, looked at every CHECK s. A failed read is closed."""
    now = time.monotonic() if now is None else now
    if _gate['checked'] is None or now - _gate['checked'] >= CHECK:
        try:
            _gate['open'] = gate(datetime.now(blocks._tz()).date())['open']
        except Exception as e:  # noqa: BLE001 - the rule is optional
            logger.warning('Train waits gate unavailable: %r', e)
            _gate['open'] = False
        _gate['checked'] = now
    return _gate['open']


def status_lines(today: date) -> list[str]:
    from prestop_statistics.models import TrainWaitDay
    g = gate(today)
    rows = TrainWaitDay.objects.filter(version=trainwaits.RULE, day__gte=today - timedelta(days=KEEP_DAYS), day__lt=today).order_by('-day')
    out = [f'Trains waiting on single track, rule {trainwaits.RULE}, on {today}: ' + ('shown to riders.' if g['open'] else 'not shown to riders.'),
           f'Cases: {g["cases"]} of {MIN_CASES} needed, on {g["days"]} of {MIN_DAYS} days needed.']
    if g['cases']:
        out.append(f'Right (within {TOLERANCE // 60} min): {g["hits"]} of {g["cases"]}, {g["hits"] / g["cases"]:.0%}; needed {PRECISION:.0%}. '
                   f'95 % lower bound {g["lower"]:.0%}.')
    out.append(f'Not scored (no report afterwards): {g["unscored"]}. Order unknown, nothing said: {g["unclear"]}.')
    out += [f'  {r.day}  {r.cases} cases, {r.hits} right, {r.unscored} not scored, {r.unclear} unknown' for r in rows[:10]]
    if not rows:
        out.append('(no day judged yet: the collector judges them after 04:30)')
    return out


# ---------------------------------------------------------------- the local replay

def stored_runs(day: date) -> dict[str, dict]:
    """A day's runs from its rollups alone (for days OTP no longer has): one time per stop, its departure, and only the
    trains something was stored of. Good for a look, never for the gate."""
    from prestop_statistics.models import TrainDay
    out = {}
    for number, stops in TrainDay.objects.filter(service_date=day).values_list('number', 'stops'):
        timed = [{'id': s['id'], 'name': s.get('name') or '', 'arr': s['time'], 'dep': s['time']} for s in stops or [] if s.get('time') is not None]
        if len(timed) >= 2:
            out[number] = {'number': number, 'stops': timed}
    return out


def backtest() -> list[dict]:
    """Every stored day judged from its rollups alone (`stored_runs`): approximate, and stored nowhere."""
    from prestop_statistics.models import TrainDay
    layout = raillayout.layout()
    out = []
    for day in sorted(set(TrainDay.objects.values_list('service_date', flat=True))):
        out.append({'day': day, **judge(layout, day, trains_of(stored_runs(day), train_stays.rollups(day)))})
    return out
