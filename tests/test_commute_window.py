from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import main as entrypoint
from core.calendar_service import CalendarEvent
from core.daily_brief import KST, day_request, morning_brief_wanted, prepare_alert_extras
from core.notifier import NotificationDelivery
from core.scheduler import PrepStage, SchedulePlan, ScheduledAlert

NOW = datetime(2026, 11, 30, 8, 0, tzinfo=KST)
WORK_ADDRESS = "가상 직장 주소"


def make_plan(event: CalendarEvent, travel: int) -> SchedulePlan:
    departure = event.start_time - timedelta(minutes=travel + 10)
    return SchedulePlan(
        event_id=event.event_id, summary=event.summary, location=event.location,
        event_start=event.start_time, travel_minutes=travel, is_estimated=False,
        departure_time=departure, prep_alert_time=None, transport_mode="transit",
        provider="google", buffer_minutes=10, occasion="casual",
        stages=(PrepStage("옷 입기", departure - timedelta(minutes=60)),),
        event_end=event.end_time,
    )


class CommuteWindowTests(unittest.TestCase):
    def setUp(self):
        self.settings = {
            "user": {"default_transport": "transit"},
            "commute": {
                "enabled": True,
                "weekdays": ["mon", "tue", "wed", "thu", "fri"],
                "leave": "08:20",
                "return": "19:00",
            },
        }
        self.commute = self.settings["commute"]
        self.events = [self.event_at(12), self.event_at(16)]
        self.plans = [make_plan(event, 20) for event in self.events]
        self.enterContext(patch.dict(os.environ, {"WORK_ADDRESS": WORK_ADDRESS}))

    def event_at(self, hour):
        return CalendarEvent(
            "가상 일정", "가상 장소", NOW.replace(hour=hour), str(hour),
            end_time=NOW.replace(hour=hour + 1),
        )

    def assert_unchanged(self, day=NOW.date()):
        for events, plans in ((self.events, self.plans), ([], [])):
            with self.subTest(event_count=len(events)):
                self.assertEqual(
                    day_request(day, events, plans, self.settings, include_commute=True),
                    day_request(day, events, plans, self.settings, include_commute=False),
                )

    def assert_window(self, request, start_hour, start_minute, end_hour, end_minute=0):
        self.assertEqual(request["window"], {
            "start": NOW.replace(hour=start_hour, minute=start_minute).isoformat(),
            "end": NOW.replace(hour=end_hour, minute=end_minute).isoformat(),
        })

    def test_disabled_by_default_matches_t023(self):
        self.commute["enabled"] = False
        self.assert_unchanged()
        del self.settings["commute"]
        self.assert_unchanged()

    def test_missing_work_address_keeps_t023(self):
        del os.environ["WORK_ADDRESS"]
        self.assert_unchanged()
        os.environ["WORK_ADDRESS"] = "  "
        self.assert_unchanged()

    def test_string_false_from_fallback_parser_is_off(self):
        self.commute["enabled"] = "false"
        self.assert_unchanged()

    def test_weekday_daytime_event_widens_to_commute_and_early_start_is_kept(self):
        self.commute["weekdays"] = [" MON "]
        for hour, start_hour, start_minute in ((12, 8, 20), (7, 6, 30)):
            with self.subTest(hour=hour):
                event = self.event_at(hour)
                request = day_request(
                    NOW.date(), [event], [make_plan(event, 20)], self.settings,
                    include_commute=True,
                )
                self.assert_window(request, start_hour, start_minute, 19)

    def test_weekday_after_work_event_extends_end(self):
        event = self.event_at(20)
        request = day_request(
            NOW.date(), [event], [make_plan(event, 30)], self.settings, include_commute=True,
        )
        self.assert_window(request, 8, 20, 21, 30)

    def test_weekday_no_events_uses_commute_window(self):
        for enabled in (True, "true", "yes", "on", "1"):
            with self.subTest(enabled=enabled):
                self.commute["enabled"] = enabled
                request = day_request(NOW.date(), [], [], self.settings, include_commute=True)
                self.assert_window(request, 8, 20, 19)
                self.assertEqual(request["segments"], [])

    def test_weekend_unchanged(self):
        for day in (5, 6):
            with self.subTest(day=day):
                self.assert_unchanged(NOW.date().replace(month=12, day=day))

    def test_invalid_times_and_weekdays_fall_back_without_error(self):
        for overrides in (
            {"leave": "8시"},
            {"leave": "8:20"},
            {"leave": 500},
            {"return": "24:00"},
            {"leave": "19:00", "return": "08:00"},
            {"leave": "19:00"},
            {"weekdays": "mon"},
            {"weekdays": ["mon", "invalid"]},
        ):
            with self.subTest(overrides=overrides), patch.dict(self.commute, overrides):
                self.assert_unchanged()

    def test_segment_line_request_ignores_commute(self):
        alerts = [
            ScheduledAlert("prep", stage.alert_time, plan, stage_id=stage.stage_id, stage_label=stage.label)
            for plan in self.plans
            for stage in plan.stages
        ]
        with patch("core.daily_brief.call_day_brief", return_value=("가짜 날씨", None, None)) as call:
            prepare_alert_extras(alerts, self.events, self.plans, self.settings, NOW.date())

        first, later = [invocation.args[0] for invocation in call.call_args_list]
        self.assert_window(first, 8, 20, 19)
        self.assertEqual(len(first["segments"]), 2)
        self.assert_window(later, 15, 30, 17, 20)
        self.assertEqual(len(later["segments"]), 1)

    def test_work_address_not_in_request_or_logs(self):
        stdout = io.StringIO()
        with (
            patch.dict(os.environ, {"OUTFIT_BRIEF_CMD": "fake"}),
            patch.object(entrypoint, "load_dotenv_file"),
            patch.object(entrypoint, "load_settings", return_value=self.settings),
            patch.object(entrypoint, "validate_environment"),
            patch.object(entrypoint, "ensure_runtime_dir"),
            patch.object(entrypoint, "load_or_build_daily_schedule", return_value=[]),
            patch.object(entrypoint, "get_alert_candidates", return_value=[]),
            patch.object(entrypoint, "filter_pending_decisions", side_effect=lambda alerts, **_: (alerts, [])),
            patch.object(entrypoint, "get_day_events", return_value=[]),
            patch.object(entrypoint, "send_notifications", return_value=[]),
            patch.object(entrypoint, "call_day_brief", return_value=("가짜 날씨", None, None)) as call,
            patch.object(entrypoint, "datetime", wraps=datetime) as fake_datetime,
            redirect_stdout(stdout),
        ):
            fake_datetime.now.return_value = NOW
            self.assertEqual(entrypoint.main(), 0)

        call.assert_called_once()
        request = call.call_args.args[0]
        self.assert_window(request, 8, 20, 19)
        self.assertNotIn(WORK_ADDRESS, json.dumps(request, ensure_ascii=False))
        self.assertNotIn(WORK_ADDRESS, stdout.getvalue())

    def test_morning_brief_wanted_on_commute_day_with_events(self):
        self.assertTrue(morning_brief_wanted(NOW.date(), self.events, self.plans, self.settings))

    def test_morning_brief_wanted_ignores_next_day_plans(self):
        self.commute["enabled"] = False
        tomorrow = (NOW + timedelta(days=1)).replace(hour=0, minute=20)
        event = CalendarEvent("가상 일정", "가상 장소", tomorrow, "after-midnight")
        plans = [make_plan(event, 30)]
        self.assertTrue(morning_brief_wanted(NOW.date(), [], plans, self.settings))
        self.assertFalse(morning_brief_wanted(NOW.date(), [], self.plans + plans, self.settings))

    def test_morning_brief_wanted_falls_back_when_commute_inactive(self):
        for case, day, commute, env in (
            ("disabled", NOW.date(), {"enabled": False}, {}),
            ("missing address", NOW.date(), {}, {"WORK_ADDRESS": ""}),
            ("Saturday", (NOW + timedelta(days=5)).date(), {}, {}),
        ):
            with self.subTest(case=case), patch.dict(self.commute, commute), patch.dict(os.environ, env):
                self.assertFalse(morning_brief_wanted(day, self.events, self.plans, self.settings))
                self.assertFalse(morning_brief_wanted(day, [], self.plans, self.settings))
                self.assertTrue(morning_brief_wanted(day, [], [], self.settings))

    def run_morning_brief(self, *times):
        self.settings["notification"] = {"enabled_channels": ["discord"]}
        stdout = io.StringIO()

        def fake_send(channel, decision, message, settings):
            return NotificationDelivery(channel, decision.event_id, True, dedup_key=decision.dedup_key)

        with (
            tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as tempdir,
            patch.dict(os.environ, {"OUTFIT_BRIEF_CMD": "fake"}),
            patch("core.dedup.SENT_ALERTS_PATH", Path(tempdir) / "sent_alerts.json"),
            patch("core.dedup._current_time_kst") as dedup_clock,
            patch("core.notifier._send_channel", side_effect=fake_send) as send,
            patch.object(entrypoint, "load_dotenv_file"),
            patch.object(entrypoint, "load_settings", return_value=self.settings),
            patch.object(entrypoint, "validate_environment"),
            patch.object(entrypoint, "ensure_runtime_dir"),
            patch.object(entrypoint, "load_or_build_daily_schedule", return_value=self.plans),
            patch.object(entrypoint, "get_alert_candidates", return_value=[]),
            patch.object(entrypoint, "get_day_events", return_value=self.events),
            patch.object(entrypoint, "get_trip_candidates", return_value=[]),
            patch.object(entrypoint, "call_day_brief", return_value=("가짜 날씨", None, None)) as call,
            patch.object(entrypoint, "datetime", wraps=datetime) as fake_datetime,
            redirect_stdout(stdout),
        ):
            for now in times:
                fake_datetime.now.return_value = now
                dedup_clock.return_value = now
                self.assertEqual(entrypoint.main(), 0)

        return call, send, stdout.getvalue()

    def test_main_sends_commute_morning_brief_with_events_once(self):
        call, send, stdout = self.run_morning_brief(
            NOW, NOW + timedelta(minutes=5), NOW + timedelta(minutes=10)
        )

        send.assert_called_once()
        _, decision, message, _ = send.call_args.args
        self.assertEqual(decision.dedup_key, f"brief:day:{NOW.date().isoformat()}")
        self.assertIn("오늘의 날씨", message)
        call.assert_called_once()
        request = call.call_args.args[0]
        self.assert_window(request, 8, 20, 19)
        self.assertEqual(len(request["segments"]), 2)
        self.assertNotIn(WORK_ADDRESS, json.dumps(request, ensure_ascii=False))
        self.assertNotIn(WORK_ADDRESS, stdout)

    def test_main_non_commute_day_with_events_skips_morning_brief(self):
        self.commute["enabled"] = False
        call, send, _ = self.run_morning_brief(NOW)

        call.assert_not_called()
        send.assert_not_called()
