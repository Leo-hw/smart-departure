"""Day-brief request planning and isolated outfit CLI invocation."""

from __future__ import annotations

import json
import math
import os
import re
import shlex
import subprocess
import time as clock
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from core.calendar_service import CalendarEvent, TripEvent
from core.scheduler import SchedulePlan, ScheduledAlert

KST = ZoneInfo("Asia/Seoul")
DEFAULT_TIMEOUT_SECONDS = 90


SAFE_REASONS = frozenset({
    "disabled", "invalid_command", "exit_nonzero", "invalid_response", "not_ok",
    "invalid_text", "timeout", "invalid_json", "command_error", "calendar_error",
})


def morning_failure_text(reason: object) -> str:
    """Fixed-format failure notice; only allow-listed reason labels are included."""
    label = reason if isinstance(reason, str) and reason in SAFE_REASONS else "unknown"
    return f"smart-departure 아침 브리프 실패: {label}"


def outfit_enabled() -> bool:
    return bool(os.environ.get("OUTFIT_BRIEF_CMD", "").strip())


def commute_window(day: date, settings: dict[str, Any]) -> tuple[datetime, datetime] | None:
    commute = settings.get("commute")
    if not isinstance(commute, dict):
        return None
    enabled = commute.get("enabled")
    if enabled is not True and not (
        isinstance(enabled, str) and enabled in {"true", "yes", "on", "1"}
    ):
        return None
    if not os.environ.get("WORK_ADDRESS", "").strip():
        return None

    weekday_names = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
    raw_weekdays = commute.get("weekdays")
    if not isinstance(raw_weekdays, list):
        return None
    weekdays = {str(value).strip().lower() for value in raw_weekdays}
    if not weekdays.issubset(weekday_names) or weekday_names[day.weekday()] not in weekdays:
        return None

    leave, return_time = commute.get("leave"), commute.get("return")
    if not all(
        isinstance(value, str) and re.fullmatch(r"[0-9]{2}:[0-9]{2}", value)
        for value in (leave, return_time)
    ):
        return None
    try:
        start = datetime.combine(day, time.fromisoformat(leave), tzinfo=KST)
        end = datetime.combine(day, time.fromisoformat(return_time), tzinfo=KST)
    except ValueError:
        return None
    return (start, end) if start < end else None


def day_request(
    day: date,
    events: Iterable[CalendarEvent],
    plans: Iterable[SchedulePlan],
    settings: dict[str, Any],
    *,
    include_commute: bool = False,
) -> dict[str, Any]:
    ordered = sorted(events, key=lambda event: event.start_time)
    by_instance = {plan.instance_key: plan for plan in plans}
    day_start = datetime.combine(day, time.min, tzinfo=KST)
    if ordered:
        first = ordered[0]
        last = max(ordered, key=lambda event: event.end_time or event.start_time + timedelta(hours=1))
        first_plan = by_instance.get(first.instance_key)
        last_plan = by_instance.get(last.instance_key)
        window_start = first_plan.departure_time if first_plan else first.start_time
        window_end = (last.end_time or last.start_time + timedelta(hours=1)) + timedelta(
            minutes=last_plan.travel_minutes if last_plan else 0
        )
        if window_end <= window_start:
            window_end = window_start + timedelta(hours=1)
    else:
        window_start, window_end = day_start, day_start + timedelta(days=1)
    commute = commute_window(day, settings) if include_commute else None
    if commute is not None:
        leave, return_time = commute
        if ordered:
            window_start = min(window_start, leave)
            window_end = max(window_end, return_time)
        else:
            window_start, window_end = commute
    return {
        "version": 1,
        "kind": "day",
        "date": day.isoformat(),
        "window": {"start": window_start.isoformat(), "end": window_end.isoformat()},
        "home_city": str(settings.get("daily_brief", {}).get("home_city", "Seoul,KR")),
        "segments": [
            {
                "start": event.start_time.isoformat(),
                "end": (event.end_time or event.start_time + timedelta(hours=1)).isoformat(),
                "title": event.summary,
                "location": event.location,
                "occasion": _outfit_occasion(by_instance[event.instance_key].occasion, settings)
                if event.instance_key in by_instance else "casual",
            }
            for event in ordered
        ],
    }


