"""manage.py stays_report: an overview of the stay-on and depot learning (stays.py), read-only.

Per feed: complete days recorded, the 7-full-days gate (open since, or the day it opens if every day from today on
counts), and what the nightly job learned (sure / likely stays, departures from the depot). With --lines, the lines
of each open feed with their learned departures; `vehicle_blocks <line>` then shows one line departure by departure.
With --why, the reasons: per feed the `sure` tuning (predicted/right at each min_days), the live-check cap, why departures that did continue
were not shown, and the "probably" sweep (L3). With --pairs N, only a seeded sample of N learned `sure` stays (see stay_consistency).
"""
from collections import Counter, defaultdict
from datetime import timedelta

from django.core.management import BaseCommand

from prestop_api import sources, trips
from prestop_statistics import stays
from prestop_statistics.models import StayDeparture


def why(write) -> None:
    """--why: per feed, why `sure` is or is not there and what a "probably" tier would cover. Self-contained: it uses only
    what the server's older stays.py has (gather, tune, backtest, demoted, level, points)."""
    today = trips.service_day()
    days, opens, groups = stays.gather(today)
    min_days, capped = stays.tune(groups), stays.demoted(today)

    def wilson(h, n, z=1.96):
        p = h / n
        return (p + z * z / (2 * n) - z * ((p * (1 - p) + z * z / (4 * n)) / n) ** 0.5) / (1 + z * z / n)

    reasons: dict[str, Counter] = defaultdict(Counter)
    sweep: dict[str, list] = defaultdict(list)
    ladder: dict[tuple, list] = defaultdict(lambda: [0, 0])
    for o, st in stays.points(groups):
        opened = opens.get(o.feed)
        if not opened or o.day < opened:
            continue
        if st.pattern == o.key[2] and st.top not in (None, stays.DEPOT) and st.share >= stays.SURE_SHARE:
            for k in range(stays.SURE_DAYS, stays.MAX_SURE_DAYS + 1):
                if stays.level(st, k) == 'sure':
                    ladder[(o.feed, k)][0] += 1
                    ladder[(o.feed, k)][1] += o.outcome == st.top
        shown = stays.level(st, min_days.get(o.feed, stays.SURE_DAYS)) if st.pattern == o.key[2] else ''
        if shown == 'likely':
            sweep[o.feed].append((st, o.outcome == st.top))
        if o.origin == stays.CONTINUES and shown not in ('sure', 'likely'):
            reasons[o.feed]['pattern changed since' if st.pattern != o.key[2] else 'usually from the depot' if st.top == stays.DEPOT
                            else 'seen under 2 days' if st.days < stays.LIKELY_DAYS else 'same previous trip under 70 %'] += 1
        elif o.origin == stays.CONTINUES:
            reasons[o.feed]['shown ' + shown] += 1
    across: dict[str, list] = defaultdict(list)  # (days, share, hit, continued-but-not-shown): the record across stop patterns
    for hist in groups.values():
        for i, o in enumerate(hist):
            opened = opens.get(o.feed)
            prior = [p for p in hist[:i] if p.day < o.day]
            if o.origin is None or not opened or o.day < opened or not prior:
                continue
            exact = stays.stats(prior)
            lvl = stays.level(exact, min_days.get(o.feed, stays.SURE_DAYS))
            known = [p.prev[:2] if p.origin == stays.CONTINUES else p.origin for p in prior if p.origin]
            if not known:
                continue
            top, n = Counter(known).most_common(1)[0]
            if top == stays.DEPOT or len(known) < stays.LIKELY_DAYS or n / len(known) < stays.LIKELY_SHARE:
                continue
            if (lvl and (top != exact.top[:2] or exact.pattern == o.key[2])) or (not lvl and exact.days >= stays.LIKELY_DAYS):
                continue
            across[o.feed].append((len(known), n / len(known), (o.prev[:2] if o.origin == stays.CONTINUES else o.origin) == top, not lvl))
    write(f'Today {today}. Departures that continued after the gate opened, and what the record before them said.')
    for feed in sorted(days):
        write(f'\n{feed}: min_days for sure {min_days.get(feed)}; capped at likely by a live-check miss: {feed in capped}')
        for k in range(stays.SURE_DAYS, stays.MAX_SURE_DAYS + 1):
            n, h = ladder[(feed, k)]
            write(f'  sure at min_days {k:>2}: predicted {n:>6}, right {h:>6}, missed {n - h:>4}')
        write('  continued, by what the record said: ' + ', '.join(f'{k} {v}' for k, v in reasons[feed].most_common()))
        rows = sweep[feed]
        for d in (2, 3, 4, 6, 8, 10):
            for sh in (0.7, 0.8, 0.9):
                hit = [x for st, x in rows if st.days >= d and st.share >= sh]
                if hit:
                    write(f'  probably if days>={d:<2} share>={sh}: predicted {len(hit):>6}, right {sum(hit):>6}, Wilson lower bound {wilson(sum(hit), len(hit)):.3f}')

        rows = across[feed]
        write('  across stop patterns (what a changed or varying pattern leaves; days it would serve: pattern differs or nothing under the current one):')
        for d in (2, 4, 8):
            for sh in (0.7, 0.9):
                hit = [x for dd, ss, x, _ in rows if dd >= d and ss >= sh]
                if hit:
                    write(f'    days>={d:<2} share>={sh}: predicted {len(hit):>6}, right {sum(hit):>6}, Wilson lower bound {wilson(sum(hit), len(hit)):.3f}, of them with nothing under the current pattern {sum(1 for dd, ss, x, nothing in rows if dd >= d and ss >= sh and nothing):>6}')


