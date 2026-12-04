"""Housekeeping for tables that only grow.

`ojpp_common_vehiclelocation` (OJPP's own position history, written by `adapter_lpp` every few seconds) is read by
nothing in KamGre, yet it was 2.9 GB and went into each nightly dump. Julian (4 Dec 2026): keep a 30-day window and
delete older rows nightly (server/nightly.sh runs `prune_vehicle_locations`).
"""
import time
from datetime import datetime, timedelta, timezone as dt_timezone
from typing import Callable, Optional

from ojpp_common.models import StopTimeInstance, VehicleLocation

KEEP_DAYS = 30
BATCH = 20000


def prune_vehicle_locations(keep_days: int = KEEP_DAYS, batch: int = BATCH, max_seconds: Optional[float] = None,
                            now: Optional[datetime] = None, clock: Callable[[], float] = time.monotonic) -> int:
    """Deletes position rows older than `keep_days`, `batch` rows per statement (short transactions, small WAL
    bursts), and stops after `max_seconds` (the rest goes the next night). Returns the number deleted."""
    cutoff = (now or datetime.now(dt_timezone.utc)) - timedelta(days=keep_days)
    started, deleted = clock(), 0
    while max_seconds is None or clock() - started < max_seconds:
        ids = list(VehicleLocation.objects.filter(time__lt=cutoff).order_by('time').values_list('pk', flat=True)[:batch])
        if not ids:
            break
        # A raw delete skips Django's cascade: the stop-time instances that point at these rows (OJPP's own) go first.
        StopTimeInstance.objects.filter(vehicle_location_id__in=ids)._raw_delete(StopTimeInstance.objects.db)
        VehicleLocation.objects.filter(pk__in=ids)._raw_delete(VehicleLocation.objects.db)
        deleted += len(ids)
    return deleted
