"""A5: a watched journey warns about a late later ride, a change at risk and a disruption on the way.
B16: it also says when to get off and which change to make (line, time, bay or track), quietly and once."""
import json
from datetime import datetime, timedelta, timezone
from unittest import mock

from django.test import TestCase

from prestop_push import journey, watcher
from prestop_push.models import PushSubscription, Watch
from prestop_push.tests.test_push import SUB

NOW = datetime(2026, 10, 10, 8, 0, tzinfo=timezone.utc)


def at(minutes, delay=0):
    return (NOW + timedelta(minutes=minutes, seconds=delay)).isoformat()


def stop(sid, name, lat, minutes, delay=None):
    live = delay is not None
    return {'stopId': sid, 'name': name, 'latitude': lat, 'longitude': 14.5,
            'scheduledArrival': at(minutes), 'scheduledDeparture': at(minutes),
            'effectiveArrival': at(minutes, delay) if live else None, 'effectiveDeparture': at(minutes, delay) if live else None, 'canceled': False}


def trips(first_delay=None, second_delay=None):
    """Bus 6 from Bavarski dvor (08:20) to Kolodvor (08:30), then train RG 1 from Ljubljana (08:36, 50 m away)."""
    return {
        'LPP:t6': {'id': 'LPP:t6', 'routeId': 'LPP:6', 'routeName': '6', 'stops': [
            stop('LPP:bd', 'Bavarski dvor', 46.050, 20, first_delay), stop('LPP:kol', 'Kolodvor', 46.058, 30, first_delay)]},
        'IJPP:rg1': {'id': 'IJPP:rg1', 'routeId': 'IJPP:rg', 'routeName': 'RG 1', 'stops': [
            stop('IJPP:lj', 'Ljubljana', 46.0584, 36, second_delay), stop('IJPP:kr', 'Kranj', 46.24, 60, second_delay)]},
    }


class JourneyBase(TestCase):
    def setUp(self):
        sub = PushSubscription.objects.create(endpoint=SUB['endpoint'], p256dh=SUB['keys']['p256dh'], auth=SUB['keys']['auth'], language='en')
        self.watch = Watch.objects.create(subscription=sub, client_id='journey:x', kind='journey', notify_at=NOW, title='Home → Kranj',
                                          body='08:20', url='/journeys/x', trip_ids=['LPP:t6', 'IJPP:rg1'], stop_id='LPP:bd',
                                          scheduled_at=NOW + timedelta(minutes=20), expires_at=NOW + timedelta(hours=2), sent_reminder=True)

    def tick(self, minutes, found, alerts=()):
        with mock.patch('prestop_push.watcher.load_trips', return_value=found), \
                mock.patch('prestop_push.watcher.load_alerts', return_value=list(alerts)), \
                mock.patch('prestop_push.journey._usual_delay', return_value=None), \
                mock.patch('prestop_push.sender.webpush') as push:
            watcher.tick(NOW + timedelta(minutes=minutes))
        return [json.loads(c.kwargs['data']) for c in push.call_args_list]


