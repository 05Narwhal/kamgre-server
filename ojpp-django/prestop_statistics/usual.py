"""A usual day's delays by the hour, for Reliability's dashed curve (GET /statistics/overview `usual`, KG5 R1).

For every past day: how many trains and buses were how late in each hour of that day, from TripDelay (the delay
reported at each stop) and TripStops (that stop's scheduled time). A vehicle counts once an hour, with its delay at the
last stop it was scheduled at in that hour. A past day no longer changes, so its counts are reckoned once and kept in
the cache, which the server's processes share: by the warmer (warm.tick), never by a request."""
import time
from datetime import date, datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.db import connection

from prestop_api import abroad
from prestop_statistics.aggregation import day_kind
from prestop_statistics.models import TripDelay, TripStops
from prestop_statistics.rollup import SZ_OPERATOR

LOCAL = ZoneInfo('Europe/Ljubljana')

BINS = 17            # more than a minute early, then each whole minute late 0 to 14, then 15 and more
WEEKS = 8
MIN_DAYS = 4         # fewer days of this kind say nothing about a usual one
MIN_VEHICLES = 8     # a thinner hour of a day is not counted (the app draws no curve under 8 either)
KEEP = (WEEKS * 7 + 14) * 86400
BUDGET = 4.0         # s of one warmer round spent on days not reckoned yet
MODES = ('trains', 'buses')
CHUNK = 2000         # trips asked of TripStops at once
ON_TIME_BINS = 4     # early, and 0, 1 or 2 minutes late: under 3 min
CELL_DAYS = 3        # a weekday's hour needs this many days, and this many vehicles over them
CELL_VEHICLES = 20

_memo: dict[tuple, tuple[float, Optional[dict]]] = {}


