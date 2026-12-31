"""Opens every train that crosses the border and says where its four views disagree (KG5-b K2).

The timetable says which trains run abroad in the next days (abroad.segments joins their legs); a running server is
then asked, as the app asks it, for the train page, the trip page, the line page and the boards of its stations abroad.
All four must name the same first and last station, number, change of number and times.

    ojpp.sh manage foreign_trains --api http://127.0.0.1:8195/api/v1

Only your own server: it is asked some thousand times. Each run is checked on the first and the last day it runs
(--all: on every day). Exits 1 when something disagrees."""
import time
from datetime import datetime, timedelta
from urllib.parse import quote

import requests
from django.core.management.base import BaseCommand, CommandError

from ... import abroad, mapping, scheduled, stopfix

SAME = 60  # s: a board row and a stop of the run this close are the same call


def _number(trip: dict):
    return abroad._number(mapping.route_name(trip['route'])) if trip['route'].get('mode') == 'RAIL' else None


def _shown(stop: dict) -> str:
    """A station as the views name an end of a run."""
    name, stop_id = stop.get('name'), stop.get('gtfsId')
    return abroad.end_text(name, stop_id) or stopfix.renamed(stop_id, name)


def _epoch(stamp):
    return datetime.fromisoformat(stamp.replace('Z', '+00:00')).timestamp() if stamp else None


def _clock(at) -> str:
    return datetime.fromtimestamp(at, abroad.LOCAL).strftime('%H:%M') if at else '-'


def crossing_runs(loaded: dict, days: list) -> list[dict]:
    """{'day', 'number', 'run', 'calls'} of each train of `days` whose whole run has stations both sides of the border.
    `loaded`: day -> its timetable trips, with the days beside each. `calls`: {'stop', 'arrives', 'leaves',
    'arriving', 'leaving' (the legs' names there)} in running order."""
    out = []
    for day in days:
        near = [t for d in (day - timedelta(days=1), day, day + timedelta(days=1)) for t in loaded.get(d, [])]
        own: dict = {}
        for trip in loaded.get(day, []):
            if (number := _number(trip)) and not trip.get('cut'):
                own.setdefault(number, []).append(trip)
        for number, trips in sorted(own.items()):
            run = abroad.main_run(trips)
            if not run:
                continue
            head, tail = abroad.segments(run, abroad.legs_of(mapping.route_name(run['route']), near))
            calls: list[dict] = []
            for trip, a, b in [*head, (run, 0, len(run['stops'])), *tail]:
                name = mapping.route_name(trip['route'])
                for i in range(a, b):
                    if calls and i == a:  # the station two legs share: in by the one, out by the other
                        calls[-1].update(leaves=trip['scheduledDepartures'][i], leaving=name)
                        continue
                    calls.append({'stop': trip['stops'][i], 'arrives': trip['scheduledArrivals'][i], 'leaves': trip['scheduledDepartures'][i],
                                  'arriving': name, 'leaving': name, 'route': trip['route']['gtfsId']})
            away = [abroad.is_abroad_stop(c['stop'].get('name'), c['stop'].get('gtfsId')) for c in calls]
            if any(away) and not all(away):
                out.append({'day': day, 'number': number, 'run': run, 'calls': calls})
    return out


def sample(runs: list[dict]) -> list[dict]:
    """Each different run of a train (its stations and their times) on the first and the last day it goes."""
    found: dict = {}
    for r in runs:
        key = (r['number'], tuple((c['stop'].get('name'), _clock(c['leaves'])) for c in r['calls']))
        first, _ = found.get(key, (r, r))
        found[key] = (first, r)
    return [r for pair in found.values() for r in (pair if pair[0] is not pair[1] else pair[:1])]


