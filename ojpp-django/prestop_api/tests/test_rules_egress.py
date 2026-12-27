"""The monthly ceiling on outbound data (deploy/oracle/server/egress-guard.sh): see tests/rules.py.

The script runs on a copy of itself whose files are in a temporary folder, with the clock, the network counter and
systemctl played by the test: nothing of this computer is read or changed."""
import os
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest import skipUnless

from django.test import SimpleTestCase
from hypothesis import example, given
from hypothesis import strategies as st

from .rules import cases

SCRIPT = Path(__file__).resolve().parents[3] / 'deploy' / 'oracle' / 'server' / 'egress-guard.sh'
STUBS = {
    'ip': 'echo "default via 10.0.0.1 dev eth0"',
    'vnstat': 'exit 1',  # no count of its own here: the script's count of the kernel's counter is what is tried
    'systemctl': 'verb=$1; shift; for unit in "$@"; do echo "$verb" > "$BOX/unit-$unit"; done',
    'date': 'for a in "$@"; do case "$a" in -d|-r) exec /bin/date "$@";; esac; done; exec /bin/date -d "@$NOW" "$@"',
}


class Server:
    def __init__(self, box: Path, limit):
        self.box, self.boot, self.counter = box, 0, 0
        (box / 'bin').mkdir()
        (box / 'net' / 'eth0' / 'statistics').mkdir(parents=True)
        for name, body in STUBS.items():
            (box / 'bin' / name).write_text(f'#!/bin/sh\n{body}\n', encoding='utf-8', newline='\n')
            (box / 'bin' / name).chmod(0o755)
        (box / 'env').write_text('' if limit is None else f'EGRESS_LIMIT_GB={limit}\n', encoding='utf-8')
        script = SCRIPT.read_text(encoding='utf-8')
        for real, mine in (('STATE=/var/lib/prestop', f'STATE={box}'), ('/etc/prestop/prestop.env', f'{box}/env'),
                           ('/sys/class/net/', f'{box}/net/'), ('/proc/sys/kernel/random/boot_id', f'{box}/boot')):
            assert real in script, real
            script = script.replace(real, mine)
        (box / 'guard.sh').write_text(script, encoding='utf-8', newline='\n')

    def run(self, now: float, sent_gb: int, rebooted: bool):
        if rebooted:
            self.boot, self.counter = self.boot + 1, 0
        self.counter += sent_gb * 1_000_000_000
        (self.box / 'boot').write_text(f'boot{self.boot}\n', encoding='utf-8')
        (self.box / 'net' / 'eth0' / 'statistics' / 'tx_bytes').write_text(f'{self.counter}\n', encoding='utf-8')
        subprocess.run(['bash', str(self.box / 'guard.sh')], check=True, capture_output=True, timeout=30,
                       env={'PATH': f'{self.box}/bin:{os.environ["PATH"]}', 'BOX': str(self.box), 'NOW': str(int(now))})

    def public(self) -> bool:
        down = any((self.box / f'unit-{u}').exists() and (self.box / f'unit-{u}').read_text().strip() == 'stop' for u in ('caddy', 'cloudflared'))
        return not down and not (self.box / 'traffic' / 'stopped').exists()


@skipUnless(SCRIPT.exists() and shutil.which('bash') and os.name == 'posix', 'needs bash and the deploy folder')
class CeilingRules(SimpleTestCase):
    # Once a month's outbound data reaches the ceiling, never above 9,000 GB whatever is set, the public server stays
    # stopped until the next month, through reboots and even if the count is lost after that; below it, it serves.
    @cases(40)
    @given(st.sampled_from([None, 500, 8000, 9000, 9999, 40000]),
           st.lists(st.tuples(st.integers(60, 12 * 86400), st.sampled_from([0, 1, 400, 600, 3000, 4999, 7999, 8000, 8999, 9000, 9500]), st.booleans(), st.booleans()), min_size=1, max_size=7))
    @example(40000, [(60, 9500, False, False)])  # a setting above the free allowance is not believed
    def test_a_month_never_passes_its_ceiling(self, limit, steps):
        ceiling = min(limit or 8000, 9000)
        now = datetime(2027, 1, 20, tzinfo=timezone.utc).timestamp()
        sent: dict = {}
        over: set = set()
        with tempfile.TemporaryDirectory() as box:
            server = Server(Path(box), limit)
            for passed, gigabytes, rebooted, lost in steps:
                now += passed
                month = datetime.fromtimestamp(now, timezone.utc).strftime('%Y-%m')
                sent[month] = sent.get(month, 0) + gigabytes
                if lost and month in over:  # the script's own count is gone; before the ceiling vnstat would be the second count
                    (Path(box) / 'egress-counter').unlink(missing_ok=True)
                server.run(now, gigabytes, rebooted)
                if sent[month] >= ceiling:
                    over.add(month)
                self.assertEqual(server.public(), month not in over, (month, sent[month], ceiling))
