"""Places abroad, and a trip's real ends.

A service that calls in Slovenia is shown whole (KG2): its stops abroad are stops (`reached`), its trips and lines
run to their real ends. Statistics, reliability and delay recording stay Slovenia-only (is_abroad_stop). Where the
feed splits a train at the border, its other legs are text beside the trip and its real end is destination text: the
RG train to Villach is "→ Beljak / Villach". Where the real end comes from, most trustworthy first:
- the trip's own stops abroad (the IJPP feed marks them with their country: "Gorizia Corso Italia 85/89 (I)");
- for SŽ's replacement buses, the station abroad in SŽ's timetable column (sztimetables.Stations.resolve);
- for trains, the feed's other legs of the same train number: the national feed splits an international train at
  the border stations ("EC 115" is three trips, München - Jesenice, Jesenice - Dobova, Dobova - Zagreb), joined
  here by their shared station and times (whole_run, learn); the timetable cache is the sync, no call of its own;
- for trains the feed doesn't take that far, `data/international_trains.csv`, the fallback.
"""
import csv
import logging
import os
import re
import time
from datetime import date, datetime, timedelta
from functools import lru_cache
from typing import Callable, Iterator, Optional, Sequence, TypeVar
from zoneinfo import ZoneInfo

from . import geometry, mapping
from .mapping import fold, iso, route_name as _route_name
from .sz import station_key, train_parts
from .upstream import UpstreamError

T = TypeVar('T')
TRAINS_CSV = os.path.join(os.path.dirname(__file__), 'data', 'international_trains.csv')
# The IJPP feed's stops abroad end in their country: "Tarvisio autostazione (I)", "Bleiburg Bahnhof (A)".
_MARK = re.compile(r'\((I|A|HR|H|D|CH|SRB|BIH)\)\s*$')
_MARK_COUNTRY = {'I': 'IT', 'A': 'AT', 'HR': 'HR', 'H': 'HU', 'D': 'DE', 'CH': 'CH', 'SRB': 'RS', 'BIH': 'BA'}
_UIC_COUNTRY = {'51': 'PL', '54': 'CZ', '55': 'HU', '78': 'HR', '80': 'DE', '81': 'AT', '83': 'IT', '85': 'CH'}  # see _INTL
# A place abroad as riders read it: Slovenian name / local name, the way SŽ and the stations sign it.
PLACES = {
    'beljak': 'Beljak / Villach', 'villach': 'Beljak / Villach',
    'opcine': 'Opčine', 'villa opicina': 'Opčine',
    'trst': 'Trst / Trieste', 'trieste': 'Trst / Trieste',
    'gorizia': 'Gorica / Gorizia', 'gorica': 'Gorica / Gorizia',
    'tarvisio': 'Trbiž / Tarvisio', 'trbiz': 'Trbiž / Tarvisio',
    'cividale': 'Čedad / Cividale', 'cedad': 'Čedad / Cividale',
    'lavamund': 'Labot / Lavamünd', 'labot': 'Labot / Lavamünd',
    'bleiburg': 'Pliberk / Bleiburg', 'pliberk': 'Pliberk / Bleiburg',
    'spielfeld': 'Špilje / Spielfeld', 'spilje': 'Špilje / Spielfeld',
    'graz': 'Gradec / Graz', 'gradec': 'Gradec / Graz',
    'wien': 'Dunaj / Wien', 'dunaj': 'Dunaj / Wien',
    'munchen': 'München', 'monakovo': 'München', 'salzburg': 'Salzburg', 'zurich': 'Zürich',
    'stuttgart': 'Stuttgart',
    'zagreb': 'Zagreb', 'rijeka': 'Reka / Rijeka', 'reka': 'Reka / Rijeka', 'pula': 'Pulj / Pula', 'pulj': 'Pulj / Pula',
    'split': 'Split', 'buzet': 'Buzet', 'cakovec': 'Čakovec', 'durmanec': 'Đurmanec',
    'budapest': 'Budimpešta / Budapest', 'budimpesta': 'Budimpešta / Budapest',
    'venezia mestre': 'Benetke / Venezia Mestre', 'benetke mestre': 'Benetke / Venezia Mestre',
    'warszawa': 'Varšava / Warszawa', 'varsava': 'Varšava / Warszawa',
}
# The country of each place above, for a row that names one without its stop (a replacement bus, the table of trains).
_PLACE_COUNTRY = {PLACES[key]: country for country, keys in {
    'AT': 'villach lavamund bleiburg spielfeld graz wien salzburg', 'IT': 'opcine trst gorizia tarvisio cividale',
    'HR': 'zagreb rijeka pula split buzet cakovec durmanec', 'HU': 'budapest', 'DE': 'munchen stuttgart', 'CH': 'zurich',
    'PL': 'warszawa',
}.items() for key in keys.split()}
_PLACE_COUNTRY['Benetke / Venezia Mestre'] = 'IT'


def _words(name: str) -> list[str]:
    return re.findall(r'[a-z0-9]+', fold(_MARK.sub('', name or '')))


# The feed's international stations (since late Oct 2026): "IJPP:INTL-5500028" (Szombathely), their UIC country code
# first: 55 Hungary, 78 Croatia, 81 Austria, 83 Italy. 79 is Slovenia's own (Lendava); "Hodos Drzavna meja" (79) is
# only the border point, no station anyone gets on at.
_INTL = re.compile(r':INTL-(\d{2})')
HOME_UIC = '79'
_BORDER = re.compile(r'dr[zž]avna meja', re.IGNORECASE)
# 'Stuttgart Hauptbahnhof' is the town of Stuttgart as a train's end.
_MAIN_STATION = re.compile(r'\s+(?:hauptbahnhof|hbf|glavni kolodvor)$', re.IGNORECASE)
AHEAD_DAYS = 60  # a station abroad with no train or bus this far ahead is not shown (KG3); its line is drawn that far too
MAX_GAP = 3600  # s: the longest stand at a border station between two legs of one train; longer, they aren't joined


def is_abroad_stop(name: Optional[str], stop_id: Optional[str] = None) -> bool:
    """A feed stop abroad: by the country the feed puts after its name, or an international station of another
    country (or the border point) by its id."""
    if _MARK.search(name or ''):
        return True
    found = _INTL.search(stop_id or '')
    return bool(found) and (found.group(1) != HOME_UIC or bool(_BORDER.search(name or '')))


def country_of(name: Optional[str], stop_id: Optional[str] = None) -> Optional[str]:
    """The country code (ISO) of a stop abroad, from the feed's own mark or id; None when they don't say."""
    mark, found = _MARK.search(name or ''), _INTL.search(stop_id or '')
    return _MARK_COUNTRY[mark.group(1)] if mark else _UIC_COUNTRY.get(found.group(1)) if found else None


def place(name: Optional[str]) -> str:
    """The place a stop or station abroad lies in, as riders read it ('Gorizia Corso Italia 85/89 (I)' ->
    'Gorica / Gorizia', 'BELJAK' -> 'Beljak / Villach'); an unknown one keeps its own name."""
    words = _words(name or '')
    for n in (2, 1):
        for i in range(len(words) - n + 1):
            found = PLACES.get(' '.join(words[i:i + n]))
            if found:
                return found
    return _MAIN_STATION.sub('', _MARK.sub('', name or '').strip()).strip()