def sample_sure(n: int, seed: int = 1) -> list[dict]:
    """About `n` learned `sure` stays spread over the feeds, seeded (stay_consistency). Self-contained: the server runs
    this file with its own, older, stays.py."""
    import random
    rng = random.Random(seed)
    by_feed: dict[str, list[dict]] = defaultdict(list)
    fields = ('feed', 'route_id', 'kind', 'start', 'pattern', 'prev_route_id', 'prev_start', 'prev_pattern')
    for r in StayDeparture.objects.filter(level='sure').order_by('feed', 'route_id', 'kind', 'start').values(*fields):
        by_feed[r['feed']].append(r)
    for rows in by_feed.values():
        rng.shuffle(rows)
    out: list[dict] = []
    while len(out) < n and any(by_feed.values()):
        for feed in sorted(by_feed):
            if by_feed[feed] and len(out) < n:
                out.append(by_feed[feed].pop())
    return out


class Command(BaseCommand):
    help = 'Overview of the stay-on and depot learning: gate per feed, what was learned, and (--lines) per line.'

    def add_arguments(self, parser):
        parser.add_argument('--lines', action='store_true', help='List the lines of each open feed')
        parser.add_argument('--feed', help='Only this feed (e.g. IJPP, LPP)')
        parser.add_argument('--why', action='store_true', help='Why `sure` is missing and what a probably tier would cover (read-only)')
        parser.add_argument('--pairs', type=int, help='Print this many learned "sure" stays as PAIR lines for stay_consistency --pairs-file')

    def handle(self, lines, feed, pairs=None, **options):
        if options.get('why'):
            return why(self.stdout.write)
        if pairs:
            import json
            for row in sample_sure(pairs):
                self.stdout.write('PAIR ' + json.dumps(row))
            return
        today = trips.service_day()
        since, until = stays.window(today)
        days, quiet = stays.complete_days(since, until), stays.quiet_days(since, until)
        learned = stays.learned_on()
        rows = list(StayDeparture.objects.values('feed', 'route_id', 'kind', 'origin', 'level'))
        counts: dict[str, Counter] = defaultdict(Counter)
        for r in rows:
            counts[r['feed']][r['level'] or r['origin']] += 1
        feeds = sorted(set(days) | set(counts))
        if feed:
            feeds = [f for f in feeds if f.lower() == feed.lower()]
        self.stdout.write(f'Today {today}. Last nightly learning: {learned or "not yet"}. '
                          f'A feed opens after {stays.GATE_DAYS} complete days in a row; the night after, its departures are learned.')
        if not feeds:
            self.stdout.write('No feeds recorded yet.')
            return
        self.stdout.write(f'\n{"feed":<10} {"days":>4} {"run":>5}  {"gate":<30} {"sure":>5} {"likely":>6} {"depot":>6}')
        for f in feeds:
            got, idle = days.get(f, set()), quiet.get(f, set())
            run, d = 0, until
            while d in got or d in idle:  # days without service are passed over (stays.quiet_days)
                run, d = run + (d in got), d - timedelta(days=1)
            opened = stays.gate_opens(got, idle)
            gate = f'open since {opened}' if opened else f'opens {today + timedelta(days=stays.GATE_DAYS - run)} if all count'
            c = counts.get(f, Counter())
            self.stdout.write(f'{f:<10} {len(got):>4} {run:>2}/{stays.GATE_DAYS}  {gate:<30} {c["sure"]:>5} {c["likely"]:>6} {c["depot"]:>6}')
        self.stdout.write(f'\n"sure" needs at least {stays.SURE_DAYS} observed days of the same kind (workday, Saturday, Sunday), '
                          'so weekends take a few weeks longer than workdays. Live check: manage.py stay_accuracy.')
        if not lines:
            return
        try:
            routes = sources.routes.get().value
        except Exception:  # noqa: BLE001 - names are a nicety
            routes = {}
        per_route: dict[tuple, Counter] = defaultdict(Counter)
        for r in rows:
            if r['feed'] in feeds:
                per_route[(r['feed'], r['route_id'])][r['level'] or r['origin']] += 1
        if not per_route:
            self.stdout.write('\nNo lines learned yet.')
            return
        name = lambda r: (routes.get(r) or {}).get('shortName') or r
        for f in feeds:
            mine = sorted((key for key in per_route if key[0] == f), key=lambda key: (name(key[1]).zfill(6), key[1]))
            if not mine:
                continue
            self.stdout.write(f'\n{f}: {len(mine)} lines   {"sure":>5} {"likely":>6} {"depot":>6}')
            for key in mine:
                c = per_route[key]
                self.stdout.write(f'  {name(key[1]):<8} {key[1]:<24} {c["sure"]:>5} {c["likely"]:>6} {c["depot"]:>6}')
        self.stdout.write('\nOne line departure by departure: manage.py vehicle_blocks <line> [--kind workday|saturday|sunday]')