def bin_of(delay: int) -> int:
    """src/features/statistics/delay-curve.ts bins the live vehicles the same way."""
    return 0 if delay <= -60 else min(max(delay, 0) // 60, BINS - 2) + 1


def count_day(rows, stops_of: dict) -> dict:
    """{'trains' | 'buses': {hour: [BINS counts]}} from (trip, operator, stop_delays) rows and {trip: (mode, stops)}.
    SŽ's buses are the trains' replacements and count in neither, as on the live page."""
    out: dict = {mode: {} for mode in MODES}
    for trip_id, operator_id, delays in rows:
        mode, stops = stops_of.get(trip_id) or ('', [])
        if mode == 'rail':
            counts = out['trains']
        elif mode == 'bus' and operator_id != SZ_OPERATOR:
            counts = out['buses']
        else:
            continue
        at_hour: dict[int, tuple[int, int]] = {}
        for position, stop_id, name, at in stops:
            delay = (delays or {}).get(str(position))
            # A call after midnight is on the next weekday's clock: left out rather than counted as this day's.
            if at is None or at >= 86400 or not isinstance(delay, int) or abroad.is_abroad_stop(name, stop_id):
                continue
            hour = at // 3600
            if hour not in at_hour or at >= at_hour[hour][0]:
                at_hour[hour] = (at, delay)
        for hour, (_, delay) in at_hour.items():
            counts.setdefault(hour, [0] * BINS)[bin_of(delay)] += 1
    return out


def build(day: date) -> dict:
    rows = list(TripDelay.objects.filter(service_date=day, canceled=False).values_list('trip_id', 'operator_id', 'stop_delays'))
    ids = sorted({r[0] for r in rows})
    stops_of: dict = {}
    for i in range(0, len(ids), CHUNK):
        for trip_id, mode, stops in TripStops.objects.filter(trip_id__in=ids[i:i + CHUNK]).values_list('trip_id', 'mode', 'stops'):
            stops_of[trip_id] = (mode, stops)
    return count_day(rows, stops_of)


def _key(day: date) -> str:
    # The database's name: a test run shares the cache with the server beside it.
    return f"usual:2:{connection.settings_dict['NAME']}:{day.isoformat()}"


def complete_from(now: datetime) -> date:
    """The day `warm` counts back from at `now` (Ljubljana). Yesterday's last trips are on the way until the night is
    over, and a day is counted once: before 04:00 yesterday is not yet asked."""
    return (now - timedelta(hours=4)).date()


def _past(today: date) -> list[date]:
    return [today - timedelta(days=n) for n in range(1, WEEKS * 7 + 1)]


def warm(today: date, budget: float = BUDGET) -> int:
    """Reckons the days of the last WEEKS not kept yet, newest first, for about `budget` s; how many it did."""
    days = _past(today)
    kept = cache.get_many([_key(d) for d in days])
    until = time.monotonic() + budget
    done = 0
    for day in days:
        if _key(day) in kept or not cache.add(f'{_key(day)}:busy', 1, 300):  # another process is on it
            continue
        cache.set(_key(day), build(day), KEEP)
        done += 1
        if time.monotonic() >= until:
            break
    return done


def week(today: date) -> Optional[dict]:
    """{'trains'?: [7 weekdays, Monday first][24 hours] of the share on time or None, 'buses'?: …} over the last WEEKS,
    for Reliability's "when to expect delays". A holiday on another day is left out: it runs like a Sunday. None where
    nothing is counted yet. Kept like usual()."""
    memo_key = (connection.settings_dict['NAME'], today, 'week')
    hit = _memo.get(memo_key)
    if hit and time.time() < hit[0]:
        return hit[1]
    days = [d for d in _past(today) if day_kind(d) == {5: 'saturday', 6: 'sunday'}.get(d.weekday(), 'workday')]
    found = cache.get_many([_key(d) for d in days])
    out: dict = {}
    for mode in MODES:
        cells = [[[0, 0, 0] for _ in range(24)] for _ in range(7)]  # on time, vehicles, days
        for day in days:
            for hour, row in found.get(_key(day), {}).get(mode, {}).items():
                cell = cells[day.weekday()][hour]
                cell[0] += sum(row[:ON_TIME_BINS])
                cell[1] += sum(row)
                cell[2] += 1
        shares = [[round(on_time / all_, 3) if seen >= CELL_DAYS and all_ >= CELL_VEHICLES else None
                   for on_time, all_, seen in row] for row in cells]
        if any(share is not None for row in shares for share in row):
            out[mode] = shares
    value = out or None
    _memo[memo_key] = (time.time() + (3600 if len(found) == len(days) else 60), value)
    return value


def usual(today: date, hour: int) -> Optional[dict]:
    """{'kind', 'hour', 'trains'?: {'shares', 'days'}, 'buses'?: …}: how the vehicles of this kind of day at this hour
    are usually spread over the delay bins, over the last WEEKS. None where fewer than MIN_DAYS days say so. Kept for
    the hour once every day is reckoned."""
    kind = day_kind(today)
    memo_key = (connection.settings_dict['NAME'], today, hour)
    hit = _memo.get(memo_key)
    if hit and time.time() < hit[0]:
        return hit[1]
    days = [d for d in _past(today) if day_kind(d) == kind]
    found = cache.get_many([_key(d) for d in days])
    out: dict = {'kind': kind, 'hour': hour}
    for mode in MODES:
        total = [0] * BINS
        counted = 0
        for counts in found.values():
            row = counts[mode].get(hour)
            if row and sum(row) >= MIN_VEHICLES:
                total = [a + b for a, b in zip(total, row)]
                counted += 1
        if counted >= MIN_DAYS:
            vehicles = sum(total)
            out[mode] = {'shares': [round(n / vehicles, 4) for n in total], 'days': counted}
    value = out if any(mode in out for mode in MODES) else None
    if len(_memo) > 100:
        _memo.clear()
    _memo[memo_key] = (time.time() + (3600 if len(found) == len(days) else 60), value)
    return value
