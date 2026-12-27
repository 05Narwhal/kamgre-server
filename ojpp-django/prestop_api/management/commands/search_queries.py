"""Where the search measuring list stands (searchlist.py).

    manage.py search_queries                  # every query that does not pass, with its first results
    manage.py search_queries --record         # also ask the real services what is not recorded yet, and keep it
    manage.py search_queries --record --stops # record the stop list again as well
    manage.py search_queries Trst "UKC Lj"    # these queries of the list only, with their first results
    manage.py search_queries --index FILE     # with a search index (--offline: and both geocoders switched off)
    manage.py search_queries --sample ZIP --date 2026-12-26   # rewrite the tests' rows from the whole register

UNRECORDED marks a query the recording has never asked: it was searched as if that service were down.
"""
import time
from pathlib import Path

from django.core.management.base import BaseCommand

from ... import searchlist
from ...upstream import UpstreamError, get_json

PAUSE = 1.0  # s before each request to a real service
GIVE_UP = 5  # failures in a row after which a service is left alone


class Command(BaseCommand):
    help = 'Run the search measuring list over its recorded answers.'

    def add_arguments(self, parser):
        parser.add_argument('only', nargs='*', help='queries of the list to show')
        parser.add_argument('--record', action='store_true', help='ask the services what is not recorded')
        parser.add_argument('--stops', action='store_true', help='with --record: record the stop list again')
        parser.add_argument('--index', default='', help='a search index file to answer with')
        parser.add_argument('--offline', action='store_true', help='both geocoders switched off')
        parser.add_argument('--sample', type=Path, help="a zip of the whole register, to rewrite the tests' sample from")
        parser.add_argument('--date', default='', help='with --sample: the date of its data')

    def handle(self, *args, only, record, stops, index, offline, sample, date, **options):
        if sample:
            self.stdout.write(f'{searchlist.sample(sample, date)} rows -> {searchlist.SAMPLE}')
            return
        recorded = searchlist.load()
        if record and (stops or not recorded['stops']):
            recorded['stops'] = searchlist.snapshot()
        missing: set[str] = set()
        failures: dict[str, int] = {}

        def ask(url, params, **kwargs):
            # The public geocoder's fair use: slowly, and not at all once it has stopped answering.
            if failures.get(url, 0) >= GIVE_UP:
                raise UpstreamError(f'{url} failed {GIVE_UP} times in a row, not asked again')
            time.sleep(PAUSE)
            try:
                data = get_json(url, params, **kwargs)
            except UpstreamError:
                failures[url] = failures.get(url, 0) + 1
                raise
            failures[url] = 0
            return data

        entries = [e for e in searchlist.queries() if not only or e['q'] in only]
        failing = 0
        with searchlist.replayed(recorded, missing, record=ask if record else None, index=index, offline=offline):
            for entry in entries:
                before = len(missing)
                found = searchlist.answer(entry)
                gap = ' UNRECORDED' if len(missing) > before else ''
                ok = searchlist.passes(entry, found)
                failing += not ok
                if not ok or only:
                    self.stdout.write(f'{"ok  " if ok else "FAIL"} {entry["q"]!r} [{entry["group"]}{" todo " + entry["todo"] if entry.get("todo") else ""}] '
                                      f'rank {searchlist.rank(entry, found)}{gap}')
                    for p in found[:5]:
                        self.stdout.write(f'       {p["kind"][:3]} {p.get("category") or "":8} {p["name"]} | {p.get("detail") or ""}')
                elif entry.get('todo'):
                    self.stdout.write(f'DONE {entry["q"]!r}: passes, take its todo out')
                if record:
                    searchlist.save(recorded)  # a run cut short keeps what it got
        if record:
            searchlist.save(recorded)
        if missing:
            self.stdout.write(f'{len(missing)} answers not recorded (run with --record): {sorted(missing)[:5]}')
        down = sum(1 for answered in recorded['answers'].values() if answered is None)
        if down:
            self.stdout.write(f'{down} questions a service did not answer when recorded (--record asks them again)')
        self.stdout.write(f'{len(entries) - failing} of {len(entries)} pass')
