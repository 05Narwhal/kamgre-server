"""Builds or refreshes the search index of addresses and institutions (searchbuild.py).

    manage.py search_index                       # download the register and build a new index
    manage.py search_index --if-stale            # only when it is missing, old or of other institutions
    manage.py search_index --register FILE.zip --date 2026-12-26   # from a register already downloaded

A build that fails leaves the old index as it was and ends with an error.
"""
import time
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from ... import searchbuild

MAX_DAYS = 28  # GURS publishes daily; addresses change slowly


def _peak() -> str:
    try:
        import resource  # not on Windows
    except ImportError:
        return ''
    return f', peak memory {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024:.0f} MB'


class Command(BaseCommand):
    help = 'Build the search index of addresses and institutions.'

    def add_arguments(self, parser):
        parser.add_argument('--if-stale', action='store_true', help='build only when missing, old or out of date')
        parser.add_argument('--register', type=Path, help='a zip of the register instead of downloading it')
        parser.add_argument('--date', default='', help='with --register: the date of its data')

    def handle(self, *args, if_stale, register, date, **options):
        if not settings.PRESTOP_SEARCH_INDEX:
            raise CommandError('PRESTOP_SEARCH_INDEX is empty: no index is used')
        target = Path(settings.PRESTOP_SEARCH_INDEX)
        if if_stale:
            why = searchbuild.stale(target, MAX_DAYS)
            if not why:
                self.stdout.write(f'{target} is up to date')
                return
            self.stdout.write(f'Building: {why}')
        started = time.monotonic()
        try:
            meta = searchbuild.build(target, register, date)
        except Exception as e:  # noqa: BLE001 — whatever it was, the old index stays
            raise CommandError(f'The search index was not built, the old one stays: {e!r}') from e
        self.stdout.write(f'{target}: {meta["houses"]} addresses on {meta["streets"]} streets and villages, {meta["institutions"]} '
                          f'institutions, register of {meta["date"]}, {target.stat().st_size / 1e6:.0f} MB in '
                          f'{time.monotonic() - started:.0f} s{_peak()}')