_station_countries: dict[str, str] = {}  # a rail station abroad, as riders read it -> its country (learn)


def country_of_place(text: Optional[str], rail: bool = False) -> Optional[str]:
    """The country of a place abroad as a row names it ('Dunaj / Wien' -> 'AT'); None for one in Slovenia or unknown.
    `rail`: also a station abroad that trains call at, by the name it goes under ('Szombathely')."""
    return _PLACE_COUNTRY.get(text) or (_station_countries.get(text) if rail else None) or country_of(text)


def reached(stops: Sequence[dict], runs: Sequence[dict]) -> dict[str, set[str]]:
    """The stops abroad KamGre shows, those a service that also calls in Slovenia reaches (KG2): stop id -> the lines
    of such services there, the only ones its board lists. `stops`: the feed's stops; `runs`: its patterns
    ({'routeId', 'stops': [stop ids]}). Never the border point, which is no station anyone gets on at."""
    foreign = {s['gtfsId']: s.get('name') for s in stops if is_abroad_stop(s.get('name'), s.get('gtfsId'))}
    out: dict[str, set[str]] = {}
    for run in runs:
        ids = run.get('stops') or []
        if all(i in foreign for i in ids):
            continue
        for i in ids:
            if i in foreign and not _BORDER.search(foreign[i] or ''):
                out.setdefault(i, set()).add(run.get('routeId'))
    return out


def runs_ahead(pattern: dict, today: date, days: int = AHEAD_DAYS) -> bool:
    """A pattern ({'trips': [{'activeDates': ['YYYYMMDD']}]}) with a trip today or on one of the `days` after."""
    first, last = f'{today:%Y%m%d}', f'{today + timedelta(days=days):%Y%m%d}'
    return any(first <= d <= last for trip in pattern.get('trips') or [] for d in trip.get('activeDates') or [])


def check_dates(patterns: Sequence[dict]) -> None:
    """Raises when patterns were asked for their trips' dates and no trip has any: that is the timetable server not
    saying, never "no train", so the caller keeps its last good answer."""
    asked = [p['trips'] for p in patterns if 'trips' in p]
    if asked and not any(trip.get('activeDates') for trips in asked for trip in trips or []):
        raise UpstreamError('OTP gave no active dates')


def touches_slovenia(items: Sequence[T], name_of: Callable[[T], Optional[str]],
                     id_of: Optional[Callable[[T], Optional[str]]] = None) -> bool:
    """A trip or pattern with a stop in Slovenia: KamGre shows it whole, to its real ends."""
    a, b, _, _ = trim(items, name_of, id_of)
    return a < b


def end_text(name: Optional[str], stop_id: Optional[str] = None) -> Optional[str]:
    """A run's end abroad as riders read the place ('Dunaj / Wien'); None for one in Slovenia."""
    return place(name) if is_abroad_stop(name, stop_id) else None


def trim(items: Sequence[T], name_of: Callable[[T], Optional[str]],
         id_of: Optional[Callable[[T], Optional[str]]] = None) -> tuple[int, int, Optional[str], Optional[str]]:
    """The stretch of `items` (a trip's stops, in order) in Slovenia, as (start, end) slice bounds, with the place
    abroad the trip comes from and goes to (None where it starts or ends in Slovenia). No stop in Slovenia: (0, 0)."""
    inside = [i for i, s in enumerate(items) if not is_abroad_stop(name_of(s), id_of(s) if id_of else None)]
    if not inside:
        return 0, 0, None, None
    a, b = inside[0], inside[-1] + 1
    return a, b, place(name_of(items[0])) if a > 0 else None, place(name_of(items[-1])) if b < len(items) else None


@lru_cache(maxsize=1)
def _trains() -> dict[str, tuple[str, str]]:
    out = {}
    try:
        with open(TRAINS_CSV, encoding='utf-8') as f:
            for row in csv.DictReader(r for r in f if not r.startswith('#')):
                out[re.sub(r'\s+', ' ', row['train'].strip().upper())] = (row['from'].strip(), row['to'].strip())
    except OSError:
        pass
    return out


def train_ends(route_name: Optional[str], first: Optional[str] = None, last: Optional[str] = None) -> tuple[Optional[str], Optional[str]]:
    """An international train's places abroad: (where it comes from, where it goes), each None in Slovenia.
    'EC 115' -> ('München', 'Zagreb'). `first`/`last`: the trip's own end stations in the feed; a start or end
    the table puts in Slovenia, or at a station the feed has, is no place abroad."""
    feed = _feed_ends.get(_number(route_name), (None, None))
    found = _trains().get(re.sub(r'\s+', ' ', (route_name or '').strip().upper()))
    if not found:
        return feed
    ends = []
    for real, own in zip(found, (first, last)):
        label = place(real) if real else ''
        ends.append(label if label and label in PLACES.values() and fold(real) not in fold(own or '') else None)
    return feed[0] or ends[0], feed[1] or ends[1]


# ---------------------------------------------------------------- the whole run, from the feed's legs

LOCAL = ZoneInfo('Europe/Ljubljana')
_feed_ends: dict[str, tuple[Optional[str], Optional[str]]] = {}  # train number -> its places abroad (learn)
_carriers: dict[str, str] = {}  # through coaches' number -> the number of the train that carries them in Slovenia (learn)


_home: dict[str, tuple[str, str, str]] = {}  # a foreign leg's trip id -> SŽ's (trip id, route id, name) of the same train (learn)


def learned() -> frozenset:
    """What learn knows of the trains' places abroad, as a key: what was built from train_ends is built again when it
    changes."""
    return frozenset(dict(_feed_ends).items())


def _number(route_name: Optional[str]) -> Optional[str]:
    """A train's number, whatever the category each leg's operator gives it ('RG 678' and 'IR 678' are one train)."""
    category, number = train_parts(route_name or '')
    return None if category == 'BUS' else number


def _inside(run: dict) -> int:
    return sum(not is_abroad_stop(s.get('name'), s.get('gtfsId')) for s in run['stops'])


def only_touches_slovenia(run: dict) -> bool:
    """A leg abroad with one station here, the border station it leaves from or arrives at."""
    return _inside(run) == 1


def main_run(runs: Sequence[dict]) -> Optional[dict]:
    """The leg with most stations in Slovenia, the one a train's page shows; on a tie the first found, SŽ's own
    (their ids have no INTL). None: no leg in Slovenia."""
    best = max(runs, key=lambda t: (_inside(t), 'INTL' not in t['id']), default=None)
    return best if best and _inside(best) else None


# ---------------------------------------------------------------- one run listed twice
#
# The gateway carries a cross-border train twice: SŽ's own trip (its stops in Slovenia, its times) and the run in a
# foreign operator's feed (id INTL-), with other times and some stations left out ('RG 318' 06:42 and 06:50 at
# Ljubljana, 27 Dec 2026). SŽ's is the train in Slovenia: the copy keeps only what SŽ's trips do not reach.

