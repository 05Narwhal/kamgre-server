from django.core.management import BaseCommand

from prestop_data import retention


class Command(BaseCommand):
    help = "Delete OJPP vehicle position rows older than the retention window (nightly, server/nightly.sh)."

    def add_arguments(self, parser):
        parser.add_argument('--days', type=int, default=retention.KEEP_DAYS, help='rows younger than this stay')
        parser.add_argument('--max-seconds', type=float, default=None, help='stop after this long; the rest goes next night')

    def handle(self, days, max_seconds, **options):
        deleted = retention.prune_vehicle_locations(keep_days=days, max_seconds=max_seconds)
        self.stdout.write(f'vehicle locations older than {days} days deleted: {deleted}')
