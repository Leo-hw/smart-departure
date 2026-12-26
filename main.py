"""Application entrypoint for scheduled departure checks."""

from __future__ import annotations

import sys
from dataclasses import replace
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from core.calendar_service import get_day_events, get_trip_candidates
from core.daily_brief import (
    call_day_brief,
    day_request,
    due_trip_briefs,
    is_trip,
    morning_brief_wanted,
    morning_failure_text,
    morning_is_due,
    outfit_enabled,
    packing_is_due,
    prepare_alert_extras,
    trip_request,
)
from core.dedup import (
    filter_pending_decisions,
    get_record_statuses,
    mark_skipped_deliveries,
    mark_successful_deliveries,
)
from core.notifier import NotificationDelivery, PlainTextAlert, send_failure_notification, send_notifications
from core.privacy import safe_exception_label, short_id
from core.scheduler import (
    ScheduledAlert,
    get_alert_candidates,
    get_departure_update_candidates,
    load_or_build_daily_schedule,
    select_latest_prep_alerts,
)
from shared.config.runtime_config import load_dotenv_file, load_settings, validate_environment

BASE_DIR = Path(__file__).resolve().parent
SETTINGS_PATH = BASE_DIR / "shared" / "config" / "settings.yaml"
RUNTIME_DIR = BASE_DIR / ".runtime"


def ensure_runtime_dir() -> None:
    """Create local runtime storage for schedules, dedup, and caches."""
    RUNTIME_DIR.mkdir(exist_ok=True)


def _day_candidate(prefix: str, now: datetime) -> PlainTextAlert:
    key = f"{prefix}:{now.date().isoformat()}"
    return PlainTextAlert(
        event_id=key,
        dedup_key=key,
        event_start=datetime.combine(
            now.date() + timedelta(days=1), time.min, tzinfo=now.tzinfo
        ),
        text="",
    )


def _failure_notice(
    now: datetime, settings: dict[str, Any], reason: str
) -> PlainTextAlert | None:
    """Once-per-day failure notice with its own dedup key (never the brief key)."""
    candidate = _day_candidate("brief-fail:day", now)
    pending, _ = filter_pending_decisions([candidate], settings=settings)
    if not pending:
        return None
    return replace(candidate, text=morning_failure_text(reason))


def _trip_brief(
    now: datetime, settings: dict[str, Any], outfit_skips: list[str],
    pca_context: dict[str, dict[str, Any]] | None = None,
) -> tuple[bool, PlainTextAlert | None]:
    trip_today = False
    try:
        if not (morning_is_due(now, settings) or packing_is_due(now, settings)):
            return trip_today, None
        try:
            candidates = get_trip_candidates(now.date())
        except Exception:
            outfit_skips.append("trip_calendar_error")
            return trip_today, None

        trips = [event for event in candidates if is_trip(event, settings)]
        trip_today = any(trip.start_date <= now.date() <= trip.end_date for trip in trips)
        for trip, mode, key, event_start in due_trip_briefs(now, trips, settings):
            candidate = PlainTextAlert(
                event_id=key, dedup_key=key, event_start=event_start, text=""
            )
            pending_briefs, _ = filter_pending_decisions([candidate], settings=settings)
            if not pending_briefs:
                continue
            text, summary, reason = call_day_brief(trip_request(trip, settings, mode, now.date()))
            if reason:
                outfit_skips.append(reason)
            elif text:
                if pca_context is not None and summary:
                    pca_context[key] = summary
                header = (
                    "🧳 내일 여행 짐 챙기기" if mode == "packing" else "🧭 오늘의 여행 코디"
                )
                return trip_today, replace(candidate, text=header + "\n\n" + text)
            break
    except Exception:
        outfit_skips.append("trip_error")
    return trip_today, None