SZ_AGENCY = 'IJPP:1161'
# The rail companies of a run across a border, as riders know them (a number change names the new one's).
OPERATORS = {SZ_AGENCY: 'SŽ', 'IJPP:INTL-OBB': 'ÖBB', 'IJPP:INTL-OEBB': 'ÖBB', 'IJPP:INTL-HZPP': 'HŽ', 'IJPP:INTL-MAV': 'MÁV', 'IJPP:INTL-DB': 'DB', 'IJPP:INTL-TRENITALIA': 'Trenitalia'}
COPY_TIME = 30 * 60  # s: the furthest the copy's time at a station is from SŽ's (the foreign feeds are up to 15 min off)
COPY_STATIONS = 2    # stations at SŽ's times that make a run a copy; a run that only goes on shares the border station
EARLY = 3 * 3600     # SŽ files a train's minutes after midnight under the next day (see _running_through)
_TIMES = ('arrivals', 'departures', 'delays', 'scheduledArrivals', 'scheduledDepartures')
# (copy's trip id, its service day) -> what SŽ says of that run (_learn_copy). Only a run that was cut has an entry:
# anything unknown is left as the gateway lists it, a second row being better than a missing train.
_copies: dict[tuple[str, int], dict] = {}
COPIES_KEPT = 4000  # entries, the oldest days go first: some 15 copies run a day


def _is_copy(trip: dict) -> bool:
    return 'INTL' in trip['id']


def _station(stop: Optional[dict]) -> str:
    return station_key((stop or {}).get('name') or '')


def _rail_number(trip: dict) -> Optional[str]:
    return _number(_route_name(trip['route'])) if trip['route'].get('mode') == 'RAIL' else None


def _shift_of(copy: dict, own: dict) -> Optional[int]:
    """How far SŽ's trip `own` is moved to be the run `copy` lists; None: it is another run. Moved by a day only when
    it is filed around midnight."""
    times = {_station(s): at for s, at in zip(own['stops'], own['scheduledDepartures'])}
    midnight = own['scheduledDepartures'][0] - own['serviceDay']
    for shift in (0, -86400, 86400) if midnight < EARLY or midnight >= 86400 else (0,):
        if sum(_station(s) in times and abs(at - times[_station(s)] - shift) <= COPY_TIME
               for s, at in zip(copy['stops'], copy['scheduledDepartures'])) >= COPY_STATIONS:
            return shift
    return None


def _calls(trip: dict, i: int, shift: int = 0) -> tuple:
    """One stop of a timetable trip: (stop, *its _TIMES), moved by `shift` s."""
    return (trip['stops'][i], *(trip[k][i] if k == 'delays' else trip[k][i] + shift for k in _TIMES))


def _piece(copy: dict, calls: list[tuple]) -> Optional[dict]:
    """The part of `copy` that SŽ's trips do not reach, from or to the border station; None when its times would not
    run forwards."""
    scheduled = [t for c in calls for t in (c[4], c[5])]
    if any(b < a for a, b in zip(scheduled, scheduled[1:])):
        return None
    return {**copy, 'cut': True, 'stops': [c[0] for c in calls], **{k: [c[j + 1] for c in calls] for j, k in enumerate(_TIMES)}}


def _cut(copy: dict, owns: list[tuple[int, dict]]) -> Optional[list[dict]]:
    """`copy` without what SŽ's trips `owns` ((shift, trip) of its run) reach: nothing, the part before, the part
    after, or both, each joined to SŽ's own end station at SŽ's times. None: the times do not fit, keep it whole."""
    covered = {_station(s) for _, own in owns for s in own['stops']}
    at = [i for i, s in enumerate(copy['stops']) if _station(s) in covered]
    first = min(owns, key=lambda o: o[1]['scheduledDepartures'][0] + o[0])
    last = max(owns, key=lambda o: o[1]['scheduledArrivals'][-1] + o[0])
    parts = []
    if at[0] > 0:
        parts.append([*(_calls(copy, i) for i in range(at[0])), _calls(first[1], 0, first[0])])
    if at[-1] < len(copy['stops']) - 1:
        parts.append([_calls(last[1], len(last[1]['stops']) - 1, last[0]), *(_calls(copy, i) for i in range(at[-1] + 1, len(copy['stops'])))])
    pieces = [_piece(copy, calls) for calls in parts]
    if any(p is None for p in pieces):
        return None
    if at[0] > 0:  # the part coming in goes on with SŽ's train, not just to the border
        pieces[0]['to'] = last[1]['stops'][-1].get('name')
    return pieces


def _learn_copy(copy: dict, owns: list[tuple[int, dict]]) -> None:
    """Keeps, for the boards and the planner: 'stations' {station: (arrival, departure) after the copy's service day, by
    SŽ}, 'ends' (SŽ's first and last station), 'sz', 'route', 'first', 'stops' (SŽ's longest trip of the run, its route,
    first departure and stops) and 'cancelled' (SŽ runs none of it)."""
    stations: dict[str, tuple[int, int]] = {}
    names: dict[str, Optional[str]] = {}
    for shift, own in owns:
        for i, stop in enumerate(own['stops']):
            names.setdefault(_station(stop), stop.get('name'))
            stations.setdefault(_station(stop), tuple(own[k][i] + shift - copy['serviceDay'] for k in ('scheduledArrivals', 'scheduledDepartures')))
    order = sorted(stations, key=lambda key: stations[key])
    shift, own = max(owns, key=lambda o: _inside(o[1]))
    _copies[(copy['id'], copy['serviceDay'])] = {
        'stations': stations, 'names': names, 'ends': (order[0], order[-1]), 'sz': own['id'], 'route': own['route'], 'stops': own['stops'], 'shift': shift,
        'first': own['scheduledDepartures'][0] - own['serviceDay'], 'cancelled': all(o.get('canceled') for _, o in owns),
    }
    if len(_copies) > COPIES_KEPT:
        for key in sorted(_copies, key=lambda key: key[1])[:len(_copies) - COPIES_KEPT]:
            del _copies[key]


def own_runs(trips: Sequence[dict]) -> list[dict]:
    """A timetable (scheduled._trips_for, cancelled trips still in it) with each foreign copy of an SŽ run cut to what
    SŽ's trips do not reach (_cut); what was copied is remembered for the boards and the planner (listed_by_sz,
    sz_leg). A cancelled SŽ train does not live on in Slovenia as its copy."""
    owns: dict[str, list[dict]] = {}
    for t in trips:
        if not _is_copy(t) and (t['route'].get('agency') or {}).get('gtfsId') == SZ_AGENCY and (number := _rail_number(t)):
            owns.setdefault(number, []).append(t)
    out = []
    for t in trips:
        if _is_copy(t):
            _copies.pop((t['id'], t.get('serviceDay')), None)  # this reading of the day is what holds now
        number = _rail_number(t) if _is_copy(t) else None
        if number not in owns:
            out.append(t)
            continue
        found = [(shift, own) for own in owns[number] if (shift := _shift_of(t, own)) is not None]
        unshifted = [f for f in found if not f[0]]
        found = unshifted or found
        pieces = _cut(t, found) if found else None
        if pieces is None:
            if found:
                logging.getLogger(__name__).warning('%s %s is listed twice and cannot be cut', _route_name(t['route']), t['id'])
            out.append(t)
            continue
        _learn_copy(t, found)
        out += pieces
    return out