class JourneyPushTests(JourneyBase):
    def test_the_rides_and_the_change_are_found(self):
        built = journey.rides(['LPP:t6', 'IJPP:rg1'], 'LPP:bd', trips())
        self.assertEqual([(r['trip']['id'], r['board'], r['alight']) for r in built], [('LPP:t6', 0, 1), ('IJPP:rg1', 0, None)])

    def test_a_change_at_risk_then_nothing_more_within_ten_minutes(self):
        self.assertEqual(self.tick(1, trips(first_delay=0)), [])  # the first look: what the rider saw in the app
        [sent] = self.tick(2, trips(first_delay=300))  # the bus is 5 min late: 1 min left for the train
        self.assertEqual((sent['kind'], sent['renotify']), ('update', True))
        self.assertIn('change at Ljubljana is at risk', sent['body'])
        self.assertEqual(self.tick(5, trips(first_delay=600)), [])  # now missed, but within 10 min of the last message
        [sent] = self.tick(13, trips(first_delay=600))
        self.assertIn('miss your change at Ljubljana', sent['body'])

    def test_a_later_ride_expected_late_and_no_message_for_under_two_minutes(self):
        self.tick(1, trips(second_delay=0))
        [sent] = self.tick(2, trips(second_delay=240))
        self.assertIn('RG 1 is expected 4 min late', sent['body'])
        self.assertEqual(self.tick(12, trips(second_delay=300)), [])  # 1 more minute: not worth a message
        [sent] = self.tick(19, trips(second_delay=420))  # before the change is due (transfer heads-up)
        self.assertIn('7 min late', sent['body'])

    def test_a_sure_stay_has_no_change_to_warn_about_and_no_get_off(self):
        self.watch.stay_trip_ids = ['IJPP:rg1']
        self.watch.save()
        self.assertEqual(self.tick(1, trips(first_delay=0)), [])
        sent = self.tick(2, trips(first_delay=600))  # the bus is 10 min late: only that is news, there is no change to miss
        self.assertEqual([m['body'] for m in sent if 'change' in m['body'] or 'miss' in m['body']], [])
        state = journey.state(self.watch, trips(first_delay=600), [], NOW.timestamp() + 1500, frozenset(['IJPP:rg1']))
        self.assertEqual((state['changes'], state['transfers'], state['getoff']), ({}, {}, []))
        state = journey.state(self.watch, trips(first_delay=600), [], NOW.timestamp() + 1500)
        self.assertTrue(state['changes'] or state['transfers'] or state['getoff'])

    def test_a_disruption_on_the_route(self):
        alert = {'id': 'alert:works', 'title': 'Works between Ljubljana and Kranj', 'routeIds': ['IJPP:rg'], 'stopIds': [],
                 '_from': NOW.timestamp() - 3600, '_to': None}
        other = {**alert, 'id': 'alert:other', 'routeIds': ['IJPP:elsewhere']}
        self.tick(1, trips(), alerts=[other])
        [sent] = self.tick(2, trips(), alerts=[other, alert])
        self.assertEqual(sent['body'], 'Disruption on your way: Works between Ljubljana and Kranj')
        self.assertEqual(self.tick(19, trips(), alerts=[other, alert]), [])  # told once


def long_trips(second_delay=None, track='3'):
    """Bus 6 from Bavarski dvor (08:20) to Kolodvor (08:40), then train RG 1 from Ljubljana (08:46) on `track`, to Kranj (09:10)."""
    found = trips(second_delay=second_delay)
    found['LPP:t6']['stops'] = [stop('LPP:bd', 'Bavarski dvor', 46.050, 20), stop('LPP:kol', 'Kolodvor', 46.058, 40)]
    found['IJPP:rg1'].update(mode='rail', stops=[{**stop('IJPP:lj', 'Ljubljana', 46.0584, 46, second_delay), 'platform': track},
                                                 stop('IJPP:kr', 'Kranj', 46.24, 70, second_delay)])
    return found


