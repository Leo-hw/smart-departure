from __future__ import annotations

import http.client
import sys
import tempfile
import unittest
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from datetime import datetime, timedelta, timezone
from unittest.mock import ANY, MagicMock, Mock, call, patch
from zoneinfo import ZoneInfo

from core.calendar_service import CalendarEvent
from core.maps_service import TravelResult
from core import departure_engine, maps_service, scheduler

KST = ZoneInfo("Asia/Seoul")


class DepartureEngineTests(unittest.TestCase):
    regression_settings = {
        "user": {"home_address": "Test origin", "default_transport": "transit"},
        "transport": {"transit": {"buffer_minutes": 10}},
        "schedule": {"alert_window_minutes": 10},
    }
    regression_event = CalendarEvent(
        summary="Test event A",
        location="Test destination A",
        start_time=datetime(2026, 4, 16, 15, 0, tzinfo=KST),
        event_id="test-event-a",
    )

    def _events(self):
        return [
            replace(self.regression_event, event_id=f"test-{i}", location=f"Test {i}",
                    start_time=self.regression_event.start_time + timedelta(minutes=offset))
            for i, offset in enumerate((30, 0, 10, 20))
        ]

    @contextmanager
    def _fake_maps(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(
            maps_service, "_CACHE_PATH", Path(directory) / "cache.json"
        ), patch.dict("os.environ", {"GOOGLE_MAPS_API_KEY": "test-key"}), patch.object(
            departure_engine, "load_settings", return_value=self.regression_settings
        ), patch("time.monotonic", return_value=100) as clock, patch(
            "urllib.request.urlopen"
        ) as http:
            def timeout_request(request, timeout):
                clock.return_value += timeout
                raise TimeoutError

            http.side_effect = timeout_request
            yield clock, http

    def test_events_share_one_deadline_and_keep_arrival_times(self):
        events = self._events()
        with self._fake_maps() as (clock, _), patch.object(
            departure_engine, "get_travel_time", return_value=TravelResult(20, False, "google")
        ) as lookup:
            departure_engine.build_departure_decisions(events)
            clock.assert_called_once_with()
            self.assertEqual(lookup.call_args_list, [
                call("Test origin", event.location, "transit", arrival_time=event.start_time,
                     deadline=115) for event in events
            ])

    def test_next_run_gets_a_new_deadline(self):
        events = self._events()
        with self._fake_maps() as (clock, http):
            departure_engine.build_departure_decisions(events)
            self.assertEqual(clock.return_value, 115)
            http.reset_mock()
            http.side_effect = None
            http.return_value.__enter__.return_value.read.return_value = b'{"routes":[{"duration":"1200s"}]}'
            decision, = departure_engine.build_departure_decisions(events[:1])
            http.assert_called_once_with(ANY, timeout=10)
            self.assertEqual((decision.travel_source, decision.travel_minutes), ("api", 20))

    def test_timeouts_preserve_all_decisions_and_cache_fallback(self):
        events = self._events()
        now = self.regression_event.start_time - timedelta(minutes=40)
        with self._fake_maps() as (clock, http):
            maps_service._write_cache("Test origin", events[2].location, "transit", 45)
            decisions = departure_engine.build_departure_decisions(events, now=now)
            self.assertEqual([c.kwargs["timeout"] for c in http.call_args_list], [10, 5])
            self.assertEqual(clock.return_value, 115)

        self.assertEqual([
            (d.event, d.departure_time, d.should_alert, d.travel_minutes, d.travel_source, d.is_estimated)
            for d in decisions
        ], [
            (events[2], now - timedelta(minutes=5), True, 45, "cache", False),
            (events[1], now, True, 30, "estimate", True),
            (events[3], now + timedelta(minutes=20), False, 30, "estimate", True),
            (events[0], now + timedelta(minutes=30), False, 30, "estimate", True),
        ])

    def test_oversized_api_duration_keeps_later_departure_candidate(self):
        for mode in ("transit", "driving"):
            with self.subTest(mode=mode):
                self._check_later_candidate(mode)

    def test_oversized_cached_duration_keeps_later_departure_candidate(self):
        for minutes in (10**10, 10**20):
            with self.subTest(minutes=minutes):
                self._check_later_candidate("transit", minutes)

    def _check_later_candidate(self, mode, cached_minutes=None):
        first = replace(self.regression_event, transport_override=mode)
        later = self._events()[0]
        now = later.start_time - timedelta(minutes=30)

        def response(body):
            reply = MagicMock()
            reply.__enter__.return_value.read.return_value = body
            return reply

        with self._fake_maps() as (_, http), patch.dict("os.environ", KAKAO_REST_API_KEY="test-key"):
            if cached_minutes is not None:
                maps_service._write_cache("Test origin", first.location, mode, cached_minutes)
                replies = [TimeoutError()]
            elif mode == "driving":
                address = b'{"documents":[{"x":"1","y":"2"}]}'
                replies = [response(address), response(address),
                           response(b'{"routes":[{"summary":{"duration":1e20}}]}')]
            else:
                replies = [response(b'{"routes":[{"duration":"1e20s"}]}')]
            replies.append(response(b'{"routes":[{"duration":"1200s"}]}'))
            http.side_effect = replies
            plans = scheduler.build_daily_plans(self.regression_settings, now, [first, later])
            candidates = scheduler.get_alert_candidates(plans, self.regression_settings, now)

        self.assertEqual([(p.event_id, p.travel_source, p.travel_minutes, p.is_estimated)
                          for p in plans], [
            (first.event_id, "estimate", 30, True),
            (later.event_id, "api", 20, False),
        ])
        self.assertEqual([a.alert_time for a in candidates
                          if a.plan.event_id == later.event_id and a.alert_type == "departure"], [now])

    def test_incomplete_read_keeps_processing_remaining_events(self):
        events = self._events()
        now = self.regression_event.start_time - timedelta(minutes=30)

        def fetch(request, timeout):
            response = MagicMock()
            response.__enter__.return_value = response
            response.__exit__.return_value = None
            if urlopen.call_count == 2:
                response.read.side_effect = http.client.IncompleteRead(b'{"rou', 40)
            else:
                response.read.return_value = b'{"routes":[{"duration":"1200s"}]}'
            return response

        with self._fake_maps() as (clock, urlopen):
            urlopen.side_effect = fetch
            decisions = departure_engine.build_departure_decisions(events, now=now)
            self.assertEqual(urlopen.call_count, 4)
            self.assertEqual(clock.return_value, 100)

        self.assertEqual([
            (d.event, d.departure_time, d.should_alert, d.travel_minutes, d.travel_source, d.is_estimated)
            for d in decisions
        ], [
            (events[1], now - timedelta(minutes=10), True, 30, "estimate", True),
            (events[2], now + timedelta(minutes=10), True, 20, "api", False),
            (events[3], now + timedelta(minutes=20), False, 20, "api", False),
            (events[0], now + timedelta(minutes=30), False, 20, "api", False),
        ])

    def test_deep_json_keeps_processing_remaining_events(self):
        depth = max(100_000, sys.getrecursionlimit() * 2)
        deep = b"[" * depth + b"0" + b"]" * depth
        address = b'{"documents":[{"x":"1","y":"2"}]}'
        now = self.regression_event.start_time - timedelta(minutes=30)
        for mode, coordinates, route in (
            ("transit", [], b'{"routes":[{"duration":"1200s"}]}'),
            ("driving", [address, address], b'{"routes":[{"summary":{"duration":1200}}]}'),
        ):
            with self.subTest(mode=mode), self._fake_maps() as (_, urlopen), patch.dict(
                "os.environ", KAKAO_REST_API_KEY="test-key"
            ), patch.dict(self.regression_settings["transport"], driving={"buffer_minutes": 10}):
                events = [replace(event, transport_override=mode) for event in self._events()]
                responses = []
                for body in (route, deep, route, route):
                    for payload in [*coordinates, body]:
                        response = MagicMock()
                        response.__enter__.return_value.read.return_value = payload
                        responses.append(response)
                urlopen.side_effect = responses
                decisions = departure_engine.build_departure_decisions(events, now=now)
                self.assertEqual(urlopen.call_count, len(responses))
                self.assertEqual([
                    (d.event, d.departure_time, d.should_alert, d.travel_minutes, d.travel_source, d.is_estimated)
                    for d in decisions
                ], [
                    (events[1], now - timedelta(minutes=10), True, 30, "estimate", True),
                    (events[2], now + timedelta(minutes=10), True, 20, "api", False),
                    (events[3], now + timedelta(minutes=20), False, 20, "api", False),
                    (events[0], now + timedelta(minutes=30), False, 20, "api", False),
                ])

    def test_build_departure_decisions_includes_both_alert_window_boundaries(self):
        cases = (
            (datetime(2026, 4, 16, 14, 4, 59, tzinfo=KST), False),
            (datetime(2026, 4, 16, 14, 5, tzinfo=KST), True),
            (datetime(2026, 4, 16, 14, 25, tzinfo=KST), True),
            (datetime(2026, 4, 16, 14, 25, 1, tzinfo=KST), False),
        )
        with patch.object(
            departure_engine, "load_settings", return_value=self.regression_settings
        ), patch.object(
            departure_engine,
            "get_travel_time",
            return_value=TravelResult(duration_minutes=35, is_estimated=False, provider="google"),
        ):
            for now, should_alert in cases:
                with self.subTest(now=now):
                    decision, = departure_engine.build_departure_decisions(
                        [self.regression_event], now=now
                    )
                    self.assertEqual(decision.should_alert, should_alert)

    def test_build_departure_decisions_interprets_now_in_kst(self):
        now_values = (
            datetime(2026, 4, 16, 14, 5, tzinfo=KST),
            datetime(2026, 4, 16, 5, 5, tzinfo=timezone.utc),
            datetime(2026, 4, 16, 14, 5),
        )
        expected_departure = datetime(2026, 4, 16, 14, 15, tzinfo=KST)
        with patch.object(
            departure_engine, "load_settings", return_value=self.regression_settings
        ), patch.object(
            departure_engine,
            "get_travel_time",
            return_value=TravelResult(duration_minutes=35, is_estimated=False, provider="google"),
        ):
            for now in now_values:
                with self.subTest(now=now):
                    decision, = departure_engine.build_departure_decisions(
                        [self.regression_event], now=now
                    )
                    self.assertEqual(decision.departure_time, expected_departure)
                    self.assertTrue(decision.should_alert)

    def test_build_departure_decisions_sorts_by_departure_time(self):
        later_event = CalendarEvent(
            summary="Test event B",
            location="Test destination B",
            start_time=datetime(2026, 4, 16, 15, 10, tzinfo=KST),
            event_id="test-event-b",
        )
        durations = {self.regression_event.location: 20, later_event.location: 45}

        def travel_result(origin, destination, transport_mode, arrival_time=None, deadline=None):
            return TravelResult(
                duration_minutes=durations[destination], is_estimated=False, provider="google"
            )

        with patch.object(
            departure_engine, "load_settings", return_value=self.regression_settings
        ), patch.object(departure_engine, "get_travel_time", side_effect=travel_result):
            decisions = departure_engine.build_departure_decisions(
                [self.regression_event, later_event],
                now=datetime(2026, 4, 16, 14, 15, tzinfo=KST),
            )

        self.assertEqual(
            [(decision.event.event_id, decision.departure_time) for decision in decisions],
            [
                ("test-event-b", datetime(2026, 4, 16, 14, 15, tzinfo=KST)),
                ("test-event-a", datetime(2026, 4, 16, 14, 30, tzinfo=KST)),
            ],
        )

    def test_build_departure_decisions_uses_default_transport_and_buffer(self):
        event = CalendarEvent(
            summary="Client meeting",
            location="Gangnam",
            start_time=datetime(2026, 4, 16, 15, 0, tzinfo=KST),
            event_id="event-1",
            transport_override=None,
        )
        settings = {
            "user": {
                "home_address": "Seoul Station",
                "default_transport": "transit",
            },
            "transport": {
                "transit": {"buffer_minutes": 10},
            },
            "schedule": {
                "alert_window_minutes": 10,
            },
        }

        with patch.object(departure_engine, "load_settings", return_value=settings), patch.object(
            departure_engine,
            "get_travel_time",
            return_value=TravelResult(duration_minutes=35, is_estimated=False, provider="google"),
        ) as mock_get_travel_time:
            decisions = departure_engine.build_departure_decisions(
                [event],
                now=datetime(2026, 4, 16, 14, 15, tzinfo=KST),
            )

        self.assertEqual(len(decisions), 1)
        decision = decisions[0]
        self.assertEqual(decision.transport_mode, "transit")
        self.assertEqual(decision.travel_minutes, 35)
        self.assertEqual(decision.buffer_minutes, 10)
        self.assertEqual(decision.departure_time, datetime(2026, 4, 16, 14, 15, tzinfo=KST))
        self.assertTrue(decision.should_alert)
        self.assertFalse(decision.is_estimated)
        mock_get_travel_time.assert_called_once_with(
            "Seoul Station", "Gangnam", "transit", arrival_time=datetime(2026, 4, 16, 15, 0, tzinfo=KST), deadline=ANY
        )

    def test_build_departure_decisions_prefers_transport_override(self):
        event = CalendarEvent(
            summary="Walkable event",
            location="City Hall",
            start_time=datetime(2026, 4, 16, 10, 0, tzinfo=KST),
            event_id="event-2",
            transport_override="walking",
        )
        settings = {
            "user": {
                "home_address": "Home",
                "default_transport": "transit",
            },
            "transport": {
                "transit": {"buffer_minutes": 10},
                "walking": {"buffer_minutes": 5},
            },
            "schedule": {
                "alert_window_minutes": 10,
            },
        }

        with patch.object(departure_engine, "load_settings", return_value=settings), patch.object(
            departure_engine,
            "get_travel_time",
            return_value=TravelResult(duration_minutes=20, is_estimated=True, provider="google"),
        ):
            decisions = departure_engine.build_departure_decisions(
                [event],
                now=datetime(2026, 4, 16, 9, 34, tzinfo=KST),
            )

        decision = decisions[0]
        self.assertEqual(decision.transport_mode, "walking")
        self.assertEqual(decision.buffer_minutes, 5)
        self.assertTrue(decision.should_alert)
        self.assertTrue(decision.is_estimated)

    def test_evaluate_departure_alert_returns_only_alertable_events(self):
        events = [
            CalendarEvent(
                summary="Soon",
                location="Yeoksam",
                start_time=datetime(2026, 4, 16, 12, 0, tzinfo=KST),
                event_id="event-soon",
            ),
            CalendarEvent(
                summary="Later",
                location="Jamsil",
                start_time=datetime(2026, 4, 16, 14, 0, tzinfo=KST),
                event_id="event-later",
            ),
        ]
        decisions = [
            departure_engine.DepartureDecision(
                event=events[0],
                transport_mode="transit",
                travel_minutes=40,
                buffer_minutes=10,
                departure_time=datetime(2026, 4, 16, 11, 10, tzinfo=KST),
                should_alert=True,
                is_estimated=False,
                provider="google",
            ),
            departure_engine.DepartureDecision(
                event=events[1],
                transport_mode="transit",
                travel_minutes=30,
                buffer_minutes=10,
                departure_time=datetime(2026, 4, 16, 13, 20, tzinfo=KST),
                should_alert=False,
                is_estimated=False,
                provider="google",
            ),
        ]

        with patch.object(departure_engine, "build_departure_decisions", return_value=decisions) as mock_build:
            alertable = departure_engine.evaluate_departure_alert(
                events,
                now=datetime(2026, 4, 16, 11, 10, tzinfo=KST),
            )

        self.assertEqual([item.event.event_id for item in alertable], ["event-soon"])
        mock_build.assert_called_once()

    def test_evaluate_departure_alert_fetches_events_when_none_provided(self):
        event = CalendarEvent(
            summary="Fetched",
            location="Hongdae",
            start_time=datetime(2026, 4, 16, 18, 0, tzinfo=KST),
            event_id="event-fetched",
        )
        decision = departure_engine.DepartureDecision(
            event=event,
            transport_mode="transit",
            travel_minutes=25,
            buffer_minutes=10,
            departure_time=datetime(2026, 4, 16, 17, 25, tzinfo=KST),
            should_alert=True,
            is_estimated=False,
            provider="google",
        )

        with patch.object(departure_engine, "get_upcoming_events", return_value=[event]) as mock_events, patch.object(
            departure_engine, "build_departure_decisions", return_value=[decision]
        ) as mock_build:
            alertable = departure_engine.evaluate_departure_alert()

        self.assertEqual(len(alertable), 1)
        self.assertEqual(alertable[0].event.event_id, "event-fetched")
        mock_events.assert_called_once_with()
        mock_build.assert_called_once_with([event], now=None)

    def test_build_departure_decisions_raises_when_home_address_missing(self):
        event = CalendarEvent(
            summary="Broken setup",
            location="Mapo",
            start_time=datetime(2026, 4, 16, 18, 0, tzinfo=KST),
            event_id="event-3",
        )
        settings = {
            "user": {
                "home_address": "",
                "default_transport": "transit",
            },
            "transport": {},
            "schedule": {"alert_window_minutes": 10},
        }

        with patch.object(departure_engine, "load_settings", return_value=settings):
            with self.assertRaisesRegex(RuntimeError, "HOME_ADDRESS is required"):
                departure_engine.build_departure_decisions([event])


if __name__ == "__main__":
    unittest.main()
