from django.db import models


class TripDelay(models.Model):
    """Reported delays of one trip on one service day, one value per stop already passed.

    Re-polling overwrites a stop's value instead of adding a sample, so frequent feeds
    do not gain weight. Delays come from the provider's GTFS-RT trip updates once the
    stop's event time has passed (quality "observed").
    """
    service_date = models.DateField()
    trip_id = models.CharField(max_length=200)
    route_id = models.CharField(max_length=200)
    operator_id = models.CharField(max_length=100)
    direction = models.CharField(max_length=8)
    stop_delays = models.JSONField(default=dict)  # {"<stopSequence>": delaySeconds}
    # Observed running time between consecutive stops, arrival to arrival:
    # {"<fromStopId>><toStopId>": seconds}. Averaged per route into typical travel times.
    segments = models.JSONField(default=dict)
    canceled = models.BooleanField(default=False)
    first_seen = models.DateTimeField()
    last_seen = models.DateTimeField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=['service_date', 'trip_id'], name='prestop_trip_delay_unique')]
        indexes = [models.Index(fields=['route_id', 'service_date'])]


class CollectorState(models.Model):
    """Last run of a collector, for health and freshness reporting."""
    source = models.CharField(max_length=64, primary_key=True)
    last_success = models.DateTimeField(null=True)
    last_error = models.TextField(blank=True)
    last_attempt = models.DateTimeField(null=True)
    counts = models.JSONField(default=dict)


class VehicleTrip(models.Model):
    """Which vehicle served a trip on a service day, from the vehicle positions feed (see blocks.py).

    `start`/`end` are the scheduled first departure and last arrival in seconds after the service day's
    midnight; `end_delay` is the trip's delay when the vehicle was last seen on it (its delay at the end
    once the trip is over). Kept for KEEP_DAYS days, pruned daily."""
    service_date = models.DateField()
    trip_id = models.CharField(max_length=200)
    vehicle_id = models.CharField(max_length=200)
    route_id = models.CharField(max_length=200)
    block_id = models.CharField(max_length=200, blank=True, default='')
    start = models.IntegerField()
    end = models.IntegerField()
    end_delay = models.IntegerField(null=True)
    # Recorder version 2 (blocks.py): the stop pattern (a timetable change makes a new departure), the delay as
    # the trip set off, and where the vehicle ended and started.
    version = models.SmallIntegerField(default=1)
    pattern = models.CharField(max_length=16, blank=True, default='')
    start_delay = models.IntegerField(null=True)
    first_seen = models.DateTimeField()
    last_seen = models.DateTimeField()
    # How long it stood at each stop, {stopId: seconds}; 0: it drove through (dwell.py, spec 2026-10-18 A5).
    dwell = models.JSONField(default=dict)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['service_date', 'trip_id'], name='prestop_vehicle_trip_unique')]
        indexes = [models.Index(fields=['route_id', 'service_date'], name='prestop_sta_route_i_7c1f2a_idx'),
                   models.Index(fields=['vehicle_id', 'service_date'], name='prestop_sta_vehicle_3b9e4d_idx')]


class VehicleGap(models.Model):
    """What a vehicle did between two trips (blocks.GapTracker): a small summary, not its track. The trip before
    and after are blank where unknown (its first trip of the day, the collector restarted). `idle`: the spots it
    stood still at least blocks.IDLE_SECONDS, [[lat, lon, seconds], ...], from which depots are learned. Kept
    KEEP_DAYS days, like VehicleTrip."""
    service_date = models.DateField()  # the service day of the trip before (else of the trip after)
    vehicle_id = models.CharField(max_length=200)
    after_trip_id = models.CharField(max_length=200, blank=True, default='')
    before_trip_id = models.CharField(max_length=200, blank=True, default='')
    ended = models.DateTimeField()               # last seen on the trip before (or first seen without a trip)
    started = models.DateTimeField(null=True)    # first seen on the trip after; null when the gap expired
    terminus_wait = models.IntegerField(default=0)  # s stood within blocks.TERMINUS_METERS of the trip before's last stop
    max_distance = models.IntegerField(default=0)   # m: farthest from that stop
    seen_polls = models.IntegerField(default=0)     # polls the vehicle was in the feed without a trip
    unseen_polls = models.IntegerField(default=0)   # polls it was missing from the feed
    idle = models.JSONField(default=list)

    class Meta:
        indexes = [models.Index(fields=['vehicle_id', 'service_date'], name='prestop_sta_gap_vehicle_idx'),
                   models.Index(fields=['service_date'], name='prestop_sta_gap_day_idx')]


