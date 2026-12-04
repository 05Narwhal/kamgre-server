from datetime import datetime, timedelta, timezone

from django.contrib.gis.geos import Point
from django.test import TestCase

from ojpp_common.models import Operator, Route, Stop, StopLocation, StopTime, StopTimeInstance, Trip, TripInstance, Vehicle, VehicleLocation
from prestop_data import retention

NOW = datetime(2026, 12, 4, 2, 10, tzinfo=timezone.utc)


class PruneVehicleLocationsTests(TestCase):
    def test_rows_older_than_the_window_go_in_batches_and_newer_ones_stay(self):
        vehicle = Vehicle.objects.create(lpp_id='lpp-1')
        for days in (45, 40, 31, 29, 1):
            VehicleLocation.objects.create(vehicle=vehicle, time=NOW - timedelta(days=days), location=Point(14.5, 46.05))
        deleted = retention.prune_vehicle_locations(keep_days=30, batch=2, now=NOW)  # 3 old rows: two statements
        self.assertEqual(deleted, 3)
        kept = sorted((NOW - v.time).days for v in VehicleLocation.objects.all())
        self.assertEqual(kept, [1, 29])
        self.assertEqual(retention.prune_vehicle_locations(keep_days=30, now=NOW), 0)

    def test_it_stops_at_the_time_limit_and_leaves_the_rest_for_the_next_night(self):
        vehicle = Vehicle.objects.create(lpp_id='lpp-2')
        for days in (50, 49, 48):
            VehicleLocation.objects.create(vehicle=vehicle, time=NOW - timedelta(days=days), location=Point(14.5, 46.05))
        ticks = iter([0, 1, 100, 200])  # started, first check, then past the limit
        deleted = retention.prune_vehicle_locations(keep_days=30, batch=1, max_seconds=10, now=NOW, clock=lambda: next(ticks))
        self.assertEqual(deleted, 1)
        self.assertEqual(VehicleLocation.objects.count(), 2)

    def test_rows_that_other_rows_point_at_do_not_stop_the_prune(self):
        vehicle = Vehicle.objects.create(lpp_id='lpp-3')
        old = VehicleLocation.objects.create(vehicle=vehicle, time=NOW - timedelta(days=60), location=Point(14.5, 46.05))
        trip = Trip.objects.create(route=Route.objects.create(operator=Operator.objects.create(name='X')))
        instance = TripInstance.objects.create(trip=trip, vehicle=vehicle, created=NOW)
        stoptime = StopTime.objects.create(trip=trip, sequence_num=1, stop_location=StopLocation.objects.create(stop=Stop.objects.create(name='S')))
        StopTimeInstance.objects.create(trip_instance=instance, vehicle_location=old, stoptime=stoptime)
        self.assertEqual(retention.prune_vehicle_locations(keep_days=30, now=NOW), 1)
        self.assertEqual((VehicleLocation.objects.count(), StopTimeInstance.objects.count()), (0, 0))