def _send_and_record(
    alerts: list[ScheduledAlert | PlainTextAlert],
    settings: dict[str, Any],
    *,
    extras: dict[str, str] | None = None,
    pca_context: dict[str, dict[str, Any]] | None = None,
) -> list[NotificationDelivery]:
    if not alerts:
        return []
    deliveries = send_notifications(
        alerts, settings=settings, extras=extras,
        pca_context=pca_context,
    )
    successful_keys = {item.dedup_key for item in deliveries if item.success}
    successful_alerts = [
        alert for alert in alerts
        if alert.dedup_key in successful_keys
    ]
    if successful_alerts:
        mark_successful_deliveries(successful_alerts, settings=settings)
    return deliveries


def main() -> int:
    settings = None
    outfit_skips: list[str] = []
    morning_skips: list[str] = []
    try:
        load_dotenv_file()
        settings = load_settings()
        env = validate_environment(settings)
        ensure_runtime_dir()
        plans = load_or_build_daily_schedule(settings)
        alert_candidates = [
            *get_alert_candidates(plans, settings=settings),
            *get_departure_update_candidates(plans, settings=settings),
        ]
        pending_candidates, dedup_skipped_alerts = filter_pending_decisions(
            alert_candidates,
            settings=settings,
        )
        pending_alerts, sealed_alerts = select_latest_prep_alerts(pending_candidates)
        if sealed_alerts:
            mark_skipped_deliveries(sealed_alerts, settings=settings)
        departures = []
        remaining_alerts = []
        for alert in pending_alerts:
            if alert.alert_type in ("departure", "departure_update"):
                departures.append(alert)
            else:
                remaining_alerts.append(alert)
        deliveries = _send_and_record(departures, settings)

        extras: dict[str, str] = {}
        pca_context: dict[str, dict[str, Any]] = {}
        morning_alerts: list[PlainTextAlert] = []
        morning_brief_key: str | None = None
        now = datetime.now(ZoneInfo("Asia/Seoul"))
        morning_due = morning_is_due(now, settings)
        if not outfit_enabled():
            if morning_due:
                morning_skips.append("outfit_disabled")
        else:
            trip_today, trip_alert = _trip_brief(now, settings, outfit_skips, pca_context)
            if trip_alert is not None:
                morning_alerts.append(trip_alert)
            if morning_due and trip_today:
                morning_skips.append("trip_brief_today")
            prep_pending = any(alert.alert_type == "prep" for alert in remaining_alerts)
            if prep_pending or morning_due:
                try:
                    day_events = get_day_events(now.date())
                except Exception:
                    outfit_skips.append("calendar_error")
                    day_events = None
                    if morning_due and not trip_today:
                        pending_briefs, _ = filter_pending_decisions(
                            [_day_candidate("brief:day", now)], settings=settings
                        )
                        notice = (
                            _failure_notice(now, settings, "calendar_error")
                            if pending_briefs else None
                        )
                        if notice is not None:
                            morning_alerts.append(notice)
                if day_events is not None:
                    if prep_pending:
                        try:
                            _, already = filter_pending_decisions(
                                [_day_candidate("brief:day", now)], settings=settings
                            )
                            prior_preps = [a for a in dedup_skipped_alerts if a.alert_type == "prep"]
                            statuses = get_record_statuses(prior_preps) if prior_preps else []
                            sent_events = {
                                a.event_id for a, status in zip(prior_preps, statuses)
                                if status == "sent"
                            }
                            carried_skipped = [
                                a for a, status in zip(prior_preps, statuses)
                                if status == "skipped" and a.event_id not in sent_events
                            ]
                            extras, reasons = prepare_alert_extras(
                                remaining_alerts, day_events, plans, settings, now.date(),
                                sealed_alerts=[*sealed_alerts, *carried_skipped],
                                morning_sent=bool(already), pca_context=pca_context,
                            )
                            outfit_skips.extend(reasons)
                        except Exception:
                            outfit_skips.append("request_error")
                    if morning_due and not trip_today:
                        if not morning_brief_wanted(now.date(), day_events, plans, settings):
                            morning_skips.append("events_present_no_commute")
                        else:
                            candidate = _day_candidate("brief:day", now)
                            pending_briefs, _ = filter_pending_decisions(
                                [candidate], settings=settings
                            )
                            if not pending_briefs:
                                morning_skips.append("already_sent")
                            else:
                                text, summary, reason = call_day_brief(
                                    day_request(now.date(), day_events, plans, settings, include_commute=True)
                                )
                                if reason:
                                    outfit_skips.append(reason)
                                    notice = _failure_notice(now, settings, reason)
                                    if notice is not None:
                                        morning_alerts.append(notice)
                                elif text:
                                    morning_brief_key = candidate.dedup_key
                                    if summary:
                                        pca_context[candidate.dedup_key] = summary
                                    morning_alerts.append(replace(
                                        candidate, text="🌤️ 오늘의 날씨와 옷차림\n\n" + text,
                                    ))
        deliveries.extend(_send_and_record(
            [*remaining_alerts, *morning_alerts], settings,
            extras=extras, pca_context=pca_context,
        ))
    except Exception as exc:  # pragma: no cover - CLI bootstrap path
        print(
            "[smart-departure] startup failed: "
            f"{safe_exception_label(exc)}",
            file=sys.stderr,
        )
        try:
            failure_delivery = send_failure_notification(exc, settings=settings)
            if not failure_delivery.success:
                print(
                    "[smart-departure] failure notification failed: "
                    "channel=discord error=send_failed",
                    file=sys.stderr,
                )
        except Exception as notification_exc:
            print(
                "[smart-departure] failure notification failed: "
                f"{safe_exception_label(notification_exc)}",
                file=sys.stderr,
            )
        return 1

    calendars = [item.strip() for item in env["GOOGLE_CALENDAR_IDS"].split(",") if item.strip()]
    print("[smart-departure] bootstrap ready")
    print("Loaded settings from: shared/config/settings.yaml")
    print(f"Configured calendar IDs: {len(calendars)}")
    print(f"Default transport: {settings['user'].get('default_transport', 'transit')}")
    print(f"Today's plans: {len(plans)}")
    for plan in plans:
        prep_count = len(plan.stages)
        print(
            "[smart-departure] plan "
            f"event_id={short_id(plan.event_id)} "
            f"start={plan.event_start.strftime('%Y-%m-%d %H:%M')} "
            f"prep_stages={prep_count} "
            f"departure={plan.departure_time.strftime('%Y-%m-%d %H:%M')} "
            f"travel={plan.travel_minutes}m provider={plan.provider} "
            f"estimated={plan.is_estimated}"
        )
    print(f"Due alerts: {len(pending_alerts)}")
    for alert in pending_alerts:
        print(
            "[smart-departure] due "
            f"type={alert.alert_type} stage={short_id(alert.stage_id) if alert.stage_id else '-'} "
            f"event_id={short_id(alert.event_id)} "
            f"alert_time={alert.alert_time.strftime('%Y-%m-%d %H:%M')} "
            f"classification={alert.classification}"
        )
    print(f"Dedup skipped events: {len(dedup_skipped_alerts)}")
    print(f"Sealed prep alerts: {len(sealed_alerts)}")
    print(f"Notifications attempted: {len(deliveries)}")
    if morning_brief_key is not None:
        for delivery in deliveries:
            if delivery.dedup_key == morning_brief_key:
                status = "sent" if delivery.success else "delivery_failed"
                print(f"[smart-departure] morning={status} channel={delivery.channel}")
    for reason in outfit_skips:
        print(f"[smart-departure] outfit=skipped reason={reason}")
    for reason in morning_skips:
        print(f"[smart-departure] morning=skipped reason={reason}")
    failed_deliveries = [item for item in deliveries if not item.success]
    if failed_deliveries:
        for delivery in failed_deliveries:
            print(
                f"[smart-departure] delivery failed: channel={delivery.channel} "
                f"event_id={short_id(delivery.event_id)} "
                "error=send_failed",
                file=sys.stderr,
            )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
