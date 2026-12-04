"""LPP's BRT test line (Ljubljana, Murgle – Savske stolpnice, from 2 December 2026): the Saturdays the feed lacks.

LPP's own feed carries the line on working days, with live positions, so those stay OTP's. Its timetable PDFs also list
Saturday runs, which the feed does not have (OTP returns none, 2026-12-04): only those are read here, as a correction
of the LPP feed (supplement.py, replaces.txt, mode `replace`: should the feed gain Saturdays too, no run shows twice).

One PDF per stop and direction, linked from the stop's page of LPP's timetable search (a `tmp/` file: the pages are
opened first):

    Odhodi s postajališča: 603061 Murgle v smeri: BRT-Žale
    Čas vožnje v minutah   Delavnik            Sobota      Nedelja, prazniki
         Murgle       ura  minute              minute      minute
     3   Ziherlova    02
     …                09   52                  52
    29   Savske stolpnice
    Vozni red velja od 02.12.2026

The hour column serves all three days. A run is chained stop by stop from the PDFs' times; a time no run leads up to
starts a run there (the 09:20 from Ajdovščina). Savske stolpnice has no PDF as the end of the first direction: the
travel-time column of the stop before it says how long the last hop takes. Stops, their ids and the drawing are the
feed's own, matched by LPP's stop codes (OTP's `code`), so there is no pole matching and no road routing.
"""
import re
from datetime import date

import pdfplumber

from ..upstream import otp
from . import City, build

CLOCK = re.compile(r'^\d\d$')
HEAD = re.compile(r'Odhodi s postajališča: (\d{6})')
VALID = re.compile(r'Vozni red velja od (\d\d)\.(\d\d)\.(\d{4})')
STOP_PAGE = re.compile(r'stop=(\d{6})-([12])&')
LETTER = {'1': 'Z', '2': 'B'}   # LPP's direction 1 (towards Žale) and 2 (towards Barje) in its file names
COLUMNS = (('Delavnik', 'D'), ('Sobota', 'SO'), ('Nedelja,', 'NP'))
LONGEST_HOP = 10                # min between a run's calls at two stops in a row (the printed ones are 1-5)
# LPP's code for the far side of a terminus the feed has once.
SAME_STOP = {'603062': '603061'}
# The end of a direction that has no PDF of its own.
ENDS = {'1': '202031'}
STOPS_Q = '{ route(id: "%s") { longName patterns { stops { gtfsId name code lat lon } } } }'


def parse(path) -> dict:
    """{'code', 'from' (valid from), 'rest' (minutes from this stop to the end), 'times': {'D'|'SO'|'NP': [minutes of
    the day]}} from one stop's PDF."""
    with pdfplumber.open(path) as pdf:
        page = pdf.pages[0]
        text = page.extract_text() or ''
        words = page.extract_words()
    head, valid = HEAD.search(text), VALID.search(text)
    if not head or not valid:
        raise ValueError('no stop code or "Vozni red velja od" line')
    top = {name: w for name, _ in COLUMNS for w in words if w['text'] == name}
    foot = next((w['top'] for w in words if w['text'].startswith('Opombe')), None)
    if len(top) != len(COLUMNS) or foot is None:
        raise ValueError('the day columns or "Opombe" are not where they were')
    below = [w for w in words if top['Delavnik']['top'] + 5 < w['top'] < foot - 5]
    hour_x = top['Delavnik']['x0']
    hours = [w for w in below if abs(w['x0'] - hour_x) <= 6 and CLOCK.match(w['text'])]
    times: dict[str, list[int]] = {key: [] for _, key in COLUMNS}
    for w in below:
        if w['x0'] <= hour_x + 12 or w['text'] == 'minute':
            continue
        hour = next((h for h in hours if abs(h['top'] - w['top']) <= 3), None)
        if hour is None or not CLOCK.match(w['text']) or int(w['text']) > 59:
            raise ValueError(f'"{w["text"]}" in the timetable is no minute of an hour row')
        key = [k for name, k in COLUMNS if top[name]['x0'] <= w['x0'] + 5][-1]
        times[key].append(int(hour['text']) % 24 * 60 + int(w['text']))
    travel = [int(w['text']) for w in below if w['x0'] < 50 and w['text'].isdigit()]
    return {'code': head[1], 'from': date(int(valid[3]), int(valid[2]), int(valid[1])), 'rest': max(travel, default=0),
            'times': {k: sorted(v) for k, v in times.items()}}