def listed_by_sz(trip_id: Optional[str], service_day: int, stop_name: Optional[str], kind: str) -> bool:
    """A board row of a foreign copy that SŽ's own row stands for: the station is one SŽ's train leaves from (`kind`
    'departure') or arrives at."""
    info = _copies.get((trip_id, service_day))
    if not info:
        return False
    key = station_key(stop_name or '')
    return key in info['stations'] and key != info['ends'][1 if kind == 'departure' else 0]


def sz_time(trip_id: Optional[str], service_day: int, stop_name: Optional[str], kind: str) -> Optional[int]:
    """SŽ's time at a station of a foreign copy's run, epoch s: where SŽ's train ends, the copy's departure onward is
    the only row and reads SŽ's time there, as the planner and the whole run do."""
    info = _copies.get((trip_id, service_day))
    times = info and info['stations'].get(station_key(stop_name or ''))
    return service_day + times[1 if kind == 'departure' else 0] if times else None


def _service_day_of(leg: dict) -> Optional[int]:
    """The service day of the trip a planner's leg rides (noon less 12 h, as OTP counts it), by its first departure."""
    first = ((leg.get('trip') or {}).get('departureStoptime') or {}).get('scheduledDeparture')
    if first is None:
        return None
    began = datetime.fromisoformat(leg['start']['scheduledTime']).astimezone(LOCAL) - timedelta(seconds=first - 7200)
    return int(began.replace(hour=12, minute=0, second=0, microsecond=0).timestamp()) - 43200


def _copy_of_leg(leg: dict) -> tuple[Optional[dict], int]:
    day = _service_day_of(leg)
    return _copies.get(((leg.get('trip') or {}).get('gtfsId'), day)), day or 0


def sz_ride(leg: dict) -> Optional[dict]:
    """The part of a planner's leg on a foreign copy that is SŽ's train: {'tripId', 'from', 'to' (station names),
    'departs' (SŽ's time at 'from'), 'tripStart', 'cancelled'}; None when the leg has none of it."""
    info, day = _copy_of_leg(leg)
    if not info:
        return None
    places = [leg['from'], *(leg.get('intermediatePlaces') or []), leg['to']]
    if not any(_station(p) in info['stations'] for p in places):
        return None
    start, end = (p['name'] if _station(p) in info['stations'] else info['names'][info['ends'][i]]
                  for i, p in enumerate((leg['from'], leg['to'])))
    departs = datetime.fromtimestamp(day + info['stations'][station_key(start)][1], LOCAL).isoformat()
    return {'tripId': info['sz'], 'from': start, 'to': end, 'departs': departs, 'tripStart': info['first'], 'cancelled': info['cancelled']}


def sz_leg(leg: dict) -> dict:
    """A planner's rail leg on a foreign copy (OTP's `planConnection`) with SŽ's times at its stations in Slovenia;
    ridden wholly within SŽ's train it is SŽ's trip, with that trip's stops."""
    info, day = _copy_of_leg(leg)
    return _sz_leg(leg, info, day) if info else leg


def _sz_leg(leg: dict, info: dict, day: int) -> dict:
    out = {**leg}
    for end, place, i in (('start', 'from', 1), ('end', 'to', 0)):
        times = info['stations'].get(_station(leg[place]))
        if times is None:
            continue
        moved = day + times[i] - datetime.fromisoformat(leg[end]['scheduledTime']).timestamp()
        out[end] = {k: ({**v, 'time': _moved(v['time'], moved)} if k == 'estimated' and v else _moved(v, moved) if k == 'scheduledTime' else v)
                    for k, v in leg[end].items()}
    keys = [_station(s) for s in info['stops']]
    a, b = _station(leg['from']), _station(leg['to'])
    if a in keys and b in keys[keys.index(a) + 1:]:
        i, j = keys.index(a), keys.index(b, keys.index(a) + 1)
        for place, stop in (('from', info['stops'][i]), ('to', info['stops'][j])):
            out[place] = {**leg[place], 'stop': {**(leg[place].get('stop') or {}), 'gtfsId': stop['gtfsId'], 'platformCode': None}}
        out['intermediatePlaces'] = [{'name': s.get('name'), 'lat': s.get('lat'), 'lon': s.get('lon'), 'stop': {'gtfsId': s['gtfsId']}}
                                     for s in info['stops'][i + 1:j]]
        out['trip'] = {**leg['trip'], 'gtfsId': info['sz'], 'departureStoptime': {'scheduledDeparture': info['first']},
                       'stoptimes': [{'stop': {'gtfsId': s['gtfsId'], 'name': s.get('name')}} for s in info['stops']]}
        out['route'] = info['route']
    return out


def _moved(stamp: str, seconds: float) -> str:
    return (datetime.fromisoformat(stamp) + timedelta(seconds=round(seconds))).isoformat()


def sz_parts(leg: dict) -> Optional[list[dict]]:
    """A planner's leg on a foreign copy that rides on past SŽ's train, cut at SŽ's end stations: the copy up to the
    first, SŽ's trip (sz_leg), the copy from the last, so a bus that runs part of SŽ's stretch can be put in
    (journeys.sz_times). Each part has its own stops and stretch of the line, SŽ's time at the border and none of
    another part's estimate; `_cut` marks them as one train's. None: nothing to cut off, the leg does not call at the
    border station, SŽ has no one trip between its two ends there, or the times would run backwards."""
    info, day = _copy_of_leg(leg)
    if not info:
        return None
    places = [leg['from'], *(leg.get('intermediatePlaces') or []), leg['to']]
    keys = [_station(p) for p in places]
    at = [i for i, key in enumerate(keys) if key in info['stations']]
    last = len(places) - 1
    if not at:
        return None
    a, b = at[0], at[-1]
    if a >= b or (a, b) == (0, last) or (a and keys[a] != info['ends'][0]) or (b < last and keys[b] != info['ends'][1]):
        return None

    def border(end: str, i: int, departing: bool) -> dict:
        stamp = leg[end]['scheduledTime']
        sz_at = day + info['stations'][keys[i]][1 if departing else 0]
        return {'scheduledTime': _moved(stamp, sz_at - datetime.fromisoformat(stamp).timestamp()), 'estimated': None}

    coords = mapping.decode_polyline((leg.get('legGeometry') or {}).get('points') or '')
    along = geometry.stop_distances(coords, places)
    cum = geometry.cumulative(coords)
    spans = [(i, j) for i, j in ((0, a), (a, b), (b, last)) if i < j]
    parts = []
    for i, j in spans:
        part = {
            **leg, '_cut': leg['trip']['gtfsId'], 'from': places[i], 'to': places[j], 'intermediatePlaces': places[i + 1:j],
            'start': border('start', i, True) if i else leg['start'], 'end': border('end', j, False) if j < last else leg['end'],
            'legGeometry': {'points': mapping.encode_polyline(geometry.slice_between(coords, cum, along[i], along[j])) if coords else ''},
        }
        if parts:
            part['interlineWithPreviousLeg'] = False
        if (i, j) == (a, b):
            part = _sz_leg(part, info, day)
            if part['trip']['gtfsId'] != info['sz']:
                return None
        part['duration'] = (datetime.fromisoformat(part['end']['scheduledTime']) - datetime.fromisoformat(part['start']['scheduledTime'])).total_seconds()
        parts.append(part)
    times = [datetime.fromisoformat(p[end]['scheduledTime']) for p in parts for end in ('start', 'end')]
    return None if any(later < earlier for earlier, later in zip(times, times[1:])) else parts


