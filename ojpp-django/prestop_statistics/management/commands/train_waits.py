"""manage.py train_waits [--status] [--backtest]: where the proof of the waiting rule stands (train_waits.py, KG4 T2).
--backtest replays the stored days from their rollups and stores nothing. Read-only."""
from django.core.management import BaseCommand
from django.utils import timezone

from prestop_statistics import train_waits as tw


class Command(BaseCommand):
    help = 'Where the proof of the waiting rule stands; --backtest replays the stored days.'

    def add_arguments(self, parser):
        parser.add_argument('--status', action='store_true', help='the default')
        parser.add_argument('--backtest', action='store_true')

    def handle(self, backtest=False, **options):
        if not backtest:
            self.stdout.write('\n'.join(tw.status_lines(timezone.localdate())))
            return
        self.stdout.write('Replay from the rollups alone (departure times only, reported trains only): approximate, opens no gate.')
        days = tw.backtest()
        for d in days:
            self.stdout.write(f'{d["day"]}  {d["cases"]} cases, {d["hits"]} right, {d["unscored"]} not scored, {d["unclear"]} unknown')
        cases, hits = sum(d['cases'] for d in days), sum(d['hits'] for d in days)
        self.stdout.write(f'All: {hits} of {cases} right' + (f' ({hits / cases:.0%})' if cases else '') + f', {sum(d["unscored"] for d in days)} not scored, '
                          f'{sum(d["unclear"] for d in days)} unknown.')
        for d in days:
            for c in d['detail']:
                self.stdout.write(f'  {d["day"]} {c["train"]} for {c["for"]} at {c["point"]}: said +{c["predicted"] // 60}, was ' +
                                  ('not reported' if c['measured'] is None else f'+{c["measured"] // 60} {"right" if c["right"] else "wrong"}'))