class RecorderDay(models.Model):
    """How much of a calendar day the vehicle recorder ran (blocks.record): `seconds` covered by polls a minute or
    so apart. Feed '*' is the collector itself; each feed also gets the seconds it had vehicles in the feed. The
    stay-on-the-same-vehicle learning opens only after 7 full days (blocks.gate)."""
    day = models.DateField()
    feed = models.CharField(max_length=64)
    version = models.SmallIntegerField(default=2)
    seconds = models.IntegerField(default=0)
    polls = models.IntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['day', 'feed'], name='prestop_recorder_day_unique')]


class StayDeparture(models.Model):
    """What stays.py learned, each night, about one departure (route + scheduled start + stop pattern) on one kind of
    day: where its vehicle comes from (`origin`: continues after `prev_*`, depot, unknown) and how sure staying on is
    (`level`). Only departures of feeds whose 7-full-days gate is open are written."""
    kind = models.CharField(max_length=8)
    feed = models.CharField(max_length=64)
    route_id = models.CharField(max_length=200)
    start = models.IntegerField()
    pattern = models.CharField(max_length=16)
    origin = models.CharField(max_length=10)
    level = models.CharField(max_length=6, blank=True, default='')  # 'sure', 'likely' or ''
    certainty = models.CharField(max_length=8, blank=True, default='')  # 'sure', 'probably' (stays.tune_probably) or ''
    across = models.BooleanField(default=False)  # the record across stop patterns names the same previous departure: holds under another pattern too, at probably
    prev_route_id = models.CharField(max_length=200, blank=True, default='')
    prev_start = models.IntegerField(null=True)
    prev_pattern = models.CharField(max_length=16, blank=True, default='')
    prev_end = models.IntegerField(null=True)
    days = models.SmallIntegerField(default=0)    # observed days with a known origin
    share = models.FloatField(default=0)          # of them, the share with the top origin
    absorb = models.IntegerField(null=True)       # s of the previous trip's delay the layover takes up (median)
    depot_delay = models.IntegerField(null=True)  # s: the usual start delay on days it came from the depot
    learned_on = models.DateField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=['kind', 'route_id', 'start'], name='prestop_stay_departure_unique')]


class StayCheck(models.Model):
    """The live check (stays.check): yesterday's `sure`/`likely` stays against what the vehicles did, per feed."""
    day = models.DateField()
    feed = models.CharField(max_length=64)
    level = models.CharField(max_length=6)
    hits = models.IntegerField(default=0)
    misses = models.IntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['day', 'feed', 'level'], name='prestop_stay_check_unique')]


class LearnedTime(models.Model):
    """What learned.py learned each night for one route on one kind of day ('workday', 'saturday', 'sunday', or '*'
    for all) in one hour band ('night', 'am', 'day', 'pm', 'eve', or '*'): running times between consecutive stops,
    `segments` {"from>to": [median, q25, q75, samples]}, and dwells, `dwells` {stopId: [mean s (0 s for trips that drove through included), share of trips
    that stood there, samples]}. Only keys with enough samples (learned.MIN_SAMPLES, MIN_FINE_SAMPLES for a kind of
    day or band); the table is rewritten each night."""
    route_id = models.CharField(max_length=200)
    kind = models.CharField(max_length=8)
    band = models.CharField(max_length=5)
    segments = models.JSONField(default=dict)
    dwells = models.JSONField(default=dict)
    learned_on = models.DateField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=['route_id', 'kind', 'band'], name='prestop_learned_time_unique')]


