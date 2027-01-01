import io
import json
import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import main
from core import daily_brief, dedup, scheduler
from core.calendar_service import CalendarEvent, TripEvent
from core.notifier import NotificationDelivery, PlainTextAlert
from core.privacy import short_id
from core.scheduler import PrepStage, SchedulePlan, ScheduledAlert


REAL_TRIP_IN_PROGRESS = main._trip_in_progress


class DeliveryOrderTests(unittest.TestCase):
    def setUp(self):
        now = datetime(2030, 1, 7, 8, tzinfo=dedup.KST)
        plan = SchedulePlan(
            "fake-event", "test", "test", now + timedelta(hours=1), 30,
            False, now, now, "transit", "fake", 0,
        )
        self.prep = ScheduledAlert("prep", now - timedelta(minutes=1), plan, stage_id="준비 시작")
        self.departure = ScheduledAlert("departure", now, plan)
        self.update = ScheduledAlert("departure_update", now, plan)
        self.trip = PlainTextAlert("trip", "fake-trip", plan.event_start, "trip")
        self.day_key = main._day_candidate("brief:day", now).dedup_key
        self.trace = []
        self.failed = set()
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory(dir="."))) / "sent.json"
        self.warning_path = self.path.parent / "record_warning_date.txt"
        self.enterContext(patch.object(main, "RUNTIME_DIR", self.path.parent))
        self.enterContext(patch.object(dedup, "SENT_ALERTS_PATH", self.path))
        self.enterContext(patch.object(dedup, "_current_time_kst", return_value=now))
        self.enterContext(patch.dict(os.environ, {"OUTFIT_BRIEF_CMD": "fake-command"}, clear=True))
        self.out = self.enterContext(patch("sys.stdout", new_callable=io.StringIO))
        self.err = self.enterContext(patch("sys.stderr", new_callable=io.StringIO))
        self.command = self.enterContext(patch("core.daily_brief.subprocess.run"))
        self.enterContext(patch("core.daily_brief.day_request", return_value={}))

        def mock(name, **kwargs):
            return self.enterContext(patch.object(main, name, **kwargs))

        mock("datetime", wraps=datetime).now.return_value = now
        mock("load_dotenv_file")
        mock("load_settings", return_value={"user": {}})
        mock("validate_environment", return_value={"GOOGLE_CALENDAR_IDS": "fake"})
        mock("ensure_runtime_dir")
        mock("send_failure_notification")
        mock("load_or_build_daily_schedule", return_value=[plan])
        self.candidates = mock("get_alert_candidates", return_value=[self.prep, self.departure])
        self.updates = mock("get_departure_update_candidates", return_value=[])
        mock("outfit_enabled", return_value=True)
        self.morning = mock("morning_is_due", return_value=False)
        mock("morning_brief_wanted", return_value=True)
        mock("day_request", return_value={})
        event = CalendarEvent("test", "test", plan.event_start, plan.event_id)

        def lookup(label, result):
            def run(*args, **kwargs):
                self.trace.append(label)
                return result
            return run

        self.trip_lookup = mock("_trip_brief", side_effect=lookup("trip", (False, None)))
        self.in_trip = mock("_trip_in_progress", return_value=False)
        mock("get_day_events", side_effect=lookup("events", [event]))
        mock("call_day_brief", side_effect=lookup("brief", ("day", {"day": True}, None)))
        self.prepare = mock("prepare_alert_extras", side_effect=daily_brief.prepare_alert_extras)
        self.send = mock("send_notifications", side_effect=self.fake_send)
        self.record = mock("mark_successful_deliveries", side_effect=self.save)
        self.warn = mock("send_record_failure_warning")

    def fake_send(self, alerts, **kwargs):
        self.trace.append(("send", list(alerts)))
        return [
            NotificationDelivery("discord", a.event_id, a.dedup_key not in self.failed,
                                 dedup_key=a.dedup_key,
                                 outfit_attached=bool((kwargs.get("extras") or {}).get(a.dedup_key)))
            for a in alerts
        ]

    def save(self, alerts, settings, **kwargs):
        dedup.mark_successful_deliveries(alerts, settings, **kwargs)
        self.trace.append(("saved", list(alerts)))

    def stored(self):
        return json.loads(self.path.read_text())

    def extras(self, alerts, *args, pca_context, **kwargs):
        self.trace.append(("prepare", list(alerts)))
        key = self.prep.dedup_key
        pca_context[key] = {"prep": True}
        return {key: "outfit"}, []

    def trip_candidates(self):
        stages = (PrepStage("짐 챙기기 시작", self.prep.alert_time - timedelta(minutes=5)),
                  PrepStage("최종 짐 확인", self.prep.alert_time))
        plan = replace(self.prep.plan, stages=stages)
        main.load_or_build_daily_schedule.return_value = [plan]
        self.candidates.return_value = [
            ScheduledAlert("prep", s.alert_time, plan, stage_id=s.stage_id, stage_label=s.label)
            for s in stages
        ]
        return self.candidates.return_value

    def test_prep_at_departure_sends_departure_only_and_records_skip(self):
        main.outfit_enabled.return_value = False
        now = self.prep.plan.departure_time
        prep = replace(self.prep, evaluated_at=now)
        departure = replace(self.departure, evaluated_at=now)
        self.candidates.return_value = [prep, departure]

        self.assertEqual(main.main(), 0)
        self.assertEqual(self.stored()[short_id(prep.dedup_key)]["status"], "skipped")
        self.assertEqual(main.main(), 0)
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], [departure])

    def sealed_departure(self):
        now = self.departure.alert_time
        self.candidates.return_value = [replace(self.prep, evaluated_at=now), self.departure]
        return "brief:first-outfit:" + now.date().isoformat()

    def set_clock(self, now):
        main.datetime.now.return_value = now
        dedup._current_time_kst.return_value = now

    def early_departure(self):
        os.environ["WORK_ADDRESS"] = "fake-work"
        main.load_settings.return_value["commute"] = {
            "enabled": True, "weekdays": ["mon"], "leave": "07:30", "return": "18:00",
        }
        self.morning.side_effect = daily_brief.morning_is_due
        main.morning_brief_wanted.side_effect = daily_brief.morning_brief_wanted
        self.morning_time = self.departure.alert_time
        early = self.morning_time - timedelta(minutes=30)
        prep_time = early - timedelta(minutes=1)
        plan = replace(self.departure.plan, departure_time=early, prep_alert_time=prep_time,
                       travel_minutes=90)
        main.load_or_build_daily_schedule.return_value = [plan]
        self.prep = replace(self.prep, alert_time=prep_time, plan=plan)
        self.departure = replace(self.departure, alert_time=early, plan=plan)
        self.set_clock(early)
        return self.sealed_departure()

    def delivery_keys(self):
        return [a.dedup_key for call in self.send.call_args_list for a in call.args[0]]

    def test_early_first_outfit_success_suppresses_morning_brief(self):
        key = self.early_departure()
        self.assertEqual(main.main(), 0)
        self.assertEqual(self.delivery_keys(), [self.departure.dedup_key, key])
        self.assertEqual(self.stored()[short_id(key)]["status"], "sent")
        self.assertEqual(self.stored()[short_id(self.day_key)]["status"], "sent")

        self.set_clock(self.morning_time)
        self.assertEqual(main.main(), 0)
        self.assertEqual(self.delivery_keys(), [self.departure.dedup_key, key])
        main.call_day_brief.assert_called_once()

    def test_early_first_outfit_failure_allows_morning_brief(self):
        key = self.early_departure()
        self.failed.add(key)
        self.assertEqual(main.main(), 1)
        self.assertEqual(self.delivery_keys(), [self.departure.dedup_key, key])
        self.assertNotIn(short_id(self.day_key), self.stored())

        self.failed.clear()
        self.set_clock(self.morning_time)
        self.assertEqual(main.main(), 0)
        self.assertEqual(self.delivery_keys(), [self.departure.dedup_key, key, self.day_key])
        self.assertEqual(self.stored()[short_id(self.day_key)]["status"], "sent")

    def test_early_first_outfit_denied_allows_morning_brief(self):
        key = self.early_departure()
        self.send.side_effect = self.deny_brief
        self.assertEqual(main.main(), 0)
        self.assertEqual(self.delivery_keys(), [self.departure.dedup_key, key])
        self.assertEqual(self.stored()[short_id(key)]["status"], "skipped")
        self.assertNotIn(short_id(self.day_key), self.stored())

        self.send.side_effect = self.fake_send
        self.set_clock(self.morning_time)
        self.assertEqual(main.main(), 0)
        self.assertEqual(self.delivery_keys(), [self.departure.dedup_key, key, self.day_key])
        self.assertEqual(self.stored()[short_id(self.day_key)]["status"], "sent")

    def test_sealed_first_prep_at_departure_sends_outfit_after_departure(self):
        key = self.sealed_departure()
        self.assertEqual(main.main(), 0)
        self.assertEqual(self.trace[:5], [
            ("send", [self.departure]), ("saved", [self.departure]), "trip", "events", "brief",
        ])
        followup, = self.send.call_args.args[0]
        self.assertIsInstance(followup, PlainTextAlert)
        self.assertEqual(followup.dedup_key, key)
        self.assertEqual(followup.event_start, self.departure.plan.event_start)
        self.assertEqual(followup.text, "🌤️ 오늘의 날씨와 옷차림\n\nday")
        self.assertEqual(self.send.call_args.kwargs["pca_context"][key], {"day": True})

    def assert_no_followup(self, key):
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], [self.departure])
        main.call_day_brief.assert_not_called()
        for call in self.send.call_args_list:
            self.assertNotIn(key, [a.dedup_key for a in call.args[0]])

    def test_trip_in_progress_skips_first_outfit_followup(self):
        key = self.sealed_departure()
        self.in_trip.return_value = True
        self.assertEqual(main.main(), 0)
        self.in_trip.assert_called_once()
        self.assert_no_followup(key)

    def test_trip_today_from_trip_brief_skips_followup_without_lookup(self):
        key = self.sealed_departure()
        self.trip_lookup.side_effect = None
        self.trip_lookup.return_value = (True, None)
        self.assertEqual(main.main(), 0)
        self.in_trip.assert_not_called()
        self.assert_no_followup(key)

    def test_non_trip_day_keeps_first_outfit_followup(self):
        key = self.sealed_departure()
        self.assertEqual(main.main(), 0)
        self.in_trip.assert_called_once()
        self.assertEqual(self.send.call_args.args[0][0].dedup_key, key)
        main.call_day_brief.assert_called_once()

    def test_trip_lookup_error_keeps_followup(self):
        key = self.sealed_departure()
        with patch.object(main, "_trip_in_progress", REAL_TRIP_IN_PROGRESS), \
                patch.object(main, "get_trip_candidates", side_effect=RuntimeError("fake")):
            self.assertEqual(main.main(), 0)
        self.assertEqual(self.send.call_args.args[0][0].dedup_key, key)
        main.call_day_brief.assert_called_once()

    def test_no_followup_candidate_skips_trip_lookup(self):
        self.assertEqual(main.main(), 0)
        self.in_trip.assert_not_called()

    def real_trip_lookup(self, start_offset, end_offset):
        key = self.sealed_departure()
        today = self.departure.alert_time.date()
        trip = TripEvent("fake trip", "fake place", today + timedelta(days=start_offset),
                         today + timedelta(days=end_offset), "fake-trip", True)
        with patch.object(main, "_trip_in_progress", REAL_TRIP_IN_PROGRESS), \
                patch.object(main, "get_trip_candidates", return_value=[trip]), \
                patch.object(main, "is_trip", return_value=True):
            self.assertEqual(main.main(), 0)
        return key

    def test_real_trip_lookup_in_progress_skips_followup(self):
        self.assert_no_followup(self.real_trip_lookup(-1, 1))

    def test_real_trip_lookup_past_trip_keeps_followup(self):
        key = self.real_trip_lookup(-3, -1)
        self.assertEqual(self.send.call_args.args[0][0].dedup_key, key)
        main.call_day_brief.assert_called_once()

    def test_departure_record_failure_does_not_block_remaining_alerts(self):
        self.record.side_effect = OSError("fake-secret-path")
        self.assertEqual(main.main(), 1)
        self.assertEqual(self.send.call_count, 2)
        self.assertIn(self.prep, self.send.call_args_list[1].args[0])
        self.warn.assert_called_once()
        main.send_failure_notification.assert_not_called()

    def test_record_failure_warning_sent_once_per_run(self):
        self.sealed_departure()
        self.record.side_effect = OSError("fake-secret-path")
        with patch.object(main, "mark_skipped_deliveries", side_effect=OSError("fake-secret-path")):
            self.assertEqual(main.main(), 1)
        self.assertGreaterEqual(self.record.call_count, 1)
        self.assertEqual(self.warn.call_count, 1)

    def test_no_record_failure_means_no_warning(self):
        self.assertEqual(main.main(), 0)
        self.warn.assert_not_called()
        self.assertFalse(self.warning_path.exists())
        self.warning_path.write_text("2030-01-06")
        self.assertEqual(main.main(), 0)
        self.assertEqual(self.warning_path.read_text(), "2030-01-06")

    def test_record_warning_once_per_kst_day_across_runs(self):
        self.record.side_effect = OSError
        for _ in range(3):
            self.assertEqual(main.main(), 1)
        self.warn.assert_called_once()
        self.assertEqual(self.warning_path.read_text(), "2030-01-07")

    def test_record_warning_respects_existing_date_file(self):
        self.warning_path.write_text("2030-01-07")
        self.record.side_effect = OSError
        self.assertEqual(main.main(), 1)
        self.warn.assert_not_called()

    def test_record_warning_resets_at_kst_midnight(self):
        self.record.side_effect = OSError
        start = datetime(2030, 1, 7, 23, 59, tzinfo=dedup.KST)
        for minutes, count in [(0, 1), (5, 2), (10, 2)]:
            main.datetime.now.return_value = start + timedelta(minutes=minutes)
            self.assertEqual(main.main(), 1)
            self.assertEqual(self.warn.call_count, count)

    def assert_warning_suppressed(self, error):
        self.record.side_effect = OSError
        self.err.seek(0)
        self.err.truncate()
        before = self.send.call_count
        self.assertEqual(main.main(), 1)
        self.assertEqual(self.send.call_count, before + 2)
        self.warn.assert_not_called()
        main.send_failure_notification.assert_not_called()
        log = self.err.getvalue()
        self.assertIn("record warning failed: " + error, log)
        self.assertNotIn("fake-secret", log)
        self.assertNotIn(str(self.warning_path), log)

    def test_record_warning_suppressed_on_read_error(self):
        with patch.object(Path, "read_text", side_effect=PermissionError("fake-secret")):
            self.assert_warning_suppressed("PermissionError")

    def test_record_warning_suppressed_on_invalid_date(self):
        for raw in ("", "fake-secret", "2030-02-30", "20300106", "2030-01-08"):
            with self.subTest(raw=raw):
                self.warning_path.write_text(raw)
                self.assert_warning_suppressed("ValueError")
                self.assertEqual(self.warning_path.read_text(), raw)

    def test_record_warning_suppressed_on_write_error(self):
        self.warning_path.write_text("2030-01-06")
        with patch.object(Path, "replace", side_effect=OSError("fake-secret")):
            self.assert_warning_suppressed("OSError")
        self.assertEqual(self.warning_path.read_text(), "2030-01-06")

    def test_record_warning_send_failure_consumes_day(self):
        self.record.side_effect = OSError
        self.warn.return_value.success = False
        for failure in (None, RuntimeError("fake-secret")):
            with self.subTest(failure=type(failure).__name__):
                self.warning_path.unlink(missing_ok=True)
                self.warn.reset_mock()
                self.warn.side_effect = failure
                self.assertEqual(main.main(), 1)
                self.assertEqual(main.main(), 1)
                self.warn.assert_called_once()
                main.send_failure_notification.assert_not_called()

    def test_record_failure_logs_only_class_name(self):
        self.record.side_effect = OSError("fake-secret-path")
        main.main()
        self.assertIn("record write failed: OSError", self.err.getvalue())
        self.assertNotIn("fake-secret-path", self.err.getvalue())
        self.assertNotIn("fake-secret-path", self.out.getvalue())

    def test_non_oserror_record_failure_still_fails_run(self):
        self.record.side_effect = ValueError
        self.assertEqual(main.main(), 1)
        main.send_failure_notification.assert_called_once()
        self.warn.assert_not_called()

    def test_warning_send_failure_does_not_abort_run(self):
        self.record.side_effect = OSError("fake-secret-path")
        self.warn.side_effect = RuntimeError("fake-secret-path")
        self.assertEqual(main.main(), 1)
        main.send_failure_notification.assert_not_called()
        self.assertEqual(self.send.call_count, 2)
        self.assertNotIn("fake-secret-path", self.err.getvalue())

    def test_sealed_skip_record_failure_does_not_block_departure(self):
        self.sealed_departure()
        with patch.object(main, "mark_skipped_deliveries", side_effect=OSError("fake-secret-path")):
            self.assertEqual(main.main(), 1)
        self.assertEqual(self.send.call_args_list[0].args[0], [self.departure])
        self.warn.assert_called_once()

    def expired_departure(self, minute=5, lead=55):
        departure = self.departure.alert_time.replace(hour=9)
        now = departure.replace(minute=minute)
        self.set_clock(now)
        stages = (PrepStage("준비 시작", departure - timedelta(minutes=lead)),
                  PrepStage("옷 입기", departure - timedelta(minutes=45)))
        plan = replace(self.departure.plan, departure_time=departure, stages=stages,
                       prep_alert_time=stages[0].alert_time,
                       event_start=departure + timedelta(minutes=30))
        main.load_or_build_daily_schedule.return_value = [plan]
        event = CalendarEvent("test", "test", plan.event_start, plan.event_id)

        def events(*args, **kwargs):
            self.trace.append("events")
            return [event]

        main.get_day_events.side_effect = events
        candidates = scheduler.get_alert_candidates([plan], main.load_settings.return_value, now=now)
        expected = ["prep", "prep", "departure"] if minute == 0 else ["departure"]
        self.assertEqual([a.alert_type for a in candidates], expected)
        self.candidates.return_value = candidates
        self.departure = candidates[-1]
        return main._day_candidate("brief:first-outfit", now).dedup_key

    def test_expired_unrecorded_prep_sends_first_outfit_once(self):
        key = self.expired_departure()
        expected = [self.departure.dedup_key, key]
        self.assertEqual(main.main(), 0)
        self.assertEqual(self.delivery_keys(), expected)
        saved = self.trace.index(("saved", [self.departure]))
        self.assertLess(self.trace.index(("send", [self.departure])), saved)
        self.assertLess(saved, self.trace.index("events"))
        self.assertLess(saved, self.trace.index("brief"))
        self.expired_departure(10)
        self.assertEqual(main.main(), 0)
        self.assertEqual(self.delivery_keys(), expected)
        for brief in (key, self.day_key):
            self.assertEqual(self.stored()[short_id(brief)]["status"], "sent")

    def prep_stage(self, index):
        plan = self.departure.plan
        stage = plan.stages[index]
        return ScheduledAlert("prep", stage.alert_time, plan, stage_id=stage.stage_id,
                              stage_label=stage.label)

    def test_expired_target_after_plain_prep_sends_once(self):
        key = self.expired_departure()
        dedup.mark_successful_deliveries([self.prep_stage(0)], {})
        self.assertEqual(main.main(), 0)
        self.expired_departure(10)
        self.assertEqual(main.main(), 0)
        self.assertEqual(self.delivery_keys(), [self.departure.dedup_key, key])

    def test_plain_prep_at_seven_then_departure_at_nine(self):
        key = self.expired_departure(0, lead=120)
        prep = self.prep_stage(0)
        self.set_clock(prep.alert_time)
        self.candidates.return_value = scheduler.get_alert_candidates(
            [prep.plan], main.load_settings.return_value, now=prep.alert_time)
        self.assertEqual(main.main(), 0)
        self.assertIs(self.stored()[short_id(prep.dedup_key)]["outfit_attached"], False)
        for minute in (0, 5):
            self.expired_departure(minute, lead=120)
            self.assertEqual(main.main(), 0)
            self.assertEqual(self.delivery_keys(), [prep.dedup_key, self.departure.dedup_key, key])

    def test_skipped_target_after_plain_prep_retries_only_outfit(self):
        key = self.expired_departure()
        dedup.mark_successful_deliveries([self.prep_stage(0)], {})
        dedup.mark_skipped_deliveries([self.prep_stage(1)], {})
        self.failed.add(key)
        self.assertEqual(main.main(), 1)
        self.failed.clear()
        self.expired_departure(10)
        self.assertEqual(main.main(), 0)
        self.assertEqual(self.delivery_keys(), [self.departure.dedup_key, key, key])

    def test_legacy_prep_still_blocks_followup(self):
        self.expired_departure()
        prep = self.prep_stage(0)
        dedup.mark_successful_deliveries([prep], {})
        records = self.stored()
        del records[short_id(prep.dedup_key)]["outfit_attached"]
        self.path.write_text(json.dumps(records))
        self.assertEqual(main.main(), 0)
        self.assertEqual(self.delivery_keys(), [self.departure.dedup_key])

    def check_channel_results(self, attached_success):
        key = self.expired_departure()
        target = self.prep_stage(1)
        plain = NotificationDelivery("discord", target.event_id, True, dedup_key=target.dedup_key)
        attached = replace(plain, channel="telegram", success=attached_success, outfit_attached=True)
        with patch.object(main, "send_notifications", return_value=[plain, attached]):
            main._send_and_record([target], {}, extras={target.dedup_key: "outfit"})
        record = self.stored()[short_id(target.dedup_key)]
        self.assertEqual(record["status"], "sent")
        self.assertIs(record["outfit_attached"], attached_success)
        self.assertEqual(main.main(), 0)
        self.assertEqual(main.main(), 0)
        self.assertEqual(self.delivery_keys(), [self.departure.dedup_key] +
                         ([] if attached_success else [key]))

    def test_failed_attachment_with_plain_success_gets_followup(self):
        self.check_channel_results(False)

    def test_one_successful_attachment_blocks_followup(self):
        self.check_channel_results(True)

    def test_expired_unrecorded_prep_skips_outfit_when_day_sent(self):
        self.expired_departure()
        day = main._day_candidate("brief:day", main.datetime.now())
        dedup.mark_successful_deliveries([day], settings={})
        self.assertEqual(main.main(), 0)
        self.assertEqual(self.delivery_keys(), [self.departure.dedup_key])
        main.call_day_brief.assert_not_called()

    def test_expired_unrecorded_prep_retries_failed_outfit_only(self):
        key = self.expired_departure()
        self.failed.add(key)
        self.assertEqual(main.main(), 1)
        self.assertEqual(self.delivery_keys(), [self.departure.dedup_key, key])
        self.assertNotIn(short_id(self.day_key), self.stored())
        self.failed.clear()
        self.expired_departure(10)
        self.assertEqual(main.main(), 0)
        self.assertEqual(self.delivery_keys(), [self.departure.dedup_key, key, key])
        self.assertEqual(self.stored()[short_id(self.day_key)]["status"], "sent")

    def previous_night_departure(self):
        departure = self.departure.alert_time.replace(hour=23, minute=30)
        now = departure + timedelta(minutes=5)
        self.set_clock(now)
        stage = PrepStage("옷 입기", departure - timedelta(minutes=45))
        start = departure + timedelta(minutes=50)
        plan = replace(self.departure.plan, departure_time=departure, travel_minutes=50,
                       stages=(stage,), prep_alert_time=stage.alert_time,
                       event_start=start, event_end=start + timedelta(hours=1))
        main.load_or_build_daily_schedule.return_value = [plan]
        candidates = scheduler.get_alert_candidates([plan], main.load_settings.return_value, now=now)
        self.assertEqual([a.alert_type for a in candidates], ["departure"])
        self.departure = candidates[0]
        self.candidates.return_value = candidates
        main.get_day_events.side_effect = None
        main.get_day_events.return_value = []
        return main._day_candidate("brief:first-outfit", now).dedup_key

    def test_previous_night_expired_prep_followup_sent_once(self):
        key = self.previous_night_departure()
        self.assertEqual(main.main(), 0)
        self.assertEqual(main.main(), 0)
        self.assertEqual(self.delivery_keys(), [self.departure.dedup_key, key])
        self.assertEqual(self.stored()[short_id(key)]["status"], "sent")
        main.get_day_events.assert_called_once_with(self.departure.alert_time.date())

    def test_previous_night_plain_prep_gets_followup(self):
        key = self.previous_night_departure()
        prep = self.prep_stage(0)
        dedup.mark_successful_deliveries([prep], {}, outfit_keys=set())
        self.assertIs(self.stored()[short_id(prep.dedup_key)]["outfit_attached"], False)
        plan = self.departure.plan
        later = plan.event_start + timedelta(hours=8)
        main.load_or_build_daily_schedule.return_value.append(
            replace(plan, event_start=later, event_end=later + timedelta(hours=1),
                    departure_time=later - timedelta(minutes=50), stages=(), prep_alert_time=None))
        self.assertEqual(main.main(), 0)
        self.assertEqual(self.delivery_keys(), [self.departure.dedup_key, key])
        day, events = main.day_request.call_args.args[:2]
        self.assertEqual(day, plan.departure_time.date())
        self.assertEqual(events, [CalendarEvent(plan.summary, plan.location, plan.event_start,
                                                plan.event_id, end_time=plan.event_end)])
        self.assertEqual(main.get_day_events.return_value, [])

    def test_previous_night_followup_blocked_when_received_or_trip(self):
        self.previous_night_departure()
        self.trip_lookup.side_effect = None
        for case in ("attached", "day", "in_trip", "trip_today"):
            with self.subTest(case=case):
                self.path.unlink(missing_ok=True)
                self.send.reset_mock()
                self.in_trip.return_value = case == "in_trip"
                self.trip_lookup.return_value = (case == "trip_today", None)
                if case == "attached":
                    prep = self.prep_stage(0)
                    dedup.mark_successful_deliveries([prep], {}, outfit_keys={prep.dedup_key})
                elif case == "day":
                    day = main._day_candidate("brief:day", main.datetime.now())
                    dedup.mark_successful_deliveries([day], {})
                self.assertEqual(main.main(), 0)
                self.assertEqual(self.delivery_keys(), [self.departure.dedup_key])
                main.call_day_brief.assert_not_called()

    def test_previous_night_second_outing_gets_no_followup(self):
        self.previous_night_departure()
        earlier = self.departure.alert_time - timedelta(hours=5)
        main.get_day_events.return_value = [CalendarEvent("fake", "fake", earlier, "fake-earlier")]
        self.assertEqual(main.main(), 0)
        main.get_day_events.assert_called_once()
        main.call_day_brief.assert_not_called()
        self.assertEqual(self.delivery_keys(), [self.departure.dedup_key])

    def test_previous_night_followup_retries_without_departure_resend(self):
        key = self.previous_night_departure()
        self.failed.add(key)
        self.assertEqual(main.main(), 1)
        self.assertNotIn(short_id(key), self.stored())
        self.failed.clear()
        self.set_clock(self.departure.alert_time + timedelta(minutes=10))
        self.assertEqual(main.main(), 0)
        self.assertEqual(self.delivery_keys(), [self.departure.dedup_key, key, key])
        self.assertEqual(self.stored()[short_id(key)]["status"], "sent")

    def test_first_outfit_followup_sent_once(self):
        self.sealed_departure()
        self.assertEqual(main.main(), 0)
        self.assertEqual(main.main(), 0)
        main.call_day_brief.assert_called_once()
        main.get_day_events.assert_called_once()
        self.assertEqual(self.send.call_count, 2)

    def test_first_outfit_followup_failure_retries_without_departure_resend(self):
        key = self.sealed_departure()
        self.failed.add(key)
        self.assertEqual(main.main(), 1)
        self.assertNotIn(short_id(key), self.stored())
        self.failed.clear()
        self.candidates.return_value = [self.departure]
        self.assertEqual(main.main(), 0)
        self.assertEqual([c.args[0][0].dedup_key for c in self.send.call_args_list],
                         [self.departure.dedup_key, key, key])
        self.assertEqual(self.stored()[short_id(key)]["status"], "sent")

    def test_first_outfit_skipped_when_prep_already_sent(self):
        first, latest = self.trip_candidates()
        dedup.mark_successful_deliveries([latest], settings={}, outfit_keys={latest.dedup_key})
        self.candidates.return_value = [replace(first, evaluated_at=self.departure.alert_time),
                                        latest, replace(self.departure, plan=first.plan)]
        self.assertEqual(main.main(), 0)
        main.call_day_brief.assert_not_called()
        main.get_day_events.assert_not_called()

    def test_first_outfit_skipped_when_morning_brief_sent_or_due(self):
        self.sealed_departure()
        self.morning.return_value = True
        self.assertEqual(main.main(), 0)
        self.assertEqual([a.dedup_key for a in self.send.call_args.args[0]], [self.day_key])
        self.morning.return_value = False
        self.assertEqual(main.main(), 0)
        main.call_day_brief.assert_called_once()
        self.assertEqual(self.send.call_count, 2)

    def test_first_outfit_brief_failure_keeps_departure(self):
        self.sealed_departure()
        for reason in ("timeout", "request_error", "calendar_error"):
            if reason == "calendar_error":
                main.get_day_events.side_effect = RuntimeError()
            main.call_day_brief.side_effect = None
            main.call_day_brief.return_value = (None, None, reason)
            self.assertEqual(main.main(), 0)
            self.assertIn("outfit=skipped reason=" + reason, self.out.getvalue())
        self.send.assert_called_once()
        self.assertEqual(self.stored()[short_id(self.departure.dedup_key)]["status"], "sent")

    def test_missing_calendar_skips_followup(self):
        self.sealed_departure()
        main.get_day_events.side_effect = None
        main.get_day_events.return_value = None
        self.assertEqual(main.main(), 0)
        self.assertIn("outfit=skipped reason=calendar_error", self.out.getvalue())
        main.call_day_brief.assert_not_called()
        self.send.assert_called_once()

    def test_failed_departure_waits_for_success_before_followup(self):
        self.sealed_departure()
        self.failed.add(self.departure.dedup_key)
        self.assertEqual(main.main(), 1)
        main.get_day_events.assert_not_called()
        self.failed.clear()
        self.assertEqual(main.main(), 0)
        main.call_day_brief.assert_called_once()

    def test_second_event_departure_gets_no_followup(self):
        self.sealed_departure()
        main.get_day_events.side_effect = None
        main.get_day_events.return_value = [
            CalendarEvent("fake", "fake", self.departure.alert_time, "fake-earlier"),
            CalendarEvent("fake", "fake", self.departure.plan.event_start, self.departure.event_id),
        ]
        self.assertEqual(main.main(), 0)
        main.call_day_brief.assert_not_called()

    def test_departure_update_gets_no_followup(self):
        self.sealed_departure()
        self.candidates.return_value.pop()
        self.updates.return_value = [self.update]
        self.assertEqual(main.main(), 0)
        main.get_day_events.assert_not_called()

    def deny_brief(self, alerts, **kwargs):
        if isinstance(alerts[0], PlainTextAlert):
            if "denied" in kwargs:
                kwargs["denied"].update(a.dedup_key for a in alerts)
            return []
        return self.fake_send(alerts, **kwargs)

    def test_denied_first_outfit_recorded_skipped_and_not_repeated(self):
        key = self.sealed_departure()
        self.send.side_effect = self.deny_brief
        self.assertEqual(main.main(), 0)
        self.assertEqual(self.stored()[short_id(key)]["status"], "skipped")
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.send.call_args_list[0].args[0], [self.departure])
        self.assertEqual(main.main(), 0)
        main.call_day_brief.assert_called_once()
        main.get_day_events.assert_called_once()
        self.assertEqual(self.send.call_count, 2)

    def test_denied_day_brief_not_recorded(self):
        self.sealed_departure()
        self.morning.return_value = True
        self.send.side_effect = self.deny_brief
        self.assertEqual(main.main(), 0)
        day, = self.send.call_args.args[0]
        self.assertEqual(day.dedup_key, self.day_key)
        self.assertNotIn(short_id(self.day_key), self.stored())

        # Even when all three denials are reported, only the followup is final.
        followup = replace(day, dedup_key=self.sealed_departure())
        trip = replace(self.trip, dedup_key="brief:trip:fake")
        main._send_and_record([day, trip, followup], settings={})
        self.assertIn(self.day_key, self.send.call_args.kwargs["denied"])
        self.assertEqual(self.stored()[short_id(followup.dedup_key)]["status"], "skipped")
        self.assertNotIn(short_id(trip.dedup_key), self.stored())
        self.assertNotIn(short_id(self.day_key), self.stored())

    def test_suppressed_followup_without_delivery_retries(self):
        key = self.sealed_departure()
        def suppress(alerts, **kwargs):
            return [] if alerts[0].dedup_key == key else self.fake_send(alerts, **kwargs)

        self.send.side_effect = suppress
        self.assertEqual(main.main(), 0)
        self.assertEqual(main.main(), 0)
        self.assertNotIn(short_id(key), self.stored())
        self.assertEqual(main.call_day_brief.call_count, 2)

    def test_missed_trip_prep_sends_latest_with_outfit_once(self):
        first, latest = self.trip_candidates()
        text = "가짜 날씨\n가짜 코디"
        with patch.object(daily_brief, "call_day_brief", return_value=(text, {}, None)) as call:
            self.assertEqual(main.main(), 0)
            self.assertEqual(self.stored()[short_id(first.dedup_key)]["status"], "skipped")
            self.assertEqual(main.main(), 0)
        call.assert_called_once()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], [latest])
        self.assertEqual(self.send.call_args.kwargs["extras"], {latest.dedup_key: text})

    def test_failed_latest_trip_prep_retry_keeps_outfit(self):
        first, latest = self.trip_candidates()
        self.failed.add(latest.dedup_key)
        text = "가짜 코디"
        with patch.object(daily_brief, "call_day_brief", return_value=(text, {}, None)) as call:
            self.assertEqual(main.main(), 1)
            self.assertEqual(self.stored()[short_id(first.dedup_key)]["status"], "skipped")
            self.assertNotIn(short_id(latest.dedup_key), self.stored())
            self.failed.clear()
            with patch.object(main, "mark_skipped_deliveries") as mark:
                self.assertEqual(main.main(), 0)
                mark.assert_not_called()
            self.assertEqual(self.send.call_count, 2)
            self.assertEqual(self.send.call_args.args[0], [latest])
            self.assertEqual(self.send.call_args.kwargs["extras"], {latest.dedup_key: text})
            self.assertEqual(self.stored()[short_id(latest.dedup_key)]["status"], "sent")
            call.reset_mock()
            self.assertEqual(main.main(), 0)
            call.assert_not_called()
            self.assertEqual(self.send.call_count, 2)

    def pending_third_after_skipped_first_and_sent_second(self):
        first, second = self.trip_candidates()
        dedup.mark_skipped_deliveries([first], settings={})
        dedup.mark_successful_deliveries([second], settings={}, outfit_keys={second.dedup_key})
        stage = PrepStage("가짜 확인", second.alert_time + timedelta(seconds=30))
        plan = replace(second.plan, stages=(*second.plan.stages, stage))
        third = ScheduledAlert("prep", stage.alert_time, plan, stage_id=stage.stage_id,
                               stage_label=stage.label)
        self.candidates.return_value.append(third)
        return third

    def test_retry_after_skipped_first_and_sent_second_does_not_repeat_outfit(self):
        third = self.pending_third_after_skipped_first_and_sent_second()
        with patch.object(daily_brief, "call_day_brief") as call:
            self.assertEqual(main.main(), 0)
        call.assert_not_called()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], [third])
        self.assertEqual(self.send.call_args.kwargs["extras"], {})

    def test_retry_after_skipped_first_and_sent_second_passes_no_sealed_to_prepare(self):
        self.pending_third_after_skipped_first_and_sent_second()
        with patch.object(daily_brief, "call_day_brief") as call:
            self.assertEqual(main.main(), 0)
        self.assertEqual(self.prepare.call_args.kwargs["sealed_alerts"], [])
        call.assert_not_called()
        self.assertEqual(self.send.call_args.kwargs["extras"], {})

    def test_retry_with_only_skipped_first_carries_it_as_sealed(self):
        first, latest = self.trip_candidates()
        self.failed.add(latest.dedup_key)
        with patch.object(daily_brief, "call_day_brief", return_value=("가짜 코디", {}, None)):
            self.assertEqual(main.main(), 1)
            self.failed.clear()
            self.prepare.reset_mock()
            self.assertEqual(main.main(), 0)
        self.prepare.assert_called_once()
        sealed = self.prepare.call_args.kwargs["sealed_alerts"]
        self.assertIn(first.dedup_key, [alert.dedup_key for alert in sealed])

    def test_sent_first_trip_prep_does_not_repeat_outfit(self):
        first, latest = self.trip_candidates()
        dedup.mark_successful_deliveries([first], settings={"user": {}})
        with patch.object(daily_brief, "call_day_brief") as call:
            self.assertEqual(main.main(), 0)
        call.assert_not_called()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0], [latest])
        self.assertEqual(self.send.call_args.kwargs["extras"], {})

    def test_departures_recorded_before_optional_lookups(self):
        self.updates.return_value = [self.update]
        self.morning.return_value = True
        self.prepare.side_effect = self.extras
        self.assertEqual(main.main(), 0)
        early = [self.departure, self.update]
        morning, = self.send.call_args_list[1].args[0]
        self.assertEqual(morning.dedup_key, self.day_key)
        self.assertEqual(self.trace, [
            ("send", early), ("saved", early), "trip", "events", "brief",
            ("send", [morning]), ("saved", [morning]), ("prepare", [self.prep]),
            ("send", [self.prep]), ("saved", [self.prep]),
        ])
        self.assertTrue(self.prepare.call_args.kwargs["morning_sent"])
        self.assertEqual(set(self.stored()), {
            short_id(a.dedup_key) for a in early + [morning, self.prep]
        })
        self.assertEqual(self.send.call_args.kwargs["pca_context"], {
            self.prep.dedup_key: {"prep": True}, self.day_key: {"day": True},
        })
        self.assertIn("morning=sent", self.out.getvalue())

    def test_morning_record_failure_still_compacts_and_sends_prep(self):
        def save_except_morning(alerts, settings, **kwargs):
            if alerts[0].dedup_key == self.day_key:
                raise OSError("fake")
            self.save(alerts, settings, **kwargs)

        self.morning.return_value = True
        self.record.side_effect = save_except_morning
        self.prepare.side_effect = self.extras
        self.assertEqual(main.main(), 1)
        self.assertTrue(self.prepare.call_args.kwargs["morning_sent"])
        self.assertEqual(self.send.call_args.args[0], [self.prep])
        self.assertEqual(set(self.stored()), {
            short_id(self.departure.dedup_key), short_id(self.prep.dedup_key),
        })
        self.warn.assert_called_once()
        self.assertIn("record write failed", self.err.getvalue())

    def test_full_prep_record_failure_is_reported_not_fatal(self):
        def attach(alerts, **kwargs):
            return [replace(d, outfit_attached=d.dedup_key == self.prep.dedup_key)
                    for d in self.fake_send(alerts, **kwargs)]

        def save_except_day(alerts, settings, **kwargs):
            if alerts[0].dedup_key == self.day_key:
                raise OSError("fake")
            self.save(alerts, settings, **kwargs)

        self.send.side_effect = attach
        self.record.side_effect = save_except_day
        self.prepare.side_effect = self.extras
        self.assertEqual(main.main(), 1)
        self.assertIn(self.prep.dedup_key, [a.dedup_key for a in self.send.call_args.args[0]])
        self.assertIn(short_id(self.prep.dedup_key), self.stored())
        self.assertNotIn(short_id(self.day_key), self.stored())
        self.warn.assert_called_once()

    def check_retry(self, error, reason):
        seen = []

        def fail(*args, **kwargs):
            seen.append(self.stored())
            raise error

        if reason == "request_error":
            self.prepare.side_effect = fail
        else:
            self.command.side_effect = fail
        self.assertEqual(main.main(), 0)
        key = short_id(self.departure.dedup_key)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][key]["status"], "sent")
        self.assertIn("outfit=skipped reason=" + reason, self.out.getvalue())
        self.assertEqual([c.args[0] for c in self.send.call_args_list],
                         [[self.departure], [self.prep]])
        self.assertEqual(main.main(), 0)
        followup = main._day_candidate("brief:first-outfit", main.datetime.now())
        self.assertEqual(self.delivery_keys(), [self.departure.dedup_key, self.prep.dedup_key,
                                                followup.dedup_key])
        self.assertEqual(self.stored()[key], seen[0][key])

    def test_outfit_timeout_does_not_resend_departure(self):
        self.check_retry(subprocess.TimeoutExpired("fake", 1), "timeout")

    def test_outfit_exception_preserves_departure_record(self):
        for error, reason in [(OSError(), "command_error"), (RuntimeError(), "request_error")]:
            with self.subTest(reason=reason):
                self.path.unlink(missing_ok=True)
                self.send.reset_mock()
                self.check_retry(error, reason)

    def test_mixed_delivery_results_across_batches(self):
        self.updates.return_value = [self.update]
        self.failed.add(self.departure.dedup_key)
        self.prepare.side_effect = self.extras
        self.assertEqual(main.main(), 1)
        self.assertEqual([c.args[0] for c in self.record.call_args_list],
                         [[self.update], [self.prep], [main._day_candidate("brief:day", main.datetime.now())]])
        self.assertEqual(set(self.stored()), {short_id(a.dedup_key) for a in [self.update, self.prep]} | {short_id(self.day_key)})
        self.assertIn("Due alerts: 3", self.out.getvalue())
        self.assertIn("Notifications attempted: 3", self.out.getvalue())
        self.assertIn("delivery failed: channel=discord", self.err.getvalue())

    def test_single_batch_and_empty_candidates(self):
        def trip(now, settings, skips, context):
            context[self.trip.dedup_key] = {"trip": True}
            return True, self.trip

        self.prepare.side_effect = self.extras
        for name, alerts in [("departure", [self.departure]), ("prep", [self.prep]),
                             ("trip", []), ("morning", []), ("empty", [])]:
            with self.subTest(name=name):
                self.path.unlink(missing_ok=True)
                self.send.reset_mock()
                self.record.reset_mock()
                self.candidates.return_value = alerts
                self.morning.return_value = name == "morning"
                self.trip_lookup.side_effect = trip if name == "trip" else None
                self.trip_lookup.return_value = (False, None)
                self.assertEqual(main.main(), 0)
                expected = [a.dedup_key for a in alerts]
                if name == "trip":
                    expected.append(self.trip.dedup_key)
                if name == "morning":
                    expected.append(self.day_key)
                self.assertEqual(self.send.call_count, int(bool(expected)))
                self.assertEqual(self.record.call_count, int(bool(expected)) + int(name == "prep"))
                if expected:
                    self.assertEqual([a.dedup_key for a in self.send.call_args.args[0]], expected)
                if name in ("prep", "trip", "morning"):
                    label = "day" if name == "morning" else name
                    self.assertEqual(self.send.call_args.kwargs["pca_context"],
                                     {expected[0]: {label: True}})
                if name == "prep":
                    self.assertEqual(self.send.call_args.kwargs["extras"], {expected[0]: "outfit"})
