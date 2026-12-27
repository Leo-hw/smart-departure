from __future__ import annotations

import io
import os
import shlex
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import datetime, time, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import main as entrypoint
from core.calendar_service import CalendarEvent
from core.daily_brief import call_day_brief, morning_failure_text
from core.dedup import filter_pending_decisions, mark_successful_deliveries
from core.notifier import NotificationDelivery, PlainTextAlert
from core.scheduler import SchedulePlan, ScheduledAlert

KST = ZoneInfo("Asia/Seoul")
NOW = datetime(2026, 11, 30, 8, 0, tzinfo=KST)  # Monday
FAKE_CLI = Path(__file__).resolve().parent / "fixtures" / "fake_outfit_brief.py"
WORK_ADDRESS = "가상 직장 주소"
SECRET_URL = "https://fake.invalid/webhook/secret-token"
FAKE_TITLE = "가상 비공개 일정"
FAKE_PLACE = "가상 비공개 장소"
NOTICE = "smart-departure 아침 브리프 실패: "
DAY_KEY = f"brief:day:{NOW.date().isoformat()}"


class MorningBriefFailureNoticeTests(unittest.TestCase):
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
        self.cmd = shlex.join([sys.executable, str(FAKE_CLI)])
        self.enterContext(patch.dict(os.environ, {
            "WORK_ADDRESS": WORK_ADDRESS,
            "OUTFIT_BRIEF_CMD": self.cmd,
            "OUTFIT_BRIEF_CWD": str(FAKE_CLI.parent),
            "DISCORD_WEBHOOK_URL": SECRET_URL,
            "FAKE_BRIEF_MODE": "ok",
        }))
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        self.dedup_path = Path(tempdir.name) / "sent_alerts.json"
        self.sent: list[PlainTextAlert | ScheduledAlert] = []

    def run_main(self, *, now=NOW, events=None, calendar_error=False, trip_today=False,
                 mode="ok", settings=None, timeout=None, delivery_error=None,
                 expected_code=0, candidates=None):
        settings = settings or self.settings
        events = [] if events is None else events
        sent = self.sent

        def fake_send(decisions, settings=None, extras=None, pca_context=None):
            items = list(decisions)
            sent.extend(items)
            return [
                NotificationDelivery(
                    "discord", item.event_id, delivery_error is None,
                    error=delivery_error, dedup_key=item.dedup_key,
                )
                for item in items
            ]

        out, err = io.StringIO(), io.StringIO()
        with ExitStack() as stack:
            enter = stack.enter_context
            enter(patch.dict(os.environ, {"FAKE_BRIEF_MODE": mode}))
            enter(patch("core.dedup.SENT_ALERTS_PATH", self.dedup_path))
            enter(patch("core.dedup._current_time_kst", return_value=now))
            fake_datetime = enter(patch.object(entrypoint, "datetime", wraps=datetime))
            fake_datetime.now.return_value = now
            enter(patch.object(entrypoint, "load_dotenv_file"))
            enter(patch.object(entrypoint, "load_settings", return_value=settings))
            enter(patch.object(entrypoint, "validate_environment",
                               return_value={"GOOGLE_CALENDAR_IDS": "fake"}))
            enter(patch.object(entrypoint, "ensure_runtime_dir"))
            enter(patch.object(entrypoint, "load_or_build_daily_schedule", return_value=[]))
            enter(patch.object(entrypoint, "get_alert_candidates", return_value=candidates or []))
            enter(patch.object(entrypoint, "get_trip_candidates", return_value=[]))
            enter(patch.object(entrypoint, "send_failure_notification"))
            enter(patch.object(entrypoint, "send_notifications", side_effect=fake_send))
            if calendar_error:
                enter(patch.object(entrypoint, "get_day_events",
                                   side_effect=RuntimeError(f"{SECRET_URL} {FAKE_TITLE}")))
            else:
                enter(patch.object(entrypoint, "get_day_events", return_value=events))
            if trip_today:
                enter(patch.object(entrypoint, "_trip_brief", return_value=(True, None)))
            if timeout is not None:
                def short(request, timeout_seconds=timeout):
                    return call_day_brief(request, timeout_seconds=timeout)
                enter(patch.object(entrypoint, "call_day_brief", side_effect=short))
            enter(redirect_stdout(out))
            enter(redirect_stderr(err))
            code = entrypoint.main()
        self.assertEqual(code, expected_code)
        return out.getvalue(), err.getvalue()

    def texts(self):
        return [item.text for item in self.sent]

    def notices(self):
        return [t for t in self.texts() if t.startswith(NOTICE)]

    def recorded(self, key=DAY_KEY):
        probe = PlainTextAlert(key, key, datetime.combine(
            NOW.date() + timedelta(days=1), time.min, KST), "")
        with patch("core.dedup.SENT_ALERTS_PATH", self.dedup_path), \
                patch("core.dedup._current_time_kst", return_value=NOW):
            pending, _ = filter_pending_decisions([probe], settings=self.settings)
        return not pending

    def event(self):
        return CalendarEvent(FAKE_TITLE, FAKE_PLACE, NOW.replace(hour=12), "evt-1",
                             end_time=NOW.replace(hour=13))

    def morning_lines(self, out):
        return [l for l in out.splitlines() if "morning=skipped" in l]

    def test_deep_json_returns_command_error(self):
        with patch.dict(os.environ, {"FAKE_BRIEF_MODE": "deep_json"}):
            self.assertEqual(call_day_brief({"kind": "day"}), (None, None, "command_error"))

    def test_deep_json_preserves_pending_prep_and_morning_retry(self):
        plan = SchedulePlan(
            "fake-event", FAKE_TITLE, FAKE_PLACE, NOW + timedelta(hours=1), 30,
            False, NOW + timedelta(minutes=30), NOW, "transit", "fake", 0,
        )
        prep = ScheduledAlert("prep", NOW, plan, stage_id="준비 시작")
        out, err = self.run_main(mode="deep_json", candidates=[prep])
        texts = [item.text for item in self.sent if isinstance(item, PlainTextAlert)]
        self.assertEqual(texts, [NOTICE + "command_error"])
        self.assertEqual([item.dedup_key for item in self.sent].count(prep.dedup_key), 1)
        self.assertFalse(self.recorded())

        self.sent.clear()
        retry_out, retry_err = self.run_main(
            now=NOW + timedelta(minutes=5), mode="deep_json", candidates=[prep],
        )
        self.assertEqual(self.sent, [])
        self.assertFalse(self.recorded())
        for marker in ("FAKE_DEEP_JSON_MARKER", "[" * 20, "Traceback"):
            self.assertNotIn(marker, "\n".join([*texts, out, err, retry_out, retry_err]))

        self.run_main(now=NOW + timedelta(minutes=10), candidates=[prep])
        self.assertEqual([item.dedup_key for item in self.sent], [DAY_KEY])
        self.assertIn("가짜 날씨", self.sent[0].text)
        self.assertTrue(self.recorded())

    def test_cli_failure_sends_one_safe_notice(self):
        for mode, reason in (("exit", "exit_nonzero"), ("broken", "invalid_json"),
                             ("not_ok", "not_ok"), ("sleep", "timeout")):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                self.dedup_path = Path(tmp) / "sent_alerts.json"
                self.sent.clear()
                out, err = self.run_main(mode=mode, timeout=0.2 if mode == "sleep" else None)
                self.assertEqual(self.notices(), [NOTICE + reason])
                self.assertFalse(any(i.dedup_key == DAY_KEY for i in self.sent))
                self.assertNotIn("morning=sent", out + err)
                self.assertNotIn("morning=delivery_failed", out + err)

    def test_calendar_error_sends_notice(self):
        self.run_main(calendar_error=True)
        self.assertEqual(self.notices(), [NOTICE + "calendar_error"])

    def test_failure_notice_does_not_consume_brief_key(self):
        self.run_main(mode="exit")
        self.assertFalse(self.recorded())
        self.assertTrue(self.recorded(f"brief-fail:day:{NOW.date().isoformat()}"))
        self.sent.clear()
        self.run_main(mode="ok")
        self.assertEqual(self.notices(), [])
        self.assertEqual([i.dedup_key for i in self.sent], [DAY_KEY])
        self.assertIn("가짜 날씨", self.sent[0].text)

    def test_failure_notice_once_per_day(self):
        self.run_main(mode="exit")
        self.assertEqual(len(self.notices()), 1)
        self.run_main(mode="exit")
        self.assertEqual(len(self.notices()), 1)
        self.run_main(calendar_error=True)
        self.assertEqual(len(self.notices()), 1)

    def test_notice_and_logs_contain_no_private_text(self):
        events = [self.event()]
        outputs = []
        for mode in ("exit", "broken"):
            with tempfile.TemporaryDirectory() as tmp:
                self.dedup_path = Path(tmp) / "sent_alerts.json"
                outputs.extend(self.run_main(mode=mode, events=events))
        with tempfile.TemporaryDirectory() as tmp:
            self.dedup_path = Path(tmp) / "sent_alerts.json"
            outputs.extend(self.run_main(calendar_error=True, events=events))
        blob = "\n".join([*outputs, *self.texts()])
        for secret in (self.cmd, str(FAKE_CLI), SECRET_URL, FAKE_TITLE, FAKE_PLACE,
                       WORK_ADDRESS, "not-json"):
            self.assertNotIn(secret, blob)
        self.assertEqual(morning_failure_text("boom " + SECRET_URL), NOTICE + "unknown")

    def test_skip_reason_outfit_disabled(self):
        with patch.dict(os.environ, {"OUTFIT_BRIEF_CMD": ""}):
            out, _ = self.run_main()
        self.assertEqual(self.morning_lines(out),
                         ["[smart-departure] morning=skipped reason=outfit_disabled"])
        self.assertEqual(self.sent, [])

    def test_skip_reason_events_present_no_commute(self):
        settings = {**self.settings, "commute": {**self.settings["commute"], "enabled": False}}
        out, _ = self.run_main(settings=settings, events=[self.event()])
        self.assertEqual(self.morning_lines(out),
                         ["[smart-departure] morning=skipped reason=events_present_no_commute"])
        self.assertEqual(self.sent, [])

    def test_skip_reason_already_sent(self):
        key = PlainTextAlert(DAY_KEY, DAY_KEY,
                             datetime.combine(NOW.date() + timedelta(days=1), time.min, KST), "")
        with patch("core.dedup.SENT_ALERTS_PATH", self.dedup_path), \
                patch("core.dedup._current_time_kst", return_value=NOW):
            mark_successful_deliveries([key], settings=self.settings)
        out, _ = self.run_main()
        self.assertEqual(self.morning_lines(out),
                         ["[smart-departure] morning=skipped reason=already_sent"])
        self.assertEqual(self.sent, [])

    def test_skip_reason_trip_brief_today(self):
        out, _ = self.run_main(trip_today=True)
        self.assertEqual(self.morning_lines(out),
                         ["[smart-departure] morning=skipped reason=trip_brief_today"])
        self.assertEqual(self.sent, [])

    def test_no_morning_log_or_notice_outside_window(self):
        noon = NOW.replace(hour=12)
        for kwargs in ({"mode": "exit"}, {"calendar_error": True}):
            with self.subTest(**kwargs):
                out, _ = self.run_main(now=noon, **kwargs)
                self.assertNotIn("morning=skipped", out)
        with patch.dict(os.environ, {"OUTFIT_BRIEF_CMD": ""}):
            out, _ = self.run_main(now=noon)
        self.assertNotIn("morning=skipped", out)
        self.assertEqual(self.sent, [])

    def test_ok_path_unchanged(self):
        out, _ = self.run_main()
        sent_line = "[smart-departure] morning=sent channel=discord"
        self.assertEqual(self.notices(), [])
        self.assertEqual([i.dedup_key for i in self.sent], [DAY_KEY])
        self.assertNotIn("morning=skipped", out)
        self.assertEqual(out.splitlines().count(sent_line), 1)
        self.assertTrue(self.recorded())

        self.sent.clear()
        out, _ = self.run_main(now=NOW + timedelta(minutes=5))
        self.assertEqual(self.morning_lines(out),
                         ["[smart-departure] morning=skipped reason=already_sent"])
        self.assertNotIn(sent_line, out)
        self.assertEqual(self.sent, [])

    def test_discord_delivery_failure_retries_within_morning_window(self):
        out, err = self.run_main(
            delivery_error=f"{SECRET_URL} {FAKE_TITLE}", expected_code=1,
        )
        failed_line = "[smart-departure] morning=delivery_failed channel=discord"
        self.assertEqual(out.splitlines().count(failed_line), 1)
        self.assertNotIn("morning=sent", out)
        self.assertIn("[smart-departure] delivery failed: channel=discord event_id=", err)
        self.assertIn("error=send_failed", err)
        self.assertEqual([item.dedup_key for item in self.sent], [DAY_KEY])
        for private_text in (SECRET_URL, FAKE_TITLE, self.sent[0].text):
            self.assertNotIn(private_text, out + err)
        self.assertFalse(self.recorded())

        self.sent.clear()
        out, err = self.run_main(now=NOW + timedelta(minutes=5))
        self.assertEqual([item.dedup_key for item in self.sent], [DAY_KEY])
        self.assertEqual(
            out.splitlines().count("[smart-departure] morning=sent channel=discord"), 1,
        )
        self.assertNotIn(failed_line, out)
        self.assertEqual(err, "")
        self.assertTrue(self.recorded())


if __name__ == "__main__":
    unittest.main()
