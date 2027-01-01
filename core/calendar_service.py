"""Google Calendar integration."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from googleapiclient.errors import HttpError

from shared.config.runtime_config import load_settings

KST = ZoneInfo("Asia/Seoul")
SCOPES = ("https://www.googleapis.com/auth/calendar.readonly",)
ALLOWED_TRANSPORT_OVERRIDES = {"transit", "driving", "walking"}
DEFAULT_CALENDAR_TIMEOUT_SECONDS = 10
CALENDAR_API_RETRIES = 3
MAX_CALENDAR_PAGES = 20
GLOBAL_403_REASONS = {
    "accessNotConfigured",
    "authError",
    "billingNotEnabled",
    "dailyLimitExceeded",
    "dailyLimitExceededUnreg",
    "insufficientPermissions",
    "quotaExceeded",
    "rateLimitExceeded",
    "RESOURCE_EXHAUSTED",
    "SERVICE_DISABLED",
    "UNAUTHENTICATED",
    "userRateLimitExceeded",
}


@dataclass(frozen=True)
class CalendarEvent:
    """Normalized calendar event for departure calculations."""

    summary: str
    location: str
    start_time: datetime
    event_id: str
    transport_override: str | None = None
    occasion_override: str | None = None
    end_time: datetime | None = None
    legacy_event_id: str | None = None

    @property
    def instance_key(self) -> tuple[str, datetime]:
        return self.event_id, self.start_time


@dataclass(frozen=True)
class TripEvent:
    """Calendar event dates in KST, with an inclusive last day."""

    summary: str
    location: str
    start_date: date
    end_date: date
    event_id: str
    all_day: bool
    uid_hash: str | None = None
    start_time: datetime | None = None

    @property
    def instance_key(self) -> tuple[str, date | datetime]:
        return self.uid_hash or self.event_id, self.start_time or self.start_date


def get_trip_candidates(day: date) -> list[TripEvent]:
    """Read all-day and multi-day events overlapping today or tomorrow."""
    window_start = datetime.combine(day, time.min, tzinfo=KST)
    window_end = window_start + timedelta(days=2)
    calendar_ids = _parse_calendar_ids(os.environ.get("GOOGLE_CALENDAR_IDS"))
    service = _build_calendar_service()

    seen_instances: set[tuple[str, date | datetime]] = set()
    events: list[TripEvent] = []
    accessible_calendars = 0

    for slot, calendar_id in enumerate(calendar_ids, start=1):
        try:
            items = _list_calendar_items(service, calendar_id, window_start, window_end)
        except HttpError as exc:
            status = int(exc.resp.status)
            if status not in {403, 404} or _is_global_403(exc):
                raise
            print(
                f"[smart-departure] calendar unavailable: slot={slot} status={status}",
                file=sys.stderr,
            )
            continue

        accessible_calendars += 1

        for item in items:
            event = _normalize_trip_candidate(item)
            if event is None:
                continue
            if event.instance_key in seen_instances:
                continue
            seen_instances.add(event.instance_key)
            events.append(event)

    if accessible_calendars == 0:
        raise RuntimeError("All configured calendars are unavailable")

    return events


def _normalize_trip_candidate(item: dict[str, Any]) -> TripEvent | None:
    event_id = str(item.get("id") or "").strip()
    if not event_id:
        return None

    start, end = item.get("start") or {}, item.get("end") or {}
    start_time = None
    all_day = "date" in start
    try:
        if all_day:
            start_date = date.fromisoformat(start["date"])
            end_date = start_date
            if "date" in end:
                exclusive_end = date.fromisoformat(end["date"])
                if exclusive_end <= start_date:
                    return None
                end_date = exclusive_end - timedelta(days=1)
        else:
            start_time = _parse_event_start_time(start)
            end_time = _parse_event_start_time(end)
            if start_time is None or end_time is None:
                return None
            start_date, end_date = start_time.date(), end_time.date()
            if end_time.time() == time.min:
                end_date -= timedelta(days=1)
            if end_date <= start_date:
                return None
    except (TypeError, ValueError, OverflowError):
        return None

    uid = str(item.get("iCalUID") or "").strip()
    return TripEvent(
        summary=str(item.get("summary") or "").strip(),
        location=str(item.get("location") or "").strip(),
        start_date=start_date,
        end_date=end_date,
        event_id=event_id,
        all_day=all_day,
        uid_hash="uid:" + hashlib.sha256(uid.encode()).hexdigest() if uid else None,
        start_time=start_time,
    )


def get_upcoming_events(lookahead_hours: int | None = None) -> list[CalendarEvent]:
    """Return upcoming events with locations inside the configured lookahead window."""
    settings = load_settings()
    effective_lookahead_hours = (
        int(lookahead_hours)
        if lookahead_hours is not None
        else int(settings.get("schedule", {}).get("lookahead_hours", 0))
    )
    now_kst = _current_time_kst()
    window_end = now_kst + timedelta(hours=effective_lookahead_hours)
    return _get_events_between(now_kst, window_end)


def get_day_events(day: date) -> list[CalendarEvent]:
    """Read timed events for a whole local day, including earlier/unlocated ones."""
    start = datetime.combine(day, time.min, tzinfo=KST)
    return _get_events_between(start, start + timedelta(days=1), include_unlocated=True)


def _get_events_between(
    window_start: datetime, window_end: datetime, include_unlocated: bool = False
) -> list[CalendarEvent]:
    calendar_ids = _parse_calendar_ids(os.environ.get("GOOGLE_CALENDAR_IDS"))
    service = _build_calendar_service()

    seen_instances: set[tuple[str, datetime]] = set()
    events: list[CalendarEvent] = []
    accessible_calendars = 0

    for slot, calendar_id in enumerate(calendar_ids, start=1):
        try:
            items = _list_calendar_items(service, calendar_id, window_start, window_end)
        except HttpError as exc:
            status = int(exc.resp.status)
            if status not in {403, 404} or _is_global_403(exc):
                raise
            print(
                f"[smart-departure] calendar unavailable: slot={slot} status={status}",
                file=sys.stderr,
            )
            continue

        accessible_calendars += 1

        for item in items:
            event = _normalize_event(item, include_unlocated=include_unlocated)
            if event is None:
                continue
            if event.start_time < window_start or event.start_time >= window_end:
                continue
            if event.instance_key in seen_instances:
                continue
            seen_instances.add(event.instance_key)
            events.append(event)

    if accessible_calendars == 0:
        raise RuntimeError("All configured calendars are unavailable")

    events.sort(key=lambda event: event.start_time)
    return events


def _list_calendar_items(
    service, calendar_id: str, window_start: datetime, window_end: datetime
) -> list[dict[str, Any]]:
    """Read every page of one calendar's events; raise instead of truncating."""
    params: dict[str, Any] = {
        "calendarId": calendar_id,
        "timeMin": window_start.isoformat(),
        "timeMax": window_end.isoformat(),
        "singleEvents": True,
        "orderBy": "startTime",
        "timeZone": "Asia/Seoul",
    }
    items: list[dict[str, Any]] = []
    seen_tokens: set[str] = set()
    for _ in range(MAX_CALENDAR_PAGES):
        response = service.events().list(**params).execute(num_retries=CALENDAR_API_RETRIES)
        items.extend(response.get("items", []))
        token = response.get("nextPageToken")
        if not token:
            return items
        if token in seen_tokens:
            raise RuntimeError("Calendar pagination repeated a page token")
        seen_tokens.add(token)
        params = {**params, "pageToken": token}
    raise RuntimeError(f"Calendar pagination exceeded {MAX_CALENDAR_PAGES} pages")


