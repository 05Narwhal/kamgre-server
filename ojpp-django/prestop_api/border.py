"""Slovenia's border (data/slovenia.json, scripts/build-slovenia-border.py)."""
import json
from functools import lru_cache
from pathlib import Path

DATA = Path(__file__).resolve().parent / 'data' / 'slovenia.json'
BAND = 0.01   # degrees of latitude per band of edges: a point only looks at the few edges level with it



@lru_cache(maxsize=1)
def _bands() -> dict[int, list[tuple[float, float, float, float]]]:
    bands: dict[int, list] = {}
    for ring in json.loads(DATA.read_text(encoding='utf-8'))['rings']:
        for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
            for band in range(int(min(y1, y2) / BAND), int(max(y1, y2) / BAND) + 1):
                bands.setdefault(band, []).append((x1, y1, x2, y2))
    return bands


def contains(lon: float, lat: float) -> bool:
    """Inside Slovenia: an odd number of border edges lies to the east of the point."""
    inside = False
    for x1, y1, x2, y2 in _bands().get(int(lat / BAND), ()):
        if (y1 > lat) != (y2 > lat) and lon < (x2 - x1) * (lat - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside
