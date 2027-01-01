"""The Pohorje cable car's cabins where its timetable puts them (KG5-b K4).

It reports no position, so its cabins are drawn as a train without a signal is: on the cable (the feed's shape), moved by
the timetable, quality "scheduled", never live. The castle funicular runs on demand and has no run to place; the boat has
no marker on the sea.
"""
import time
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Optional

from . import geometry, mapping, scheduled, supplement

VEHICLE = 'cableCar'


@lru_cache(maxsize=16)
def _shape(coords: tuple, stops: tuple) -> dict:
    line = [list(c) for c in coords]
    return {'coords': line, 'cum': geometry.cumulative(line),
            'distances': geometry.stop_distances(line, [{'lon': lon, 'lat': lat} for lon, lat in stops])}


def vehicles(now: Optional[float] = None) -> list[dict]:
    """One vehicle per run on its way at `now`, from scheduled.BOARDING before it leaves to scheduled.ARRIVED after."""
    now = now or time.time()
    today = datetime.fromtimestamp(now, supplement.LOCAL).date()
    out = []
    for feed in supplement.whole(supplement._feeds()).values():
        for trip in feed['trips'].values():
            route = feed['routes'][trip['routeId']]
            coords = feed['shapes'].get(trip['shapeId']) or []
            if route.get('vehicle') != VEHICLE or len(coords) < 2:
                continue
            for day in (today - timedelta(days=1), today):  # the New Year night's rides are the day before's
                base = supplement.day_start(day)
                times = {'arrivals': [base + s['arrival'] for s in trip['stops']], 'departures': [base + s['departure'] for s in trip['stops']]}
                if not times['departures'][0] - scheduled.BOARDING <= now <= times['arrivals'][-1] + scheduled.ARRIVED \
                        or not supplement.runs(feed, trip['serviceId'], day):
                    continue
                stops = [feed['stops'][s['stopId']] for s in trip['stops']]
                shape = _shape(tuple(map(tuple, coords)), tuple((s['lon'], s['lat']) for s in stops))
                at = scheduled.locate({**times, 'stops': stops}, shape, now)
                if not at:
                    continue
                i = at['stop']
                lon, lat = geometry.point_at(shape['coords'], shape['cum'], at['distance'])
                bearing = geometry.bearing_at(shape['coords'], shape['cum'], at['distance'])
                name = mapping.route_name(route)
                feed_id, local = trip['id'].split(':', 1)
                out.append({
                    'id': f'{feed_id}:scheduled-{local}', 'name': name, 'latitude': round(lat, 6), 'longitude': round(lon, 6),
                    'mode': 'rail', **mapping.vehicle_field(route),  # the mode its line and trip pages have
                    'operatorId': route['agency']['gtfsId'], 'routeId': route['gtfsId'], 'routeName': name,
                    'destination': stops[-1]['name'], 'nextStop': stops[i]['name'], 'nextStopId': stops[i]['gtfsId'],
                    'bearing': round(bearing, 1) if bearing is not None else None,
                    'updatedAt': mapping.iso(now), 'delaySeconds': None, 'quality': 'scheduled', 'tripId': trip['id'],
                    'trainCategory': None, 'trainNumber': None,
                    'speed': round(at['speed'], 2) if at['speed'] is not None else None, 'stopped': at['stopped'],
                })
    return out
