"""Each SŽ train's usual type, learned from the day lists on disk (zamudil.si's and our reader's) and the ones already
kept, into the train sets file (prestop_api/usual_sets.py). The server runs it every night (server/nightly.sh); locally
it rewrites the checked-in data/sz_train_sets.json:

    manage.py sz_train_sets
    manage.py sz_train_sets --check     # writes nothing: every train of the next 14 days that no set is known for
"""
import json
import os
from datetime import date, timedelta

from django.core.management.base import BaseCommand, CommandError

from prestop_api import mapping, scheduled, sz, usual_sets, zamudil
from prestop_statistics import train_stays

WEEK = 7  # days of timetable the usual types are made for
CHECK_DAYS = 14


def without_a_set(start: date, days: int = CHECK_DAYS) -> list[dict]:
    """Every rail number running from `start` for `days` days that has no set on some day of them: {'number', 'name',
    'ends' (the first and last stop of its first such run), 'first' (that day), 'days' (how many such days)}."""
    found: dict[str, dict] = {}
    for ahead in range(days):
        day = start + timedelta(days=ahead)
        seen = set()
        for run in scheduled._trips_for(day):  # the app's own timetable: hand-added trains included
            name = mapping.route_name(run['route'])
            number = sz.train_parts(name)[1]
            if run['route'].get('mode') != 'RAIL' or not number or number in seen or usual_sets.class_of(number, day):
                continue
            seen.add(number)
            row = found.setdefault(number, {'number': number, 'name': name, 'first': day, 'days': 0,
                                            'ends': (run['stops'][0].get('name'), run['stops'][-1].get('name'))})
            row['days'] += 1
    return sorted(found.values(), key=lambda r: int(r['number']))


class Command(BaseCommand):
    help = "Add the train class lists on disk to the train sets file and rebuild each train's usual type."

    def add_arguments(self, parser):
        parser.add_argument('--check', action='store_true', help=f'write nothing; list the trains of the next {CHECK_DAYS} days with no set')

    def handle(self, *args, **options):
        if options.get('check'):
            missing = without_a_set(zamudil.today())
            for r in missing:
                why = 'known gap' if r['number'].lstrip('0') in usual_sets.NOT_KNOWN else 'NO SET'
                self.stdout.write(f'{why:9}  {r["name"]:12}  {r["ends"][0]} – {r["ends"][1]}  from {r["first"]}, {r["days"]} day(s)')
            unexpected = sum(r['number'].lstrip('0') not in usual_sets.NOT_KNOWN for r in missing)
            self.stdout.write(f'{len(missing)} numbers without a set in the next {CHECK_DAYS} days, {unexpected} of them not a known gap')
            return
        target = usual_sets.target()
        if target is None:
            raise CommandError('No train sets file (PRESTOP_SZ_TRAIN_SETS_FILE).')
        kept, ours = usual_sets.load(usual_sets.CHECKED_IN), usual_sets.load(target)
        history = {**(kept.get('history') or {}), **(ours.get('history') or {})}
        ends = {**(kept.get('ends') or {}), **(ours.get('ends') or {})}
        today = zamudil.today()
        for back in range(zamudil.PAST_LISTS, -1, -1):
            day = today - timedelta(days=back)
            listed = zamudil.classes(day)
            if listed:
                trains = usual_sets.unpack(history.get(day.isoformat()) or {})
                trains.update({n: (c['name'], c['source']) for n, c in listed.items()})
                history[day.isoformat()] = usual_sets.pack(trains)
        history = usual_sets.recent(history)
        ends = {day: found for day, found in ends.items() if day in history}
        failed = []

        def lines(day: date) -> dict[str, str]:
            try:
                return {n: usual_sets.line_key(run) for n, run in train_stays.timetable(day).items()}
            except Exception as e:  # the lists read above are kept whatever the timetable does
                failed.append(day)
                self.stderr.write(f'timetable of {day}: {e!r}')
                return {}

        for day in sorted(set(history) - set(ends)):
            by_line: dict[str, list[int]] = {}
            for number, line in lines(date.fromisoformat(day)).items():
                by_line.setdefault(line, []).append(int(number))
            if by_line:
                ends[day] = {line: sorted(numbers) for line, numbers in by_line.items()}
        week: dict[str, set] = {}
        for ahead in range(WEEK):
            for number, line in lines(today + timedelta(days=ahead)).items():
                week.setdefault(number, set()).add(line)
        usual = usual_sets.learn(history, ends, week) if week else ours.get('usual') or kept.get('usual') or {}
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + '.tmp')
        tmp.write_text(json.dumps({'history': history, 'ends': ends, 'usual': usual}, ensure_ascii=False, separators=(',', ':'), sort_keys=True), encoding='utf-8')
        os.replace(tmp, target)
        bases = [entry[2] for number, entry in usual.items() if number in week]
        self.stdout.write(f'{len(history)} listed days ({min(history, default="-")} – {max(history, default="-")}); of {len(week)} numbers this week '
                          f'{len(bases)} have a usual type: ' + ', '.join(f'{bases.count(b)} by {b}' for b in ('number', 'line', 'last')))
        if failed and not week:
            raise CommandError('No timetable: the lists are kept, the usual types are the earlier ones.')
