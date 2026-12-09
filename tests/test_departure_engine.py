from __future__ import annotations

import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from core.calendar_service import CalendarEvent
from core.maps_service import TravelResult
from core import departure_engine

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

        def travel_result(origin, destination, transport_mode, arrival_time=None):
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
            "Seoul Station", "Gangnam", "transit", arrival_time=datetime(2026, 4, 16, 15, 0, tzinfo=KST)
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