def _is_global_403(exc: HttpError) -> bool:
    if int(exc.resp.status) != 403:
        return False
    try:
        payload = json.loads(exc.content)
        error = payload.get("error", {})
        reasons = {item.get("reason") for item in error.get("errors", []) if isinstance(item, dict)}
        if isinstance(error.get("status"), str):
            reasons.add(error["status"])
    except (TypeError, ValueError, AttributeError):
        return False
    return bool(reasons & GLOBAL_403_REASONS)


def list_upcoming_events() -> list[CalendarEvent]:
    """Backward-compatible alias for older call sites."""
    return get_upcoming_events()


def _build_calendar_service():
    try:
        import httplib2
        from google_auth_httplib2 import AuthorizedHttp
        from google.oauth2 import service_account
        from googleapiclient.discovery import build
    except ModuleNotFoundError as exc:  # pragma: no cover - import guard
        raise RuntimeError("Google Calendar dependencies are not installed") from exc

    service_account_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    if not service_account_json:
        raise RuntimeError("Missing required environment variable: GOOGLE_SERVICE_ACCOUNT_JSON")

    credentials_info = json.loads(service_account_json)
    credentials = service_account.Credentials.from_service_account_info(credentials_info, scopes=SCOPES)
    timeout_seconds = _calendar_timeout_seconds()
    authorized_http = AuthorizedHttp(
        credentials,
        http=httplib2.Http(timeout=timeout_seconds),
    )
    return build("calendar", "v3", http=authorized_http, cache_discovery=False)


