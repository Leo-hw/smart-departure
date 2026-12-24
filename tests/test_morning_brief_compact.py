from __future__ import annotations

import io
import json
import os
import shlex
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, time, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import main as entrypoint
from core.calendar_service import CalendarEvent
from core.daily_brief import call_day_brief, prepare_alert_extras
from core.dedup import mark_successful_deliveries
from core.notifier import NotificationDelivery, PlainTextAlert
from core.scheduler import PrepStage, SchedulePlan, ScheduledAlert

KST = ZoneInfo("Asia/Seoul")
NOW = datetime(2026, 11, 30, 8, 0, tzinfo=KST)
WORK_ADDRESS = "가상 직장 주소"
COMPACT_LINE = "🌤️ 이 일정 시간대 체감 9~15°C"
FAKE_CLI = Path(__file__).resolve().parent / "fixtures" / "fake_outfit_brief.py"


def make_plan(event: CalendarEvent, travel: int) -> SchedulePlan:
    departure = event.start_time - timedelta(minutes=travel + 10)
    return SchedulePlan(
        event_id=event.event_id, summary=event.summary, location=event.location,
        event_start=event.start_time, travel_minutes=travel, is_estimated=False,
        departure_time=departure, prep_alert_time=None, transport_mode="transit",
        provider="google", buffer_minutes=10, occasion="casual",
        stages=(
            PrepStage("샤워", departure - timedelta(minutes=90)),
            PrepStage("옷 입기", departure - timedelta(minutes=60)),
        ),
        event_end=event.end_time,
    )