class Check:
    """One run's views against its calls. `get(path) -> data or None` asks the API."""

    def __init__(self, get):
        self.get = get
        self.boards: dict = {}  # (stop id, kind) -> {row id: row} of every board read
        self.problems: list[tuple] = []  # (number, day, view, text)
        self.notes: list[tuple] = []  # the same for a call on one board only: to read through, not a disagreement

    def __call__(self, run: dict) -> None:
        self.run = run
        calls, day, number = run['calls'], run['day'], run['number']
        self.ends = (_shown(calls[0]['stop']), _shown(calls[-1]['stop']))
        page = self.get(f'/trains/{quote(number)}?date={day}')
        trip = (page or {}).get('trip')
        if not trip:
            return self.say('train page', 'no train that day')
        self.compare('train page', trip)
        stops = trip['stops']
        self.changes = {s['name']: s['numberChange']['to'] for s in stops if s.get('numberChange')}
        linked = self.board_rows()
        for trip_id, on in dict.fromkeys([(run['run']['id'], str(day)), *linked]):
            found = self.get(f'/trips/{quote(trip_id, safe="")}?date={on}')
            if not found:
                self.say(f'trip {trip_id}', 'not found')
            else:
                self.compare(f'trip {trip_id}', found, stops)
        # another number's line (through coaches) is named by its own run, and checked as that number
        for route in dict.fromkeys(c['route'] for c in calls if abroad._number(c['arriving']) == number):
            self.line(route, day, stops)

    def say(self, view: str, text: str, to: list = None) -> None:
        (self.problems if to is None else to).append((self.run['number'], self.run['day'], view, text))

    def compare(self, view: str, trip: dict, stops: list = None) -> None:
        """A train or trip page against the timetable's calls, and a trip page against the train page's `stops`."""
        got = trip['stops']
        first = trip.get('comesFrom') or got[0]['name']
        if (first, trip['destination']) != self.ends:
            self.say(view, f'runs {first} – {trip["destination"]}, the timetable {self.ends[0]} – {self.ends[1]}')
        calls = self.run['calls']
        if len(got) != len(calls):
            self.say(view, f'{len(got)} stops, the timetable {len(calls)}: {got[0]["name"]} – {got[-1]["name"]}')
            return
        for i, (stop, call) in enumerate(zip(got, calls)):
            for side, at, last in (('scheduledArrival', call['arrives'], 0), ('scheduledDeparture', call['leaves'], len(calls) - 1)):
                if i != last and abs((_epoch(stop.get(side)) or 0) - at) > SAME:  # two feeds' legs may differ by a minute
                    self.say(view, f'{stop["name"]} {side} {_clock(_epoch(stop.get(side)))}, the timetable {_clock(at)}')
        if stops:
            mine = {s['name']: s['numberChange']['to'] for s in got if s.get('numberChange')}
            if mine != self.changes:
                self.say(view, f'number changes {mine or "none"}, the train page {self.changes or "none"}')

    def row(self, stop_id: str, kind: str, at: float, name: str):
        number = abroad._number(name)
        for fetch in (False, True):
            if fetch:
                since = datetime.fromtimestamp(at - SAME, abroad.LOCAL).isoformat()
                data = self.get(f'/stops/{quote(stop_id, safe="")}/board?kind={kind}&at={quote(since)}') or {}
                self.boards.setdefault((stop_id, kind), {}).update({r['id']: r for r in data.get('items', [])})
            for row in self.boards.get((stop_id, kind), {}).values():
                if abroad._number(row['routeName']) == number and abs(_epoch(row['scheduledAt']) - at) < SAME:
                    return row
        return None

    def board_rows(self) -> list[tuple[str, str]]:
        """The departure and arrival boards of each station abroad and of each where the number changes; the trip ids
        their rows open, each with its service day. Another number's row (the train that carries these coaches, or the
        coaches it carries) only has to be there: its ends and changes are its own, checked under that number."""
        calls, ids = self.run['calls'], []
        for i, call in enumerate(calls):
            stop = call['stop']
            abroad_here = abroad.is_abroad_stop(stop.get('name'), stop.get('gtfsId'))
            change = self.changes.get(stopfix.renamed(stop.get('gtfsId'), stop.get('name')))
            if not abroad_here and not change:
                continue
            asked = [(kind, at, name, end, self.row(stop['gtfsId'], kind, at, name))
                     for kind, at, name, end, skip in (('departure', call['leaves'], call['leaving'], self.ends[1], len(calls) - 1),
                                                       ('arrival', call['arrives'], call['arriving'], self.ends[0], 0))
                     if i != skip]
            # A night train's set-down-only (or pick-up-only) station is on one of its two boards alone.
            one_sided = len(asked) == 2 and any(row for *_, row in asked)
            for kind, at, name, end, row in asked:
                view = f'{kind} board {stop.get("name")}'
                if not row:
                    self.say(view, f'no {name} at {_clock(at)}', self.notes if one_sided else None)
                    continue
                if abroad._number(row['routeName']) != self.run['number']:
                    continue
                began = int(row['id'].rsplit('@', 1)[1].split('/')[0])
                ids.append((row['tripId'], f'{datetime.fromtimestamp(began + 12 * 3600, abroad.LOCAL):%Y-%m-%d}'))
                if row['destination'] != end:
                    self.say(view, f'{row["routeName"]} {"to" if kind == "departure" else "from"} {row["destination"]}, not {end}')
                got = (row.get('numberChange') or {}).get('to')
                if got != change:
                    self.say(view, f'number change {got or "none"}, the train page {change or "none"}')
        return ids

    def line(self, route: str, day, stops: list) -> None:
        line = self.get(f'/lines/{quote(route, safe="")}?date={day}')
        view = f'line {route}'
        if not line:
            return self.say(view, 'not found')
        names = [s['name'] for s in stops]
        pattern = next((p for p in line['patterns'] if [s['name'] for s in p['stops']] == names), None)
        if not pattern:
            shown = '; '.join(f'{p["stops"][0]["name"]} – {p["stops"][-1]["name"]} ({len(p["stops"])})' for p in line['patterns'][:4])
            return self.say(view, f'no variant calls as the train does ({names[0]} – {names[-1]}, {len(names)}): {shown or "no variants"}')
        mine = {s['name']: s['numberChange']['to'] for s in pattern['stops'] if s.get('numberChange')}
        if mine != self.changes:
            self.say(view, f'number changes {mine or "none"}, the train page {self.changes or "none"}')
        ends = {(line['origin'], line['destination'])}
        if len(line['patterns']) == 1 and ends != {self.ends}:  # with more, the line is named after its first
            self.say(view, f'named {line["origin"]} – {line["destination"]}, not {self.ends[0]} – {self.ends[1]}')