class TrainDay(models.Model):
    """One SŽ train's run on one service day, rolled up at night from TripDelay (rollup.py, `manage.py rollup_stats`):
    delays in seconds against the timetable (max, mean over its reported stations, at its last reported station), the
    share of those stations it passed on time (under rollup.ON_TIME_LATE late), and per station in order
    `stops` [{'id', 'name', 'delay' (None: not reported), 'gained' (s of delay since the previous reported station,
    None at the first reported one or where not reported), 'track' (as announced that day, None: unknown)}].
    Since spec 2026-10-31 H1 also `departure` (scheduled first departure, s after the service day's midnight),
    `canceled` (SŽ canceled the whole run; no delays then) and `replaced` ('none', 'part', 'whole': buses ran instead
    for that much of it that day). `departure` and `replaced` are null where not known (rows rolled up before, a day
    whose plan could not be read); a null is never counted as on time."""
    service_date = models.DateField()
    number = models.CharField(max_length=16)
    category = models.CharField(max_length=8, blank=True, default='')
    route_id = models.CharField(max_length=200)
    trip_id = models.CharField(max_length=200)
    origin = models.CharField(max_length=200, blank=True, default='')
    destination = models.CharField(max_length=200, blank=True, default='')
    max_delay = models.IntegerField(null=True)
    avg_delay = models.IntegerField(null=True)
    final_delay = models.IntegerField(null=True)
    on_time_share = models.FloatField(null=True)
    stops = models.JSONField(default=list)
    departure = models.IntegerField(null=True)
    canceled = models.BooleanField(default=False)  # rows rolled up before H1 left canceled runs out, so False holds
    replaced = models.CharField(max_length=5, null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['service_date', 'number'], name='prestop_train_day_unique')]
        indexes = [models.Index(fields=['number', 'service_date'], name='prestop_sta_train_day_idx')]


class StationDay(models.Model):
    """One railway station on one service day, from that day's TrainDay rows: trains with a reported delay there,
    the share of them on time (under rollup.ON_TIME_LATE late) and their mean delay in seconds. `hours` (spec
    2026-10-31 H3): by the hour of the scheduled time there, {"7": [trains, on time, sum of their delays in s]}; {} on
    rows rolled up before. Since Nov 2026 also bus stops (`mode` 'bus', bus_rollup.py): `trains` then counts the buses
    with a delay recorded there."""
    service_date = models.DateField()
    stop_id = models.CharField(max_length=200)
    mode = models.CharField(max_length=4, default='rail')
    name = models.CharField(max_length=200, blank=True, default='')
    trains = models.IntegerField(default=0)
    on_time_share = models.FloatField(null=True)
    avg_delay = models.IntegerField(null=True)
    hours = models.JSONField(default=dict)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['service_date', 'stop_id', 'mode'], name='prestop_station_day_mode_unique')]
        indexes = [models.Index(fields=['stop_id', 'service_date'], name='prestop_sta_station_day_idx'),
                   models.Index(fields=['mode', 'service_date'], name='prestop_sta_station_mode_idx')]


class TripStops(models.Model):
    """A trip's stops as the planner listed them when the collector first met the trip (collector.ScheduleCache):
    `stops` [[position, stop id, name, scheduled arrival in s after midnight]]. The night's bus rollup maps a recorded
    stop position to its stop with it, without asking the planner again (bus_rollup.py)."""
    trip_id = models.CharField(max_length=200, unique=True)
    route_id = models.CharField(max_length=200)
    mode = models.CharField(max_length=8, blank=True, default='')
    stops = models.JSONField(default=list)
    seen = models.DateField()


class RouteDay(models.Model):
    """One line's measured trips on one service day, every line but SŽ's trains (bus_rollup.py, `rollup_stats`): the
    trips with recorded delays, of them on time (less than aggregation.ON_TIME_LATE late on average, as the line pages
    count a trip) and 5+ min late, the sum of their mean delays (s, the late part) and the worst delay recorded, the
    canceled trips, and `hours` by the hour of the trip's first scheduled departure {"7": [trips, on time, delay sum]}."""
    service_date = models.DateField()
    route_id = models.CharField(max_length=200)
    operator_id = models.CharField(max_length=100, blank=True, default='')
    mode = models.CharField(max_length=8, blank=True, default='')
    name = models.CharField(max_length=60, blank=True, default='')
    origin = models.CharField(max_length=200, blank=True, default='')
    destination = models.CharField(max_length=200, blank=True, default='')
    trips = models.IntegerField(default=0)
    on_time = models.IntegerField(default=0)
    late = models.IntegerField(default=0)
    delay_sum = models.IntegerField(default=0)
    max_delay = models.IntegerField(null=True)
    canceled = models.IntegerField(default=0)
    hours = models.JSONField(default=dict)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['service_date', 'route_id'], name='prestop_route_day_unique')]
        indexes = [models.Index(fields=['route_id', 'service_date'], name='prestop_sta_route_day_idx')]


