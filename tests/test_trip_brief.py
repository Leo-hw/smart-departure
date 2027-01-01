from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import main as entrypoint
from core.calendar_service import CalendarEvent, TripEvent, _normalize_trip_candidate, get_trip_candidates
from core.daily_brief import KST, call_day_brief, due_trip_briefs, is_trip, trip_brief_key, trip_request
from core.notifier import NotificationDelivery, format_scheduled_alert_message
from core.scheduler import ScheduledAlert
from tests.test_calendar_service import _FakeService
from tests.test_daily_brief import COMMAND, make_plan

START = date(2026, 12, 5)
END = date(2026, 12, 7)
MORNING = datetime(2026, 12, 5, 8, tzinfo=KST)
EVENING = datetime(2026, 12, 4, 21, tzinfo=KST)
TRIP = TripEvent("가상 여행", "가상도시 OO", START, END, "fake-trip", True)


class TripBriefTests(unittest.TestCase):
    def setUp(self):
        self.settings = {
            "user": {"default_transport": "transit"},
            "daily_brief": {"home_city": "FixtureHome,XX", "home_aliases": ["서울"]},
            "prep_profiles": {"travel": {"keywords": ["여행", "공항", "TRIP"]}},
            "notification": {"enabled_channels": ["discord"]},
            "schedule": {"alert_window_minutes": 15},
        }

    def test_trip_detection_survives_calendar_id_collision_in_both_orders(self):
        raw = {"id": "same", "start": {"date": START.isoformat()}}
        service = _FakeService({
            "a": {"items": [dict(raw, iCalUID="fake-a", summary="가상 일정")]},
            "b": {"items": [dict(raw, iCalUID="fake-b", summary="가상 여행")]},
        })
        for order in ("a,b", "b,a"):
            with (
                self.subTest(order=order),
                patch.dict(os.environ, {"GOOGLE_CALENDAR_IDS": order}),
                patch("core.calendar_service._build_calendar_service", return_value=service),
            ):
                events = get_trip_candidates(START)
                self.assertCountEqual(
                    [(e.summary, is_trip(e, self.settings)) for e in events],
                    [("가상 일정", False), ("가상 여행", True)],
                )

    def test_all_day_with_travel_keyword_is_trip(self):
        self.assertTrue(is_trip(replace(TRIP, summary="가상 trip", location=""), self.settings))

    def test_all_day_outside_home_location_is_trip(self):
        self.assertTrue(is_trip(replace(TRIP, summary="가상 일정"), self.settings))

    def test_all_day_home_location_without_keyword_is_not_trip(self):
        self.assertFalse(is_trip(
            replace(TRIP, summary="가상 일정", location="서울 가상구"), self.settings
        ))
        del self.settings["daily_brief"]["home_aliases"]
        self.assertFalse(is_trip(
            replace(TRIP, summary="가상 일정", location="fixturehome OO"), self.settings
        ))

    def test_all_day_without_location_or_keyword_is_not_trip(self):
        self.assertFalse(is_trip(replace(TRIP, summary="가상 일정", location=""), self.settings))

    def test_single_day_timed_airport_event_is_not_trip(self):
        event = replace(TRIP, summary="가상 공항", end_date=START, all_day=False)
        self.assertFalse(is_trip(event, self.settings))

    def test_multi_day_timed_event_with_keyword_is_trip(self):
        self.assertTrue(is_trip(replace(TRIP, all_day=False, location=""), self.settings))

    def test_all_day_end_date_is_exclusive(self):
        raw = {"id": "fake-trip", "start": {"date": "2026-12-05"}}
        event = _normalize_trip_candidate({**raw, "end": {"date": "2026-12-08"}})
        self.assertEqual(event.end_date, END)
        self.assertEqual(_normalize_trip_candidate(raw).end_date, START)

    def test_timed_event_ending_next_midnight_is_single_day(self):
        for start, end in (
            ("2026-12-05T18:00:00+09:00", "2026-12-06T00:00:00+09:00"),
            ("2026-12-05T09:00:00Z", "2026-12-05T15:00:00Z"),
            ("2026-12-05T00:00:00+09:00", "2026-12-06T00:00:00+09:00"),
        ):
            with self.subTest(start=start, end=end):
                self.assertIsNone(_normalize_trip_candidate({
                    "id": "fake-midnight",
                    "location": "가상도시 OO",
                    "start": {"dateTime": start},
                    "end": {"dateTime": end},
                }))

    def test_timed_multi_day_ending_midnight_drops_last_day(self):
        event = _normalize_trip_candidate({
            "id": "fake-multi-day",
            "start": {"dateTime": "2026-12-05T10:00+09:00"},
            "end": {"dateTime": "2026-12-07T00:00+09:00"},
        })
        self.assertIsInstance(event, TripEvent)
        self.assertEqual(event.start_date, START)
        self.assertEqual(event.end_date, date(2026, 12, 6))
        self.assertFalse(event.all_day)

    def test_timed_event_ending_after_midnight_stays_multi_day(self):
        for end_time in ("00:01:00", "00:00:30", "00:00:00.000001"):
            with self.subTest(end_time=end_time):
                event = _normalize_trip_candidate({
                    "id": "fake-after-midnight",
                    "start": {"dateTime": "2026-12-05T10:00+09:00"},
                    "end": {"dateTime": f"2026-12-06T{end_time}+09:00"},
                })
                self.assertIsInstance(event, TripEvent)
                self.assertEqual(event.end_date, date(2026, 12, 6))

    def test_invalid_trip_dates_do_not_hide_valid_candidates(self):
        all_day_start = {"date": "2026-12-05"}
        all_day_end = {"date": "2026-12-08"}
        timed_start = {"dateTime": "2026-12-04T16:00:00Z"}
        timed_end = {"dateTime": "2026-12-06T15:00:00Z"}
        valid = [
            {"id": "fake-shared", "start": all_day_start, "end": all_day_end},
            {"id": "fake-other", "start": timed_start, "end": timed_end},
        ]
        for label, start, end in (
            ("all-day start", {"date": "bad-date"}, all_day_end),
            ("all-day end", all_day_start, {"date": "bad-date"}),
            ("empty all-day end", all_day_start, {"date": ""}),
            ("null all-day end", all_day_start, {"date": None}),
            ("equal all-day end", all_day_start, all_day_start),
            ("earlier all-day end", all_day_start, {"date": "2026-12-04"}),
            ("timed start", {"dateTime": "bad-time"}, timed_end),
            ("timed end", timed_start, {"dateTime": "bad-time"}),
            ("earlier timed end", timed_end, timed_start),
            ("KST conversion overflow", timed_start, {"dateTime": "9999-12-31T23:00:00Z"}),
        ):
            with self.subTest(case=label):
                invalid = {
                    "id": "fake-shared",
                    "summary": "Fake trip summary",
                    "location": "Fake trip location",
                    "start": start,
                    "end": end,
                }
                candidates = self._fetch_trip_candidates([invalid, *valid])
                self.assertEqual(
                    [(event.event_id, event.start_date, event.end_date) for event in candidates],
                    [("fake-shared", START, END), ("fake-other", START, date(2026, 12, 6))],
                )

    def test_all_invalid_trip_dates_return_no_candidates(self):
        self.assertEqual(self._fetch_trip_candidates([
            {"id": "fake-all-day", "start": {"date": "bad-date"}},
            {"id": "fake-timed", "start": {"dateTime": "bad-time"}},
        ]), [])

    def _fetch_trip_candidates(self, items):
        service = _FakeService({"fake-calendar": {"items": items}})
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch("core.calendar_service._build_calendar_service", return_value=service),
            patch.dict(os.environ, {"GOOGLE_CALENDAR_IDS": "fake-calendar"}),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            candidates = get_trip_candidates(START)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")
        return candidates

    def test_trip_request_packing_and_daily_shape(self):
        packing = {
            "version": 1, "kind": "trip", "start_date": "2026-12-05",
            "end_date": "2026-12-07", "location": "가상도시 OO",
            "home_city": "FixtureHome,XX", "mode": "packing",
        }
        self.assertEqual(trip_request(TRIP, self.settings, "packing"), packing)
        self.assertEqual(
            trip_request(TRIP, self.settings, "daily", START),
            {**packing, "mode": "daily", "date": "2026-12-05"},
        )

    def trip_keys(self, trip):
        return tuple(trip_brief_key(trip, mode, START) for mode in ("packing", "daily"))

    def test_trip_keys_distinguish_same_id_different_uid(self):
        for a, b in zip(self.trip_keys(replace(TRIP, uid_hash="uid:a")),
                        self.trip_keys(replace(TRIP, uid_hash="uid:b"))):
            self.assertNotEqual(a, b)

    def test_trip_keys_match_calendar_copies(self):
        trip = replace(TRIP, uid_hash="uid:a")
        self.assertEqual(self.trip_keys(trip), self.trip_keys(replace(trip, event_id="copy")))

    def check_starts(self, trip):
        timed = replace(trip, all_day=False, start_time=MORNING.replace(hour=0))
        variants = [trip, replace(trip, start_date=END), timed, replace(timed, start_time=MORNING)]
        for keys in zip(*(self.trip_keys(item) for item in variants)):
            self.assertEqual(len(set(keys)), len(variants))

    def test_trip_keys_distinguish_repeated_instances(self):
        self.check_starts(replace(TRIP, uid_hash="uid:a"))

    def test_trip_keys_without_uid_include_start(self):
        self.check_starts(TRIP)

    def test_trip_keys_follow_delivery_date(self):
        self.assertEqual(self.trip_keys(TRIP), self.trip_keys(TRIP))
        packing, daily = self.trip_keys(TRIP)
        self.assertEqual(packing, trip_brief_key(TRIP, "packing", END))
        self.assertNotEqual(daily, trip_brief_key(TRIP, "daily", END))

    def test_due_trip_briefs_packing_window_and_daily_range(self):
        token = '["fake-trip","date","2026-12-05"]'
        for now, mode, key in (
            (EVENING, "packing", f"brief:trip-pack:v2:{token}"),
            (EVENING + timedelta(minutes=45), None, None),
            (EVENING + timedelta(minutes=50), None, None),
            (MORNING.replace(minute=10), "daily", f"brief:trip-day:v2:{token}:2026-12-05"),
            (MORNING.replace(day=7, minute=10), "daily", f"brief:trip-day:v2:{token}:2026-12-07"),
            (MORNING.replace(day=8), None, None),
        ):
            with self.subTest(now=now):
                due = due_trip_briefs(now, [TRIP], self.settings)
                expected = []
                if mode:
                    anchor = now.replace(hour=0, minute=0) + timedelta(days=1)
                    expected.append((TRIP, mode, key, anchor))
                self.assertEqual(due, expected)

    def test_invalid_packing_time_preserves_custom_morning_window(self):
        custom_morning = MORNING.replace(hour=9, minute=5)
        brief = self.settings["daily_brief"]
        brief["morning_time"] = "9:05"
        invalid_settings = (
            {},
            *({"packing_time": value} for value in (
                None, 2100, "", "21-00", "21:00:00", "24:00", "21:60",
            )),
        )
        for overrides in invalid_settings:
            settings = {**self.settings, "daily_brief": {**brief, **overrides}}
            for now, expected in (
                (EVENING - timedelta(minutes=1), []),
                (EVENING, ["packing"]),
                (EVENING + timedelta(minutes=45), []),
                (MORNING, []),
                (custom_morning, ["daily"]),
                (custom_morning + timedelta(minutes=45), []),
            ):
                with self.subTest(overrides=overrides, now=now):
                    due = due_trip_briefs(now, [TRIP], settings)
                    self.assertEqual([mode for _, mode, _, _ in due], expected)

    def test_invalid_morning_time_preserves_custom_packing_window(self):
        self.settings["daily_brief"].update(morning_time="08:60", packing_time=" 22 : 5 ")
        custom_evening = EVENING.replace(hour=22, minute=5)
        for now, expected in (
            (MORNING, ["daily"]),
            (MORNING + timedelta(minutes=45), []),
            (EVENING, []),
            (custom_evening - timedelta(minutes=1), []),
            (custom_evening, ["packing"]),
            (custom_evening + timedelta(minutes=44), ["packing"]),
            (custom_evening + timedelta(minutes=45), []),
        ):
            with self.subTest(now=now):
                due = due_trip_briefs(now, [TRIP], self.settings)
                self.assertEqual([mode for _, mode, _, _ in due], expected)

    def run_main(self, now, *, trips=(TRIP,), prep=None, mode="ok", command=COMMAND,
                 request_error=None, runs=3, initial_records=None, trips_by_run=None,
                 counts=None):
        sent = []
        output = io.StringIO()

        def fake_send(channel, decision, message, settings):
            sent.append(message)
            return NotificationDelivery(channel, decision.event_id, True,
                                        dedup_key=decision.dedup_key)

        def invoke(request):
            return call_day_brief(request, timeout_seconds=0.05 if mode == "sleep" else 5)

        with ExitStack() as stack:
            tempdir = stack.enter_context(tempfile.TemporaryDirectory(dir=entrypoint.BASE_DIR))
            stack.enter_context(redirect_stdout(output))
            stack.enter_context(patch.dict(os.environ, {
                "OUTFIT_BRIEF_CMD": command, "OUTFIT_BRIEF_CWD": str(entrypoint.BASE_DIR),
                "FAKE_BRIEF_MODE": mode,
            }))
            path = Path(tempdir) / "sent.json"
            if initial_records is not None:
                path.write_text(json.dumps(initial_records))
            stack.enter_context(patch("core.dedup.SENT_ALERTS_PATH", path))
            dedup_clock = stack.enter_context(patch("core.dedup._current_time_kst"))
            stack.enter_context(patch("core.notifier._send_channel", side_effect=fake_send))
            entrypoint_patches = {
                "load_dotenv_file": {},
                "load_settings": {"return_value": self.settings},
                "validate_environment": {"return_value": {"GOOGLE_CALENDAR_IDS": "fake"}},
                "ensure_runtime_dir": {},
                "datetime": {"wraps": datetime},
                "get_day_events": {"return_value": []},
                "load_or_build_daily_schedule": {"return_value": [prep.plan] if prep else []},
                "get_alert_candidates": {"return_value": [prep] if prep else []},
                "get_trip_candidates": (
                    {"side_effect": trips} if isinstance(trips, Exception)
                    else {"return_value": trips}
                ),
                "call_day_brief": {"side_effect": invoke},
            }
            if request_error:
                entrypoint_patches["trip_request"] = {"side_effect": request_error}
            mocked = {
                name: stack.enter_context(patch.object(entrypoint, name, **options))
                for name, options in entrypoint_patches.items()
            }
            for start in (now,) if isinstance(now, datetime) else now:
                for run in range(runs):
                    if trips_by_run is not None:
                        mocked["get_trip_candidates"].return_value = trips_by_run[run]
                    instant = start + timedelta(minutes=run * 5)
                    mocked["datetime"].now.return_value = instant
                    dedup_clock.return_value = instant
                    self.assertEqual(entrypoint.main(), 0)
                    if counts is not None:
                        counts.append((len(sent), mocked["call_day_brief"].call_count))

        requests = [call.args[0] for call in mocked["call_day_brief"].call_args_list]
        return sent, requests, output.getvalue(), mocked["get_trip_candidates"].call_count

    def test_main_invalid_times_send_each_default_brief_once(self):
        self.settings["daily_brief"].update(morning_time="08:00:00", packing_time="21:60")
        morning = EVENING.replace(hour=8)
        sent, requests, _, _ = self.run_main([morning, EVENING])
        self.assertEqual([request["kind"] for request in requests], ["day", "trip"])
        self.assertEqual(requests[1], trip_request(TRIP, self.settings, "packing"))
        self.assertEqual(len(sent), 2)
        self.assertTrue(sent[0].startswith("🌤️ 오늘의 날씨와 옷차림"))
        self.assertTrue(sent[1].startswith("🧳 내일 여행 짐 챙기기\n\n"))

    def _pca_contexts(self, now, **kwargs):
        real = entrypoint.send_notifications
        with patch.object(entrypoint, "send_notifications", wraps=real) as send, patch.dict(
            os.environ, {"FAKE_BRIEF_WEATHER_AT": "2026-12-05T08:00:00+09:00"}
        ):
            self.run_main(now, runs=1, **kwargs)
        return [call.kwargs.get("pca_context") for call in send.call_args_list]

    def test_main_trip_brief_summary_reaches_pca_context(self):
        contexts = self._pca_contexts(EVENING)
        self.assertEqual(len(contexts), 1)
        (key, summary), = contexts[0].items()
        self.assertTrue(key.startswith("brief:") or key.startswith("trip"))
        self.assertEqual(summary["weather_at"], "2026-12-05T08:00:00+09:00")
        self.assertEqual(summary["outer"], "가디건")

    def test_main_morning_brief_summary_reaches_pca_context(self):
        contexts = self._pca_contexts(MORNING, trips=())
        self.assertEqual(len(contexts), 1)
        self.assertEqual(list(contexts[0]), ["brief:day:2026-12-05"])
        self.assertEqual(contexts[0]["brief:day:2026-12-05"]["feels_max"], 15)

    def test_main_colliding_trips_send_once_each(self):
        trips = [replace(TRIP, uid_hash="uid:b", location="Fixture B"),
                 replace(TRIP, uid_hash="uid:a", location="Fixture A")]
        for now, mode in ((EVENING, "packing"), (MORNING, "daily")):
            counts = []
            sent, requests, _, _ = self.run_main(now, trips=trips, counts=counts)
            self.assertEqual(counts, [(1, 1), (2, 2), (2, 2)])
            self.assertEqual(len(sent), 2)
            self.assertEqual(requests, [trip_request(t, self.settings, mode, now.date())
                                        for t in trips])

    def test_main_trip_copy_order_does_not_resend(self):
        trip = replace(TRIP, uid_hash="uid:a")
        copy = replace(trip, event_id="fake-copy")
        for now, mode in ((EVENING, "packing"), (MORNING, "daily")):
            sent, requests, _, _ = self.run_main(now, trips_by_run=[[trip], [copy], [trip]])
            self.assertEqual(len(sent), 1)
            self.assertEqual(requests, [trip_request(trip, self.settings, mode, now.date())])

    def test_main_legacy_collision_claim_is_order_independent(self):
        first = replace(TRIP, uid_hash="uid:a", location="Fixture A")
        second = replace(TRIP, uid_hash="uid:b", location="Fixture B")
        for now, mode, legacy in (
            (EVENING, "packing", "brief:trip-pack:fake-trip"),
            (MORNING, "daily", "brief:trip-day:fake-trip:2026-12-05"),
        ):
            records = {legacy: {"status": "sent", "event_start": now.isoformat()}}
            for trips in ([first, second], [second, first]):
                sent, requests, _, _ = self.run_main(now, trips=trips, initial_records=records)
                self.assertEqual(len(sent), 1)
                self.assertEqual(requests, [trip_request(second, self.settings, mode, now.date())])

    def test_main_packing_sent_once_across_runs(self):
        sent, requests, _, _ = self.run_main(EVENING)
        self.assertEqual(requests, [trip_request(TRIP, self.settings, "packing")])
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0].startswith("🧳 내일 여행 짐 챙기기\n\n"))

    def test_main_trip_daily_sent_once_and_suppresses_day_brief(self):
        sent, requests, _, _ = self.run_main([MORNING, MORNING + timedelta(days=1)])
        self.assertEqual(requests, [
            trip_request(TRIP, self.settings, "daily", day)
            for day in (START, START + timedelta(days=1))
        ])
        self.assertEqual(len(sent), 2)
        self.assertTrue(all(message.startswith("🧭 오늘의 여행 코디\n\n") for message in sent))

    def test_main_overlapping_trips_use_one_call_per_run_in_order(self):
        first = replace(
            TRIP, start_date=START - timedelta(days=1), event_id="fake-first", location="가상도시 A"
        )
        second = replace(TRIP, event_id="fake-a", location="가상도시 B")
        sent, requests, _, _ = self.run_main(MORNING, trips=(TRIP, second, first), runs=1)
        self.assertEqual(len(sent), 1)
        self.assertEqual(requests, [trip_request(first, self.settings, "daily", START)])
        _, requests, _, _ = self.run_main(MORNING, trips=(TRIP, second, first))
        self.assertEqual([request["location"] for request in requests],
                         [first.location, second.location, TRIP.location])

    def test_main_trip_failure_keeps_prep_alert(self):
        event = CalendarEvent("가상 일정", "가상 장소", EVENING + timedelta(hours=1), "fake-prep")
        plan = make_plan(event, 20)
        stage = plan.stages[0]
        prep = ScheduledAlert("prep", stage.alert_time, plan, stage_id=stage.stage_id,
                              stage_label=stage.label)
        cases = [
            ("trip_calendar_error", {"trips": RuntimeError("가상 캘린더 오류")}),
            ("trip_error", {"request_error": ValueError("가상 요청 오류")}),
            ("exit_nonzero", {"mode": "exit"}),
            ("not_ok", {"mode": "not_ok"}),
            ("invalid_json", {"mode": "broken"}),
            ("timeout", {"mode": "sleep"}),
        ]
        for reason, options in cases:
            with self.subTest(reason=reason):
                sent, requests, output, _ = self.run_main(EVENING, prep=prep, **options)
                self.assertEqual(sent, [format_scheduled_alert_message(prep)])
                self.assertIn(f"outfit=skipped reason={reason}", output)
                self.assertNotIn(TRIP.location, output)
                self.assertNotIn(TRIP.event_id, output)
                if "mode" in options:
                    self.assertEqual(len(requests), 3)

    def test_main_morning_calendar_failure_allows_day_brief(self):
        sent, requests, output, _ = self.run_main(MORNING, trips=RuntimeError("가상 오류"))
        self.assertEqual([request["kind"] for request in requests], ["day"])
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0].startswith("🌤️ 오늘의 날씨와 옷차림"))
        self.assertIn("outfit=skipped reason=trip_calendar_error", output)

    def test_main_daily_cli_failure_still_suppresses_day_brief(self):
        sent, requests, output, _ = self.run_main(MORNING, mode="exit")
        self.assertEqual(sent, [])
        self.assertEqual([request["kind"] for request in requests], ["trip"] * 3)
        self.assertIn("outfit=skipped reason=exit_nonzero", output)

    def test_main_outside_windows_skips_trip_query(self):
        sent, requests, _, queries = self.run_main(MORNING.replace(hour=12))
        self.assertEqual((sent, requests, queries), ([], [], 0))

    def test_main_disabled_command_skips_trip_query(self):
        sent, requests, _, queries = self.run_main(MORNING, command="")
        self.assertEqual((sent, requests, queries), ([], [], 0))