class MorningBriefCompactTests(unittest.TestCase):
    def setUp(self):
        self.settings = {
            "user": {"default_transport": "transit"},
            "commute": {
                "enabled": True,
                "weekdays": ["mon", "tue", "wed", "thu", "fri"],
                "leave": "08:20",
                "return": "19:00",
            },
            "notification": {"enabled_channels": ["discord"]},
        }
        self.enterContext(patch.dict(os.environ, {
            "WORK_ADDRESS": WORK_ADDRESS,
            "OUTFIT_BRIEF_CMD": shlex.join([sys.executable, str(FAKE_CLI)]),
            "OUTFIT_BRIEF_CWD": str(FAKE_CLI.parent),
            "FAKE_BRIEF_MODE": "ok",
        }))

    def prepare_first_outing(self, now=NOW, *, morning_sent):
        events = [
            CalendarEvent(
                "가상 일정", "가상 장소", now.replace(hour=hour), str(hour),
                end_time=now.replace(hour=hour + 1),
            )
            for hour in (12, 16)
        ]
        plans = [make_plan(event, 20) for event in events]
        alerts = [
            ScheduledAlert(
                "prep", stage.alert_time, plans[0],
                stage_id=stage.stage_id, stage_label=stage.label,
            )
            for stage in plans[0].stages
        ]
        extras, failures = prepare_alert_extras(
            alerts, events, plans, self.settings, now.date(), morning_sent=morning_sent,
        )
        self.assertEqual(failures, [])
        return extras, alerts

    def test_commute_day_morning_sent_first_stage_gets_one_line(self):
        extras, (shower, clothing) = self.prepare_first_outing(morning_sent=True)
        self.assertNotIn(shower.dedup_key, extras)
        self.assertEqual(extras[clothing.dedup_key], COMPACT_LINE)

    def test_commute_day_one_line_request_has_single_segment_without_address(self):
        with patch("core.daily_brief.call_day_brief", wraps=call_day_brief) as call:
            self.prepare_first_outing(morning_sent=True)

        call.assert_called_once()
        request = call.call_args.args[0]
        self.assertEqual(len(request["segments"]), 1)
        self.assertEqual(request["segments"][0]["start"], NOW.replace(hour=12).isoformat())
        self.assertEqual(request["window"], {
            "start": NOW.replace(hour=11, minute=30).isoformat(),
            "end": NOW.replace(hour=13, minute=20).isoformat(),
        })
        self.assertNotIn(WORK_ADDRESS, json.dumps(request, ensure_ascii=False))

    def test_prepare_alert_extras_fills_pca_context_only_for_success(self):
        event = CalendarEvent("가상 일정", "가상 장소", NOW.replace(hour=12), "first")
        plan = make_plan(event, 20)
        stage = plan.stages[1]
        alert = ScheduledAlert("prep", stage.alert_time, plan,
                               stage_id=stage.stage_id, stage_label=stage.label)
        for mode, expected in (("ok", {alert.dedup_key: {
                "outer": "가디건", "feels_min": 9, "feels_max": 15}}), ("not_ok", {})):
            with self.subTest(mode=mode), patch.dict(
                os.environ, {"OUTFIT_BRIEF_CMD": shlex.join([sys.executable, str(FAKE_CLI)]), "FAKE_BRIEF_MODE": mode}
            ):
                context: dict = {}
                result = prepare_alert_extras(
                    [alert], [event], [plan], self.settings, NOW.date(), pca_context=context,
                )
                self.assertEqual(len(result), 2)
                self.assertEqual(context, expected)

    def test_morning_not_sent_keeps_full_brief(self):
        extras, (_, clothing) = self.prepare_first_outing(morning_sent=False)
        self.assertIn("가짜 날씨", extras[clothing.dedup_key])

    def test_commute_inactive_keeps_full_brief_even_if_morning_sent(self):
        for case, enabled, address, now in (
            ("disabled", False, WORK_ADDRESS, NOW),
            ("empty address", True, "", NOW),
            ("Saturday", True, WORK_ADDRESS, NOW + timedelta(days=5)),
        ):
            with (
                self.subTest(case=case),
                patch.dict(self.settings["commute"], {"enabled": enabled}),
                patch.dict(os.environ, {"WORK_ADDRESS": address}),
            ):
                extras, (_, clothing) = self.prepare_first_outing(now, morning_sent=True)
                self.assertIn("가짜 날씨", extras[clothing.dedup_key])

    def test_main_uses_dedup_record_for_morning_sent(self):
        event = CalendarEvent("가상 일정", "가상 장소", NOW.replace(hour=9, minute=30), "first")
        plan = make_plan(event, 20)
        clothing = plan.stages[1]
        alert = ScheduledAlert(
            "prep", clothing.alert_time, plan,
            stage_id=clothing.stage_id, stage_label=clothing.label,
        )
        day_key = f"brief:day:{NOW.date().isoformat()}"
        morning = PlainTextAlert(
            day_key, day_key, datetime.combine(NOW.date() + timedelta(days=1), time.min, KST), "",
        )

        def fake_send(channel, decision, message, settings):
            return NotificationDelivery(channel, decision.event_id, True, dedup_key=decision.dedup_key)

        for morning_sent in (True, False):
            stdout = io.StringIO()
            with (
                self.subTest(morning_sent=morning_sent),
                tempfile.TemporaryDirectory(dir=FAKE_CLI.parents[2]) as tempdir,
                patch("core.dedup.SENT_ALERTS_PATH", Path(tempdir) / "sent_alerts.json"),
                patch("core.dedup._current_time_kst", return_value=NOW),
                patch.object(entrypoint, "datetime", wraps=datetime) as fake_datetime,
                patch.object(entrypoint, "load_dotenv_file"),
                patch.object(entrypoint, "load_settings", return_value=self.settings),
                patch.object(entrypoint, "validate_environment", return_value={"GOOGLE_CALENDAR_IDS": "fake"}),
                patch.object(entrypoint, "ensure_runtime_dir"),
                patch.object(entrypoint, "get_trip_candidates", return_value=[]),
                patch.object(entrypoint, "get_day_events", return_value=[event]),
                patch.object(entrypoint, "load_or_build_daily_schedule", return_value=[plan]),
                patch.object(entrypoint, "get_alert_candidates", return_value=[alert]),
                # 출근일 08:00 아침 브리프(T-024-1)가 같은 실행에 함께 나가는 경우는 T-024-3에서 그대로 두기로 했다.
                # 이 시험은 준비 알림 문구만 보므로 아침 브리프 발송은 끈다.
                patch.object(entrypoint, "morning_brief_wanted", return_value=False),
                patch.object(entrypoint, "send_failure_notification"),
                patch("core.notifier._send_channel", side_effect=fake_send) as send,
                redirect_stdout(stdout),
            ):
                fake_datetime.now.return_value = NOW
                if morning_sent:
                    mark_successful_deliveries([morning], settings=self.settings)
                self.assertEqual(entrypoint.main(), 0)
                send.assert_called_once()
                message = send.call_args.args[2]
                if morning_sent:
                    self.assertEqual(message.split("\n\n")[-1], COMPACT_LINE)
                    self.assertNotIn("가짜 날씨", message)
                else:
                    self.assertIn("가짜 날씨", message)
                self.assertNotIn(WORK_ADDRESS, stdout.getvalue())