def legs_of(route_name: Optional[str], trips: Sequence[dict]) -> list[dict]:
    """The timetable's trips (scheduled._trips_for) of this train's number; for through coaches with no leg in
    Slovenia of their own, also the train that carries them here (carrier). For a train that carries through coaches,
    their legs too: where it has none of its own, it goes on as them (EN 415: Dobova - Zagreb is filed as EN 40237)."""
    number = _number(route_name)
    own = [t for t in trips if number and t['route'].get('mode') == 'RAIL' and _number(_route_name(t['route'])) == number]
    # Through coaches: every day's carrier. Several days' timetables hold several, and each leg joins its own by time.
    nightly: dict = {}
    for gap, run in _carrying(own, trips):
        if (day := run.get('serviceDay')) not in nightly or gap < nightly[day][0]:
            nightly[day] = (gap, run)
    coaches = [t for t in trips if number and t['route'].get('mode') == 'RAIL' and _carriers.get(_number(_route_name(t['route']))) == number]
    return [*own, *(run for _, run in nightly.values()), *coaches]


def carrier(legs: Sequence[dict], trips: Sequence[dict]) -> Optional[dict]:
    """The train that carries a number's through coaches across Slovenia: the feed gives EN 40414 (Zagreb - Zürich)
    only its legs abroad, Zagreb - Dobova and Jesenice - Villach, and runs it here as EN 414. A run in Slovenia that
    leaves the station one of `legs` ends at and reaches the station another starts from, each within MAX_GAP; both
    ends must match, so a train that only reaches a border station (R 4437 to Šentilj) rides in nothing. None when
    `legs` already have a run in Slovenia, or none fits. Of several, the one with the shortest stands."""
    return min(_carrying(legs, trips), key=lambda found: found[0], default=(None, None))[1]


def _carrying(legs: Sequence[dict], trips: Sequence[dict]) -> Iterator[tuple[int, dict]]:
    """(the seconds it stands for them, run) of every run in `trips` that carries `legs` (carrier), in their order."""
    legs = [t for t in legs if t.get('stops')]
    if not legs or any(_inside(t) > 1 for t in legs):
        return
    ids = {t['id'] for t in legs}
    for run in trips:
        if run['route'].get('mode') != 'RAIL' or run['id'] in ids or len(run.get('stops') or ()) < 2 or _inside(run) < 2:
            continue
        start, leave = run['stops'][0]['gtfsId'], run['scheduledDepartures'][0]
        end, reach = run['stops'][-1]['gtfsId'], run['scheduledArrivals'][-1]
        into = [leave - t['scheduledArrivals'][-1] for t in legs if t['stops'][-1]['gtfsId'] == start and 0 <= leave - t['scheduledArrivals'][-1] <= MAX_GAP]
        out = [t['scheduledDepartures'][0] - reach for t in legs if t['stops'][0]['gtfsId'] == end and 0 <= t['scheduledDepartures'][0] - reach <= MAX_GAP]
        if into and out:
            yield min(into) + min(out), run


def _joined(run: dict, legs: Sequence[dict]) -> tuple[list[dict], list[dict]]:
    """The legs before and after `run`, in running order: each starts at the station the last one ended at, within
    MAX_GAP. A train that divides takes the part leaving soonest. Each leg once, by itself and not by its id: a cut
    copy's two pieces share theirs (EC 115: München – Jesenice and Dobova – Zagreb). Its through coaches' legs
    (legs_of) only where it has none of its own."""
    number = _number(_route_name(run['route'])) if run.get('route') else None

    def coach(t: dict) -> bool:
        return bool(number) and _carriers.get(_number(_route_name(t['route']))) == number

    seen, before, after = {id(run)}, [], []
    now = run
    while True:
        end, at = now['stops'][-1]['gtfsId'], now['scheduledArrivals'][-1]
        found = [t for t in legs if id(t) not in seen and t['stops'][0]['gtfsId'] == end and 0 <= t['scheduledDepartures'][0] - at <= MAX_GAP]
        if not found:
            break
        now = min(found, key=lambda t: (coach(t), t['scheduledDepartures'][0]))
        seen.add(id(now))
        after.append(now)
    now = run
    while True:
        start, at = now['stops'][0]['gtfsId'], now['scheduledDepartures'][0]
        found = [t for t in legs if id(t) not in seen and t['stops'][-1]['gtfsId'] == start and 0 <= at - t['scheduledArrivals'][-1] <= MAX_GAP]
        if not found:
            break
        now = max(found, key=lambda t: (not coach(t), t['scheduledArrivals'][-1]))
        seen.add(id(now))
        before.insert(0, now)
    return before, after


def _row(trip: dict, i: int, kept: Optional[dict] = None) -> dict:
    """A stop outside the trip's stretch in Slovenia, as text: no coordinates, so nothing can draw it, and an id only
    for a station in Slovenia. Times by the timetable; a delay only where the feed itself reports one, never guessed.
    A live 0 counts as none: the feed marks stops abroad live at 0 in bulk, and that must not read as on time.
    `kept` (kept_delays): what the feed reported for this stop earlier, still there once it stops reporting the leg."""
    stop, delay = trip['stops'][i], trip['delays'][i]
    country = country_of(stop.get('name'), stop.get('gtfsId'))
    observed = (kept or {}).get((trip.get('id'), trip.get('serviceDay')), {}).get(stop.get('gtfsId'))
    return {
        'name': stop.get('name') or '',
        **({'abroad': True, **({'country': country} if country else {})} if is_abroad_stop(stop.get('name'), stop.get('gtfsId')) else {'stopId': stop.get('gtfsId')}),
        'scheduledArrival': iso(trip['scheduledArrivals'][i]), 'scheduledDeparture': iso(trip['scheduledDepartures'][i]),
        **({'effectiveArrival': iso(trip['arrivals'][i]), 'effectiveDeparture': iso(trip['departures'][i]), 'delaySeconds': delay} if delay else {}),
        **({'observedDelaySeconds': observed} if observed else {}),
    }


