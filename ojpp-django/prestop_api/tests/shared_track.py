"""The checked-in railway track, read once (some 5 s) for the tests that only ask it things."""
import functools

from prestop_api import railtrack


@functools.cache
def shared_track() -> railtrack.Track:
    return railtrack.load()
