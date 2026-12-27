"""`testcopy.sh check`, inside the copy: nothing real can be reached from here, and it fails when something can."""
import os
import socket
import subprocess
import sys
from pathlib import Path

failures = []


def expect(ok: bool, what: str, detail: str = ''):
    print(f'  {"ok  " if ok else "FAIL"} {what}{f" ({detail})" if detail else ""}')
    if not ok:
        failures.append(what)


def out(*command) -> str:
    return subprocess.run(command, capture_output=True, text=True, timeout=30).stdout.strip()


def cannot_connect(host: str, port: int, what: str):
    try:
        with socket.create_connection((host, port), timeout=5):
            expect(False, f'no connection to {what}', f'{host}:{port} CONNECTED')
    except OSError as error:
        expect(True, f'no connection to {what}', f'{host}:{port}: {error.strerror or type(error).__name__}')


def main() -> int:
    links = [line.split(':')[1].strip().split('@')[0] for line in out('ip', '-o', 'link').splitlines()]
    up = [name for name in links if name == 'lo' or 'UP' in out('ip', '-o', 'link', 'show', name)]
    expect(up == ['lo'], 'the only network interface that is up is loopback', ', '.join(up))
    routes = out('ip', 'route') + out('ip', '-6', 'route', 'show', 'default')
    expect(not routes, 'there is no route out', routes[:80])

    for name in ('api.kamgre.si', 'www.kamgre.si', 'otp1.ojpp-gateway.derp.si'):
        try:
            socket.getaddrinfo(name, 443)
            expect(False, f'{name} does not resolve')
        except OSError:
            expect(True, f'{name} does not resolve')
    for address in os.environ.get('ADDRESSES', '').split():
        cannot_connect(address, 443, 'production or a source by address')
    cannot_connect('1.1.1.1', 443, 'the internet')
    cannot_connect('10.255.255.254', 53, "WSL's name server")
    if os.environ.get('GATEWAY'):
        cannot_connect(os.environ['GATEWAY'], 445, 'the Windows host')

    for folder in ('/', '/usr', '/usr/local/bin', '/srv'):
        probe = Path(folder, '.testcopy-write-probe')
        try:
            probe.touch(exist_ok=False)
            probe.unlink()
            expect(False, f"WSL's {folder} is read-only", 'a file could be written')
        except OSError as error:
            expect(True, f"WSL's {folder} is read-only", error.strerror)

    cannot_connect('127.0.0.1', 5433, "the development database (TCP)")
    for path in ('/run/postgresql/.s.PGSQL.5433', '/var/lib/postgresql/18/prestop', '/etc/postgresql/18/prestop'):
        expect(not Path(path).exists(), f'the development database is not visible: {path}')
    info = out('redis-cli', '-p', '6379', 'info', 'server')
    run_id = next((line.split(':', 1)[1].strip() for line in info.splitlines() if line.startswith('run_id')), '')
    expect(bool(run_id) and run_id != os.environ.get('DEV_REDIS_RUN_ID'), 'the Redis on :6379 is the copy\'s own, not the development one')

    mounts = [line.split()[4] for line in Path('/proc/self/mountinfo').read_text().splitlines()]
    drives = [m for m in mounts if m.startswith('/mnt/')]
    expect(not drives, 'no Windows drive is mounted, not even under the cover', ' '.join(drives))
    for folder in ('/mnt', '/home', '/root'):
        expect(not any(Path(folder).iterdir()), f'{folder} is empty (no Windows drives, no home folders)')
    expect(not Path('/run/WSL').exists(), "there is no Windows interop socket (/run/WSL)")
    program = Path(os.environ.get('ROOT', '/nowhere'), 'run', 'whoami.exe')
    if program.exists():
        try:
            result = subprocess.run([str(program)], capture_output=True, text=True, timeout=20)
            expect(result.returncode != 0, 'a Windows program cannot be started', f'exit {result.returncode}')
        except (OSError, subprocess.TimeoutExpired) as error:
            expect(True, 'a Windows program cannot be started', type(error).__name__)
    else:
        expect(False, 'a Windows program cannot be started', 'no test program was copied in')

    # The server's own HTTP library, with and without the replay: our production is refused, everything else has no way out.
    sys.path.insert(0, '/opt/testcopy')
    import requests
    try:
        requests.get('https://api.kamgre.si/api/v1/health', timeout=5)
        expect(False, "the server's HTTP library cannot reach production")
    except requests.RequestException as error:
        expect(True, "the server's HTTP library cannot reach production", type(error).__name__)
    import testcopy_outbound
    testcopy_outbound.install('http://127.0.0.1:8900')
    answer = requests.get('https://api.kamgre.si/api/v1/health', timeout=10)
    expect(answer.status_code == 403, 'the replay refuses production', f'status {answer.status_code}')
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())