def _calendar_timeout_seconds() -> int:
    raw_value = os.environ.get("GOOGLE_CALENDAR_TIMEOUT_SECONDS")
    if not raw_value:
        return DEFAULT_CALENDAR_TIMEOUT_SECONDS
    try:
        timeout_seconds = int(raw_value)
    except ValueError as exc:
        raise RuntimeError("GOOGLE_CALENDAR_TIMEOUT_SECONDS must be an integer") from exc
    if timeout_seconds <= 0:
        raise RuntimeError("GOOGLE_CALENDAR_TIMEOUT_SECONDS must be greater than zero")
    return timeout_seconds


def _parse_calendar_ids(raw_value: str | None) -> list[str]:
    if not raw_value:
        raise RuntimeError("Missing required environment variable: GOOGLE_CALENDAR_IDS")

    calendar_ids = [item.strip() for item in raw_value.split(",") if item.strip()]
    if not calendar_ids:
        raise RuntimeError("GOOGLE_CALENDAR_IDS must contain at least one calendar ID")
    return calendar_ids


def _current_time_kst() -> datetime:
    return datetime.now(tz=KST)


def _normalize_event(item: dict[str, Any], include_unlocated: bool = False) -> CalendarEvent | None:
    location = str(item.get("location", "")).strip()
    if not location and not include_unlocated:
        return None

    start = item.get("start") or {}
    end = item.get("end") or {}
    raw_start = start.get("dateTime")
    if not isinstance(raw_start, str) or not raw_start:
        return None
    if "dateTime" in end:
        raw_end = end["dateTime"]
        if not isinstance(raw_end, str) or not raw_end:
            return None

    try:
        start_time = _parse_event_start_time(start)
        if start_time is None:
            return None
        end_time = _parse_event_end_time(end, start_time)
    except (TypeError, ValueError, OverflowError):
        return None

    summary = str(item.get("summary", "")).strip()
    event_id = str(item.get("id", "")).strip()
    if not event_id:
        return None

    uid = str(item.get("iCalUID") or "").strip()
    legacy_event_id = None
    if uid:
        legacy_event_id = event_id
        event_id = "uid:" + hashlib.sha256(uid.encode()).hexdigest()

    transport_override = _parse_transport_override(item.get("description"))
    occasion_override = _parse_occasion_override(item.get("description"))
    return CalendarEvent(
        summary=summary,
        location=location,
        start_time=start_time,
        event_id=event_id,
        legacy_event_id=legacy_event_id,
        transport_override=transport_override,
        occasion_override=occasion_override,
        end_time=end_time,
    )


def _parse_event_end_time(end: dict[str, Any], start_time: datetime) -> datetime:
    parsed = _parse_event_start_time(end)
    return parsed if parsed is not None and parsed > start_time else start_time + timedelta(hours=1)


def _parse_event_start_time(start: dict[str, Any]) -> datetime | None:
    raw_start_time = start.get("dateTime")
    if not raw_start_time:
        return None

    parsed = datetime.fromisoformat(str(raw_start_time).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=KST)
    return parsed.astimezone(KST)


def _parse_transport_override(description: Any) -> str | None:
    if not description:
        return None

    match = re.search(r"(?im)^\s*transport\s*:\s*([a-z]+)\s*$", str(description))
    if not match:
        return None

    transport = match.group(1).strip().lower()
    if transport not in ALLOWED_TRANSPORT_OVERRIDES:
        return None
    return transport


def _parse_occasion_override(description: Any) -> str | None:
    if not description:
        return None
    match = re.search(r"(?im)^\s*occasion\s*:\s*([a-z_]+)\s*$", str(description))
    return match.group(1).lower() if match else None