def _take(row: dict, other: dict, side: str) -> None:
    """Gives `row` the arrival or departure of `other`, the leg that does it: its live time or none, never this leg's
    beside the other's timetable. No live time out, and in after it should have gone: not gone before it came."""
    row.pop(f'effective{side}', None)
    row.update({key: other[key] for key in (f'scheduled{side}', f'effective{side}') if key in other})
    came = row.get('effectiveArrival')
    if came and 'effectiveDeparture' not in row and datetime.fromisoformat(came) > datetime.fromisoformat(row['scheduledDeparture']):
        row['effectiveDeparture'] = came


def _end(stop: dict) -> Optional[str]:
    return place(stop.get('name')) if is_abroad_stop(stop.get('name'), stop.get('gtfsId')) else None


def _running_through(run: dict, legs: Sequence[dict]) -> tuple[Optional[dict], int]:
    """A longer leg that calls at all of `run`'s stations at the same moments, and where `run` starts in it: SŽ lists
    the minutes after midnight of a train from abroad as its own trip of the next day (RG 873, Graz – Maribor: Šentilj
    00:17 – Maribor 00:27), inside the foreign leg of the evening before. By name: the two feeds' stop ids differ."""
    names = [s.get('name') for s in run['stops']]
    number = _number(_route_name(run['route'])) if run.get('route') else None
    for leg in legs:
        if number and _number(_route_name(leg['route'])) != number:
            continue  # another number's coaches coupled to it (EN 40237 with EN 415 from Salzburg): their ends, not its
        for at in range(len(leg['stops']) - len(names) + 1 if len(leg['stops']) > len(names) else 0):
            if leg['scheduledDepartures'][at] == run['scheduledDepartures'][0] and [s.get('name') for s in leg['stops'][at:at + len(names)]] == names:
                return leg, at
    return None, 0


def segments(run: dict, legs: Sequence[dict]) -> tuple[list[tuple], list[tuple]]:
    """The rest of `run`'s way among its other `legs` (legs_of), as (before, after): each a list of (trip, first, end)
    stop ranges in running order, `end` exclusive. A range ends where the next one starts, so the last one before and
    the first one after share a stop with `run`."""
    through, at = _running_through(run, legs)
    before, after = _joined(through or run, legs)
    last = at + len(run['stops']) - 1
    head = [(t, 0, len(t['stops'])) for t in before] + ([(through, 0, at + 1)] if through and at else [])
    tail = ([(through, last, len(through['stops']))] if through and last < len(through['stops']) - 1 else []) + [(t, 0, len(t['stops'])) for t in after]
    return head, tail


def whole_run(run: dict, legs: Sequence[dict], kept: Optional[dict] = None) -> dict:
    """`run`, a timetable trip, with its other `legs` (legs_of): {'before', 'after'}, the stops of those legs either
    side of it (its own, abroad or not, are the trip's stops), and {'comes', 'goes'}, the places abroad it really
    starts and ends at (None in Slovenia). `kept`: the delays kept for the legs' stops (kept_delays)."""
    head, tail = segments(run, legs)
    before, after = [], []
    # Where two legs meet, out past `run`'s own: in by the one, out by the other (run's own ends: trips.whole_trip).
    for n, (t, a, b) in enumerate(head):
        for i in range(a, b - 1):
            row = _row(t, i, kept)
            if i == a and n:
                came, _, end = head[n - 1]
                _take(row, _row(came, end - 1, kept), 'Arrival')
            before.append(row)
    for n, (t, a, b) in enumerate(tail):
        for i in range(a + 1, b):
            row = _row(t, i, kept)
            if i == b - 1 and n + 1 < len(tail):
                goes, start, _ = tail[n + 1]
                _take(row, _row(goes, start, kept), 'Departure')
            after.append(row)
    return {
        'before': before,
        'after': after,
        'comes': _end(head[0][0]['stops'][head[0][1]] if head else run['stops'][0]),
        'goes': _end(tail[-1][0]['stops'][tail[-1][2] - 1] if tail else run['stops'][-1]),
    }


def service_day_of(day: date) -> int:
    """A service day as the timetable stamps it: noon less 12 h, epoch s."""
    return int(datetime(day.year, day.month, day.day, 12, tzinfo=LOCAL).timestamp()) - 43200


def sz_trip(trip_id: str, day: date) -> Optional[str]:
    """SŽ's trip of the run a foreign copy's trip lists on service day `day` (or the day before, for a run still on
    its way); None when it is no copy, SŽ's run is not known, or SŽ files it under another day (a night train): its
    trip id would then open that other day's run."""
    for stamp in (service_day_of(day), service_day_of(day - timedelta(days=1))):
        if info := _copies.get((trip_id, stamp)):
            return None if info.get('shift') else info['sz']
    return None


def kept_delays(legs: Sequence[dict]) -> dict[tuple[str, int], dict[str, int]]:
    """{(trip id, service day): {stop id: seconds}}: the delays the collector kept for these timetable trips (TripDelay,
    by stop sequence; TripStops says which stop that is), so a delay outlives the feed's report of it. By day: the
    timetable in memory holds several service days, so one trip id comes once per day. A kept 0 is left out, as
    in _row: the feed's bulk 0 abroad is no measurement. Optional: without the database the live delays still stand."""
    from prestop_statistics.models import TripDelay, TripStops
    days = {(t['id'], datetime.fromtimestamp(t['serviceDay'] + 12 * 3600, LOCAL).date()): t['serviceDay'] for t in legs}
    try:
        rows = [r for r in TripDelay.objects.filter(trip_id__in={k[0] for k in days}, service_date__in={k[1] for k in days}) if (r.trip_id, r.service_date) in days]
        stops = {s.trip_id: s.stops for s in TripStops.objects.filter(trip_id__in=[r.trip_id for r in rows])} if rows else {}
    except Exception as e:  # noqa: BLE001 - optional, see above
        logging.getLogger(__name__).warning('Kept delays unavailable: %r', e)
        return {}
    out: dict[tuple[str, int], dict[str, int]] = {}
    for r in rows:
        ids = {str(s[0]): s[1] for s in stops.get(r.trip_id) or []}
        found = {ids[seq]: delay for seq, delay in r.stop_delays.items() if delay and seq in ids}
        if found:
            out[(r.trip_id, days[(r.trip_id, r.service_date)])] = found
    return out


def _a_day_earlier(leg: dict) -> dict:
    return {**leg, 'scheduledDepartures': [t - 86400 for t in leg['scheduledDepartures']], 'scheduledArrivals': [t - 86400 for t in leg['scheduledArrivals']]}


# (a rail leg's trip id, its service day) -> (first stop, last stop, {stop id: numberChange}) of the whole run it is a
# part of; a stop is None where the run does not go beyond the leg's own (learn). The feed cuts a train at the border,
# so a board of a station abroad lists a leg that ends there: its real end is the run's.
_runs: dict[tuple[str, int], tuple[Optional[dict], Optional[dict], dict[str, dict]]] = {}
RUNS_KEPT = 8000  # entries, the oldest days go first


def run_end(trip_id: Optional[str], service_day: int, kind: str) -> Optional[dict]:
    """Where the whole run of a rail leg comes from (`kind` 'arrival') or goes to ('departure'): the stop, when that is
    further than the leg itself goes; None otherwise, or when not known."""
    found = _runs.get((trip_id, service_day))
    return found[0 if kind == 'arrival' else 1] if found else None


