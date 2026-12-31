"""Stops with no trip in the next days leave the map and search (spec 2026-10-23 E7).

A marker none of whose member stops has a departure or arrival in the next SERVICE_DAYS days is left out of
/stops and place search, and so of the prerendered station pages and the sitemap (scripts/prerender.mjs reads
/stops). A stop counts as served when OTP's board lists a trip there (asked in batches of BATCH stops), a trip of
a feed read here serves it (supplement.py), an SŽ replacement bus of today's or tomorrow's plan stops there, or the
collector saw a vehicle of one of its lines live in the last SERVICE_DAYS days (TripDelay). The check takes ~25 s
of OTP time for the whole country, so it runs in the cache warmer every few hours; service coming back brings a
stop back with the next one.

Its board still answers (saved stops and links keep working) and `/stops?stopId=` still finds it. Until the first
check, and for stops the check has not seen yet, nothing is hidden; railway stations in Slovenia and `keep` rows in
stop_overrides.csv never are. Abroad, railway stations are hidden too, and the look ahead is abroad.AHEAD_DAYS.
"""
import json
import time
from datetime import date, timedelta
from typing import Optional

from . import abroad, onward, sources, stopfix, supplement, trips
from .upstream import Cached, UpstreamError, otp

SERVICE_DAYS = 7
BATCH = 200  # stops per OTP query (200 boards of one departure: ~0.4 s)


def members(marker: dict) -> list[str]:
    return marker.get('memberIds') or [marker['id']]


def departures(ids: list[str], most: int, batch: int = BATCH) -> dict[str, int]:
    """Stop id -> departures and arrivals in the next SERVICE_DAYS days, at most `most` (0 for a stop OTP lacks)."""
    out, now = {}, int(time.time())
    for i in range(0, len(ids), batch):
        part = ids[i:i + batch]
        q = '{ ' + ' '.join(
            f's{k}: stop(id: {json.dumps(sid)}) {{ stoptimesWithoutPatterns(startTime: {now}, timeRange: {SERVICE_DAYS * 86400}, '
            f'numberOfDepartures: {most}, omitNonPickups: false) {{ serviceDay }} }}' for k, sid in enumerate(part)) + ' }'
        data = otp().query(q, timeout=(5, 120))
        for k, sid in enumerate(part):
            stop = data.get(f's{k}')
            out[sid] = len(stop.get('stoptimesWithoutPatterns') or []) if stop else 0
    return out


def live_routes() -> set[str]:
    """Routes the collector saw a vehicle of in the last SERVICE_DAYS days."""
    from prestop_statistics.models import TripDelay
    since = trips.service_day() - timedelta(days=SERVICE_DAYS)
    return set(TripDelay.objects.filter(service_date__gte=since).values_list('route_id', flat=True).distinct())


def served_abroad(beyond: dict, today) -> set[str]:
    """The stations abroad a service that calls in Slovenia stops at within abroad.AHEAD_DAYS (a seasonal train, a
    diversion next month). `beyond`: abroad.reached's stop id -> route ids."""
    routes = sorted({r for ids in beyond.values() for r in ids if r})
    if not routes:
        return set()
    q = f'{{ routes(ids: {json.dumps(routes)}) {{ patterns {{ stops {{ gtfsId name }} trips {{ activeDates }} }} }} }}'
    answered = otp().query(q, timeout=(5, 120))['routes'] or []
    # None for a line it lacks: a feed read here always, any other only when its ids changed under us (no answer).
    unknown = [i for i, route in zip(routes, answered) if route is None and not supplement.has_line(i)]
    if unknown:
        raise UpstreamError(f'OTP lacks {len(unknown)} lines abroad, e.g. {unknown[0]}')
    patterns = [p for route in answered if route for p in route.get('patterns') or []]
    # Nothing at all about lines we know stop there is no answer: the last good check stays (Cached).
    if not any('trips' in p for p in patterns):
        raise UpstreamError('OTP gave no patterns for the lines abroad')
    abroad.check_dates(patterns)
    out: set = set()
    for pattern in patterns:
        stops = pattern.get('stops') or []
        if abroad.touches_slovenia(stops, lambda x: x.get('name'), lambda x: x.get('gtfsId')) and abroad.runs_ahead(pattern, today):
            out |= {x['gtfsId'] for x in stops if x['gtfsId'] in beyond}
    return out


