from __future__ import annotations

import io
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import main
from core.notifier import NotificationDelivery
from core.privacy import short_id
from core.scheduler import SchedulePlan, ScheduledAlert

KST = ZoneInfo("Asia/Seoul")
FAKE_WEBHOOK_URL = "https://example.invalid/webhook/fake-token"


class MainPrivacyTests(unittest.TestCase):
    def setUp(self):
        self.plan = SchedulePlan(
            event_id="private-event-id",
            summary="민감한 병원 일정",
            location="서울시 민감구 비밀로 123",
            event_start=datetime(2026, 6, 8, 18, 0, tzinfo=KST),
            travel_minutes=30,
            is_estimated=False,
            departure_time=datetime(2026, 6, 8, 17, 20, tzinfo=KST),
            prep_alert_time=datetime(2026, 6, 8, 16, 20, tzinfo=KST),
            transport_mode="transit",
            provider="google",
            buffer_minutes=10,
        )
        self.alert = ScheduledAlert(
            alert_type="departure",
            alert_time=self.plan.departure_time,
            plan=self.plan,
        )
        self.settings = {
            "user": {"default_transport": "transit"},
            "notification": {"enabled_channels": ["discord"]},
        }

    def test_delivery_failure_logs_only_safe_fields(self):
        delivery = NotificationDelivery(
            channel="discord",
            event_id=self.plan.event_id,
            success=False,
            error=f"{FAKE_WEBHOOK_URL} {self.plan.summary} {self.plan.location}",
            dedup_key=self.alert.dedup_key,
        )
        stdout = io.StringIO()
        stderr = io.StringIO()

        with patch.object(main, "load_dotenv_file"), patch.object(
            main, "load_settings", return_value=self.settings
        ), patch.object(
            main,
            "validate_environment",
            return_value={"GOOGLE_CALENDAR_IDS": "calendar-a"},
        ), patch.object(main, "ensure_runtime_dir"), patch.object(
            main, "load_or_build_daily_schedule", return_value=[self.plan]
        ), patch.object(
            main, "get_alert_candidates", return_value=[self.alert]
        ), patch.object(
            main,
            "filter_pending_decisions",
            return_value=([self.alert], []),
        ), patch.object(
            main,
            "select_latest_prep_alerts",
            return_value=([self.alert], []),
        ), patch.object(
            main, "outfit_enabled", return_value=False
        ), patch.object(
            main, "send_notifications", return_value=[delivery]
        ), patch("sys.stdout", stdout), patch("sys.stderr", stderr):
            result = main.main()

        output = stdout.getvalue() + stderr.getvalue()
        self.assertEqual(result, 1)
        self.assertIn(
            "[smart-departure] delivery failed: channel=discord "
            f"event_id={short_id(self.plan.event_id)} error=send_failed",
            stderr.getvalue().splitlines(),
        )
        self.assertNotIn(FAKE_WEBHOOK_URL, output)
        self.assertNotIn(self.plan.event_id, output)
        self.assertNotIn(self.plan.summary, output)
        self.assertNotIn(self.plan.location, output)

    def test_startup_failure_logs_only_exception_type(self):
        sensitive_message = "민감한 병원 일정 서울시 민감구 비밀로 123"
        stderr = io.StringIO()
        failure_delivery = SimpleNamespace(success=True, error=None)

        with patch.object(main, "load_dotenv_file"), patch.object(
            main, "load_settings", side_effect=RuntimeError(sensitive_message)
        ), patch.object(
            main, "send_failure_notification", return_value=failure_delivery
        ), patch("sys.stderr", stderr):
            result = main.main()

        output = stderr.getvalue()
        self.assertEqual(result, 1)
        self.assertIn("RuntimeError", output)
        self.assertNotIn(sensitive_message, output)

    def test_failed_startup_notification_logs_only_safe_fields(self):
        sensitive_message = "fake startup exception message"
        failure_delivery = NotificationDelivery(
            channel="discord",
            event_id="runtime-error",
            success=False,
            error=f"{FAKE_WEBHOOK_URL} {self.plan.summary} {self.plan.location}",
            dedup_key="runtime-error",
        )
        stdout = io.StringIO()
        stderr = io.StringIO()

        with patch.object(main, "load_dotenv_file"), patch.object(
            main, "load_settings", side_effect=RuntimeError(sensitive_message)
        ), patch.object(
            main, "send_failure_notification", return_value=failure_delivery
        ), patch("sys.stdout", stdout), patch("sys.stderr", stderr):
            result = main.main()

        self.assertEqual(result, 1)
        self.assertIn(
            "[smart-departure] startup failed: RuntimeError",
            stderr.getvalue().splitlines(),
        )
        self.assertIn(
            "[smart-departure] failure notification failed: "
            "channel=discord error=send_failed",
            stderr.getvalue().splitlines(),
        )
        output = stdout.getvalue() + stderr.getvalue()
        self.assertNotIn(sensitive_message, output)
        self.assertNotIn(FAKE_WEBHOOK_URL, output)
        self.assertNotIn(self.plan.summary, output)
        self.assertNotIn(self.plan.location, output)

    def test_departure_update_candidate_is_sent_and_recorded_by_key(self):
        update = ScheduledAlert(
            alert_type="departure_update", alert_time=self.plan.departure_time,
            plan=self.plan, evaluated_at=self.plan.departure_time,
        )
        deliveries = [
            NotificationDelivery(
                channel="discord", event_id=self.plan.event_id, success=True,
                dedup_key=update.dedup_key,
            ),
            NotificationDelivery(
                channel="discord", event_id=self.plan.event_id, success=False,
                error="send_failed", dedup_key=self.alert.dedup_key,
            ),
        ]
        captured = {}

        def fake_send(items, settings=None, extras=None, pca_context=None):
            captured["sent"] = list(items)
            return deliveries

        with patch.object(main, "load_dotenv_file"), patch.object(
            main, "load_settings", return_value=self.settings
        ), patch.object(
            main, "validate_environment", return_value={"GOOGLE_CALENDAR_IDS": "c"}
        ), patch.object(main, "ensure_runtime_dir"), patch.object(
            main, "load_or_build_daily_schedule", return_value=[self.plan]
        ), patch.object(
            main, "get_alert_candidates", return_value=[self.alert]
        ), patch.object(
            main, "get_departure_update_candidates", return_value=[update]
        ), patch.object(
            main, "filter_pending_decisions", side_effect=lambda items, settings: (list(items), [])
        ), patch.object(main, "outfit_enabled", return_value=False), patch.object(
            main, "morning_is_due", return_value=False
        ), patch.object(main, "send_notifications", side_effect=fake_send), patch.object(
            main, "mark_successful_deliveries"
        ) as mark, patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
            result = main.main()

        self.assertEqual(result, 1)  # failed departure delivery -> exit 1
        self.assertEqual(captured["sent"], [self.alert, update])
        mark.assert_called_once()
        self.assertEqual(mark.call_args.args[0], [update])


if __name__ == "__main__":
    unittest.main()