def number_change(trip_id: Optional[str], service_day: int, stop_id: Optional[str]) -> Optional[dict]:
    """{'from', 'to'} where the run of this leg goes on under another number at `stop_id` (number_changes)."""
    found = _runs.get((trip_id, service_day))
    return found[2].get(stop_id) if found else None


def operator_of(trip: dict) -> Optional[str]:
    """The company of a timetable trip by the short name it goes under; None for one not listed (OPERATORS)."""
    return OPERATORS.get(((trip.get('route') or {}).get('agency') or {}).get('gtfsId'))


def _same_name(a: str, b: str) -> bool:
    """One name for a train: the same number, and the same letters where both have them ('674' is 'RG 674')."""
    (one, first), (other, second) = train_parts(a), train_parts(b)
    return _number(a) == _number(b) and (not one or not other or one == other)


def number_changes(run: dict, legs: Sequence[dict]) -> dict[str, dict]:
    """{stop id: {'from', 'to'}}: where `run`'s train goes on under another number (EN 415 after Dobova is EN 40237 and
    EN 40465) or other letters (S 4099 after Šentilj is MV 4099), or a part of it does (EN 414's coaches to Zürich
    leave Jesenice as EN 40414; then 'part' is true, as the train also goes on under its own number). 'operator': whose
    the new one is, where that is one other company. `legs`: the train's other legs (legs_of)."""
    head, tail = segments(run, legs)
    parts = [(t, a, b) for t, a, b in [*head, (run, 0, len(run['stops'])), *tail] if b - a > 0]
    out: dict[str, dict] = {}
    for (before, _, end), (after, start, _) in zip(parts, parts[1:]):
        stop, at = after['stops'][start]['gtfsId'], before['scheduledArrivals'][end - 1]
        name = _route_name(before['route'])
        leaving = [after, *(t for t in legs if t['stops'][0]['gtfsId'] == stop and 0 <= t['scheduledDepartures'][0] - at <= MAX_GAP)]
        other = {_number(n) or n: (n, t) for t in leaving if not _same_name(n := _route_name(t['route']), name)}
        if other:
            part = any(_same_name(_route_name(t['route']), name) for t in leaving)
            new = [other[key] for key in sorted(other)]
            companies = {operator_of(t) for _, t in new}
            operator = companies.pop() if len(companies) == 1 else None  # named only when one company runs them all
            out[stop] = {'from': name, 'to': ' / '.join(n for n, _ in new),
                         **({'operator': operator} if operator and operator != operator_of(before) else {}),
                         **({'part': True} if part else {})}
    return out


def _a_day_later(leg: dict) -> dict:
    return {**leg, 'scheduledDepartures': [t + 86400 for t in leg['scheduledDepartures']], 'scheduledArrivals': [t + 86400 for t in leg['scheduledArrivals']]}


def _trains_of_days(trips: Sequence[dict]) -> dict[int, dict[str, list[dict]]]:
    """{service day: {train number: its legs and those of the coaches it carries}} of the timetable's trains."""
    out: dict[int, dict[str, list[dict]]] = {}
    seen = set()
    for t in trips:
        number = _number(_route_name(t['route'])) if t['route'].get('mode') == 'RAIL' else None
        key = (t['id'], t['serviceDay'], t['stops'][0]['gtfsId'])
        if not number or key in seen:
            continue
        seen.add(key)
        day = out.setdefault(t['serviceDay'], {})
        for train in filter(None, (number, _carriers.get(number))):
            day.setdefault(train, []).append(t)
    return out


def _learn_runs(known: dict[int, dict[str, list[dict]]], days: dict[tuple, list[dict]], rides: dict[tuple, Optional[dict]], carried: dict[tuple, list[dict]]) -> None:
    """Keeps for every leg of `days` ((service day, number) -> legs) where its whole run starts and ends and where its
    number changes. A night train's legs are filed on two days: the days beside it are read from `known`
    (_trains_of_days), and only a day whose timetable is not loaded is taken to run as this one. A leg that turns out
    to be the whole train forgets what an earlier reading said of it (the rest cancelled since)."""
    found: dict[tuple[str, int], tuple[Optional[dict], Optional[dict], dict]] = {}
    for (day, number), own in days.items():
        ride = rides.get((day, number))
        others = [*own, *carried.get((day, number), [])]
        beside, guessed, carrying = [], [], []
        for side, shift in ((-1, _a_day_earlier), (1, _a_day_later)):
            near = next((key for hours in (24, 23, 25) if (key := day + side * hours * 3600) in known), None)
            if near is None:
                guessed.append(shift)
            else:
                beside += known[near].get(number, [])
                # Coaches in from abroad in the morning were filed the day before their carrier leaves (EN 40465), and
                # this evening's ride in tomorrow's, which may be in memory only (`around`).
                carrying += [t for t in known[near].get(_carriers.get(number), []) if _inside(t) > 1]
        alone = len(others) + len(beside) + len(carrying) + bool(ride) < 2
        pool = [] if alone else [*others, *([ride] if ride else []), *carrying, *beside, *(shift(t) for shift in guessed for t in [*others, *([ride] if ride else [])])]
        for leg in own:
            key = (leg['id'], leg['serviceDay'])
            # Two pieces of one trip share its id (a cut copy, the calls beyond Gorizia): each knows the far side.
            was = found.get(key, (None, None, {}))
            if alone:
                found[key] = was
                continue
            head, tail = segments(leg, pool)
            first = head[0][0]['stops'][head[0][1]] if head else None
            last = tail[-1][0]['stops'][tail[-1][2] - 1] if tail else None
            found[key] = (first or was[0], last or was[1], {**was[2], **number_changes(leg, pool)})
    for key, value in found.items():
        if any(value):
            _runs[key] = value
        else:
            _runs.pop(key, None)
    if len(_runs) > RUNS_KEPT:  # the days furthest from now go first; two timetables may be read at once
        now = time.time()
        for key in sorted(list(_runs), key=lambda key: abs(key[1] - now), reverse=True)[:len(_runs) - RUNS_KEPT]:
            _runs.pop(key, None)


