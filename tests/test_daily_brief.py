from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import main as entrypoint
from core.calendar_service import CalendarEvent
from core.daily_brief import (
    _outfit_occasion,
    first_outing, first_outing_outfit_due,
    call_day_brief, day_request, morning_is_due, prepare_alert_extras, segment_weather_line,
)
from core.notifier import NotificationDelivery, format_scheduled_alert_message, send_notifications
from core.scheduler import PrepStage, SchedulePlan, ScheduledAlert

KST = ZoneInfo("Asia/Seoul")
FAKE_CLI = Path(__file__).parent / "fixtures" / "fake_outfit_brief.py"
COMMAND = f"{sys.executable} {FAKE_CLI}"
NOW = datetime(2026, 11, 30, 8, 0, tzinfo=KST)


def make_plan(event: CalendarEvent, travel: int, label: str = "옷 입기") -> SchedulePlan:
    departure = event.start_time - timedelta(minutes=travel + 10)
    return SchedulePlan(
        event_id=event.event_id, summary=event.summary, location=event.location,
        event_start=event.start_time, travel_minutes=travel, is_estimated=False,
        departure_time=departure, prep_alert_time=None, transport_mode="transit",
        provider="google", buffer_minutes=10, occasion="casual",
        stages=(PrepStage(label, departure - timedelta(minutes=60)),),
        event_end=event.end_time,
    )