class TrainLinkDay(models.Model):
    """One day of evidence for train A's set going on as train B (train_stays.py, spec 2026-10-31 H5/H6): A ends at
    the station B starts from, B leaving `gap` s after A's timetable arrival. The delays SŽ reported that day (A at
    its last reported station near the end, B at its first near the start; None: not reported), whether A or B was
    canceled or replaced by buses (the day says nothing then), and the level the pair had that morning (the live
    check: a `sure` that a day contradicts caps the pair)."""
    day = models.DateField()
    from_number = models.CharField(max_length=16)
    to_number = models.CharField(max_length=16)
    station = models.CharField(max_length=200)        # B's first stop id
    station_name = models.CharField(max_length=200, blank=True, default='')
    arrival = models.IntegerField()                   # A's timetable arrival, s after the service day's midnight
    departure = models.IntegerField()                 # B's timetable departure
    from_delay = models.IntegerField(null=True)
    to_delay = models.IntegerField(null=True)
    skipped = models.CharField(max_length=16, blank=True, default='')  # 'canceled', 'replaced', 'class' or ''
    level = models.CharField(max_length=6, blank=True, default='')     # what TrainStay said that day

    class Meta:
        constraints = [models.UniqueConstraint(fields=['day', 'from_number', 'to_number'], name='prestop_train_link_day_unique')]
        indexes = [models.Index(fields=['day'], name='prestop_sta_link_day_idx')]


class TrainCoverDay(models.Model):
    """How much of a service day's trains SŽ's live data covered (the train-stay gate, train_stays.py): trains in the
    timetable, of them the ones with a rolled-up delay (TrainDay), and the seconds the collector ran that day."""
    day = models.DateField(unique=True)
    trains = models.IntegerField(default=0)
    reported = models.IntegerField(default=0)
    collector_seconds = models.IntegerField(default=0)
    # Of `trains`, the ones SŽ reported on none of the stored days (international trains, mostly): left out of the
    # share the gate asks for (B2). Null: recorded before, so the nightly backfill records the day again.
    unreported = models.IntegerField(null=True, default=None)


class TrainStay(models.Model):
    """Train A's set goes on as train B (train_stays.py): `continues` (the same set, new number) or `coupled` (A's
    set joins B, as SŽ's notice says). Relearned every night from TrainLinkDay; `level` 'sure' or 'likely'.
    `slack`: s of A's delay B's timetable takes up (gap minus the station's least turn)."""
    from_number = models.CharField(max_length=16)
    to_number = models.CharField(max_length=16)
    station = models.CharField(max_length=200)
    station_name = models.CharField(max_length=200, blank=True, default='')
    kind = models.CharField(max_length=10, default='continues')
    level = models.CharField(max_length=6)
    certainty = models.CharField(max_length=8, blank=True, default='')  # 'sure', 'probably' (train_stays.tune_probably) or ''
    arrival = models.IntegerField()
    departure = models.IntegerField()
    slack = models.IntegerField(default=0)
    informative_days = models.SmallIntegerField(default=0)
    agree_days = models.SmallIntegerField(default=0)
    last_seen = models.DateField()
    learned_on = models.DateField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=['from_number', 'to_number'], name='prestop_train_stay_unique')]


class TrainWaitDay(models.Model):
    """How often the waiting rule (prestop_api/trainwaits.py) was right on one service day, judged at night
    (train_waits.py): `cases` scored and of them `hits`, the ones never reported afterwards, the orders it could not
    tell, and each case in `detail`. `version` is the rule's: only the current one counts towards the gate."""
    day = models.DateField(unique=True)
    version = models.IntegerField()
    cases = models.IntegerField(default=0)
    hits = models.IntegerField(default=0)
    unscored = models.IntegerField(default=0)
    unclear = models.IntegerField(default=0)
    detail = models.JSONField(default=list)
