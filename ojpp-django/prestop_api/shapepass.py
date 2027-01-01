"""The trains' shapes pass after a deploy that changed the track files or how lines are worked out, so lines are on the
track within the hour and not only after the night's pass (prestop-shapes.timer): the delay collector starts it in a
process of its own (`railtrack.computing` holds for a whole process, and it must not slow the polls)."""
import logging
import subprocess
import sys
import time
from pathlib import Path

from django.core.cache import cache

from . import railtrack

logger = logging.getLogger(__name__)

TIMEOUT = 2 * 3600.0  # s: a pass that takes longer is stopped; what it stored stays
AGAIN = 3600.0        # s: how soon a pass that failed (the timetable unreachable) is tried again
LATER = 300.0         # s: how soon to look again when it could not be started
MEMORY = 4 * 1024**3  # bytes: free before a pass starts, and the most address space it may take (a cold one: 2.3 GB)
_state: dict = {'process': None, 'started': 0.0, 'next': 0.0, 'done': False}


def _available() -> int | None:
    """Free memory in bytes (Linux); None where it cannot be told."""
    try:
        with open('/proc/meminfo', encoding='ascii') as f:
            return next(int(line.split()[1]) * 1024 for line in f if line.startswith('MemAvailable:'))
    except (OSError, StopIteration, ValueError):
        return None


def poll(now: float | None = None) -> str | None:
    """Called on every collector poll; what happened, if anything did."""
    now = now or time.time()
    process = _state['process']
    if process is not None:
        code = process.poll()
        if code is None:
            if now - _state['started'] <= TIMEOUT:
                return None
            process.kill()
            _state['process'] = None
            return 'stopped after %d s' % TIMEOUT
        _state['process'] = None
        return 'done' if code == 0 else f'failed ({code})'
    if _state['done'] or now < _state['next']:
        return None
    _state['next'] = now + LATER
    if railtrack.passed():
        _state['done'] = True  # the files cannot change under a running process: a deploy restarts it
        return None
    free = _available()
    if free is not None and free < MEMORY:
        logger.warning('train shapes pass not started: %d MB free', free // 1024**2)
        return None
    # Kept in Redis: a collector restarted in the middle (an OOM kill stops the whole service) does not start the pass
    # again at once. By track version, so the next deploy's does not wait for this one's.
    if not cache.add('shapepass:' + railtrack._passed_key(), 1, int(AGAIN) - 60):
        return None
    _state['next'] = now + AGAIN
    _state['process'] = subprocess.Popen(['nice', '-n', '10', 'prlimit', f'--as={MEMORY}', sys.executable, 'manage.py', 'road_shapes', '--rail'],
                                         cwd=str(Path(__file__).resolve().parents[1]))  # where manage.py is
    _state['started'] = now
    return 'started'