def chain(columns: list[list[int]]) -> list[list]:
    """Runs from each stop's times, in stop order: [minute or None per stop]. A time carries on the run that called
    latest at an earlier stop, at most LONGEST_HOP before; else a run starts there. Every run must go on to the last
    stop without a gap (ValueError): a time read wrong must not become a run that skips a stop."""
    runs: list[list] = []
    for i, times in enumerate(columns):
        for t in times:
            open_ = [r for r in runs if r[i - 1] is not None and r[i] is None and 0 <= t - r[i - 1] <= LONGEST_HOP] if i else []
            if open_:
                max(open_, key=lambda r: r[i - 1])[i] = t
            else:
                runs.append([t if n == i else None for n in range(len(columns))])
    broken = [r for r in runs if r[-1] is None or None in r[next(n for n, v in enumerate(r) if v is not None):]]
    if broken:
        first = next(v for v in broken[0] if v is not None)
        raise ValueError(f'the run at {_clock(first)} does not go on to the last stop')
    return sorted(runs, key=lambda r: next(v for v in r if v is not None))


def _clock(minute: int) -> str:
    return f'{minute // 60:02d}:{minute % 60:02d}'


def tables(city: City, docs: dict[str, dict], service: str = 'SO') -> list[dict]:
    """One table per direction as build.compose takes them, 'stops' still LPP's codes. docs: file name -> parse()."""
    pages = [STOP_PAGE.search(u).groups() for u in city.pages]
    out = []
    for n, side in enumerate(('1', '2')):
        codes = [code for code, d in pages if d == side]
        read = []
        for code in codes:
            name = f'BRT_{LETTER[side]}_{code}.pdf'
            doc = docs[name]
            if doc['code'] != code:
                raise ValueError(f'{name} is the table of stop {doc["code"]}')
            read.append(doc)
        columns = [d['times'][service] for d in read]
        if side in ENDS:
            codes = codes + [ENDS[side]]
            columns.append([t + read[-1]['rest'] for t in columns[-1]])
        runs = chain(columns)
        out.append({'line': city.replaces[0][0], 'direction': n, 'service': service, 'title': '',
                    'stops': [SAME_STOP.get(c, c) for c in codes],
                    'runs': [['' if v is None else _clock(v) for v in r] for r in runs]})
    return out


def feed_stops(city: City) -> dict[str, dict]:
    """LPP stop code -> the feed's stop on this line: {'id', 'name', 'lat', 'lon'}."""
    route = otp().query(STOPS_Q % f'{city.feed}:{city.replaces[0][0]}').get('route') or {}
    return {s['code']: {'id': s['gtfsId'], 'name': s['name'], 'lat': s['lat'], 'lon': s['lon']}
            for p in route.get('patterns') or [] for s in p.get('stops') or [] if s.get('code')}


def make(city: City, page: str, files: list[dict], stops: dict[str, dict], legs: dict, today: date) -> tuple[dict, dict]:
    """The folder's files and status from the pages' text, the PDFs ({'name', 'url', 'data'}), the feed's stops by code
    and its drawing of every two stops in a row (build.feed_legs); BuildError with every problem."""
    problems = [] if city.days in build.plain(page) else [f'the page no longer says "{city.days}": the line may have changed']
    docs = {}
    for f in files:
        try:
            with build.temp_file(f['data']) as path:
                doc = docs[f['name']] = parse(path)
        except ValueError as e:
            problems.append(f'{f["name"]}: {e}')
            continue
        if doc['from'] != city.start:
            problems.append(f'{f["name"]} is valid from {doc["from"]}, not {city.start}: a new timetable, check its days and end')
        if doc['times']['NP']:
            problems.append(f'{f["name"]} now lists Sunday or holiday runs')
    if problems:
        raise build.BuildError('\n'.join(problems))
    try:
        found = tables(city, docs)
    except (ValueError, KeyError) as e:
        raise build.BuildError(f'{city.name}: {e}') from e
    missing = sorted({c for t in found for c in t['stops'] if c not in stops})
    if missing:
        raise build.BuildError(f'the feed has no stop with the code {", ".join(missing)} on this line')
    poles = {s['id']: s for s in stops.values()}
    found = [{**t, 'ids': [stops[c]['id'] for c in t['stops']], 'stops': [stops[c]['name'] for c in t['stops']]} for t in found]

    def shape(points: list[dict]) -> list:
        coords: list = []
        for a, b in zip(points, points[1:]):
            leg = legs.get((a['id'], b['id']))
            if not leg:
                raise build.BuildError(f'the feed draws no way from {a["name"]} to {b["name"]}')
            coords += leg if not coords else leg[1:]
        return coords

    rows, problems = build.compose(city, found, lambda t: t['ids'], shape, poles)
    out = {name: build.to_text(r) for name, r in rows.items()}
    out['replaces.txt'] = build.to_text([{'route_id': line, 'mode': mode} for line, mode in city.replaces])
    problems += build.check(city, out, found, today)
    if problems:
        raise build.BuildError('\n'.join(problems))
    return build.stamp(city, out, found, files, [])


def run(city: City, today: date) -> tuple[dict[str, str], dict]:
    """Fetch and build; what manage.py city_timetables calls for this city."""
    page, files = build.fetch(city)
    return make(city, page, files, feed_stops(city), build.feed_legs(city), today)

