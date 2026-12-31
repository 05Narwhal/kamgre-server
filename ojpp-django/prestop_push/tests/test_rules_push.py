"""Rules of the push messages (watcher, journey): see prestop_api/tests/rules.py."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase
from hypothesis import given
from hypothesis import strategies as st

from prestop_api.tests.rules import cases
from prestop_push import journey, watcher

START = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)
DEPARTS = START + timedelta(minutes=40)


def call(stop: str, minutes: int, delay, canceled=False) -> dict:
    planned = DEPARTS + timedelta(minutes=minutes)
    effective = None if delay is None else (planned + timedelta(seconds=delay)).isoformat()
    return {'stopId': stop, 'name': stop.upper(), 'latitude': 46.0, 'longitude': 14.0 + ord(stop) / 100,
            'scheduledArrival': planned.isoformat(), 'scheduledDeparture': planned.isoformat(),
            'effectiveArrival': effective, 'effectiveDeparture': effective, 'canceled': canceled}


def trips_at(first, second, canceled=False) -> dict:
    """Two rides with a change at b, each running `first` / `second` s late (None: no live times)."""
    return {'A': {'id': 'A', 'routeId': 'r1', 'routeName': '1', 'mode': 'bus',
                  'stops': [call('a', 0, first, canceled), call('m', 10, first), call('b', 20, first)]},
            'B': {'id': 'B', 'routeId': 'r2', 'routeName': '2', 'mode': 'bus', 'stops': [call('b', 26, second), call('c', 45, second)]}}


delays = st.one_of(st.none(), st.integers(-4, 30).map(lambda m: m * 60))
# A tick of the watcher: how long after the one before, the rides' delays then, a cancelled first ride, whether the
# push service takes the message.
ticks = st.lists(st.tuples(st.integers(1, 12), delays, delays, st.sampled_from([False] * 6 + [True]), st.sampled_from(['ok'] * 8 + ['error', 'gone'])),
                 min_size=1, max_size=25)


def run(kind: str, lead: int, steps: list) -> list[tuple]:
    """(now, payload, departure then, send result) of every message the watcher tried to send."""
    sub = SimpleNamespace(pk=1, language='sl', failures=0, last_ok=None, delete=lambda: None)
    watch = SimpleNamespace(subscription=sub, kind=kind, trip_ids=['A', 'B'] if kind == 'journey' else ['A'], stay_trip_ids=[],
                            stop_id='a', exit_stop_id='c' if kind == 'journey' else '', exit_scheduled_at=None, notify_at=DEPARTS - timedelta(minutes=lead), scheduled_at=DEPARTS,
                            title='t', body='b', url='/', client_id='x', sent_reminder=False, last_delay=None, last_status='',
                            last_sent=None, journey_state={}, save=lambda: None)
    sent, now = [], START
    for step, first, second, canceled, result in steps:
        now += timedelta(minutes=step)
        trips = trips_at(first, second, canceled)

        def send(sub, payload, urgent=False, now=now, result=result, first=first):
            sent.append((now, payload, DEPARTS + timedelta(seconds=first or 0), result))
            return result
        with mock.patch.object(watcher, 'Watch') as model, mock.patch.object(watcher, 'PushSubscription'), \
                mock.patch.object(watcher, 'load_trips', return_value=trips), mock.patch.object(watcher, 'load_alerts', return_value=[]), \
                mock.patch.object(watcher.sender, 'send', side_effect=send), mock.patch.object(journey, '_usual_delay', return_value=None):
            model.objects.select_related.return_value.filter.return_value.order_by.side_effect = \
                lambda *a: [watch] if watch.notify_at <= now + watcher.LOOKAHEAD else []
            watcher.tick(now)
        if result == 'gone' and sent and sent[-1][0] == now:
            break  # the subscription is deleted, and its watches with it
    return sent


class WatcherRules(SimpleTestCase):
    # A reminder is sent once, no update repeats the message before it, and none is sent for a departure already gone
    # (more than a minute ago), unless to say that it was cancelled.
    @cases(100)
    @given(st.sampled_from(['departure', 'journey']), st.one_of(st.integers(0, 8), st.integers(0, 30)), ticks)
    def test_a_message_goes_once_and_never_after_the_time(self, kind, lead, steps):
        sent = [m for m in run(kind, lead, steps) if m[3] == 'ok']
        self.assertLessEqual(sum(1 for _, p, _, _ in sent if p['kind'] == 'reminder'), 1)
        for now, payload, departs, _ in sent:
            if (payload['kind'] == 'reminder' or kind == 'departure') and not payload['body'].startswith('Odpovedano'):
                self.assertGreaterEqual(departs, now - timedelta(minutes=1), payload)
        news = [(p['kind'], p['body'].split(' · ')[0]) for _, p, _, _ in sent]  # without the "in 5 min" that counts down by itself
        self.assertEqual([b for (_, a), (of, b) in zip(news, news[1:]) if of == 'update' and a == b], [])  # the rider's own reminder may


class NewsRules(SimpleTestCase):
    # What the way holds is only about times still to come, and each piece of news is told once.
    @cases(120)
    @given(st.integers(-15, 90), delays, delays, st.booleans())
    def test_news_is_of_what_is_to_come_and_is_told_once(self, minutes, first, second, quiet):
        now = (DEPARTS + timedelta(minutes=minutes)).timestamp()
        watch = SimpleNamespace(trip_ids=['A', 'B'], stop_id='a', exit_stop_id='c', scheduled_at=None, exit_scheduled_at=None)
        alerts = [{'id': 'z', 'title': 'Z', 'routeIds': ['r2'], 'stopIds': [], '_from': 0, '_to': None}]
        with mock.patch.object(journey, '_usual_delay', return_value=None):
            found = journey.state(watch, trips_at(first, second), alerts, now)
        for leaves, _ in found['transfers'].values():
            self.assertGreater(leaves, now)
        for key in found['getoff']:
            arrives = DEPARTS + timedelta(minutes=(20, 45)[int(key)], seconds=(first, second)[int(key)] or 0)
            self.assertGreater(arrives.timestamp() + 60, now)
        if 'B' in found['late']:
            self.assertGreater((DEPARTS + timedelta(minutes=26, seconds=max(0, second))).timestamp(), now)
        before, said = {'seen': True}, []
        for _ in range(20):
            news = journey.news(before, found, 'sl', quiet)
            if not news:
                break
            said.append(str(news[2][0]))  # what the message is about; the rest only records what it says along the way
            before = journey.told(before, news[2])
        self.assertIsNone(journey.news(before, found, 'sl', quiet))
        self.assertEqual(len(said), len(set(said)), said)

    # As the way changes, the same words are never said twice in a row: each message has something new in it.
    @cases(150)
    @given(st.lists(st.tuples(st.integers(1, 8), delays, delays), min_size=2, max_size=10))
    def test_the_same_words_are_not_said_twice_in_a_row(self, steps):
        watch = SimpleNamespace(trip_ids=['A', 'B'], stop_id='a', exit_stop_id='c', scheduled_at=None, exit_scheduled_at=None)
        now, before, said = DEPARTS, None, []
        for step, first, second in steps:
            now += timedelta(minutes=step)
            with mock.patch.object(journey, '_usual_delay', return_value=None):
                found = journey.state(watch, trips_at(first, second), [], now.timestamp())
            if before is None:
                before = journey.baseline(found)
            elif news := journey.news(before, found, 'sl'):
                said.append(news[0])
                before = journey.told(before, news[2])
        self.assertEqual([b for a, b in zip(said, said[1:]) if a == b], [], said)


class VehicleBell(SimpleTestCase):
    # The bell on a vehicle's page is set for when it gets to a stop, so the push counts to the arrival there; a train
    # may stand at it. At the first stop it is the departure, and a board's reminder is about the departure everywhere.
    def test_the_bell_counts_to_the_arrival_and_a_boards_reminder_to_the_departure(self):
        def at(minutes):
            return (DEPARTS + timedelta(minutes=minutes)).isoformat()

        def standing(stop, arrives, leaves):
            return {'stopId': stop, 'name': stop, 'scheduledArrival': at(arrives), 'scheduledDeparture': at(leaves),
                    'effectiveArrival': at(arrives + 2), 'effectiveDeparture': at(leaves), 'canceled': False}

        trips = {'T': {'stops': [standing('a', -5, 0), standing('b', 30, 50), standing('c', 60, 60)]}}

        def state(client_id, stop):
            watch = SimpleNamespace(client_id=client_id, trip_ids=['T'], stop_id=stop, scheduled_at=None, notify_at=DEPARTS)
            return watcher.trip_state(watch, trips)

        self.assertEqual(state('vehicle:T:b@1', 'b')['departs'], DEPARTS + timedelta(minutes=32))  # it stands here 20 min
        self.assertEqual(state('vehicle:T:b@1', 'b')['delay'], 120)
        self.assertEqual(state('vehicle:T:c@1', 'c')['departs'], DEPARTS + timedelta(minutes=62))  # no stand
        self.assertEqual(state('vehicle:T:a@1', 'a')['departs'], DEPARTS)
        self.assertEqual(state('board:T', 'b')['departs'], DEPARTS + timedelta(minutes=50))