def served_stops(snap: dict) -> tuple[set, dict]:
    """(stop ids with a trip in the next SERVICE_DAYS days, stop id -> why one has none)."""
    today = trips.service_day()
    by_stop = sources.patterns.get().value['by_stop']
    ids = [s['id'] for s in snap['all']]
    served = supplement.running_stops(today + timedelta(days=i) for i in range(SERVICE_DAYS))
    # A station abroad counts only by a service that calls in Slovenia (served_abroad), the ones that draw its line:
    # not by a purely foreign train at its board, nor by a line of ours seen on its way somewhere else.
    beyond = snap.get('abroad') or {}
    counts = departures([i for i in ids if i in by_stop and not supplement.owns(i) and i not in beyond], 1)
    served |= {i for i, n in counts.items() if n}
    served |= served_abroad(beyond, today)
    served |= onward.served(today, abroad.AHEAD_DAYS) & set(beyond)  # the feed has no train at these (onward.py)
    # The feeds read here (the Trieste bus) look as far ahead over the border.
    served |= supplement.running_stops(today + timedelta(days=i) for i in range(abroad.AHEAD_DAYS + 1)) & set(beyond)
    seen = live_routes()
    served |= {i for i in ids if i not in beyond and (snap['routes'].get(i) or set()) & seen}
    # SŽ's replacement buses (closures.py, sztimetables.py) are not in OTP: today's and tomorrow's plans, kept warm.
    from . import scheduled
    for day in (today, today + timedelta(days=1)):
        plan = scheduled.day_plan(day) or {}
        served |= {s.get('gtfsId') for bus in plan.get('synthetic') or [] if not bus.get('connecting') for s in bus.get('stops') or []}
    why = {i: 'no OTP pattern' if i not in by_stop and not supplement.owns(i) else f'no trip in {SERVICE_DAYS} days'
           for i in ids if i not in served}
    return served, why


def _load() -> dict:
    try:
        served_ids, why = served_stops(sources.stops.get().value)
    finally:
        from django.db import connection
        connection.close()  # the warmer's thread for it (see `warm`)
    return {'served': served_ids, 'unserved': set(why)}


served = Cached(_load, ttl=6 * 3600, max_stale=48 * 3600, revalidate=6 * 3600)


def warm():
    """From the cache warmer: starts the check in a thread of its own when it is due, so the warmer's other caches
    are not held up for its ~25 s."""
    snap = served.peek()
    if snap is None or snap.age >= served.ttl * 0.8 or snap.error:
        served._refresh_in_background()
_memo: dict = {'of': None, 'ids': frozenset()}


def empty_markers(markers: list[dict], unserved: set, keep: set) -> set[str]:
    """Ids of the markers all of whose member stops were checked and have no trip, none of them kept. A railway
    station in Slovenia stays: SŽ's replacement buses can stop there with no trip in OTP (sztimetables.py,
    closures.py). One abroad with nothing for abroad.AHEAD_DAYS goes, as a bus stop does, and so does a pier or a cable
    station once its season's timetable has ended."""
    return {m['id'] for m in markers if ('rail' not in m['modes'] or m.get('country') or m.get('vehicle')) and all(i in unserved for i in members(m)) and not keep & set(members(m))}


def hidden() -> frozenset:
    """Marker ids /stops and search leave out (empty when the check or the stop index is not loaded yet)."""
    index, check = sources.stops.peek(), served.peek()
    if not index or not check:
        return frozenset()
    of = (index.value, check.value)
    if _memo['of'] is None or _memo['of'][0] is not of[0] or _memo['of'][1] is not of[1]:
        keep = stopfix.tables()[0]['keep']
        _memo.update(of=of, ids=frozenset(empty_markers(index.value['list'], check.value['unserved'], keep)))
    return _memo['ids']


def _noted(listed: list[dict]) -> list[dict]:
    """A pier or cable station out of season says so (`outOfSeason`, other_lines.py)."""
    if not any(m.get('vehicle') for m in listed):
        return listed
    from . import other_lines
    idle = other_lines.idle(date.today())[1]
    return [{**m, 'outOfSeason': idle[m['id']]} if m.get('vehicle') and m['id'] in idle else m for m in listed]


def searchable() -> list[dict]:
    """What search looks through: the map's markers, and the piers and cable stations that are off the map because
    their season is over, which say so (whether or not the check for empty stops has run yet)."""
    gone, shown = hidden(), markers()
    if gone:
        shown = shown + [m for m in sources.stops.get().value['list'] if m['id'] in gone and m.get('vehicle')]
    return _noted(shown)


def markers(held: Optional[str] = None) -> list[dict]:
    """The map's stop markers without the empty ones; with `held`, only the marker holding that stop, empty or not."""
    listed = sources.stops.get().value['list']
    if held:
        return _noted([m for m in listed if held in members(m)])
    gone = hidden()
    return [m for m in listed if m['id'] not in gone] if gone else listed