class Command(BaseCommand):
    help = 'Compare the four views of every train that crosses the border, on a running server of your own.'

    def add_arguments(self, parser):
        parser.add_argument('--api', default='http://127.0.0.1:8066/api/v1')
        parser.add_argument('--days', type=int, default=8)
        parser.add_argument('--train', action='append', help='only this number (repeatable)')
        parser.add_argument('--all', action='store_true', help='every day, not only the first and last of each run')

    def handle(self, *args, **options):
        today = scheduled.service_day()
        days = [today + timedelta(days=i) for i in range(options['days'])]
        loaded = {d: scheduled._trips_for(d) for d in [today - timedelta(days=1), *days, days[-1] + timedelta(days=1)]}
        runs = crossing_runs(loaded, days)
        if options['train']:
            runs = [r for r in runs if r['number'] in options['train']]
        if not runs:
            raise CommandError('No train crosses the border: is the timetable server answering?')
        if not options['all']:
            runs = sample(runs)
        api, session, failed = options['api'].rstrip('/'), requests.Session(), []

        def get(path):
            for attempt in range(3):
                answer = session.get(api + path, timeout=180)
                if answer.status_code == 200:
                    return answer.json()['data']
                if answer.status_code == 404:
                    return None
                time.sleep(2 * (attempt + 1))
            failed.append(f'{answer.status_code} {path}')
            return None

        check = Check(get)
        for i, run in enumerate(runs):
            before, noted = len(check.problems), len(check.notes)
            check(run)
            calls = run['calls']
            self.stdout.write(f'{i + 1}/{len(runs)} {run["day"]} {run["number"]} {_shown(calls[0]["stop"])} {_clock(calls[0]["leaves"])}'
                              f' – {_shown(calls[-1]["stop"])} {_clock(calls[-1]["arrives"])}')
            for _, _, view, text in check.problems[before:]:
                self.stdout.write(f'    {view}: {text}')
            for _, _, view, text in check.notes[noted:]:
                self.stdout.write(f'    note, one board only: {view}: {text}')
        self.stdout.write(f'{len(check.notes)} calls on one board only (a set-down-only or pick-up-only station has that)')
        self.stdout.write(f'{len(runs)} runs of {len({r["number"] for r in runs})} trains, {len(check.problems)} disagreements, {len(failed)} requests failed')
        for line in failed[:20]:
            self.stdout.write(f'    failed {line}')
        if check.problems or failed:
            raise CommandError(f'{len(check.problems)} disagreements, {len(failed)} requests failed')