class GetOffAndChangeTests(JourneyBase):
    def test_the_change_is_announced_ahead_then_get_off_next_and_nothing_twice(self):
        self.assertEqual(self.tick(1, long_trips()), [])  # the first look
        self.assertEqual(self.tick(25, long_trips()), [])  # the bus is still 15 min from the change
        [sent] = self.tick(31, long_trips())
        self.assertEqual(sent['body'], 'Transfer at Kolodvor: RG 1 leaves 10:46 · Ljubljana, track 3')
        self.assertTrue(sent['renotify'])
        self.assertEqual(self.tick(32, long_trips()), [])  # nothing changed
        [sent] = self.tick(36, long_trips())  # within the 10 min gap, but get off next is due now
        self.assertEqual((sent['body'], sent['renotify']), ('Get off at Kolodvor next · RG 1 leaves 10:46 · Ljubljana, track 3', True))
        self.assertEqual(self.tick(37, long_trips()), [])

    def test_a_change_that_moves_updates_quietly_and_a_new_track_alerts_again(self):
        self.tick(1, long_trips())
        self.tick(31, long_trips())
        self.tick(36, long_trips())
        self.assertEqual(self.tick(40, long_trips(second_delay=60)), [])  # a minute: not worth a message
        [sent] = self.tick(47, long_trips(second_delay=300))  # the bus is in; the train now leaves 10:51
        self.assertEqual((sent['body'], sent['renotify']), ('Transfer at Kolodvor: RG 1 leaves 10:51 · Ljubljana, track 3', False))
        [sent] = self.tick(48, long_trips(second_delay=300, track='5'))  # a new track does not wait for the 10 min gap
        self.assertEqual((sent['body'], sent['renotify']), ('Transfer at Kolodvor: RG 1 leaves 10:51 · Ljubljana, track 5', True))

    def test_the_unknown_track_is_left_out_and_a_usual_one_says_so(self):
        self.tick(1, long_trips(track=None))
        [sent] = self.tick(31, long_trips(track=None))
        self.assertEqual(sent['body'], 'Transfer at Kolodvor: RG 1 leaves 10:46 · Ljubljana')
        found = long_trips()
        found['IJPP:rg1']['stops'][0]['platformUsual'] = True
        [sent] = self.tick(42, found)
        self.assertEqual(sent['body'], 'Transfer at Kolodvor: RG 1 leaves 10:46 · Ljubljana, usually track 3')

    def test_a_risky_change_does_not_get_a_second_message_about_the_same_change(self):
        late_bus = long_trips()
        late_bus['LPP:t6']['stops'] = [stop('LPP:bd', 'Bavarski dvor', 46.050, 20, 300), stop('LPP:kol', 'Kolodvor', 46.058, 40, 300)]
        self.tick(1, long_trips())
        [sent] = self.tick(36, late_bus)  # the change is due, with a minute to spare
        self.assertIn('at risk', sent['body'])
        [sent] = self.tick(41, late_bus)
        self.assertTrue(sent['body'].startswith('Get off at Kolodvor next'))
        self.assertEqual(self.tick(47, late_bus), [])  # the change itself was told with the risk

    def test_the_last_ride_gets_a_get_off_when_the_watch_knows_where_the_journey_ends(self):
        self.watch.exit_stop_id = 'IJPP:kr'
        self.watch.save()
        self.assertEqual(self.tick(1, trips()), [])
        [sent] = self.tick(20, trips())  # the bus leaves Bavarski dvor; the train has hours to go
        self.assertNotIn('Kranj', sent['body'])
        [sent] = self.tick(56, trips())
        self.assertEqual(sent['body'], 'Get off at Kranj next')
        self.assertEqual(self.tick(57, trips()), [])

    def test_without_the_exit_stop_the_last_ride_stays_quiet(self):
        self.tick(1, trips())
        self.assertEqual(self.tick(56, trips()), [])

    def test_slovene(self):
        Watch.objects.update(exit_stop_id='IJPP:kr')
        PushSubscription.objects.update(language='sl')
        self.tick(1, long_trips())
        [sent] = self.tick(31, long_trips())
        self.assertEqual(sent['body'], 'Prestop na Kolodvor: RG 1 odpelje ob 10:46 · Ljubljana, tir 3')


def loop_trips(delay=None):
    """A loop: bus 27 leaves A (08:20), calls at B (08:30), is back at A (08:40), then B again (08:50) and ends at C."""
    return {'LPP:t27': {'id': 'LPP:t27', 'routeId': 'LPP:27', 'routeName': '27', 'stops': [
        stop('LPP:a', 'Start', 46.050, 20, delay), stop('LPP:b', 'Exit', 46.058, 30, delay), stop('LPP:a', 'Start', 46.050, 40, delay),
        stop('LPP:b', 'Exit', 46.058, 50, delay), stop('LPP:c', 'Depot', 46.070, 55, delay)]}}


