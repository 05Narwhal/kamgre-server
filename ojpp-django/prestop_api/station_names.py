"""Station names with their letters: the feed writes "Cakovec", the station is Čakovec (data/station_names.json,
OpenStreetMap's spelling, scripts/build-station-names.py). `spell` is the json object hook of the timetable server's
answers (upstream.Otp), so every name the app gets from it is written the same, a train's headsign too."""
import json
from pathlib import Path

NAMES: dict[str, str] = json.loads((Path(__file__).resolve().parent / 'data' / 'station_names.json').read_text(encoding='utf-8'))['names']
KEYS = ('name', 'headsign', 'tripHeadsign')


def spell(obj: dict) -> dict:
    for key in KEYS:
        value = obj.get(key)
        if isinstance(value, str) and value in NAMES:
            obj[key] = NAMES[value]
    return obj