def learn(trips: Sequence[dict], around: Sequence[dict] = ()) -> None:
    """Each train's real ends from a day's timetable, for whatever reads only a name (board rows, vehicles, lines,
    journeys: train_ends). Kept between days: a train that runs on Saturdays is still known on Monday. `around`: what is
    in memory of the other service days (scheduled._around), read only to join this day's legs."""
    days: dict[tuple, list[dict]] = {}
    for t in trips:
        number = _number(_route_name(t['route'])) if t['route'].get('mode') == 'RAIL' else None
        if number:
            days.setdefault((t['serviceDay'], number), []).append(t)
    runs = [t for t in trips if t['route'].get('mode') == 'RAIL' and _inside(t) > 1]
    ordered = sorted(days.items(), key=lambda item: item[0][0])
    rides, carried = {}, {}
    for (day, number), legs in ordered:
        # Through coaches ride in the train here. A night train's leg to the border is filed the day before the one
        # from the other border (EN 40465 from Zürich and on to Zagreb), so yesterday's legs count too.
        before = next((days[key] for hours in (24, 23, 25) if (key := (day - hours * 3600, number)) in days), None)
        ride = rides[day, number] = carrier([*legs, *(before or map(_a_day_earlier, legs))], runs)
        if ride and (train := _number(_route_name(ride['route']))) != number:
            _carriers[number] = train
            carried.setdefault((day, train), []).extend(legs)
    # A day with fewer of a train's legs must not take back an end another day named; written once, for readers.
    found: dict[str, tuple[Optional[str], Optional[str]]] = {}
    for (day, number), legs in ordered:  # every carrier is known by now: a train goes on as its coaches where it must
        ride = rides[day, number]
        legs = [*legs, *([ride] if ride else []), *carried.get((day, number), [])]
        run = main_run(legs)
        if run:
            both = [*legs, *map(_a_day_earlier, legs)]  # a run just after midnight goes on from last evening's leg
            whole = whole_run(run, both)
            comes, goes = found.get(number, (None, None))
            found[number] = (whole['comes'] or comes, whole['goes'] or goes)
            if 'INTL' not in run['id'] and _number(_route_name(run['route'])) == number:
                head, tail = segments(run, both)
                # Only legs of the run's own service day: yesterday evening's leg of a night train goes on as the run
                # SŽ files today, which its trip id (no day in it) would open as yesterday's at that hour.
                _home.update({t['id']: (run['id'], run['route']['gtfsId'], _route_name(run['route'])) for t, _, _ in head + tail
                              if t['id'] != run['id'] and any(t is leg for leg in legs) and number in ((own := _number(_route_name(t['route']))), _carriers.get(own))})
    for number, (comes, goes) in found.items():
        known = _feed_ends.get(number, (None, None))
        _feed_ends[number] = (comes or known[0], goes or known[1])
    for t in trips:
        if t['route'].get('mode') == 'RAIL':
            for stop in t['stops']:
                if is_abroad_stop(stop.get('name'), stop.get('gtfsId')) and (country := country_of(stop.get('name'), stop.get('gtfsId'))):
                    _station_countries[place(stop.get('name'))] = country
    mine = {t['serviceDay'] for t in trips}
    _learn_runs(_trains_of_days([*(t for t in around if t['serviceDay'] not in mine), *trips]), days, rides, carried)


def as_one_train(vehicles: Sequence[dict]) -> list[dict]:
    """Timetable vehicles of a train's foreign legs under SŽ's trip, line and vehicle id, so a followed train stays the
    same one across the border (learn). A vehicle keeps its own where SŽ's is taken: another day's run still on its
    way, or through coaches beside their train's own leg. Coaches the train goes on as take its name too."""
    taken = {v['id'] for v in vehicles}
    out = []
    for v in vehicles:
        home = _home.get(v.get('tripId')) if v.get('mode') == 'rail' and ':scheduled-' in v['id'] else None
        if home:
            feed, local = home[0].split(':', 1)
            if (vehicle_id := f'{feed}:scheduled-{local}') not in taken:
                taken.add(vehicle_id)
                number = _number(home[2])
                named = {'name': home[2], 'routeName': home[2], 'trainNumber': number} if _carriers.get(_number(v.get('name'))) == number else {}
                v = {**v, 'id': vehicle_id, 'tripId': home[0], 'routeId': home[1], **named}
        out.append(v)
    return out


def one_train_at_border(previous: dict, leg: dict, stand: float) -> bool:
    """Two rail legs of a journey, the second starting where the first ended, that are one train the feed split at the
    border (EC 115 Ljubljana - Dobova, then Dobova - Zagreb): the same train number, one of the four ends abroad, and
    a stand of `stand` seconds that is no longer than MAX_GAP. The planner's counterpart of the `stands` rule on the
    map (scheduled.py) and of whole_run on the boards, so the rider stays on instead of changing. A train that changes
    its number at the border is the same train when the timetable carries the foreign number's coaches in the other
    (EN 414 in Slovenia, EN 40414 abroad: `carrier`, learned)."""
    if previous.get('mode') != 'rail' or leg.get('mode') != 'rail' or not 0 <= stand <= MAX_GAP:
        return False
    number = _number(previous.get('routeName'))
    other = _number(leg.get('routeName'))
    if not number or not other or not (number == other or _carriers.get(number) == other or _carriers.get(other) == number):
        return False
    ends = (previous.get('origin'), previous.get('destination'), leg.get('origin'), leg.get('destination'))
    return any(is_abroad_stop(e.get('name'), e.get('stopId')) for e in ends if e)


def same_train(previous: dict, leg: dict, stand: float) -> bool:
    """Two rail legs of a journey that are one train the feed split, at a border or where a foreign feed takes over
    (EC 70 at Maribor): the second leaves the station the first reached, after `stand` s of at most MAX_GAP, with the
    same number or as its through coaches, and the train runs abroad."""
    if previous.get('mode') != 'rail' or leg.get('mode') != 'rail' or not 0 <= stand <= MAX_GAP:
        return False
    if previous.get('canceled') or leg.get('canceled') or previous.get('replacement') or leg.get('replacement'):
        return False
    end, begin = previous.get('destination') or {}, leg.get('origin') or {}
    if not end.get('stopId') or (end['stopId'] != begin.get('stopId') and station_key(end.get('name') or '') != station_key(begin.get('name') or '')):
        return False
    if one_train_at_border(previous, leg, stand):
        return True
    number = _number(previous.get('routeName'))  # both ends of the rider's legs at home, the train not
    return bool(number) and number == _number(leg.get('routeName')) and crosses(leg.get('routeName'))


def carried_by(route_name: Optional[str], others: Sequence[Optional[str]]) -> Optional[str]:
    """The name of the train that carries the through coaches `route_name` among `others` (the names of a ride's
    legs); None when `route_name` is no through coach, or its carrier is not one of them."""
    carrier_number = _carriers.get(_number(route_name))
    return next((name for name in others if carrier_number and _number(name) == carrier_number), None)


def has_through_coaches(route_name: Optional[str]) -> bool:
    """A train that carries another number's coaches, or is those coaches (learn)."""
    number = _number(route_name)
    return number in _carriers or number in _carriers.values()


def crosses(route_name: Optional[str]) -> bool:
    """A train known to run abroad (learn); a domestic train needs no look at its legs."""
    return any(_feed_ends.get(_number(route_name), ()))


def scheduled_ends(trip: dict) -> tuple[Optional[str], Optional[str]]:
    """A scheduled.py run's places abroad (where it comes from, where it goes): a replacement bus's from SŽ's
    timetable (closures._timetable_bus), a train's from the table of international trains."""
    if trip.get('synthetic'):
        return trip.get('comesFrom'), trip.get('goesTo')
    from .mapping import route_name
    stops = trip.get('stops') or [{}]
    return train_ends(route_name(trip.get('route') or {}), stops[0].get('name'), stops[-1].get('name'))