class DailyBriefTests(unittest.TestCase):
    def setUp(self):
        self.settings = {
            "user": {"default_transport": "transit"},
            "daily_brief": {"morning_time": "08:00", "home_city": "Seoul,KR"},
            "notification": {"enabled_channels": ["discord"]},
            "schedule": {"alert_window_minutes": 15},
        }

    def trip_preps(self, event_id="trip", middle=False):
        event = CalendarEvent("가상 여행", "가상 장소", NOW.replace(hour=12), event_id)
        labels = ["짐 챙기기 시작", "최종 짐 확인"]
        if middle:
            labels.insert(1, "중간 확인")
        stages = tuple(PrepStage(label, NOW + timedelta(minutes=i * 10))
                       for i, label in enumerate(labels))
        plan = replace(make_plan(event, 20), stages=stages)
        alerts = [ScheduledAlert("prep", s.alert_time, plan, stage_id=s.stage_id,
                                 stage_label=s.label) for s in stages]
        return event, plan, alerts

    def test_outfit_tone_can_differ_from_prep_profile(self):
        settings = {"prep_profiles": {"interview": {"outfit_occasion": "semi_formal"}, "formal": {}}}
        self.assertEqual(_outfit_occasion("interview", settings), "semi_formal")
        self.assertEqual(_outfit_occasion("formal", settings), "formal")
        self.assertEqual(_outfit_occasion("casual", {}), "casual")

    def test_first_outing_prefers_location(self):
        event, _, _ = self.trip_preps()
        earlier = replace(event, location="", start_time=NOW, event_id="fake-online")
        self.assertEqual(first_outing([earlier, event]), event)
        self.assertEqual(first_outing([earlier]), earlier)

    def previous_night_prep(self):
        start = datetime(2026, 12, 1, 0, 20, tzinfo=KST)
        event = CalendarEvent("가상 약속", "가상 장소", start, "night",
                              end_time=start + timedelta(minutes=45))
        plan = make_plan(event, 30)
        stage = plan.stages[0]
        alert = ScheduledAlert("prep", stage.alert_time, plan, stage_id=stage.stage_id,
                               stage_label=stage.label)
        return event, plan, alert

    def test_previous_night_prep_includes_next_day_outfit(self):
        event, plan, alert = self.previous_night_prep()
        self.assertEqual(alert.alert_time, NOW.replace(hour=22, minute=40))
        context = {}
        summary = {"feels_min": 5, "feels_max": 8}
        text = "가상 날씨\n가상 코디"
        today = []
        with patch("core.daily_brief.call_day_brief", return_value=(text, summary, None)) as call:
            extras, failures = prepare_alert_extras(
                [alert], today, [plan], self.settings, NOW.date(), pca_context=context,
            )
        call.assert_called_once()
        request = call.call_args.args[0]
        self.assertEqual(today, [])
        self.assertEqual(request["date"], NOW.date().isoformat())
        self.assertEqual(request["window"], {
            "start": "2026-11-30T23:40:00+09:00", "end": "2026-12-01T01:35:00+09:00",
        })
        self.assertEqual(request["segments"], [{
            "start": event.start_time.isoformat(), "end": event.end_time.isoformat(),
            "title": event.summary, "location": event.location, "occasion": "casual",
        }])
        self.assertEqual(failures, [])
        self.assertEqual(extras, {alert.dedup_key: text})
        self.assertEqual(context, {alert.dedup_key: summary})

    def test_previous_night_prep_deduplicates_outfit_event(self):
        event, plan, alert = self.previous_night_prep()
        existing = replace(event, summary="수정된 가상 약속")
        with patch("core.daily_brief.call_day_brief", return_value=("코디", None, None)) as call:
            prepare_alert_extras([alert], [existing], [plan], self.settings, NOW.date())
        call.assert_called_once()
        self.assertEqual([s["title"] for s in call.call_args.args[0]["segments"]], [existing.summary])

    def test_previous_night_prep_preserves_today_first_outing(self):
        event, plan, alert = self.previous_night_prep()
        today, today_plan, _ = self.trip_preps()
        with patch("core.daily_brief.call_day_brief", return_value=("날씨\n코디", None, None)) as call:
            extras, failures = prepare_alert_extras(
                [alert], [today], [today_plan, plan], self.settings, NOW.date(),
            )
        call.assert_called_once()
        self.assertEqual([s["title"] for s in call.call_args.args[0]["segments"]], [event.summary])
        self.assertEqual(extras, {alert.dedup_key: "날씨"})
        self.assertEqual(failures, [])

    def test_previous_night_prep_excludes_unrelated_tomorrow_plans(self):
        event, plan, alert = self.previous_night_prep()
        other = replace(event, event_id="other", summary="다른 가상 약속",
                        start_time=event.start_time.replace(hour=9), end_time=None)
        with patch("core.daily_brief.call_day_brief", return_value=("날씨\n코디", None, None)) as call:
            extras, failures = prepare_alert_extras(
                [alert], [], [plan, make_plan(other, 20)], self.settings, NOW.date(),
            )
        call.assert_called_once()
        self.assertEqual([s["title"] for s in call.call_args.args[0]["segments"]], [event.summary])
        self.assertEqual(extras, {alert.dedup_key: "날씨\n코디"})
        self.assertEqual(failures, [])

    def test_followup_requires_target_and_expires_at_start(self):
        event, plan, (first, last) = self.trip_preps()
        departure = ScheduledAlert("departure", plan.departure_time, plan)
        self.assertEqual(first_outing_outfit_due([departure], [first], set(), plan.departure_time),
                         {event.event_id})
        self.assertFalse(first_outing_outfit_due([departure], [last], set(), plan.departure_time))
        self.assertFalse(first_outing_outfit_due([departure], [first], set(), event.start_time))

    def test_sealed_first_prep_transfers_full_brief_to_latest(self):
        event, plan, (first, latest) = self.trip_preps()
        context = {}
        summary = {"feels_min": 9, "feels_max": 15}
        text = "가짜 날씨\n가짜 코디"
        with patch("core.daily_brief.call_day_brief", return_value=(text, summary, None)) as call:
            extras, failures = prepare_alert_extras(
                [latest], [event], [plan], self.settings, NOW.date(),
                sealed_alerts=[first], pca_context=context,
            )
        call.assert_called_once()
        self.assertEqual(failures, [])
        self.assertEqual(extras, {latest.dedup_key: text})
        self.assertEqual(context, {latest.dedup_key: summary})
        with patch("core.notifier.pca_enabled", return_value=True), patch(
            "core.notifier.pca_allow", return_value=(False, None, "deny")
        ) as allow, patch("core.notifier._send_channel", return_value=NotificationDelivery(
            "discord", latest.event_id, True
        )) as send:
            send_notifications([latest], self.settings, extras=extras, pca_context=context)
        allow.assert_called_once()
        send.assert_called_once()
        self.assertEqual(send.call_args.args[2], format_scheduled_alert_message(latest))

    def test_unrelated_sealed_prep_does_not_transfer_brief(self):
        event, plan, (_, middle, latest) = self.trip_preps(middle=True)
        _, _, (other, _) = self.trip_preps("other")
        for sealed in (other, middle):
            with self.subTest(key=sealed.dedup_key), patch("core.daily_brief.call_day_brief") as call:
                result = prepare_alert_extras(
                    [latest], [event], [plan], self.settings, NOW.date(), sealed_alerts=[sealed],
                )
                self.assertEqual(result, ({}, []))
                call.assert_not_called()

    def test_transferred_brief_stays_compact_after_commute_morning(self):
        event, plan, (first, latest) = self.trip_preps()
        self.settings["commute"] = {
            "enabled": True, "weekdays": ["mon"], "leave": "08:20", "return": "19:00",
        }
        summary = {"feels_min": 9, "feels_max": 15}
        with patch.dict(os.environ, {"WORK_ADDRESS": "가상 직장"}), patch(
            "core.daily_brief.call_day_brief", return_value=("가짜 코디", summary, None)
        ):
            result = prepare_alert_extras(
                [latest], [event], [plan], self.settings, NOW.date(),
                sealed_alerts=[first], morning_sent=True,
            )
        self.assertEqual(result, ({latest.dedup_key: "🌤️ 이 일정 시간대 체감 9~15°C"}, []))

    def test_morning_time_defaults_for_missing_or_invalid_settings(self):
        brief = self.settings["daily_brief"]
        brief.pop("morning_time")
        invalid_settings = (
            {},
            *({"morning_time": value} for value in (
                None, 800, "", "08-00", "08:00:00", "24:00", "08:60", "+8:00", "0_8:00",
            )),
        )
        for overrides in invalid_settings:
            with self.subTest(overrides=overrides):
                settings = {**self.settings, "daily_brief": {**brief, **overrides}}
                self.assertFalse(morning_is_due(NOW - timedelta(minutes=1), settings))
                self.assertTrue(morning_is_due(NOW, settings))
                self.assertFalse(morning_is_due(NOW + timedelta(minutes=45), settings))

    def test_custom_morning_time_window(self):
        for value in (" 9:05 ", " 9 : 5 "):
            self.settings["daily_brief"]["morning_time"] = value
            for minute, expected in ((4, False), (5, True), (49, True), (50, False)):
                with self.subTest(value=value, minute=minute):
                    now = NOW.replace(hour=9, minute=minute)
                    self.assertEqual(morning_is_due(now, self.settings), expected)

    def test_two_events_window_and_missing_end(self):
        first = CalendarEvent("첫 일정", "가상 장소 A", NOW.replace(hour=16), "a",
                              end_time=NOW.replace(hour=17))
        second = CalendarEvent("다음 일정", "가상 장소 B", NOW.replace(hour=19), "b")
        plans = [make_plan(first, 20), make_plan(second, 30)]
        request = day_request(NOW.date(), [first, second], plans, self.settings)
        self.assertEqual(request["window"]["start"], plans[0].departure_time.isoformat())
        self.assertEqual(request["window"]["end"], (second.start_time + timedelta(minutes=90)).isoformat())
        self.assertEqual(request["segments"][1]["end"], (second.start_time + timedelta(hours=1)).isoformat())
        self.assertEqual(request["segments"][0]["occasion"], "casual")

    def test_fake_cli_failure_modes_preserve_original_prep(self):
        event = CalendarEvent("가상 일정", "가상 장소", NOW.replace(hour=12), "a")
        plan = make_plan(event, 20)
        stage = plan.stages[0]
        alert = ScheduledAlert("prep", stage.alert_time, plan, stage_id=stage.stage_id,
                               stage_label=stage.label)
        original = format_scheduled_alert_message(alert)
        with patch.dict(os.environ, {"OUTFIT_BRIEF_CMD": COMMAND}):
            for mode, expected in (("exit", "exit_nonzero"), ("not_ok", "not_ok"),
                                   ("broken", "invalid_json"), ("sleep", "timeout")):
                with self.subTest(mode=mode), patch.dict(os.environ, {"FAKE_BRIEF_MODE": mode}), patch(
                    "core.daily_brief.DEFAULT_TIMEOUT_SECONDS", 0.01 if mode == "sleep" else 90
                ):
                    extras, failures = prepare_alert_extras(
                        [alert], [event], [plan], self.settings, NOW.date()
                    )
                    self.assertEqual(extras, {})
                    self.assertEqual(failures, [expected])
                    self.assertEqual(format_scheduled_alert_message(alert), original)
                    seen: list[str] = []
                    with patch("core.notifier._send_channel", side_effect=lambda channel, decision, message, settings: (
                        seen.append(message) or NotificationDelivery(channel, decision.event_id, True)
                    )):
                        send_notifications([alert], self.settings, extras=extras)
                    self.assertEqual(seen, [original])

    def test_first_clothing_stage_gets_full_brief_later_stage_gets_one_line(self):
        first = CalendarEvent("첫 일정", "가상 장소 A", NOW.replace(hour=16), "a")
        later = CalendarEvent("뒤 일정", "가상 장소 B", NOW.replace(hour=19), "b")
        first_plan = make_plan(first, 20)
        earlier = PrepStage("샤워", first_plan.stages[0].alert_time - timedelta(minutes=30))
        first_plan = SchedulePlan(**{
            **vars(first_plan), "stages": (earlier, first_plan.stages[0]),
        })
        later_plan = make_plan(later, 30, label="준비 시작")
        alerts = [
            ScheduledAlert("prep", earlier.alert_time, first_plan,
                           stage_id=earlier.stage_id, stage_label=earlier.label),
            ScheduledAlert("prep", first_plan.stages[1].alert_time, first_plan,
                           stage_id="옷 입기", stage_label="옷 입기"),
            ScheduledAlert("prep", later_plan.stages[0].alert_time, later_plan,
                           stage_id="준비 시작", stage_label="준비 시작"),
        ]
        with patch.dict(os.environ, {"OUTFIT_BRIEF_CMD": COMMAND, "FAKE_BRIEF_MODE": "ok"}):
            extras, failures = prepare_alert_extras(
                alerts, [first, later], [first_plan, later_plan], self.settings, NOW.date()
            )
        self.assertEqual(failures, [])
        self.assertNotIn(alerts[0].dedup_key, extras)
        self.assertIn("가짜 날씨", extras[alerts[1].dedup_key])
        self.assertEqual(extras[alerts[2].dedup_key], "🌤️ 이 일정 시간대 체감 9~15°C")

    def test_invalid_feels_like_values_use_first_nonblank_text_line(self):
        first_line = "가짜 날씨"
        text = f"\n  \n  {first_line}  \n가짜 둘째 줄"
        long_line = first_line + " " + "x" * 180
        long_text = f"\n  \n  {long_line}  \n가짜 둘째 줄"
        valid_summary = {"feels_min": 9, "feels_max": 15}
        invalid_values = (True, False, float("nan"), float("inf"), float("-inf"), None, "9")
        for field in valid_summary:
            for value in invalid_values:
                with self.subTest(field=field, value=value):
                    summary = {**valid_summary, field: value}
                    self.assertEqual(segment_weather_line(text, summary), first_line)
                    self.assertEqual(segment_weather_line(long_text, summary), long_line[:180])
            with self.subTest(missing=field):
                summary = valid_summary.copy()
                del summary[field]
                self.assertEqual(segment_weather_line(text, summary), first_line)

    def test_segment_weather_line_formats_negative_fraction_and_zero(self):
        self.assertEqual(
            segment_weather_line("가짜 날씨", {"feels_min": -2.5, "feels_max": 0}),
            "🌤️ 이 일정 시간대 체감 -2.5~0°C",
        )

    def test_later_prep_uses_fallback_from_successful_cli_with_invalid_temperature(self):
        first = CalendarEvent("가상 첫 일정", "가상 장소 A", NOW.replace(hour=16), "a")
        later = CalendarEvent("가상 후속 일정", "가상 장소 B", NOW.replace(hour=19), "b")
        first_plan, later_plan = make_plan(first, 20), make_plan(later, 30, label="준비 시작")
        stage = later_plan.stages[0]
        alert = ScheduledAlert("prep", stage.alert_time, later_plan, stage_id=stage.stage_id,
                               stage_label=stage.label)
        stdout = json.dumps({
            "version": 1,
            "ok": True,
            "text": "\n  \n  가짜 대체 문구  \n가짜 stdout 확인용 둘째 줄",
            "summary": {"feels_min": 9, "feels_max": float("inf")},
        }, ensure_ascii=False)
        result = subprocess.CompletedProcess(
            ["fake-brief"], 0, stdout=stdout, stderr="가짜 stderr 확인용 문구",
        )
        output = io.StringIO()
        with patch.dict(os.environ, {"OUTFIT_BRIEF_CMD": "fake-brief"}), patch(
            "core.daily_brief.subprocess.run", return_value=result
        ) as run, self.assertNoLogs(level="DEBUG"), redirect_stdout(output), redirect_stderr(output):
            extras, failures = prepare_alert_extras(
                [alert], [first, later], [first_plan, later_plan], self.settings, NOW.date()
            )
        run.assert_called_once()
        self.assertEqual(extras, {alert.dedup_key: "가짜 대체 문구"})
        self.assertEqual(failures, [])
        self.assertEqual(output.getvalue(), "")

    def test_disabled_command_does_not_invoke_cli(self):
        with patch.dict(os.environ, {"OUTFIT_BRIEF_CMD": ""}), patch(
            "core.daily_brief.subprocess.run"
        ) as run:
            text, summary, reason = call_day_brief(day_request(NOW.date(), [], [], self.settings))
        self.assertEqual((text, summary, reason), (None, None, "disabled"))
        run.assert_not_called()

    def test_disabled_command_skips_extra_calendar_query_in_main(self):
        with patch.dict(os.environ, {"OUTFIT_BRIEF_CMD": ""}), patch.object(
            entrypoint, "load_dotenv_file"
        ), patch.object(entrypoint, "load_settings", return_value=self.settings), patch.object(
            entrypoint, "validate_environment", return_value={"GOOGLE_CALENDAR_IDS": "fake"}
        ), patch.object(entrypoint, "ensure_runtime_dir"), patch.object(
            entrypoint, "load_or_build_daily_schedule", return_value=[]
        ), patch.object(entrypoint, "get_alert_candidates", return_value=[]), patch.object(
            entrypoint, "get_day_events"
        ) as day_events, patch.object(entrypoint, "send_notifications", return_value=[]), redirect_stdout(
            io.StringIO()
        ):
            self.assertEqual(entrypoint.main(), 0)
        day_events.assert_not_called()

    def test_morning_brief_sends_once_and_new_event_can_get_outfit(self):
        event = CalendarEvent("가상 일정", "가상 장소", NOW.replace(hour=12), "new-event")
        plan = make_plan(event, 20)
        stage = plan.stages[0]
        alert = ScheduledAlert("prep", stage.alert_time, plan, stage_id=stage.stage_id,
                               stage_label=stage.label)
        sent_messages: list[str] = []

        def fake_send(channel, decision, message, settings):
            sent_messages.append(message)
            return NotificationDelivery(channel, decision.event_id, True,
                                        dedup_key=decision.dedup_key)

        with tempfile.TemporaryDirectory(dir=entrypoint.BASE_DIR) as tempdir, patch.dict(os.environ, {
            "OUTFIT_BRIEF_CMD": COMMAND, "FAKE_BRIEF_MODE": "ok",
        }), patch("core.dedup.SENT_ALERTS_PATH", Path(tempdir) / "sent_alerts.json"), patch(
            "core.dedup._current_time_kst", return_value=NOW
        ), patch.object(entrypoint, "get_trip_candidates", return_value=[]), patch.object(
            entrypoint, "load_dotenv_file"
        ), patch.object(entrypoint, "load_settings", return_value=self.settings), patch.object(
            entrypoint, "validate_environment", return_value={"GOOGLE_CALENDAR_IDS": "fake"}
        ), patch.object(entrypoint, "ensure_runtime_dir"), patch.object(
            entrypoint, "datetime", wraps=datetime
        ) as fake_datetime, patch("core.notifier._send_channel", side_effect=fake_send), patch.object(
            entrypoint, "get_day_events", side_effect=[[], [], [event]]
        ), patch.object(entrypoint, "load_or_build_daily_schedule", side_effect=[[], [], [plan]]), patch.object(
            entrypoint, "get_alert_candidates", side_effect=[[], [], [alert]]
        ):
            fake_datetime.now.side_effect = [NOW, NOW + timedelta(minutes=5), NOW + timedelta(minutes=10)]
            with redirect_stdout(io.StringIO()):
                self.assertEqual(entrypoint.main(), 0)
                self.assertEqual(entrypoint.main(), 0)
                self.assertEqual(entrypoint.main(), 0)

        self.assertEqual(len(sent_messages), 2)
        self.assertIn("오늘의 날씨", sent_messages[0])
        self.assertIn("가짜 날씨", sent_messages[1])
        self.assertIn("가상 일정", sent_messages[1])


if __name__ == "__main__":
    unittest.main()
