from __future__ import annotations

import hashlib
import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from googleapiclient.errors import HttpError
from httplib2 import Response

from core import calendar_service


class _FakeRequest:
    def __init__(self, payload: dict):
        self._payload = payload
        self.num_retries = None

    def execute(self, num_retries=0):
        self.num_retries = num_retries
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _FakeEventsResource:
    def __init__(self, responses: dict[str, dict]):
        self.responses = responses
        self.calls: list[dict] = []
        self.requests: list[_FakeRequest] = []

    def list(self, **kwargs):
        self.calls.append(kwargs)
        request = _FakeRequest(self.responses.get(kwargs["calendarId"], {"items": []}))
        self.requests.append(request)
        return request


class _FakeService:
    def __init__(self, responses: dict[str, dict]):
        self._events = _FakeEventsResource(responses)

    def events(self):
        return self._events


class _PagedEventsResource:
    """Responses keyed by (calendarId, pageToken or None)."""

    def __init__(self, responses: dict):
        self.responses = responses
        self.calls: list[dict] = []
        self.requests: list[_FakeRequest] = []

    def list(self, **kwargs):
        self.calls.append(kwargs)
        key = (kwargs["calendarId"], kwargs.get("pageToken"))
        request = _FakeRequest(self.responses.get(key, {"items": []}))
        self.requests.append(request)
        return request


class _PagedFakeService:
    def __init__(self, responses: dict):
        self._events = _PagedEventsResource(responses)

    def events(self):
        return self._events


