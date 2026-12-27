#!/usr/bin/env python3
"""The test copy's stand-in for systemd: runs the server's own units (deploy/oracle/systemd) with its own database,
cache and proxy, and answers the `systemctl` the server's scripts call. Runs as root inside the copy only."""
import json
import os
import pwd
import shlex
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
from pathlib import Path

DEPLOY = Path('/opt/prestop/deploy')
ENV_FILE = Path('/etc/prestop/prestop.env')
CONTROL = '/run/testcopy/control.sock'
REPLAY = 'http://127.0.0.1:8900'
LOGS = Path('/var/log/testcopy')  # an image of its own (inside.sh)
CADDY = str(Path(os.environ.get('ROOT', '/srv/kamgre-testcopy')) / 'server-caddy' / 'caddy')  # testcopy.sh fetches it
LONG_RUNNING = ('prestop-web', 'prestop-collector', 'prestop-push', 'prestop-ingest')
STOP_ORDER = ('caddy', 'bridge', 'prestop-web', 'prestop-collector', 'prestop-push', 'prestop-ingest', 'replay', 'redis-server')
# The drop-ins update.sh installs over the package units, by the file's name in deploy/oracle/systemd.
DROPINS = {'caddy': ('egress-hold.conf', 'caddy-restart.conf'), 'postgresql': ()}


def log(*parts):
    print(time.strftime('%F %T'), 'supervisor:', *parts, flush=True)


def parse_unit(text: str, wanted: str = 'Service') -> dict:
    """One section of a unit file: key -> value; repeated keys become a list, `\\` continues a line."""
    service, section, pending = {}, None, ''
    for raw in text.splitlines():
        line = pending + raw.strip()
        if line.endswith('\\'):
            pending = line[:-1].rstrip() + ' '
            continue
        pending = ''
        if not line or line[0] in '#;':
            continue
        if line.startswith('['):
            section = line.strip('[]')
            continue
        if section != wanted or '=' not in line:
            continue
        key, value = line.split('=', 1)
        if key in service:
            service[key] = [*([service[key]] if isinstance(service[key], str) else service[key]), value]
        else:
            service[key] = value
    return service


def dropin(name: str, section: str = 'Service') -> dict:
    """What the installed drop-ins of a package unit add to one of its sections."""
    merged = {}
    for file in DROPINS.get(name, ()):
        path = DEPLOY / 'systemd' / file
        if path.exists():
            merged.update(parse_unit(path.read_text(), section))
    return merged


def condition_met(path: str) -> bool:
    """A ConditionPathExists= value; `!` in front means the file must not be there."""
    return not path or os.path.exists(path.lstrip('!')) != path.startswith('!')


def parse_env(text: str) -> dict:
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith('#') and '=' in line:
            key, value = line.split('=', 1)
            values[key] = value.strip().strip('"')
    return values


def expand(command: str, env: dict) -> list:
    """An ExecStart line as systemd would split it, with ${VAR} from the unit's environment."""
    for key, value in env.items():
        command = command.replace('${%s}' % key, value)
    return shlex.split(command.lstrip('-+@'))


def as_user(user: str, command: list) -> list:
    """The command as that user, without capabilities or a way to get them back."""
    if not user or user == 'root':
        return command
    group = pwd.getpwnam(user).pw_gid
    return ['setpriv', f'--reuid={user}', f'--regid={group}', '--init-groups', '--no-new-privs', '--inh-caps=-all',
            '--bounding-set=-all', '--', *command]


def base_env(user: str = 'root') -> dict:
    return {'PATH': '/run/testcopy/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin', 'LANG': 'C.UTF-8',
            'HOME': pwd.getpwnam(user).pw_dir}


def run(command: list, user: str = 'root', env: dict = None, cwd: str = '/', check: bool = True, **kwargs):
    return subprocess.run(as_user(user, command), env={**base_env(user), **(env or {})}, cwd=cwd, check=check, **kwargs)