def _outfit_occasion(occasion: str, settings: dict[str, Any]) -> str:
    """Return the outfit tone for a prep profile (its own name unless overridden)."""
    profile = settings.get("prep_profiles", {}).get(occasion) or {}
    return str(profile.get("outfit_occasion") or occasion)


def morning_brief_wanted(
    day: date,
    day_events: list[CalendarEvent],
    plans: list[SchedulePlan],
    settings: dict[str, Any],
) -> bool:
    """출근일이면 항상, 그 외에는 일정과 계획이 모두 없을 때만 보낸다."""
    if commute_window(day, settings) is not None:
        return True
    # 자정 직후 다음 날 일정 계획(T-076)은 아침 브리프 판단에서 뺀다.
    day_plans = [plan for plan in plans if _plan_start_date(plan) <= day]
    return not day_events and not day_plans


def _plan_start_date(plan: SchedulePlan) -> date:
    start = plan.event_start
    if start.tzinfo is None:
        return start.date()
    return start.astimezone(KST).date()


def _parse_brief_time(raw_time: object, default: time) -> time:
    if not isinstance(raw_time, str):
        return default

    parts = [part.strip() for part in raw_time.split(":")]
    if len(parts) != 2 or not all(part.isdecimal() for part in parts):
        return default

    try:
        return time(*map(int, parts))
    except ValueError:
        return default


def morning_is_due(now: datetime, settings: dict[str, Any]) -> bool:
    raw_time = settings.get("daily_brief", {}).get("morning_time")
    start = datetime.combine(now.date(), _parse_brief_time(raw_time, time(8)), tzinfo=KST)
    return start <= now < start + timedelta(minutes=45)


def is_trip(event: TripEvent, settings: dict[str, Any]) -> bool:
    if not event.all_day and event.start_date == event.end_date:
        return False

    keywords = settings.get("prep_profiles", {}).get("travel", {}).get("keywords", [])
    if any(str(keyword).casefold() in event.summary.casefold() for keyword in keywords):
        return True

    brief_settings = settings.get("daily_brief", {})
    home_city = str(brief_settings.get("home_city", "Seoul,KR"))
    aliases = brief_settings.get("home_aliases", [home_city.split(",")[0].strip()])
    location = event.location.strip().casefold()
    return bool(location) and not any(str(alias).casefold() in location for alias in aliases)


def trip_request(
    event: TripEvent, settings: dict[str, Any], mode: str, day: date | None = None
) -> dict[str, Any]:
    request = {
        "version": 1,
        "kind": "trip",
        "start_date": event.start_date.isoformat(),
        "end_date": event.end_date.isoformat(),
        "location": event.location,
        "home_city": str(settings.get("daily_brief", {}).get("home_city", "Seoul,KR")),
        "mode": mode,
    }
    if mode == "daily":
        if day is None:
            raise ValueError("A daily trip brief requires a date")
        request["date"] = day.isoformat()
    return request


def packing_is_due(now: datetime, settings: dict[str, Any]) -> bool:
    raw_time = settings.get("daily_brief", {}).get("packing_time")
    start = datetime.combine(now.date(), _parse_brief_time(raw_time, time(21)), tzinfo=KST)
    return start <= now < start + timedelta(minutes=45)


def trip_brief_key(trip: TripEvent, mode: str, today: date) -> str:
    identity, start = trip.instance_key
    kind = "datetime" if isinstance(start, datetime) else "date"
    token = json.dumps([identity, kind, start.isoformat()], separators=(",", ":"))
    if mode == "packing":
        return f"brief:trip-pack:v2:{token}"
    return f"brief:trip-day:v2:{token}:{today.isoformat()}"