class CalendarServiceTests(unittest.TestCase):
    def setUp(self):
        self.settings = {
            "user": {"home_address": "서울시 OO구 OO동 OO"},
            "schedule": {"lookahead_hours": 3},
        }

    def test_get_upcoming_events_filters_and_normalizes_events(self):
        original_env = {
            "GOOGLE_SERVICE_ACCOUNT_JSON": calendar_service.os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON"),
            "GOOGLE_CALENDAR_IDS": calendar_service.os.environ.get("GOOGLE_CALENDAR_IDS"),
        }
        self.addCleanup(self._restore_env, original_env)
        calendar_service.os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"] = '{"type": "service_account"}'
        calendar_service.os.environ["GOOGLE_CALENDAR_IDS"] = "calendar-a, calendar-b"

        original_now = calendar_service._current_time_kst
        calendar_service._current_time_kst = lambda: datetime(2026, 4, 15, 9, 0, tzinfo=ZoneInfo("Asia/Seoul"))
        self.addCleanup(self._restore_now, original_now)

        fake_service = _FakeService(
            {
                "calendar-a": {
                    "items": [
                        {
                            "id": "event-1",
                            "summary": "Morning standup",
                            "location": "Gangnam",
                            "start": {"dateTime": "2026-04-15T00:30:00Z"},
                            "description": "transport: driving\noccasion: formal\nbring laptop",
                        },
                        {
                            "id": "event-empty-location",
                            "summary": "Hidden event",
                            "location": "  ",
                            "start": {"dateTime": "2026-04-15T01:00:00Z"},
                        },
                        {
                            "id": "event-outside-window",
                            "summary": "Too late",
                            "location": "Yeoksam",
                            "start": {"dateTime": "2026-04-15T03:30:00Z"},
                        },
                        {
                            "id": "event-all-day",
                            "summary": "All day event",
                            "location": "Seoul",
                            "start": {"date": "2026-04-15"},
                        },
                    ]
                },
                "calendar-b": {
                    "items": [
                        {
                            "id": "event-1",
                            "summary": "Morning standup duplicate",
                            "location": "Gangnam",
                            "start": {"dateTime": "2026-04-15T00:30:00Z"},
                            "description": "transport: transit",
                        },
                        {
                            "id": "event-2",
                            "summary": "Lunch",
                            "location": "City Hall",
                            "start": {"dateTime": "2026-04-15T01:15:00Z"},
                            "description": "transport: bicycle",
                        },
                    ]
                },
            }
        )
        original_builder = calendar_service._build_calendar_service
        calendar_service._build_calendar_service = lambda: fake_service
        self.addCleanup(self._restore_builder, original_builder)
        original_load_settings = calendar_service.load_settings
        calendar_service.load_settings = lambda: self.settings
        self.addCleanup(self._restore_load_settings, original_load_settings)

        events = calendar_service.get_upcoming_events()

        self.assertEqual([event.event_id for event in events], ["event-1", "event-2"])
        self.assertEqual(events[0].summary, "Morning standup")
        self.assertEqual(events[0].location, "Gangnam")
        self.assertEqual(events[0].start_time, datetime(2026, 4, 15, 9, 30, tzinfo=ZoneInfo("Asia/Seoul")))
        self.assertEqual(events[0].transport_override, "driving")
        self.assertEqual(events[0].occasion_override, "formal")
        self.assertEqual(events[1].start_time, datetime(2026, 4, 15, 10, 15, tzinfo=ZoneInfo("Asia/Seoul")))
        self.assertIsNone(events[1].transport_override)
        self.assertEqual(events[0].start_time.tzinfo.key, "Asia/Seoul")

        calls = fake_service.events().calls
        self.assertEqual([call["calendarId"] for call in calls], ["calendar-a", "calendar-b"])
        self.assertTrue(all(call["singleEvents"] is True for call in calls))
        self.assertTrue(all(call["orderBy"] == "startTime" for call in calls))
        self.assertTrue(all(call["timeZone"] == "Asia/Seoul" for call in calls))
        self.assertTrue(
            all(
                request.num_retries == calendar_service.CALENDAR_API_RETRIES
                for request in fake_service.events().requests
            )
        )

    def test_get_day_events_includes_earlier_and_unlocated_timed_events(self):
        service = _FakeService({"calendar-a": {"items": [
            {"id": "past", "summary": "Fixture A", "location": "Fixture place",
             "start": {"dateTime": "2026-04-15T00:30:00Z"},
             "end": {"dateTime": "2026-04-15T02:00:00Z"}},
            {"id": "unlocated", "summary": "Fixture B",
             "start": {"dateTime": "2026-04-15T03:00:00Z"}},
            {"id": "tomorrow", "summary": "Fixture C",
             "start": {"dateTime": "2026-04-15T15:00:00Z"}},
            {"id": "all-day", "summary": "Fixture D", "start": {"date": "2026-04-15"}},
        ]}})
        with self._calendar_context("calendar-a", service):
            events = calendar_service.get_day_events(datetime(2026, 4, 15).date())
        self.assertEqual([event.event_id for event in events], ["past", "unlocated"])
        self.assertEqual(events[0].end_time, datetime(2026, 4, 15, 11, tzinfo=ZoneInfo("Asia/Seoul")))
        self.assertEqual(events[1].end_time, events[1].start_time.replace(hour=13))
        self.assertEqual(events[1].location, "")
        self.assertEqual(service.events().calls[0]["timeMin"], "2026-04-15T00:00:00+09:00")
        self.assertEqual(service.events().calls[0]["timeMax"], "2026-04-16T00:00:00+09:00")

    def test_invalid_timed_event_dates_do_not_hide_valid_events(self):
        day = date(2026, 4, 15)
        calendar_id = "fake-calendar-id"
        valid = {
            "id": "fake-shared-id",
            "summary": "Fake valid summary",
            "location": "Fake valid location",
            "start": {"dateTime": "2026-04-15T01:00:00Z"},
            "end": {"dateTime": "2026-04-15T01:30:00Z"},
        }
        other = {
            **valid,
            "id": "fake-other-id",
            "start": {"dateTime": "2026-04-15T02:00:00Z"},
            "end": {"dateTime": "2026-04-15T02:30:00Z"},
        }
        cases = [
            (field, value)
            for field in ("start", "end")
            for value in ("fake-invalid-date", "", None, 20260415)
        ]
        cases.append(("end", "9999-12-31T23:00:00Z"))
        for field, value in cases:
            with self.subTest(field=field, value=value):
                invalid = {
                    **valid,
                    "summary": "Fake invalid summary",
                    "location": "Fake invalid location",
                    field: {"dateTime": value},
                }
                service = _FakeService({calendar_id: {"items": [invalid, valid, other]}})
                stdout, stderr = io.StringIO(), io.StringIO()
                with (
                    self._calendar_context(calendar_id, service),
                    redirect_stdout(stdout),
                    redirect_stderr(stderr),
                ):
                    upcoming = calendar_service.get_upcoming_events()
                    daily = calendar_service.get_day_events(day)

                for events in (upcoming, daily):
                    self.assertEqual(
                        [
                            (event.event_id, event.start_time.isoformat(), event.end_time.isoformat())
                            for event in events
                        ],
                        [
                            ("fake-shared-id", "2026-04-15T10:00:00+09:00", "2026-04-15T10:30:00+09:00"),
                            ("fake-other-id", "2026-04-15T11:00:00+09:00", "2026-04-15T11:30:00+09:00"),
                        ],
                    )
                self.assertEqual(stdout.getvalue(), "")
                self.assertEqual(stderr.getvalue(), "")

    def test_get_day_events_defaults_equal_and_earlier_end_times(self):
        start = {"dateTime": "2026-04-15T01:00:00Z"}
        service = _FakeService({"calendar-a": {"items": [
            {"id": "fake-equal", "start": start, "end": start},
            {"id": "fake-earlier", "start": start, "end": {"dateTime": "2026-04-15T00:30:00Z"}},
        ]}})
        with self._calendar_context("calendar-a", service):
            events = calendar_service.get_day_events(date(2026, 4, 15))

        self.assertEqual([event.event_id for event in events], ["fake-equal", "fake-earlier"])
        for event in events:
            self.assertEqual(event.end_time, event.start_time + timedelta(hours=1))

    def test_trip_same_raw_id_different_uid_across_calendars(self):
        raw = {"id": "same", "start": {"date": "2026-04-15"}}
        service = _FakeService({
            name: {"items": [dict(raw, iCalUID=name, summary=name)]}
            for name in ("a", "b")
        })
        for order in ("a,b", "b,a"):
            with self.subTest(order=order), self._calendar_context(order, service):
                events = calendar_service.get_trip_candidates(date(2026, 4, 15))
                self.assertEqual([e.summary for e in events], order.split(","))

    def test_trip_calendar_copies_deduplicate_across_pages(self):
        raw = {"iCalUID": "fake-copy", "start": {"date": "2026-04-15"}}
        service = _PagedFakeService({
            ("a", None): {"items": [dict(raw, id="first")], "nextPageToken": "next"},
            ("a", "next"): {"items": [dict(raw, id="second")]},
            ("b", None): {"items": [dict(raw, id="third")]},
        })
        with self._calendar_context("a,b", service):
            events = calendar_service.get_trip_candidates(date(2026, 4, 15))
        self.assertEqual([e.event_id for e in events], ["first"])
        self.assertEqual(len(service.events().calls), 3)

    def test_trip_same_uid_distinct_instances(self):
        raw = {"iCalUID": "fake-series", "id": "series"}
        items = [dict(raw, start={"date": day}) for day in ("2026-04-15", "2026-04-16")]
        items.extend(
            dict(raw, start={"dateTime": "2026-04-15T" + clock},
                 end={"dateTime": "2026-04-16T12:00:00+09:00"})
            for clock in ("00:00:00Z", "09:00:00+09:00", "10:00:00+09:00")
        )
        with self._calendar_context("a", _FakeService({"a": {"items": items}})):
            events = calendar_service.get_trip_candidates(date(2026, 4, 15))
        self.assertEqual([e.instance_key[1] for e in events], [
            date(2026, 4, 15), date(2026, 4, 16),
            datetime(2026, 4, 15, 9, tzinfo=calendar_service.KST),
            datetime(2026, 4, 15, 10, tzinfo=calendar_service.KST),
        ])

    def test_trip_missing_icaluid_falls_back_to_id_and_start(self):
        raw = {"id": "same", "start": {"date": "2026-04-15"}}
        items = [raw, dict(raw, iCalUID=""), dict(raw, iCalUID="  "),
                 dict(raw, start={"date": "2026-04-16"}), dict(raw, id="other")]
        with self._calendar_context("a", _FakeService({"a": {"items": items}})):
            events = calendar_service.get_trip_candidates(date(2026, 4, 15))
        self.assertEqual([e.instance_key for e in events], [
            ("same", date(2026, 4, 15)), ("same", date(2026, 4, 16)),
            ("other", date(2026, 4, 15)),
        ])

    def test_trip_identity_preserves_raw_id_and_hides_uid(self):
        event = calendar_service._normalize_trip_candidate({
            "id": "raw", "iCalUID": " fake-uid ", "start": {"date": "2026-04-15"},
        })
        self.assertEqual(event.event_id, "raw")
        self.assertEqual(event.instance_key, (
            "uid:" + hashlib.sha256(b"fake-uid").hexdigest(), date(2026, 4, 15),
        ))
        self.assertNotIn("fake-uid", repr(event))

    def test_get_trip_candidates_includes_all_day_and_ongoing_events(self):
        all_day = {
            "id": "all-day", "summary": "가상 여행",
            "start": {"date": "2026-04-15"}, "end": {"date": "2026-04-18"},
        }
        ongoing = {
            "id": "ongoing", "summary": "가상 출장", "location": "가상도시 OO",
            "start": {"dateTime": "2026-04-14T14:00:00Z"},
            "end": {"dateTime": "2026-04-15T15:00:00Z"},
        }
        timed = {
            "id": "timed", "summary": "가상 공항", "location": "가상 장소",
            "start": {"dateTime": "2026-04-15T01:00:00Z"},
            "end": {"dateTime": "2026-04-15T02:00:00Z"},
        }
        service = _FakeService({
            "calendar-a": {"items": [all_day, ongoing, timed]},
            "calendar-b": {"items": [all_day]},
        })
        day = date(2026, 4, 15)
        with self._calendar_context("calendar-a,calendar-b", service):
            candidates = calendar_service.get_trip_candidates(day)
            upcoming = calendar_service.get_upcoming_events()
            daily = calendar_service.get_day_events(day)

        self.assertEqual([event.event_id for event in candidates], ["all-day", "ongoing"])
        self.assertEqual(candidates[0].end_date, date(2026, 4, 17))
        self.assertEqual(candidates[1].start_date, date(2026, 4, 14))
        self.assertEqual(candidates[1].end_date, date(2026, 4, 15))
        self.assertEqual([event.event_id for event in upcoming], ["timed"])
        self.assertEqual([event.event_id for event in daily], ["timed"])
        for call in service.events().calls[:2]:
            self.assertEqual(call["timeMin"], "2026-04-15T00:00:00+09:00")
            self.assertEqual(call["timeMax"], "2026-04-17T00:00:00+09:00")

    def test_get_trip_candidates_excludes_event_ending_next_midnight(self):
        day = date(2026, 4, 15)
        service = _FakeService({"calendar-a": {"items": [
            {"id": "all-day", "start": {"date": "2026-04-15"},
             "end": {"date": "2026-04-18"}},
            {"id": "until-midnight", "location": "가상도시 OO",
             "start": {"dateTime": "2026-04-15T18:00:00+09:00"},
             "end": {"dateTime": "2026-04-16T00:00:00+09:00"}},
        ]}})

        with self._calendar_context("calendar-a", service):
            candidates = calendar_service.get_trip_candidates(day)

        self.assertEqual([event.event_id for event in candidates], ["all-day"])

    def test_calendar_request_retries_transient_failures_then_succeeds(self):
        class RetryRequest:
            def __init__(self):
                self.attempts = 0
                self.num_retries = None

            def execute(self, num_retries=0):
                self.num_retries = num_retries
                while True:
                    self.attempts += 1
                    if self.attempts <= 2 and self.attempts <= num_retries:
                        continue
                    if self.attempts <= 2:
                        raise TimeoutError("temporary timeout")
                    return {
                        "items": [
                            {
                                "id": "event-retried",
                                "summary": "Retried event",
                                "location": "Gangnam",
                                "start": {"dateTime": "2026-04-15T00:30:00Z"},
                            }
                        ]
                    }

        request = RetryRequest()

        class RetryEvents:
            def list(self, **kwargs):
                return request

        class RetryService:
            def events(self):
                return RetryEvents()

        with patch.dict(
            calendar_service.os.environ,
            {
                "GOOGLE_SERVICE_ACCOUNT_JSON": '{"type": "service_account"}',
                "GOOGLE_CALENDAR_IDS": "calendar-a",
            },
        ), patch.object(
            calendar_service,
            "_current_time_kst",
            return_value=datetime(2026, 4, 15, 9, 0, tzinfo=ZoneInfo("Asia/Seoul")),
        ), patch.object(
            calendar_service,
            "_build_calendar_service",
            return_value=RetryService(),
        ), patch.object(
            calendar_service,
            "load_settings",
            return_value=self.settings,
        ):
            events = calendar_service.get_upcoming_events()

        self.assertEqual([event.event_id for event in events], ["event-retried"])
        self.assertEqual(request.num_retries, 3)
        self.assertEqual(request.attempts, 3)

    def test_transport_override_helper_accepts_only_allowed_values(self):
        self.assertEqual(calendar_service._parse_transport_override("transport: transit"), "transit")
        self.assertEqual(calendar_service._parse_transport_override("transport: driving"), "driving")
        self.assertEqual(calendar_service._parse_transport_override("transport: walking"), "walking")
        self.assertIsNone(calendar_service._parse_transport_override("transport: bicycle"))
        self.assertIsNone(calendar_service._parse_transport_override("other: transit"))

    def test_unavailable_calendar_does_not_block_healthy_calendar(self):
        secret_id = "private-calendar-id@example.com"
        secret_response = "private-address-and-credential"
        failure = self._http_error(404, "notFound", secret_response)
        service = _FakeService({
            secret_id: failure,
            "healthy-calendar": {"items": [{
                "id": "event-1", "summary": "meeting", "location": "Seoul",
                "start": {"dateTime": "2026-04-15T00:30:00Z"},
            }]},
        })
        stderr = io.StringIO()
        with self._calendar_context(f"{secret_id},healthy-calendar", service), redirect_stderr(stderr):
            events = calendar_service.get_upcoming_events()

        self.assertEqual([event.event_id for event in events], ["event-1"])
        self.assertIn("slot=1 status=404", stderr.getvalue())
        self.assertNotIn(secret_id, stderr.getvalue())
        self.assertNotIn(secret_response, stderr.getvalue())
        self.assertNotIn("meeting", stderr.getvalue())
        self.assertEqual(len(service.events().calls), 2)

    def test_403_permission_denied_skips_only_one_calendar(self):
        service = _FakeService({
            "blocked": self._http_error(403, "forbidden"),
            "empty-but-accessible": {"items": []},
        })
        with self._calendar_context("blocked,empty-but-accessible", service), redirect_stderr(io.StringIO()):
            self.assertEqual(calendar_service.get_upcoming_events(), [])

    def test_all_calendars_unavailable_is_failure(self):
        service = _FakeService({
            "first": self._http_error(404, "notFound"),
            "second": self._http_error(403, "forbidden"),
        })
        with self._calendar_context("first,second", service), redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "All configured calendars are unavailable"):
                calendar_service.get_upcoming_events()

    def test_global_http_and_network_failures_are_not_swallowed(self):
        for failure in (
            self._http_error(401, "authError"),
            self._http_error(403, "quotaExceeded"),
            self._http_error(403, "insufficientPermissions"),
            self._http_error(429, "rateLimitExceeded"),
            self._http_error(500, "backendError"),
            OSError("network unavailable"),
        ):
            with self.subTest(failure=type(failure).__name__, status=getattr(getattr(failure, "resp", None), "status", None)):
                service = _FakeService({"failed": failure, "next": {"items": []}})
                with self._calendar_context("failed,next", service):
                    with self.assertRaises(type(failure)):
                        calendar_service.get_upcoming_events()
                self.assertEqual(len(service.events().calls), 1)

    def _paged_target(self, event_id="fake-target", hour=1):
        return {
            "id": event_id, "summary": "가상 일정", "location": "가상 장소",
            "start": {"dateTime": f"2026-04-15T0{hour}:00:00Z"},
            "end": {"dateTime": f"2026-04-15T0{hour}:30:00Z"},
        }

    def _two_pages(self, second_item):
        return _PagedFakeService({
            ("calendar-a", None): {
                "items": [{"id": "fake-noise", "summary": "가상 메모",
                           "start": {"dateTime": "2026-04-15T00:30:00Z"}}],
                "nextPageToken": "t1",
            },
            ("calendar-a", "t1"): {"items": [second_item]},
        })

    def _assert_paged_calls(self, service, time_max):
        calls = service.events().calls
        self.assertEqual(len(calls), 2)
        self.assertNotIn("pageToken", calls[0])
        self.assertEqual(calls[1]["pageToken"], "t1")
        base = dict(calls[0])
        for call in calls:
            self.assertEqual({k: v for k, v in call.items() if k != "pageToken"}, base)
        self.assertEqual(base["timeMax"], time_max)
        for key in ("calendarId", "timeMin", "singleEvents", "orderBy", "timeZone"):
            self.assertIn(key, base)
        self.assertTrue(all(
            r.num_retries == calendar_service.CALENDAR_API_RETRIES for r in service.events().requests
        ))

    def test_get_upcoming_events_reads_events_only_on_second_page(self):
        service = self._two_pages(self._paged_target())
        with self._calendar_context("calendar-a", service):
            events = calendar_service.get_upcoming_events()
        self.assertEqual([e.event_id for e in events], ["fake-target"])
        self._assert_paged_calls(service, "2026-04-15T12:00:00+09:00")

    def test_get_day_events_reads_events_only_on_second_page(self):
        service = self._two_pages(self._paged_target())
        with self._calendar_context("calendar-a", service):
            events = calendar_service.get_day_events(date(2026, 4, 15))
        self.assertEqual([e.event_id for e in events], ["fake-noise", "fake-target"])
        self._assert_paged_calls(service, "2026-04-16T00:00:00+09:00")

    def test_get_trip_candidates_reads_events_only_on_second_page(self):
        trip = {"id": "fake-trip", "summary": "가상 여행",
                "start": {"date": "2026-04-15"}, "end": {"date": "2026-04-17"}}
        service = self._two_pages(trip)
        with self._calendar_context("calendar-a", service):
            candidates = calendar_service.get_trip_candidates(date(2026, 4, 15))
        self.assertEqual([e.event_id for e in candidates], ["fake-trip"])
        self._assert_paged_calls(service, "2026-04-17T00:00:00+09:00")

    def test_same_id_different_uid_and_start_across_calendars(self):
        service = _FakeService({
            "a": {"items": [dict(self._paged_target(hour=2), iCalUID="fake-a")]},
            "b": {"items": [dict(self._paged_target(), iCalUID="fake-b")]},
        })
        with self._calendar_context("a,b", service):
            events = calendar_service.get_upcoming_events()
        self.assertEqual([e.start_time.hour for e in events], [10, 11])

    def test_calendar_copy_and_distinct_instance_identity(self):
        first = dict(self._paged_target(), iCalUID="fake-a")
        for uid, raw, hour, count in [
            ("fake-b", first["id"], 1, 2), ("fake-a", "copy", 1, 1),
            ("fake-a", first["id"], 2, 2),
        ]:
            with self.subTest(uid=uid, raw=raw, hour=hour):
                other = dict(self._paged_target(raw, hour), iCalUID=uid, summary="copy")
                if hour == 1:
                    other["start"] = {"dateTime": "2026-04-15T10:00:00+09:00"}
                service = _PagedFakeService({
                    ("a", None): {"items": [first], "nextPageToken": "next"},
                    ("a", "next"): {"items": [other]},
                    ("b", None): {"items": [other]},
                })
                with self._calendar_context("a,b", service):
                    events = calendar_service.get_upcoming_events()
                self.assertEqual(len(events), count)
                self.assertEqual(events[0].summary, first["summary"])
                if count == 1:
                    with self._calendar_context("b", service):
                        copy = calendar_service.get_upcoming_events()[0]
                    self.assertEqual(copy.event_id, events[0].event_id)
                    self.assertNotIn(uid, copy.event_id)

    def test_missing_icaluid_falls_back_to_id_and_start(self):
        service = _FakeService({"a": {"items": [
            self._paged_target(), dict(self._paged_target(), iCalUID=" "),
            self._paged_target(hour=2),
        ]}})
        with self._calendar_context("a", service):
            events = calendar_service.get_upcoming_events()
        self.assertEqual([e.start_time.hour for e in events], [10, 11])

    def test_paginated_duplicate_event_ids_are_returned_once(self):
        dup = self._paged_target("fake-dup")
        service = _PagedFakeService({
            ("calendar-a", None): {"items": [dup], "nextPageToken": "t1"},
            ("calendar-a", "t1"): {"items": [dup]},
            ("calendar-b", None): {"items": [dup], "nextPageToken": "t2"},
            ("calendar-b", "t2"): {"items": [dup, self._paged_target("fake-other", 2)]},
        })
        with self._calendar_context("calendar-a,calendar-b", service):
            events = calendar_service.get_upcoming_events()
        self.assertEqual([e.event_id for e in events], ["fake-dup", "fake-other"])

    def test_second_page_unavailable_skips_only_that_calendar(self):
        secret_id = "fake-private-calendar-id@example.com"
        secret_body = "fake-private-response-body"
        for status, reason in ((404, "notFound"), (403, "forbidden")):
            with self.subTest(status=status):
                service = _PagedFakeService({
                    (secret_id, None): {"items": [self._paged_target("fake-partial")],
                                        "nextPageToken": "t1"},
                    (secret_id, "t1"): self._http_error(status, reason, secret_body),
                    ("healthy", None): {"items": [self._paged_target("fake-ok", 2)]},
                })
                stderr = io.StringIO()
                with self._calendar_context(f"{secret_id},healthy", service), redirect_stderr(stderr):
                    events = calendar_service.get_upcoming_events()
                self.assertEqual([e.event_id for e in events], ["fake-ok"])
                self.assertEqual(stderr.getvalue().count("slot=1"), 1)
                self.assertIn(f"slot=1 status={status}", stderr.getvalue())
                self.assertNotIn(secret_id, stderr.getvalue())
                self.assertNotIn(secret_body, stderr.getvalue())

        service = _PagedFakeService({
            ("only", None): {"items": [], "nextPageToken": "t1"},
            ("only", "t1"): self._http_error(404, "notFound"),
        })
        with self._calendar_context("only", service), redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "All configured calendars are unavailable"):
                calendar_service.get_upcoming_events()

    def test_second_page_global_error_is_not_swallowed(self):
        for failure in (self._http_error(403, "quotaExceeded"), self._http_error(500, "backendError")):
            with self.subTest(status=failure.resp.status):
                service = _PagedFakeService({
                    ("first", None): {"items": [], "nextPageToken": "t1"},
                    ("first", "t1"): failure,
                    ("next", None): {"items": []},
                })
                with self._calendar_context("first,next", service):
                    with self.assertRaises(HttpError):
                        calendar_service.get_upcoming_events()
                self.assertEqual([c["calendarId"] for c in service.events().calls], ["first", "first"])

    def test_repeated_page_token_raises_instead_of_looping(self):
        service = _PagedFakeService({
            ("calendar-a", None): {"items": [], "nextPageToken": "t1"},
            ("calendar-a", "t1"): {"items": [], "nextPageToken": "t1"},
        })
        with self._calendar_context("calendar-a", service):
            with self.assertRaisesRegex(RuntimeError, "repeated"):
                calendar_service.get_upcoming_events()
        self.assertEqual(len(service.events().calls), 2)

    def test_page_limit_raises_instead_of_truncating(self):
        responses = {("calendar-a", None if i == 0 else f"t{i}"): {"items": [], "nextPageToken": f"t{i + 1}"}
                     for i in range(calendar_service.MAX_CALENDAR_PAGES + 1)}
        service = _PagedFakeService(responses)
        with self._calendar_context("calendar-a", service):
            with self.assertRaisesRegex(RuntimeError, "exceeded"):
                calendar_service.get_upcoming_events()
        self.assertEqual(len(service.events().calls), calendar_service.MAX_CALENDAR_PAGES)

    def _calendar_context(self, calendar_ids, service):
        from contextlib import ExitStack
        stack = ExitStack()
        stack.enter_context(patch.dict(calendar_service.os.environ, {"GOOGLE_CALENDAR_IDS": calendar_ids}))
        stack.enter_context(patch.object(calendar_service, "load_settings", return_value=self.settings))
        stack.enter_context(patch.object(calendar_service, "_build_calendar_service", return_value=service))
        stack.enter_context(patch.object(
            calendar_service, "_current_time_kst",
            return_value=datetime(2026, 4, 15, 9, 0, tzinfo=ZoneInfo("Asia/Seoul")),
        ))
        return stack

    def _http_error(self, status, reason, message="failure"):
        content = json.dumps({"error": {"errors": [{"reason": reason}], "message": message}}).encode()
        return HttpError(Response({"status": status}), content)

    def _restore_env(self, original_env):
        for key, value in original_env.items():
            if value is None:
                calendar_service.os.environ.pop(key, None)
            else:
                calendar_service.os.environ[key] = value

    def _restore_now(self, original_now):
        calendar_service._current_time_kst = original_now

    def _restore_builder(self, original_builder):
        calendar_service._build_calendar_service = original_builder

    def _restore_load_settings(self, original_load_settings):
        calendar_service.load_settings = original_load_settings


if __name__ == "__main__":
    unittest.main()