class Service:
    def __init__(self, name, command, user='root', env=None, cwd='/', restart='no', restart_sec=1.0, stop_timeout=25,
                 condition=''):
        self.condition = condition
        self.name, self.command, self.user, self.env, self.cwd = name, command, user, env or {}, cwd
        self.restart, self.restart_sec, self.stop_timeout = restart, restart_sec, stop_timeout
        self.process, self.wanted, self.restarts, self.since, self.due = None, False, 0, 0.0, 0.0

    @property
    def active(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def start(self):
        if not self.active and not condition_met(self.condition):  # as systemd: the start does nothing
            self.wanted = False
            log(f'{self.name} not started: condition {self.condition} not met')
            return
        self.wanted, self.due = True, 0.0
        if self.active:
            return
        out = open(LOGS / f'{self.name}.log', 'ab')
        self.process = subprocess.Popen(as_user(self.user, self.command), env={**base_env(self.user), **self.env}, cwd=self.cwd,
                                        stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True)
        out.close()
        self.since = time.time()
        log(f'{self.name} started (pid {self.process.pid})')

    def signal(self, sig: int, main_only: bool = False):
        if self.active:
            (os.kill if main_only else os.killpg)(self.process.pid, sig)

    def reap(self):
        """As systemd does with a unit's control group: nothing the main process started outlives it."""
        if self.process:
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def stop(self):
        self.wanted = False
        if not self.active:
            self.reap()
            return
        self.signal(signal.SIGTERM)
        try:
            self.process.wait(self.stop_timeout)
        except subprocess.TimeoutExpired:
            log(f'{self.name} did not stop in {self.stop_timeout} s; killed')
            self.signal(signal.SIGKILL)
            self.process.wait(10)
        self.reap()

    def watch(self):
        """Restarts it as the unit's Restart= says, after RestartSec."""
        if not self.wanted or self.active:
            return
        code = self.process.returncode if self.process else 0
        if self.restart == 'always' or (self.restart == 'on-failure' and code != 0):
            if not self.due:
                self.reap()
                self.due = time.time() + self.restart_sec
                log(f'{self.name} ended (status {code}); restarting in {self.restart_sec:g} s')
            elif time.time() >= self.due:
                self.restarts += 1
                self.start()
        else:
            self.wanted = False
            self.reap()
            log(f'{self.name} ended (status {code})')


class Postgres:
    """The copy's own cluster, set up as bootstrap.sh sets up the server's: 18/main on :5432."""
    name, restarts = 'postgresql', 0

    def command(self, *args, check=True):
        return run(['pg_ctlcluster', '18', 'main', *args], check=check)

    @property
    def active(self) -> bool:
        return run(['pg_isready', '-q', '-h', '/run/postgresql', '-p', '5432'], check=False).returncode == 0

    def start(self):
        if not self.active:
            self.command('start')

    def stop(self):
        if self.active:
            self.command('stop', '--', '-m', 'fast')

    def watch(self):
        pass

    def prepare(self, root: Path):
        data = Path('/var/lib/postgresql/18/main/PG_VERSION')
        fresh = not data.exists()
        if fresh:
            if Path('/etc/postgresql/18/main').exists():
                shutil.rmtree('/etc/postgresql/18/main')  # config without data: an earlier disk image
            run(['pg_createcluster', '18', 'main', '--port', '5432'])
        shutil.copyfile(DEPLOY / 'postgres' / 'prestop.conf', '/etc/postgresql/18/main/conf.d/prestop.conf')
        os.chmod('/etc/postgresql/18/main/conf.d/prestop.conf', 0o644)
        self.start()
        if (root / '.database-ready').exists():
            return
        dump = root / 'dump' / 'dev.dump'
        log('restoring the copy of the development data (a few minutes)')
        psql = ['psql', '-p', '5432', '-v', 'ON_ERROR_STOP=1', '-qtA']
        if not run([*psql, '-c', "SELECT 1 FROM pg_roles WHERE rolname='prestop'"], 'postgres', capture_output=True, text=True).stdout.strip():
            run(['createuser', '-p', '5432', 'prestop'], 'postgres')
        run(['dropdb', '-p', '5432', '--if-exists', 'prestop'], 'postgres')
        run(['createdb', '-p', '5432', '-O', 'prestop', 'prestop'], 'postgres')
        run([*psql, '-d', 'prestop', '-c', 'CREATE EXTENSION IF NOT EXISTS postgis; CREATE EXTENSION IF NOT EXISTS hstore; '
                                           'CREATE EXTENSION IF NOT EXISTS pg_prewarm;'], 'postgres')
        with dump.open('rb') as source:
            run(['pg_restore', '-p', '5432', '-d', 'prestop', '--no-owner', '--no-comments', '--role=prestop', '--exit-on-error'],
                'postgres', stdin=source)
        (root / '.database-ready').touch()
        (root / '.seeded').unlink(missing_ok=True)
        dump.unlink()


class Supervisor:
    def __init__(self, root: Path, mode: str):
        self.root, self.mode = root, mode
        self.services, self.units = {}, {}
        self.postgres = Postgres()
        self.lock = threading.RLock()
        self.done = threading.Event()
        self.watchdog_next = time.time() + 300  # prestop-watchdog.timer: OnBootSec=5min, then every 2 min
        # The timers update.sh enables. Only the watchdog's runs by itself here; the others only say whether they are on.
        self.timers = {p.stem for p in (DEPLOY / 'systemd').glob('*.timer') if p.stem != 'prestop-szsite-guard'}

    # -- settings ----------------------------------------------------------------------------------------------------
    def write_env(self):
        """/etc/prestop/prestop.env from the server's template, as bootstrap.sh writes it; what differs is below."""
        if ENV_FILE.exists() and 'PRESTOP_VAPID_PRIVATE_KEY=' in ENV_FILE.read_text():
            return
        text = (DEPLOY / 'server' / 'prestop.env.template').read_text()
        text = text.replace('__SECRET_KEY__', os.urandom(32).hex()).replace('__DOMAIN__', 'kamgre.test')
        text = text.replace('DJANGO_SETTINGS_MODULE=prestop_production', 'DJANGO_SETTINGS_MODULE=prestop_testcopy')
        text = text.replace('PYTHONPATH=/opt/prestop/deploy/django', 'PYTHONPATH=/opt/prestop/deploy/django:/opt/testcopy')
        text += f'\n# Test copy only: where outside requests go (testcopy/replay.py).\nTESTCOPY_REPLAY={REPLAY}\n'
        ENV_FILE.write_text(text)
        shutil.chown(ENV_FILE, 'root', 'prestop')
        os.chmod(ENV_FILE, 0o640)
        # Its own throwaway Web Push keys, made as update.sh makes them; no real key is ever copied.
        keys = self.manage('vapid_keys', capture_output=True, text=True).stdout
        ENV_FILE.write_text(text + keys)

    def env(self) -> dict:
        return parse_env(ENV_FILE.read_text())

    def manage(self, *args, **kwargs):
        return run(['/opt/prestop/venv/bin/python', 'manage.py', *args], 'prestop', env=self.env(), cwd='/opt/prestop/app', **kwargs)

    # -- services ----------------------------------------------------------------------------------------------------
    def unit(self, name: str) -> dict:
        return parse_unit((DEPLOY / 'systemd' / f'{name}.service').read_text())

    def from_unit(self, name: str) -> Service:
        unit, env = self.unit(name), self.env()
        sec = unit.get('RestartSec', '100ms')
        seconds = float(sec[:-2]) / 1000 if sec.endswith('ms') else float(sec.rstrip('s'))
        return Service(name, expand(unit['ExecStart'], env), user=unit.get('User', 'root'), env=env,
                       cwd=unit.get('WorkingDirectory', '/'), restart=unit.get('Restart', 'no'), restart_sec=seconds)

    def oneshot(self, name: str) -> int:
        """A timer's unit, run once when asked (backup, watchdog, the night jobs)."""
        unit, env = self.unit(name), self.env()
        if 'RuntimeDirectory' in unit:
            Path('/run', unit['RuntimeDirectory']).mkdir(exist_ok=True)
        with open(LOGS / f'{name}.log', 'ab') as out:
            code = run(expand(unit['ExecStart'], env), unit.get('User', 'root'), env=env if 'EnvironmentFile' in unit else None,
                       cwd=unit.get('WorkingDirectory', '/'), check=False, stdout=out, stderr=out).returncode
        log(f'{name} ran (status {code})')
        return code

    def define(self):
        root = self.root
        redis = Path('/etc/redis/redis.conf')
        if '# prestop' not in redis.read_text():
            # bootstrap.sh's block, word for word.
            with redis.open('a') as conf:
                conf.write('# prestop: cache only, bounded, no snapshots\nmaxmemory 512mb\nmaxmemory-policy allkeys-lru\nsave ""\n')
        Path('/etc/caddy').mkdir(exist_ok=True)
        shutil.copyfile(DEPLOY / 'caddy' / 'Caddyfile', '/etc/caddy/Caddyfile')
        os.chmod('/etc/caddy/Caddyfile', 0o644)
        replay = ['/opt/prestop/venv/bin/python', '/opt/testcopy/replay.py', 'serve', '--listen', '127.0.0.1:8900',
                  '--recordings', str(root / 'recordings'), '--log', str(LOGS / 'replay/replay.log')]
        if self.mode == 'record':
            replay += ['--recorder', str(root / 'record/recorder.sock')]
        caddy = dropin('caddy')
        self.services = {
            'redis-server': Service('redis-server', ['redis-server', '/etc/redis/redis.conf', '--daemonize', 'no', '--supervised', 'no',
                                                     '--dir', '/var/lib/redis', '--logfile', ''], user='redis', restart='always'),
            'replay': Service('replay', replay, user='prestop', restart='always'),
            # The package's caddy.service has no Restart=: what the bundle's drop-ins add is all there is.
            'caddy': Service('caddy', [CADDY, 'run', '--config', '/etc/caddy/Caddyfile'], user='caddy',
                             env={'XDG_DATA_HOME': '/var/lib/caddy', 'XDG_CONFIG_HOME': '/var/lib/caddy'},
                             restart=caddy.get('Restart', 'no'), restart_sec=float(caddy.get('RestartSec', '0.1').rstrip('s')),
                             condition=dropin('caddy', 'Unit').get('ConditionPathExists', '')),
            'bridge': Service('bridge', ['socat', f'UNIX-LISTEN:{root}/run/proxy.sock,fork,mode=666,unlink-early', 'TCP:127.0.0.1:80'],
                              user='nobody', restart='always'),
        }
        for name in LONG_RUNNING:
            self.services[name] = self.from_unit(name)

    def seed(self):
        """First start only: the server's state files, and invented push rows so a backup has something to lose."""
        for item in (self.root / 'seed').iterdir():
            target = Path('/var/lib/prestop') / item.name
            if item.name != '.ready' and not target.exists():
                (shutil.copytree if item.is_dir() else shutil.copyfile)(item, target)
        run(['chown', '-R', 'prestop:prestop', '/var/lib/prestop'])
        if (self.root / '.seeded').exists():
            return
        self.manage('shell', '-c', (
            'from datetime import timedelta; from django.utils import timezone\n'
            'from prestop_push.models import PushSubscription as S, Watch as W\n'
            'later = timezone.now() + timedelta(days=3650)\n'
            'for i in range(25):\n'
            '    s, _ = S.objects.get_or_create(endpoint=f"https://push.invalid/testcopy/{i}", defaults={"p256dh": "x" * 87, "auth": "y" * 22})\n'
            '    W.objects.get_or_create(subscription=s, client_id=f"testcopy-{i}", defaults={"kind": "departure", "notify_at": later,\n'
            '        "title": "Invented reminder", "body": "Test copy row", "url": "/", "expires_at": later})\n'))
        (self.root / '.seeded').touch()

    def boot(self):
        for name, mode in (('prestop', 0o755), ('static', 0o755), ('media', 0o750), ('gtfs', 0o750), ('tmp', 0o750), ('traffic', 0o755),
                           ('sz-timetables', 0o750)):
            path = Path('/var/lib/prestop') if name == 'prestop' else Path('/var/lib/prestop', name)
            path.mkdir(exist_ok=True)
            os.chmod(path, mode)
            shutil.chown(path, 'prestop', 'prestop')
        shutil.chown('/var/backups/prestop', 'prestop', 'prestop')
        os.chmod('/var/backups/prestop', 0o750)
        (LOGS / 'replay/replay.log').unlink(missing_ok=True)  # `check` counts this run's answers only
        self.postgres.prepare(self.root)
        self.write_env()
        self.define()
        self.services['redis-server'].start()
        self.services['replay'].start()
        log('migrating and collecting static files, as update.sh does')
        self.manage('migrate', '--noinput', '-v', '0')
        self.manage('collectstatic', '--noinput', '-v', '0')
        self.seed()
        for name in (*LONG_RUNNING, 'caddy', 'bridge'):
            self.services[name].start()
        deadline = time.time() + 180
        while run(['curl', '-fsS', '-m', '30', '-o', '/dev/null', 'http://127.0.0.1/api/v1/health'], check=False).returncode != 0:
            if time.time() > deadline:
                raise RuntimeError('the API did not answer through Caddy within 3 minutes')
            time.sleep(2)

    # -- systemctl ---------------------------------------------------------------------------------------------------
    def find(self, unit: str):
        name = unit.removesuffix('.service')
        if name in ('postgresql', 'postgresql@18-main'):
            return self.postgres
        return self.services.get(name)

    def systemctl(self, args: list) -> tuple:
        """(exit status, output) for the verbs the server's scripts and O4's tests use."""
        options = [a for a in args if a.startswith('-')]
        words = [a for i, a in enumerate(args) if not a.startswith('-') and args[i - 1:i] != ['-s']]
        verb, units = (words[0], words[1:]) if words else ('', [])
        if verb == 'shutdown':
            self.done.set()
            return 0, 'stopping'
        if verb == 'status':
            rows = [self.postgres, *self.services.values()]
            return 0, '\n'.join(f'{s.name:20} {"active" if s.active else "inactive":9} restarts {s.restarts}' for s in rows)
        if verb in ('daemon-reload', 'enable', 'disable', 'reset-failed'):
            return 0, ''
        out, code = [], 0
        for unit in units:
            if unit.endswith('.timer'):
                name = unit.removesuffix('.timer')
                if not (DEPLOY / 'systemd' / unit).exists():
                    out.append(f'Unit {unit} is not part of the test copy.')
                    code = 5
                elif verb in ('start', 'restart'):
                    self.timers.add(name)
                elif verb == 'stop':
                    self.timers.discard(name)
                elif verb == 'is-active':
                    out.append('active' if name in self.timers else 'inactive')
                    code = code if name in self.timers else 3
                continue
            service = self.find(unit)
            name = unit.removesuffix('.service')
            if service is None:
                if (DEPLOY / 'systemd' / f'{name}.service').exists() and verb == 'start' and name != 'cloudflared':
                    code = max(code, self.oneshot(name))
                elif verb == 'is-active':
                    out.append('inactive')
                    code = 3
                elif verb == 'stop' and (DEPLOY / 'systemd' / f'{name}.service').exists():
                    continue  # a timer's unit that is not running
                elif name != 'cloudflared':  # there is no tunnel in the copy
                    out.append(f'Unit {unit} is not part of the test copy.')
                    code = 5
                continue
            with self.lock:
                if verb in ('start', 'restart', 'reload-or-restart', 'try-restart'):
                    if verb != 'start':
                        service.stop()
                    service.start()
                elif verb == 'stop':
                    service.stop()
                elif verb == 'kill' and service is not self.postgres:
                    number = args[args.index('-s') + 1] if '-s' in args else 'TERM'
                    service.signal(getattr(signal, f'SIG{number.removeprefix("SIG")}'),
                                   main_only=any(o in ('--kill-whom=main', '--kill-who=main') for o in options))
                elif verb == 'is-active':
                    out.append('active' if service.active else 'inactive')
                    code = code if service.active else 3
                else:
                    return 1, f'the test copy does not know `systemctl {verb}`'
        return code, '\n'.join(out) if '-q' not in options and '--quiet' not in options else ''

    def serve_control(self):
        supervisor = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                try:
                    code, out = supervisor.systemctl(json.loads(self.rfile.readline()))
                except Exception as error:  # a failed command must answer, not hang its caller
                    code, out = 1, f'{type(error).__name__}: {error}'
                self.wfile.write(json.dumps({'code': code, 'out': out}).encode() + b'\n')

        server = socketserver.ThreadingUnixStreamServer(CONTROL, Handler)
        server.daemon_threads = True
        os.chmod(CONTROL, 0o600)
        threading.Thread(target=server.serve_forever, daemon=True).start()

    def loop(self):
        while not self.done.wait(0.5):
            with self.lock:
                for service in self.services.values():
                    service.watch()
            if time.time() >= self.watchdog_next and 'prestop-watchdog' in self.timers:
                self.watchdog_next = time.time() + 120
                threading.Thread(target=self.oneshot, args=('prestop-watchdog',), daemon=True).start()

    def shutdown(self):
        log('stopping')
        with self.lock:
            for name in STOP_ORDER:
                if name in self.services:
                    self.services[name].stop()
            self.postgres.stop()


def main():
    root = Path(os.environ['ROOT'])
    # Never outside a copy: this creates users' databases and writes under /etc.
    if socket.gethostname() != 'kamgre-testcopy' or not (root / '.kamgre-testcopy').exists():
        sys.exit('supervisor.py runs only inside the test copy (testcopy.sh start)')
    supervisor = Supervisor(root, os.environ.get('MODE', 'replay'))
    signal.signal(signal.SIGTERM, lambda *_: supervisor.done.set())
    try:
        supervisor.boot()
        supervisor.serve_control()
        (root / 'run' / 'ready').touch()
        log('ready')
        supervisor.loop()
    except BaseException:
        # The services' logs live on the log image: show their ends where `start` can read them.
        for path in sorted([*LOGS.glob('*.log'), *LOGS.glob('postgresql/*.log')]):
            print(f'--- {path.name}', *path.read_text(errors='replace').splitlines()[-8:], sep='\n', flush=True)
        raise
    finally:
        supervisor.shutdown()


if __name__ == '__main__':
    main()