def legacy_trip_brief_key(trip: TripEvent, mode: str, today: date) -> str:
    if mode == "packing":
        return f"brief:trip-pack:{trip.event_id}"
    return f"brief:trip-day:{trip.event_id}:{today.isoformat()}"


def due_trip_briefs(
    now: datetime, trips: Iterable[TripEvent], settings: dict[str, Any]
) -> list[tuple[TripEvent, str, str, datetime]]:
    today = now.date()
    tomorrow = today + timedelta(days=1)
    packing_due = packing_is_due(now, settings)
    morning_due = morning_is_due(now, settings)
    expiry_anchor = datetime.combine(tomorrow, time.min, tzinfo=KST)
    due = []
    for trip in sorted(trips, key=lambda event: (event.start_date, event.event_id)):
        if packing_due and trip.start_date == tomorrow:
            mode = "packing"
        elif morning_due and trip.start_date <= today <= trip.end_date:
            mode = "daily"
        else:
            continue
        due.append((trip, mode, trip_brief_key(trip, mode, today), expiry_anchor))
    return due


def brief_target(alert: ScheduledAlert, first_event_id: str) -> bool:
    if alert.alert_type != "prep" or alert.event_id != first_event_id:
        return False
    stages = alert.plan.stages
    clothing = next((stage for stage in stages if "옷 입기" in stage.label), None)
    target = clothing or (stages[0] if stages else None)
    if target is None:
        return alert.stage_id == "준비 시작" or alert.stage_label == "준비 시작"
    return alert.stage_id == target.stage_id


def first_outing(ordered_events: list[CalendarEvent]) -> CalendarEvent | None:
    if not ordered_events:
        return None
    return next((event for event in ordered_events if event.location), ordered_events[0])


def first_outing_outfit_due(
    departures: Iterable[ScheduledAlert], missing_outfit_stages: Iterable[ScheduledAlert],
    outfit_received: set[str], now: datetime,
) -> set[str]:
    return {key[0] for key in first_outing_outfit_instances(
        departures, missing_outfit_stages, set(), now
    ) if key[0] not in outfit_received}


def first_outing_outfit_instances(
    departures: Iterable[ScheduledAlert], missing_outfit_stages: Iterable[ScheduledAlert],
    outfit_received: set[tuple[str, datetime]], now: datetime,
) -> set[tuple[str, datetime]]:
    """Narrow candidates before the calendar lookup confirms the first outing."""
    target_events = {a.plan.instance_key for a in missing_outfit_stages if brief_target(a, a.event_id)}
    return {
        a.plan.instance_key for a in departures
        if a.alert_type == "departure" and a.plan.departure_time <= now < a.plan.event_start
        and a.plan.instance_key in target_events and a.plan.instance_key not in outfit_received
    }


def event_from_alert(alert: ScheduledAlert) -> CalendarEvent:
    return CalendarEvent(
        summary=alert.plan.summary,
        location=alert.plan.location,
        start_time=alert.plan.event_start,
        event_id=alert.event_id,
        end_time=alert.plan.event_end,
    )


def events_with_next_day_alerts(
    events: Iterable[CalendarEvent],
    alerts: Iterable[ScheduledAlert],
    day: date,
) -> list[CalendarEvent]:
    """Include missing next-day instances only from the selected alerts."""
    by_instance = {event.instance_key: event for event in events}
    tomorrow = day + timedelta(days=1)
    for alert in alerts:
        if alert.plan.instance_key not in by_instance and _plan_start_date(alert.plan) == tomorrow:
            by_instance[alert.plan.instance_key] = event_from_alert(alert)
    return sorted(by_instance.values(), key=lambda event: event.start_time)