class LoopRunTests(JourneyBase):
    """R2: a run that passes both the boarding and the exit stop twice."""

    def setUp(self):
        super().setUp()
        Watch.objects.update(trip_ids=['LPP:t27'], stop_id='LPP:a', exit_stop_id='LPP:b',
                             scheduled_at=NOW + timedelta(minutes=40), exit_scheduled_at=NOW + timedelta(minutes=50))

    def built(self, board, leave):
        [ride] = journey.rides(['LPP:t27'], 'LPP:a', loop_trips(), 'LPP:b', (NOW + timedelta(minutes=board)).timestamp(),
                               None if leave is None else (NOW + timedelta(minutes=leave)).timestamp())
        return ride['board'], ride['alight']

    def test_the_calls_nearest_the_planned_times_are_taken(self):
        self.assertEqual(self.built(20, 30), (0, 1))
        self.assertEqual(self.built(40, 50), (2, 3))
        self.assertEqual(self.built(20, 50), (0, 3))  # round the loop once more before getting off
        self.assertEqual(self.built(40, None), (2, 3))  # an older reminder: the first call after boarding

    def test_get_off_next_comes_for_the_call_meant(self):
        self.assertEqual(self.tick(1, loop_trips()), [])
        self.assertEqual(self.tick(26, loop_trips()), [])  # the first pass by the exit stop is not the rider's
        [sent] = self.tick(46, loop_trips())
        self.assertEqual(sent['body'], 'Get off at Exit next')

    def test_a_reminder_without_the_exit_time_still_works(self):
        Watch.objects.update(exit_scheduled_at=None)
        self.tick(1, loop_trips())
        [sent] = self.tick(46, loop_trips())
        self.assertEqual(sent['body'], 'Get off at Exit next')


class UsualDelayTests(JourneyBase):
    """R2 (from U2): how late a ride usually is warns of a change, but never says it is missed."""

    def usual(self, seconds, bus=None, train=0, minutes=2):
        found = trips(first_delay=bus)
        with mock.patch('prestop_push.journey._usual_delay', side_effect=lambda t: seconds if t['id'] == 'LPP:t6' else train):
            state = journey.state(self.watch, found, [], (NOW + timedelta(minutes=minutes)).timestamp())
        return state['changes']['0'], state

    def test_a_usual_delay_alone_leaves_no_time_at_worst(self):
        spare, state = self.usual(900)  # 6 min to change, usually 15 late
        self.assertEqual(spare, 0)
        self.assertNotIn('miss', journey.news({'changes': {'0': 360}}, state, 'en')[0])
        self.assertEqual(self.usual(120)[0], 240)

    def test_a_timetable_that_misses_stays_missed_and_an_early_usual_adds_nothing(self):
        self.assertEqual(self.usual(-600)[0], 360)
        found = trips()
        found['IJPP:rg1']['stops'][0]['scheduledDeparture'] = at(29)  # the train leaves before the bus is due
        with mock.patch('prestop_push.journey._usual_delay', return_value=300):
            state = journey.state(self.watch, found, [], (NOW + timedelta(minutes=2)).timestamp())
        self.assertEqual(state['changes']['0'], -60)

    def test_missed_is_said_once_when_the_live_delay_comes_and_goes(self):
        def said(before, state):
            found = journey.news(before, state, 'en')
            return (found[0], journey.told(before, found[2])) if found else (None, before)
        _, live = self.usual(900, bus=600)
        _, guess = self.usual(900)
        body, before = said({'changes': {'0': 360}, 'transfers': live['transfers']}, live)
        self.assertIn('miss your change', body)
        for state in (guess, live):
            body, before = said(before, {**state, 'transfers': live['transfers']})
            self.assertIsNone(body)

    def test_no_time_to_spare_has_words_of_its_own(self):
        _, state = self.usual(900)
        self.assertIn('there may be no time to catch RG 1', journey.news({'changes': {'0': 360}}, state, 'en')[0])

    def test_the_live_delay_then_says_missed(self):
        _, warned = self.usual(900)
        _, live = self.usual(900, bus=390)  # half a minute short: less than MIN_CHANGE from the 0 told
        self.assertEqual(live['changes']['0'], -30)
        self.assertIn('miss your change', journey.news({'changes': warned['changes'], 'transfers': live['transfers']}, live, 'en')[0])
