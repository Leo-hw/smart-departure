from __future__ import annotations

import io
from contextlib import nullcontext, redirect_stderr
import json
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from core.calendar_service import CalendarEvent, TripEvent
from core.daily_brief import legacy_trip_brief_key, trip_brief_key
from core.notifier import PlainTextAlert
from core.dedup import (
    filter_pending_decisions,
    get_delivery_records,
    get_record_statuses,
    get_sent_departure_time,
    mark_skipped_deliveries,
    mark_successful_deliveries,
)
from core.departure_engine import DepartureDecision
from core.privacy import short_id
from core.scheduler import SchedulePlan, ScheduledAlert, select_latest_prep_alerts

KST = ZoneInfo("Asia/Seoul")


class DedupTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.sent_alerts_path = Path(self.tempdir.name) / "sent_alerts.json"
        self.settings = {"schedule": {"dedup_ttl_minutes": 60}}
        self.now = datetime(2026, 4, 16, 14, 15, tzinfo=KST)
        self.decision = DepartureDecision(
            event=CalendarEvent(
                summary="스터디 모임",
                location="강남구 역삼동 OO카페",
                start_time=datetime(2026, 4, 16, 15, 0, tzinfo=KST),
                event_id="event-1",
                transport_override="transit",
            ),
            transport_mode="transit",
            travel_minutes=35,
            buffer_minutes=10,
            departure_time=datetime(2026, 4, 16, 14, 15, tzinfo=KST),
            should_alert=True,
            is_estimated=False,
            provider="google",
        )

    def trip_alert(self, uid_hash="uid:fixture"):
        day = self.now.date()
        trip = TripEvent("Fixture Trip", "Fixture Place", day, day, "fake-id", True, uid_hash)
        key = trip_brief_key(trip, "daily", day)
        return PlainTextAlert(key, key, self.now + timedelta(hours=1), "",
                              legacy_trip_brief_key(trip, "daily", day))

    def test_trip_legacy_record_migrates_once(self):
        alert = self.trip_alert()
        for key in (alert.legacy_dedup_key, short_id(alert.legacy_dedup_key)):
            with self.subTest(key=key), patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
                record = {"status": "sent", "event_start": self.now.isoformat()}
                self.sent_alerts_path.write_text(json.dumps({key: record}))
                for _ in range(2):
                    self.assertEqual(filter_pending_decisions([alert], self.settings, self.now),
                                     ([], [alert]))
                saved = json.loads(self.sent_alerts_path.read_text())
                self.assertEqual(saved, {short_id(alert.dedup_key): dict(record, identity_version=1)})

    def test_trip_expired_legacy_record_allows_delivery(self):
        alert = self.trip_alert()
        expired = self.now - timedelta(minutes=61)
        record = {"status": "sent", "event_start": expired.isoformat()}
        self.sent_alerts_path.write_text(json.dumps({alert.legacy_dedup_key: record}))
        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            self.assertEqual(filter_pending_decisions([alert], self.settings, self.now),
                             ([alert], []))

    def test_trip_uidless_new_record_does_not_block_other_uid(self):
        no_uid, other = self.trip_alert(None), self.trip_alert()
        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            mark_successful_deliveries([no_uid], self.settings, self.now)
            self.assertEqual(filter_pending_decisions([no_uid, other], self.settings, self.now),
                             ([other], [no_uid]))
            self.assertNotIn("fake-id", self.sent_alerts_path.read_text())

    def test_trip_migration_preserves_record_and_privacy(self):
        alert = self.trip_alert()
        record = {"status": "sent", "sent_at": (self.now - timedelta(minutes=5)).isoformat(),
                  "event_start": self.now.isoformat()}
        old = dict(record, event_id="fake-id", summary="Fixture Trip", location="Fixture Place")
        self.sent_alerts_path.write_text(json.dumps({alert.legacy_dedup_key: old}))
        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            filter_pending_decisions([alert], self.settings, self.now)
        self.assertEqual(json.loads(self.sent_alerts_path.read_text()),
                         {short_id(alert.dedup_key): dict(record, identity_version=1)})

    def test_record_status_returns_sent_skipped_or_none(self):
        plan = self._plan()
        items = [ScheduledAlert("prep", self.now, plan, stage_id=str(i)) for i in range(3)]
        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            mark_successful_deliveries([items[0]], self.settings, now=self.now)
            mark_skipped_deliveries([items[1]], self.settings, now=self.now)
            self.assertEqual(get_record_statuses(items, self.now), ["sent", "skipped", None])
            expired = plan.event_start + timedelta(minutes=60, seconds=1)
            self.assertEqual(get_record_statuses(items, expired), [None, None, None])

    def test_prep_attachment_round_trip(self):
        items = [ScheduledAlert("prep", self.now, self._plan(), stage_id=str(i)) for i in range(2)]
        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            mark_successful_deliveries(items, {}, self.now, outfit_keys={items[0].dedup_key})
            self.assertEqual(get_delivery_records(items, self.now), [("sent", True), ("sent", False)])

    def test_legacy_and_plain_prep_remain_distinct_until_expiry(self):
        plan = self._plan()
        items = [ScheduledAlert("prep", self.now, plan, stage_id=str(i)) for i in range(4)]
        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            mark_successful_deliveries(items[:2], {}, self.now)
            records = json.loads(self.sent_alerts_path.read_text())
            del records[short_id(items[0].dedup_key)]["outfit_attached"]
            self.sent_alerts_path.write_text(json.dumps(records))
            mark_skipped_deliveries(items[2:3], {}, self.now)
            self.assertEqual(get_delivery_records(items, self.now),
                             [("sent", None), ("sent", False), ("skipped", None), (None, None)])
            self.assertEqual(filter_pending_decisions(items, {}, self.now), (items[3:], items[:3]))
            expired = plan.event_start + timedelta(minutes=61)
            self.assertEqual(get_delivery_records(items, expired), [(None, None)] * 4)

    def test_mixed_records_survive_datetime_overflow(self):
        plan = self._plan()
        items = [ScheduledAlert("prep", self.now, plan, stage_id=str(i)) for i in range(5)]
        sent, conversion, addition, skipped, unsent = items
        start = plan.event_start.isoformat()
        records = {
            short_id(sent.dedup_key): {"status": "sent", "event_start": start},
            short_id(conversion.dedup_key): {
                "status": "sent", "event_start": "9999-12-31T23:30:00+00:00",
            },
            short_id(addition.dedup_key): {
                "status": "sent", "event_start": "9999-12-31T23:30:00+09:00",
            },
            short_id(skipped.dedup_key): {"status": "skipped", "event_start": start},
        }
        self.sent_alerts_path.write_text(json.dumps(records), encoding="utf-8")

        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            self.assertEqual(
                get_record_statuses(items, self.now), ["sent", None, None, "skipped", None],
            )
            pending, duplicates = filter_pending_decisions(items, self.settings, self.now)

        self.assertEqual(pending, [conversion, addition, unsent])
        self.assertEqual(duplicates, [sent, skipped])
        expected = {key: records[key] for key in (short_id(sent.dedup_key), short_id(skipped.dedup_key))}
        self.assertEqual(json.loads(self.sent_alerts_path.read_text(encoding="utf-8")), expected)

    def test_expiry_boundary_with_overflow_record(self):
        start = self.decision.event.start_time
        records = {
            short_id("overflow"): {"status": "sent", "event_start": "9999-12-31T23:30:00+09:00"},
            short_id(self.decision.event.event_id): {"status": "sent", "event_start": start.isoformat()},
        }
        self.sent_alerts_path.write_text(json.dumps(records), encoding="utf-8")
        boundary = start + timedelta(minutes=60)
        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            self.assertEqual(get_record_statuses([self.decision], boundary), ["sent"])
            self.assertEqual(get_record_statuses([self.decision], boundary + timedelta(seconds=1)), [None])

    def test_invalid_departure_time_overflow_preserves_sent_status(self):
        plan = self._plan()
        item = ScheduledAlert("departure", plan.departure_time, plan)
        record = {
            "status": "sent",
            "event_start": plan.event_start.isoformat(),
            "departure_time": "9999-12-31T23:30:00+00:00",
        }
        self.sent_alerts_path.write_text(json.dumps({short_id(item.dedup_key): record}), encoding="utf-8")
        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            self.assertIsNone(get_sent_departure_time(item, self.now))
            self.assertEqual(get_record_statuses([item], self.now), ["sent"])

    def _write_record(self):
        self.sent_alerts_path.parent.mkdir(parents=True, exist_ok=True)
        self.sent_alerts_path.write_text(
            json.dumps({short_id("event-1"): {
                "status": "sent",
                "sent_at": (self.now - timedelta(minutes=15)).isoformat(),
                "event_start": self.decision.event.start_time.isoformat(),
            }}),
            encoding="utf-8",
        )

    def _other_decision(self):
        return replace(self.decision, event=replace(self.decision.event, event_id="event-2"))

    def test_filter_pending_decisions_survives_unwritable_sent_alerts_path(self):
        self._write_record()
        # A path whose parent is a regular file: mkdir/open raise OSError on save.
        blocked = self.sent_alerts_path.parent / "blocker"
        blocked.write_text("x", encoding="utf-8")
        bad_path = blocked / "sent_alerts.json"
        good_text = self.sent_alerts_path.read_text(encoding="utf-8")
        other = self._other_decision()
        # Reads come from the good file, writes go to the blocked path.
        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path), \
                patch("core.dedup._save_sent_alerts", side_effect=OSError("x")), \
                redirect_stderr(io.StringIO()):
            pending, skipped = filter_pending_decisions(
                [self.decision, other], self.settings, now=self.now,
            )
        self.assertEqual(skipped, [self.decision])
        self.assertEqual(pending, [other])
        self.assertEqual(self.sent_alerts_path.read_text(encoding="utf-8"), good_text)
        # Truly unwritable path: no exception, nothing pending lost.
        with patch("core.dedup.SENT_ALERTS_PATH", bad_path), redirect_stderr(io.StringIO()):
            pending, skipped = filter_pending_decisions([other], self.settings, now=self.now)
        self.assertEqual((pending, skipped), ([other], []))

    def test_filter_pending_decisions_write_failure_logs_class_name_only(self):
        self._write_record()
        buffer = io.StringIO()
        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path), \
                patch("core.dedup.json.dump", side_effect=OSError("secret-path-detail")), \
                redirect_stderr(buffer):
            filter_pending_decisions([self.decision], self.settings, now=self.now)
        output = buffer.getvalue()
        self.assertIn("OSError", output)
        self.assertNotIn("secret-path-detail", output)
        self.assertNotIn(self.tempdir.name, output)
        self.assertFalse(self.sent_alerts_path.with_suffix(".json.tmp").exists())

    def test_filter_pending_decisions_write_failure_does_not_swallow_other_errors(self):
        self._write_record()
        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path), \
                patch("core.dedup.json.dump", side_effect=ValueError("boom")):
            with self.assertRaises(ValueError):
                filter_pending_decisions([self.decision], self.settings, now=self.now)

    def test_mark_deliveries_still_raise_when_write_fails(self):
        plan = self._plan()
        item = ScheduledAlert("prep", self.now, plan, stage_id="0")
        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path), \
                patch("core.dedup.json.dump", side_effect=OSError("x")):
            with self.assertRaises(OSError):
                mark_successful_deliveries([item], self.settings, now=self.now)
            with self.assertRaises(OSError):
                mark_skipped_deliveries([item], self.settings, now=self.now)

    def test_filter_pending_decisions_skips_recently_sent_event(self):
        self.sent_alerts_path.parent.mkdir(parents=True, exist_ok=True)
        self.sent_alerts_path.write_text(
            json.dumps(
                {
                    short_id("event-1"): {
                        "status": "sent",
                        "sent_at": (self.now - timedelta(minutes=15)).isoformat(),
                        "event_start": self.decision.event.start_time.isoformat(),
                    }
                }
            ),
            encoding="utf-8",
        )

        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            pending, skipped = filter_pending_decisions([self.decision], self.settings, now=self.now)

        self.assertEqual(len(pending), 0)
        self.assertEqual([item.event.event_id for item in skipped], ["event-1"])

    def test_filter_pending_decisions_prunes_after_event_start_plus_60_minutes(self):
        after_expiry = self.decision.event.start_time + timedelta(minutes=61)
        self.sent_alerts_path.parent.mkdir(parents=True, exist_ok=True)
        self.sent_alerts_path.write_text(
            json.dumps(
                {
                    short_id("event-1"): {
                        "status": "sent",
                        "sent_at": self.now.isoformat(),
                        "event_start": self.decision.event.start_time.isoformat(),
                    }
                }
            ),
            encoding="utf-8",
        )

        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            pending, skipped = filter_pending_decisions(
                [self.decision],
                self.settings,
                now=after_expiry,
            )

        self.assertEqual([item.event.event_id for item in pending], ["event-1"])
        self.assertEqual(len(skipped), 0)
        persisted = json.loads(self.sent_alerts_path.read_text(encoding="utf-8"))
        self.assertEqual(persisted, {})

    def test_filter_pending_decisions_recovers_from_truncated_json(self):
        self.sent_alerts_path.write_text('{"unfinished":', encoding="utf-8")

        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            pending, skipped = filter_pending_decisions([self.decision], self.settings, now=self.now)

        self.assertEqual(pending, [self.decision])
        self.assertEqual(skipped, [])
        self.assertEqual(json.loads(self.sent_alerts_path.read_text(encoding="utf-8")), {})

    def test_filter_pending_decisions_recovers_from_invalid_utf8(self):
        self.sent_alerts_path.write_bytes(b"\xff\xfe{\"broken\":")

        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            pending, skipped = filter_pending_decisions([self.decision], self.settings, now=self.now)

        self.assertEqual(pending, [self.decision])
        self.assertEqual(skipped, [])
        self.assertEqual(json.loads(self.sent_alerts_path.read_text(encoding="utf-8")), {})

    def test_filter_pending_decisions_recovers_from_deeply_nested_json(self):
        depth = max(100_000, sys.getrecursionlimit() * 2)
        nested = b"[" * depth + b"0" + b"]" * depth
        with self.assertRaises(RecursionError):
            json.loads(nested)

        self.sent_alerts_path.write_bytes(nested)

        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            pending, skipped = filter_pending_decisions([self.decision], self.settings, now=self.now)

        self.assertEqual(pending, [self.decision])
        self.assertEqual(skipped, [])
        self.assertEqual(json.loads(self.sent_alerts_path.read_text(encoding="utf-8")), {})

    def _prepare_oversized_integer_record(self):
        oversized = b'{"fake-record":{"value":' + b"9" * 4301 + b'}}'
        self.sent_alerts_path.write_bytes(oversized)
        limit = getattr(sys, "get_int_max_str_digits", lambda: 0)()
        if 0 < limit < 4301:
            with self.assertRaises(ValueError) as error:
                json.loads(oversized)
            self.assertNotIsInstance(error.exception, json.JSONDecodeError)
            return nullcontext()
        return patch("core.dedup.json.load", side_effect=ValueError)

    def test_filter_pending_decisions_recovers_from_oversized_integer(self):
        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            with self._prepare_oversized_integer_record():
                pending, skipped = filter_pending_decisions([self.decision], self.settings, now=self.now)

        self.assertEqual(pending, [self.decision])
        self.assertEqual(skipped, [])
        self.assertEqual(json.loads(self.sent_alerts_path.read_text(encoding="utf-8")), {})

    def test_filter_pending_decisions_removes_malformed_records(self):
        sent_record = {
            "status": "sent",
            "sent_at": self.now.isoformat(),
            "event_start": self.decision.event.start_time.isoformat(),
        }
        sent_records = {short_id(self.decision.event.event_id): sent_record}
        malformed_records = {
            "fake-non-object": [],
            "fake-missing-start": {"status": "sent"},
            "fake-invalid-start": {**sent_record, "event_start": "invalid"},
            "fake-array-status": {**sent_record, "status": ["sent"]},
            "fake-object-status": {**sent_record, "status": {"value": "sent"}},
            "fake-unknown-status": {**sent_record, "status": "unknown"},
        }
        candidates = [
            replace(self.decision, event=replace(self.decision.event, event_id=event_id))
            for event_id in malformed_records
        ]
        records = {**sent_records, **{short_id(key): value for key, value in malformed_records.items()}}
        self.sent_alerts_path.write_text(json.dumps(records), encoding="utf-8")

        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            pending, skipped = filter_pending_decisions(
                [*candidates, self.decision], self.settings, now=self.now,
            )

        self.assertEqual(pending, candidates)
        self.assertEqual(skipped, [self.decision])
        self.assertEqual(json.loads(self.sent_alerts_path.read_text(encoding="utf-8")), sent_records)

    def test_mark_successful_deliveries_persists_sent_alert(self):
        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            mark_successful_deliveries([self.decision], self.settings, now=self.now)

        persisted = json.loads(self.sent_alerts_path.read_text(encoding="utf-8"))
        hashed_key = short_id("event-1")
        self.assertIn(hashed_key, persisted)
        self.assertEqual(persisted[hashed_key]["sent_at"], self.now.isoformat())
        self.assertEqual(persisted[hashed_key]["status"], "sent")
        self.assertEqual(
            persisted[hashed_key]["event_start"],
            self.decision.event.start_time.isoformat(),
        )
        serialized = json.dumps(persisted, ensure_ascii=False)
        self.assertNotIn("event-1", serialized)
        self.assertNotIn("스터디 모임", serialized)
        self.assertNotIn("강남구 역삼동 OO카페", serialized)

    def test_mark_successful_deliveries_recovers_from_invalid_utf8(self):
        self.sent_alerts_path.write_bytes(b"\xff\xfe{\"broken\":")

        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            mark_successful_deliveries([self.decision], self.settings, now=self.now)

        persisted = json.loads(self.sent_alerts_path.read_text(encoding="utf-8"))
        self.assertEqual(persisted[short_id("event-1")]["status"], "sent")

    def test_mark_successful_deliveries_recovers_from_deeply_nested_json(self):
        depth = max(100_000, sys.getrecursionlimit() * 2)
        nested = b"[" * depth + b"0" + b"]" * depth
        with self.assertRaises(RecursionError):
            json.loads(nested)

        self.sent_alerts_path.write_bytes(nested)

        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            mark_successful_deliveries([self.decision], self.settings, now=self.now)

        persisted = json.loads(self.sent_alerts_path.read_text(encoding="utf-8"))
        self.assertEqual(persisted[short_id("event-1")]["status"], "sent")

        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            pending, skipped = filter_pending_decisions([self.decision], self.settings, now=self.now)

        self.assertEqual(pending, [])
        self.assertEqual(skipped, [self.decision])

    def test_mark_successful_deliveries_recovers_from_oversized_integer(self):
        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            with self._prepare_oversized_integer_record():
                mark_successful_deliveries([self.decision], self.settings, now=self.now)

            persisted = json.loads(self.sent_alerts_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted[short_id("event-1")]["status"], "sent")
            pending, skipped = filter_pending_decisions([self.decision], self.settings, now=self.now)

        self.assertEqual(pending, [])
        self.assertEqual(skipped, [self.decision])

    def test_mark_skipped_deliveries_persists_skipped_status(self):
        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            mark_skipped_deliveries([self.decision], self.settings, now=self.now)

        persisted = json.loads(self.sent_alerts_path.read_text(encoding="utf-8"))
        self.assertEqual(persisted[short_id("event-1")]["status"], "skipped")

    def test_legacy_plaintext_key_is_migrated_to_hash(self):
        self.sent_alerts_path.parent.mkdir(parents=True, exist_ok=True)
        self.sent_alerts_path.write_text(
            json.dumps(
                {
                    "event-1": {
                        "event_id": "event-1",
                        "summary": "스터디 모임",
                        "location": "강남구 역삼동 OO카페",
                        "status": "sent",
                        "sent_at": self.now.isoformat(),
                        "event_start": self.decision.event.start_time.isoformat(),
                    }
                }
            ),
            encoding="utf-8",
        )

        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            pending, skipped = filter_pending_decisions(
                [self.decision],
                self.settings,
                now=self.now,
            )

        persisted = json.loads(self.sent_alerts_path.read_text(encoding="utf-8"))
        self.assertEqual(pending, [])
        self.assertEqual(skipped, [self.decision])
        self.assertEqual(list(persisted), [short_id("event-1")])
        self.assertTrue({"event_id", "summary", "location"}.isdisjoint(persisted[short_id("event-1")]))
        serialized = json.dumps(persisted, ensure_ascii=False)
        self.assertNotIn("event-1", serialized)
        self.assertNotIn("스터디 모임", serialized)
        self.assertNotIn("강남구 역삼동 OO카페", serialized)

        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            pending, skipped = filter_pending_decisions([self.decision], self.settings, now=self.now)

        self.assertEqual(pending, [])
        self.assertEqual(skipped, [self.decision])
        self.assertEqual(json.loads(self.sent_alerts_path.read_text(encoding="utf-8")), persisted)

    def test_prep_sealed_at_departure_is_not_resent(self):
        plan = SchedulePlan(
            "fake-event", "test", "test", self.now + timedelta(hours=1), 30,
            False, self.now, self.now - timedelta(hours=1), "transit", "fake", 0,
        )
        prep = ScheduledAlert("prep", plan.prep_alert_time, plan, classification="catch_up")
        selected, sealed = select_latest_prep_alerts([prep], now=self.now)
        self.assertEqual(selected, [])
        self.assertEqual(sealed, [prep])
        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            mark_skipped_deliveries(sealed, self.settings, now=self.now)
            pending, skipped = filter_pending_decisions([prep], self.settings, now=self.now)

        self.assertEqual(pending, [])
        self.assertEqual(skipped, [prep])
        stored = json.loads(self.sent_alerts_path.read_text(encoding="utf-8"))
        self.assertEqual(stored[short_id(prep.dedup_key)]["status"], "skipped")

    def test_older_missed_prep_is_persisted_as_skipped(self):
        now = datetime(2026, 4, 16, 14, 10, tzinfo=KST)
        plan = SchedulePlan(
            event_id="event-1",
            summary="스터디 모임",
            location="강남",
            event_start=datetime(2026, 4, 16, 15, 0, tzinfo=KST),
            travel_minutes=35,
            is_estimated=False,
            departure_time=datetime(2026, 4, 16, 14, 15, tzinfo=KST),
            prep_alert_time=datetime(2026, 4, 16, 13, 15, tzinfo=KST),
            transport_mode="transit",
            provider="google",
            buffer_minutes=10,
        )
        older = ScheduledAlert(
            "prep",
            datetime(2026, 4, 16, 12, 45, tzinfo=KST),
            plan,
            classification="catch_up",
            evaluated_at=now,
            stage_id="early",
        )
        latest = ScheduledAlert(
            "prep",
            datetime(2026, 4, 16, 13, 45, tzinfo=KST),
            plan,
            classification="catch_up",
            evaluated_at=now,
            stage_id="late",
        )

        unrecorded = ScheduledAlert("departure", plan.departure_time, plan)
        selected, sealed = select_latest_prep_alerts([older, latest], now=now)
        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            mark_skipped_deliveries(sealed, self.settings, now=now)
            mark_successful_deliveries(selected, self.settings, now=now)
            pending, skipped = filter_pending_decisions(
                [older, latest, unrecorded], self.settings, now=now,
            )

        persisted = json.loads(self.sent_alerts_path.read_text(encoding="utf-8"))
        self.assertEqual([item.dedup_key for item in selected], [latest.dedup_key])
        self.assertEqual(pending, [unrecorded])
        self.assertEqual(skipped, [older, latest])
        self.assertEqual(
            {key: record["status"] for key, record in persisted.items()},
            {short_id(older.dedup_key): "skipped", short_id(latest.dedup_key): "sent"},
        )
        hashed_key = short_id(older.dedup_key)
        self.assertEqual(
            persisted[hashed_key]["event_start"],
            plan.event_start.isoformat(),
        )

    def test_changed_travel_time_does_not_resend_prep_or_departure(self):
        original = SchedulePlan(
            event_id="event-1",
            summary="스터디 모임",
            location="강남",
            event_start=datetime(2026, 4, 16, 15, 0, tzinfo=KST),
            travel_minutes=35,
            is_estimated=False,
            departure_time=datetime(2026, 4, 16, 14, 15, tzinfo=KST),
            prep_alert_time=datetime(2026, 4, 16, 13, 15, tzinfo=KST),
            transport_mode="transit",
            provider="google",
            buffer_minutes=10,
        )
        changed = SchedulePlan(
            **{
                **vars(original),
                "travel_minutes": 38,
                "departure_time": original.departure_time - timedelta(minutes=3),
                "prep_alert_time": original.prep_alert_time - timedelta(minutes=3),
            }
        )
        original_alerts = [
            ScheduledAlert("prep", original.prep_alert_time, original),
            ScheduledAlert("departure", original.departure_time, original),
        ]
        changed_alerts = [
            ScheduledAlert("prep", changed.prep_alert_time, changed),
            ScheduledAlert("departure", changed.departure_time, changed),
        ]

        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            mark_successful_deliveries(original_alerts, self.settings, now=self.now)
            pending, skipped = filter_pending_decisions(changed_alerts, self.settings, now=self.now)

        self.assertEqual(pending, [])
        self.assertEqual(skipped, changed_alerts)

    def test_new_start_time_and_distinct_prep_stages_are_independent(self):
        plan = SchedulePlan(
            event_id="event-1",
            summary="스터디 모임",
            location="강남",
            event_start=datetime(2026, 4, 16, 15, 0, tzinfo=KST),
            travel_minutes=35,
            is_estimated=False,
            departure_time=datetime(2026, 4, 16, 14, 15, tzinfo=KST),
            prep_alert_time=datetime(2026, 4, 16, 13, 15, tzinfo=KST),
            transport_mode="transit",
            provider="google",
            buffer_minutes=10,
        )
        first = ScheduledAlert("prep", plan.prep_alert_time, plan, stage_id="start")
        second = ScheduledAlert("prep", plan.prep_alert_time, plan, stage_id="check")
        rescheduled = SchedulePlan(**{**vars(plan), "event_start": plan.event_start + timedelta(hours=1)})
        moved = ScheduledAlert("prep", plan.prep_alert_time, rescheduled, stage_id="start")

        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            mark_successful_deliveries([first], self.settings, now=self.now)
            pending, skipped = filter_pending_decisions([second, moved], self.settings, now=self.now)

        self.assertEqual(pending, [second, moved])
        self.assertEqual(skipped, [])


    def _calendar_plans(self, uids, stagger=False, missing_uid=()):
        from tests.test_calendar_service import _FakeService
        from core.calendar_service import _get_events_between
        from core.scheduler import build_daily_plans
        from shared.config.runtime_config import load_settings
        service = _FakeService({uid: {"items": [{
            "id": "fake-id", "location": "fake", "summary": uid[-1],
            **({} if uid in missing_uid else {"iCalUID": uid}),
            "start": {"dateTime": (self.decision.event.start_time + timedelta(hours=i if stagger else 0)).isoformat()},
        }]} for i, uid in enumerate(uids)})
        with patch.dict("os.environ", {"GOOGLE_CALENDAR_IDS": ",".join(uids)}), patch(
            "core.calendar_service._build_calendar_service", return_value=service
        ):
            events = _get_events_between(self.now, self.now + timedelta(hours=2))
        decisions = [replace(self.decision, event=e) for e in events]
        with patch("core.scheduler.build_departure_decisions", return_value=decisions):
            return build_daily_plans(load_settings(), self.now, events)

    def test_colliding_calendar_ids_generate_both_alert_types(self):
        from core.scheduler import get_alert_candidates
        plans = self._calendar_plans(["fake-a", "fake-b"], stagger=True)
        self.assertEqual(len(plans), 2)
        for plan in plans:
            candidates = get_alert_candidates(plans, self.settings, now=plan.departure_time)
            self.assertEqual({a.alert_type for a in candidates if a.plan == plan},
                             {"prep", "departure"})

    def test_colliding_calendar_ids_do_not_suppress_other_alerts(self):
        from core.scheduler import _serialize_plan, _deserialize_plans
        def alerts(p):
            return [ScheduledAlert("prep", self.now, p, stage_id="fake-stage"),
                    ScheduledAlert("departure", self.now, p)]
        a, b = self._calendar_plans(["fake-a", "fake-b"])
        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            mark_successful_deliveries(alerts(a)[:1], self.settings, now=self.now)
            mark_skipped_deliveries(alerts(a)[1:], self.settings, now=self.now)
            for plans in (self._calendar_plans(["fake-b", "fake-a"]),
                          _deserialize_plans([_serialize_plan(b), _serialize_plan(a)])):
                by_name = {p.summary: p for p in plans}
                pending, skipped = filter_pending_decisions(
                    alerts(by_name["a"]) + alerts(by_name["b"]), self.settings, now=self.now)
                self.assertEqual(pending, alerts(by_name["b"]))
                self.assertEqual(skipped, alerts(by_name["a"]))
            single, = self._calendar_plans(["fake-a"])
            self.assertEqual(get_record_statuses(alerts(single), self.now), ["sent", "skipped"])
            self.assertNotIn("fake-a", self.sent_alerts_path.read_text())

    def test_new_uidless_records_stay_with_original_when_only_uid_event_returns(self):
        a, _ = self._calendar_plans(["fake-a", "fake-b"], missing_uid={"fake-a"})
        b, = self._calendar_plans(["fake-b"])
        departure = ScheduledAlert("departure", self.now, a)
        prep = ScheduledAlert("prep", self.now, a, stage_id="fake-stage")
        other = [replace(alert, plan=b) for alert in (departure, prep)]
        self.assertEqual(other[0].legacy_dedup_key, departure.dedup_key)
        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            mark_successful_deliveries([departure], self.settings, now=self.now)
            mark_skipped_deliveries([prep], self.settings, now=self.now)
            original = json.loads(self.sent_alerts_path.read_text())
            self.assertEqual(filter_pending_decisions(other, self.settings, now=self.now),
                             (other, []))
            self.assertEqual(json.loads(self.sent_alerts_path.read_text()), original)
            self.assertEqual(get_record_statuses([departure, prep], self.now), ["sent", "skipped"])
            self.assertIsNone(get_sent_departure_time(other[0], self.now))

    def test_existing_non_colliding_alert_key_remains_compatible(self):
        plan, = self._calendar_plans(["fake-a"])
        alert = ScheduledAlert("departure", self.now, plan)
        old_key = f"fake-id:{plan.event_start.isoformat()}:departure"
        self.sent_alerts_path.write_text(json.dumps({short_id(old_key): {
            "status": "sent", "sent_at": self.now.isoformat(),
            "event_start": plan.event_start.isoformat(),
        }}))
        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            a, b = self._calendar_plans(["fake-a", "fake-b"])
            self.assertEqual(get_record_statuses(
                [replace(alert, plan=a), replace(alert, plan=b)], self.now
            ), [None, None])
            self.assertEqual(filter_pending_decisions([alert], self.settings, now=self.now),
                             ([], [alert]))
            self.assertEqual(get_record_statuses(
                [replace(alert, plan=a), replace(alert, plan=b)], self.now
            ), ["sent", None])

    def _plan(self):
        return SchedulePlan(
            event_id="event-1", summary="스터디 모임", location="강남구 역삼동 OO카페",
            event_start=datetime(2026, 4, 16, 15, 0, tzinfo=KST), travel_minutes=35,
            is_estimated=False, departure_time=datetime(2026, 4, 16, 14, 15, tzinfo=KST),
            prep_alert_time=None, transport_mode="transit", provider="google",
            buffer_minutes=10,
        )

    def _records_after(self, alerts):
        with patch("core.dedup.SENT_ALERTS_PATH", self.sent_alerts_path):
            mark_successful_deliveries(alerts, self.settings, now=self.now)
        return json.loads(self.sent_alerts_path.read_text(encoding="utf-8"))

    def test_departure_sent_record_stores_departure_time_only(self):
        plan = self._plan()
        records = self._records_after([ScheduledAlert("departure", plan.departure_time, plan)])
        (record,) = records.values()
        self.assertEqual(record.pop("identity_version"), 1)
        self.assertEqual(set(record), {"status", "sent_at", "event_start", "departure_time"})
        self.assertEqual(record["departure_time"], plan.departure_time.isoformat())
        raw = self.sent_alerts_path.read_text(encoding="utf-8")
        for secret in ("event-1", plan.summary, plan.location):
            self.assertNotIn(secret, raw)

    def test_only_prep_records_gain_attachment_flag(self):
        plan = self._plan()
        prep = ScheduledAlert("prep", plan.departure_time, plan, stage_id="s", stage_label="s")
        update = ScheduledAlert("departure_update", plan.departure_time, plan)
        records = self._records_after([prep, update, self.decision])
        self.assertEqual(len(records), 3)
        for alert in (prep, update):
            self.assertEqual(records[short_id(alert.dedup_key)].pop("identity_version"), 1)
        prep_record = records.pop(short_id(prep.dedup_key))
        self.assertIs(prep_record.pop("outfit_attached"), False)
        for record in [prep_record, *records.values()]:
            self.assertEqual(set(record), {"status", "sent_at", "event_start"})


if __name__ == "__main__":
    unittest.main()