def prepare_alert_extras(
    alerts: Iterable[ScheduledAlert],
    events: Iterable[CalendarEvent],
    plans: Iterable[SchedulePlan],
    settings: dict[str, Any],
    day: date,
    *,
    sealed_alerts: Iterable[ScheduledAlert] = (),
    morning_sent: bool = False,
    pca_context: dict[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, str], list[str]]:
    """Attach a full brief once, and a compact line to later prep stages.

    On commute days, the first outing also gets a compact line after the morning brief is sent.
    """
    pending = [alert for alert in alerts if alert.alert_type == "prep"]
    if not pending:
        return {}, []

    ordered_events = events_with_next_day_alerts(events, pending, day)
    by_instance = {event.instance_key: event for event in ordered_events}
    all_plans = list(plans)
    outing = first_outing(ordered_events)
    if outing is None:
        return {}, []
    first_id = outing.event_id
    target_sealed = any(
        alert.plan.instance_key == outing.instance_key and brief_target(alert, first_id)
        for alert in sealed_alerts
    )
    extras: dict[str, str] = {}
    failures: list[str] = []
    deadline = clock.monotonic() + DEFAULT_TIMEOUT_SECONDS
    compact_first = morning_sent and commute_window(day, settings) is not None
    for alert in pending:
        is_first = alert.plan.instance_key == outing.instance_key
        if is_first and not (target_sealed or brief_target(alert, first_id)):
            continue
        full_brief = is_first and not compact_first
        if full_brief:
            request = day_request(day, ordered_events, all_plans, settings, include_commute=True)
        else:
            event = by_instance.get(alert.plan.instance_key) or event_from_alert(alert)
            request = day_request(day, [event], [alert.plan], settings)
        remaining = deadline - clock.monotonic()
        if remaining <= 0:
            failures.append("budget_exhausted")
            continue
        text, summary, reason = call_day_brief(request, timeout_seconds=remaining)
        if reason:
            failures.append(reason)
        elif text:
            extras[alert.dedup_key] = text if full_brief else segment_weather_line(text, summary)
            if pca_context is not None and summary:
                pca_context[alert.dedup_key] = summary
    return extras, failures


def call_day_brief(
    request: dict[str, Any], timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
) -> tuple[str | None, dict[str, Any] | None, str | None]:
    """Return (text, summary, safe failure reason); never log subprocess output."""
    raw_command = os.environ.get("OUTFIT_BRIEF_CMD", "").strip()
    if not raw_command:
        return None, None, "disabled"
    try:
        command = shlex.split(raw_command)
        if not command:
            return None, None, "invalid_command"
        cwd = os.environ.get("OUTFIT_BRIEF_CWD") or _inferred_cwd(command[0])
        result = subprocess.run(
            command,
            input=json.dumps(request, ensure_ascii=False),
            text=True,
            capture_output=True,
            timeout=timeout_seconds,
            check=False,
            cwd=cwd,
        )
        if result.returncode != 0:
            return None, None, "exit_nonzero"
        response = json.loads(result.stdout)
        if not isinstance(response, dict) or response.get("version") != 1:
            return None, None, "invalid_response"
        if response.get("ok") is not True:
            return None, None, "not_ok"
        body = response.get("text")
        if not isinstance(body, str) or not body.strip() or len(body) > 1500:
            return None, None, "invalid_text"
        summary = response.get("summary")
        return body.strip(), summary if isinstance(summary, dict) else None, None
    except subprocess.TimeoutExpired:
        return None, None, "timeout"
    except (OSError, ValueError, RecursionError) as exc:
        return None, None, "invalid_json" if isinstance(exc, json.JSONDecodeError) else "command_error"


def segment_weather_line(text: str, summary: dict[str, Any] | None) -> str:
    """Use the compact response summary when possible, otherwise one text line."""
    if summary:
        low, high = summary.get("feels_min"), summary.get("feels_max")
        if all(
            not isinstance(value, bool)
            and (isinstance(value, int) or (isinstance(value, float) and math.isfinite(value)))
            for value in (low, high)
        ):
            return f"🌤️ 이 일정 시간대 체감 {low:g}~{high:g}°C"
    first_line = next((line.strip() for line in text.splitlines() if line.strip()), "")
    return first_line[:180]


def _inferred_cwd(executable: str) -> str | None:
    path = Path(executable)
    if path.parent.name == "bin" and path.parent.parent.name == ".venv":
        return str(path.parent.parent.parent)
    return None
