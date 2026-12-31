from __future__ import annotations

import io
import json
import os
import shlex
import sys
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, time, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import main as entrypoint
from core.calendar_service import CalendarEvent
from core.daily_brief import call_day_brief, prepare_alert_extras
from core.dedup import mark_successful_deliveries
from core.notifier import NotificationDelivery, PlainTextAlert
from core.notifier import format_scheduled_alert_message
from core.privacy import short_id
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

    @contextmanager
    def main_case(self, failed_channels=(), denied=(), failed_prep=False, stages=None):
        event = CalendarEvent("가상 일정", "가상 장소", NOW.replace(hour=9, minute=30), "first")
        plan = make_plan(event, 20)
        if stages:
            plan = replace(plan, stages=stages)
        alerts = [
            ScheduledAlert("prep", stage.alert_time, plan,
                           stage_id=stage.stage_id, stage_label=stage.label)
            for stage in (stages or plan.stages[1:])
        ]
        day_key = f"brief:day:{NOW.date().isoformat()}"
        morning = PlainTextAlert(
            day_key, day_key, datetime.combine(NOW.date() + timedelta(days=1), time.min, KST), "",
        )

        def fake_send(channel, decision, message, settings):
            if decision.dedup_key == day_key:
                success = channel not in failed_channels
            else:
                success = not failed_prep
            return NotificationDelivery(channel, decision.event_id, success, dedup_key=decision.dedup_key)

        def allow(entity, *args, **kwargs):
            kind = "day" if entity == day_key else "prep"
            return kind not in denied, None, None

        stdout = io.StringIO()
        with (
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
            patch.object(entrypoint, "get_alert_candidates", return_value=alerts),
            patch.object(entrypoint, "send_failure_notification"),
            patch("core.notifier._send_channel", side_effect=fake_send) as send,
            patch("core.notifier.pca_enabled", return_value=True),
            patch("core.notifier.pca_allow", side_effect=allow) as pca,
            redirect_stderr(io.StringIO()),
            redirect_stdout(stdout),
        ):
            fake_datetime.now.return_value = NOW
            yield morning, alerts[0], send, stdout, Path(tempdir) / "sent_alerts.json", pca

    def test_main_uses_dedup_record_for_morning_sent(self):
        for morning_sent in (True, False):
            with (
                self.subTest(morning_sent=morning_sent),
                self.main_case() as case,
                patch.object(entrypoint, "morning_brief_wanted", return_value=False),
            ):
                morning, _, send, stdout, _, _ = case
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

    def check_same_run(self, expected, *, failed=(), denied=()):
        channels = self.settings["notification"]["enabled_channels"]
        with self.main_case(failed, denied) as case:
            morning, prep, send, stdout, path, pca = case
            self.assertEqual(entrypoint.main(), int(bool(failed)))
            day = morning.dedup_key
            self.assertEqual(pca.call_count, 2)
            self.assertEqual(pca.call_args_list[0].args[0], day)
            keys = [prep.dedup_key] if "day" in denied else [day, prep.dedup_key]
            self.assertEqual(
                [(c.args[1].dedup_key, c.args[0]) for c in send.call_args_list],
                [(key, channel) for key in keys for channel in channels],
            )
            base = format_scheduled_alert_message(prep)
            for call in send.call_args_list:
                channel, decision, message, _ = call.args
                if decision.dedup_key == day:
                    self.assertEqual(message.count("가짜 날씨"), 1)
                    status = "delivery_failed" if channel in failed else "sent"
                    self.assertIn(f"morning={status} channel={channel}", stdout.getvalue())
                elif expected == "compact":
                    self.assertEqual(message, base + "\n\n" + COMPACT_LINE)
                elif expected == "full":
                    self.assertTrue(message.startswith(base + "\n\n"))
                    self.assertEqual(message.count("가짜 날씨"), 1)
                    self.assertNotIn(COMPACT_LINE, message)
                else:
                    self.assertEqual(message, base)
            saved = json.loads(path.read_text())
            expected_keys = [prep.dedup_key] if expected == "base" else [prep.dedup_key, day]
            self.assertEqual({k: v["status"] for k, v in saved.items()},
                             {short_id(k): "sent" for k in expected_keys})

    def test_same_run_morning_success_compacts_first_prep(self):
        self.check_same_run("compact")

    def test_same_run_morning_failure_keeps_full_prep(self):
        self.check_same_run("full", failed=("discord",))

    def test_same_run_morning_pca_denied_keeps_full_prep(self):
        self.check_same_run("full", denied=("day",))

    def test_same_run_both_outfits_denied_preserves_prep(self):
        self.check_same_run("base", denied=("day", "prep"))

    def test_same_run_partial_channel_success_compacts_prep(self):
        self.settings["notification"]["enabled_channels"].append("telegram")
        self.check_same_run("compact", failed=("discord",))

    def run_twice(self, case):
        morning, prep, send, stdout, path, _ = case
        day = morning.dedup_key
        entrypoint.main()
        first = json.loads(path.read_text())
        stdout.truncate(0)
        stdout.seek(0)
        with patch.object(entrypoint, "call_day_brief", wraps=call_day_brief) as brief:
            entrypoint.main()
        return day, first, brief, send, stdout

    def full_count(self, send, day, *, delivered_day=False):
        # a failed morning send never reached the user, so only prep sends count
        return sum(
            c.args[2].count("가짜 날씨") for c in send.call_args_list
            if delivered_day or c.args[1].dedup_key != day
        )

    def run_transferred(self, *, fail=False, deny=False):
        stages = (
            PrepStage("옷 입기", NOW - timedelta(minutes=20)),
            PrepStage("외출 준비", NOW - timedelta(minutes=10)),
        )
        with self.main_case(stages=stages, failed_prep=fail,
                            denied=("prep",) if deny else ()) as case:
            morning, original, send, _, path, _ = case
            day = morning.dedup_key
            with (
                patch.object(entrypoint, "datetime", wraps=datetime) as clock,
                patch("core.dedup._current_time_kst") as dedup_clock,
            ):
                clock.now.return_value = dedup_clock.return_value = NOW - timedelta(minutes=5)
                entrypoint.main()
                first = json.loads(path.read_text())
                self.assertEqual(first[short_id(original.dedup_key)]["status"], "skipped")
                send.assert_called_once()
                latest = send.call_args.args[1]
                self.assertEqual(latest.stage_id, stages[1].stage_id)
                if fail:
                    self.assertNotIn(short_id(latest.dedup_key), first)
                else:
                    self.assertEqual(first[short_id(latest.dedup_key)]["status"], "sent")
                self.assertEqual(self.full_count(send, day, delivered_day=True), 0 if deny else 1)
                clock.now.return_value = dedup_clock.return_value = NOW + timedelta(minutes=5)
                with patch.object(entrypoint, "call_day_brief", wraps=call_day_brief) as brief:
                    entrypoint.main()
            return day, first, json.loads(path.read_text()), brief, send

    def test_transferred_full_prep_before_morning_suppresses_day_brief(self):
        day, first, _, brief, send = self.run_transferred()
        self.assertEqual(first[short_id(day)]["status"], "sent")
        brief.assert_not_called()
        send.assert_called_once()
        self.assertEqual(self.full_count(send, day, delivered_day=True), 1)

    def test_transferred_prep_send_failure_keeps_morning_brief(self):
        day, first, second, brief, send = self.run_transferred(fail=True)
        self.assertNotIn(short_id(day), first)
        brief.assert_called_once()
        self.assertIn(day, [c.args[1].dedup_key for c in send.call_args_list])
        self.assertEqual(second[short_id(day)]["status"], "sent")

    def test_transferred_prep_outfit_denied_keeps_morning_brief(self):
        day, first, second, brief, send = self.run_transferred(deny=True)
        self.assertNotIn(short_id(day), first)
        brief.assert_called_once()
        self.assertIn(day, [c.args[1].dedup_key for c in send.call_args_list])
        self.assertEqual(second[short_id(day)]["status"], "sent")

    def test_morning_failure_then_full_prep_stops_next_morning_retry(self):
        with self.main_case(failed_channels=("discord",)) as case:
            day, first, brief, send, stdout = self.run_twice(case)
            self.assertEqual(first[short_id(day)]["status"], "sent")
            brief.assert_not_called()
            self.assertIn("morning=skipped reason=already_sent", stdout.getvalue())
            self.assertEqual(self.full_count(send, day), 1)

    def test_pca_denied_morning_then_full_prep_stops_retry(self):
        with self.main_case(denied=("day",)) as case:
            day, first, brief, send, stdout = self.run_twice(case)
            self.assertEqual(first[short_id(day)]["status"], "sent")
            brief.assert_not_called()
            self.assertIn("morning=skipped reason=already_sent", stdout.getvalue())
            self.assertEqual(self.full_count(send, day), 1)

    def test_prep_outfit_denied_keeps_morning_retry(self):
        with self.main_case(denied=("day", "prep")) as case:
            day, first, brief, _, stdout = self.run_twice(case)
            self.assertNotIn(short_id(day), first)
            brief.assert_called()
            self.assertNotIn("already_sent", stdout.getvalue())

    def test_prep_send_failure_keeps_morning_retry(self):
        with self.main_case(failed_channels=("discord",), failed_prep=True) as case:
            day, first, brief, _, _ = self.run_twice(case)
            self.assertNotIn(short_id(day), first)
            brief.assert_called()

    def test_non_commute_day_does_not_record_morning(self):
        with (
            self.main_case(failed_channels=("discord",)) as case,
            patch.object(entrypoint, "morning_brief_wanted", return_value=False),
        ):
            morning, _, _, _, path, _ = case
            self.assertEqual(entrypoint.main(), 0)
            self.assertNotIn(short_id(morning.dedup_key), json.loads(path.read_text()))
