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
    brief_target,
    call_day_brief,
    day_request,
    due_trip_briefs,
    legacy_trip_brief_key,
    events_with_next_day_alerts,
    first_outing,
    first_outing_outfit_instances,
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
    get_delivery_records,
    mark_skipped_deliveries,
    mark_successful_deliveries,
)
from core.notifier import (
    NotificationDelivery,
    PlainTextAlert,
    send_failure_notification,
    send_notifications,
    send_record_failure_warning,
)
from core.privacy import safe_exception_label, short_id
from core.record_warning import claim_record_warning_day
from core.scheduler import (
    ScheduledAlert,
    _get_prep_stages,
    classify_alert,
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
        due = due_trip_briefs(now, trips, settings)
        if not due:
            return trip_today, None

        # Give each old record one stable owner, independent of delivery order.
        owners = {}
        for trip, mode, key, _ in due:
            legacy = legacy_trip_brief_key(trip, mode, now.date())
            identity, start = trip.instance_key
            rank = (start.isoformat(), identity, key)
            owners[legacy] = min(owners.get(legacy, rank), rank)

        candidates = []
        for trip, mode, key, event_start in due:
            legacy = legacy_trip_brief_key(trip, mode, now.date())
            candidates.append(PlainTextAlert(
                event_id=key, dedup_key=key, event_start=event_start, text="",
                legacy_dedup_key=legacy if owners[legacy][2] == key else None,
            ))
        pending_briefs, _ = filter_pending_decisions(candidates, settings=settings)
        pending_keys = {brief.dedup_key for brief in pending_briefs}
        for (trip, mode, key, _), candidate in zip(due, candidates):
            if key not in pending_keys:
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


def _trip_in_progress(
    now: datetime, settings: dict[str, Any], outfit_skips: list[str] | None = None,
) -> bool:
    """Whether today falls inside a trip. Fails open (False) on lookup errors."""
    try:
        candidates = get_trip_candidates(now.date())
        return any(
            is_trip(event, settings) and event.start_date <= now.date() <= event.end_date
            for event in candidates
        )
    except Exception:
        if outfit_skips is not None:
            outfit_skips.append("trip_calendar_error")
        return False


def _send_and_record(
    alerts: list[ScheduledAlert | PlainTextAlert],
    settings: dict[str, Any],
    *,
    extras: dict[str, str] | None = None,
    pca_context: dict[str, dict[str, Any]] | None = None,
    record_errors: list[OSError] | None = None,
) -> list[NotificationDelivery]:
    if not alerts:
        return []
    followups = [a for a in alerts if a.dedup_key.startswith("brief:first-outfit:")]
    denied: set[str] = set()
    deliveries = send_notifications(
        alerts, settings=settings, extras=extras,
        pca_context=pca_context, **({"denied": denied} if followups else {}),
    )
    successful_keys = {item.dedup_key for item in deliveries if item.success}
    successful_alerts = [
        alert for alert in alerts
        if alert.dedup_key in successful_keys
    ]
    if successful_alerts:
        outfit_keys = {d.dedup_key for d in deliveries if d.success and d.outfit_attached}
        try:
            mark_successful_deliveries(
                successful_alerts, settings=settings,
                **({"outfit_keys": outfit_keys} if outfit_keys else {}),
            )
        except OSError as exc:
            if record_errors is not None:
                record_errors.append(exc)
    denied_followups = [a for a in followups if a.dedup_key in denied]
    if denied_followups:
        try:
            mark_skipped_deliveries(denied_followups, settings=settings)
        except OSError as exc:
            if record_errors is not None:
                record_errors.append(exc)
    return deliveries


def _outfit_history(
    previous: list[ScheduledAlert], departures: list[ScheduledAlert],
    now: datetime, settings: dict[str, Any],
) -> tuple[list[ScheduledAlert], set[tuple[str, datetime]], list[ScheduledAlert], list[ScheduledAlert]]:
    prior = {a.dedup_key: a for a in previous if a.alert_type == "prep"}
    restored_keys = set()
    for departure in departures:
        for stage in _get_prep_stages(departure.plan):
            prep = ScheduledAlert("prep", stage.alert_time, departure.plan,
                                  stage_id=stage.stage_id, stage_label=stage.label)
            restored_keys.add(prep.dedup_key)
            prior.setdefault(prep.dedup_key, prep)
    items = [*departures, *prior.values()]
    history = get_delivery_records(items, now) if items else []
    sent_departures = [a for a, (status, _) in zip(departures, history) if status == "sent"]
    records = list(zip(prior.values(), history[len(departures):]))
    # Legacy sent records lack an attachment flag. Preserve their duplicate protection.
    outfit_received = {
        a.plan.instance_key for a, (status, attached) in records
        if status == "sent" and attached is not False
    }
    carried = []
    followup_only = []
    for alert, (status, attached) in records:
        if alert.plan.instance_key in outfit_received:
            continue
        if status == "skipped":
            carried.append(alert)
        elif status == "sent" and attached is False:
            followup_only.append(alert)
        elif (status is None and alert.dedup_key in restored_keys
              and classify_alert(alert, now, settings) == "expired"):
            followup_only.append(alert)
    return sent_departures, outfit_received, carried, followup_only


def main() -> int:
    settings = None
    outfit_skips: list[str] = []
    morning_skips: list[str] = []
    record_errors: list[OSError] = []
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
            try:
                mark_skipped_deliveries(sealed_alerts, settings=settings)
            except OSError as exc:
                record_errors.append(exc)
        departures = []
        remaining_alerts = []
        for alert in pending_alerts:
            if alert.alert_type in ("departure", "departure_update"):
                departures.append(alert)
            else:
                remaining_alerts.append(alert)
        deliveries = _send_and_record(departures, settings, record_errors=record_errors)

        extras: dict[str, str] = {}
        pca_context: dict[str, dict[str, Any]] = {}
        morning_alerts: list[PlainTextAlert] = []
        morning_brief_key: str | None = None
        full_prep_keys: set[str] = set()
        now = datetime.now(ZoneInfo("Asia/Seoul"))
        followup = None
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
            skipped = list(sealed_alerts)
            already = []
            try:
                active_departures = [
                    a for a in alert_candidates
                    if a.alert_type == "departure" and a.plan.departure_time <= now < a.plan.event_start
                ]
                sent_departures, outfit_received, carried, followup_only = _outfit_history(
                    dedup_skipped_alerts, active_departures, now, settings
                )
                skipped = [a for a in sealed_alerts if a.plan.instance_key not in outfit_received]
                sealed_keys = {a.dedup_key for a in sealed_alerts}
                skipped.extend(a for a in carried if a.dedup_key not in sealed_keys)
                eligible = first_outing_outfit_instances(
                    sent_departures, [*skipped, *followup_only], outfit_received, now
                )
                if prep_pending or eligible:
                    _, already = filter_pending_decisions(
                        [_day_candidate("brief:day", now)], settings=settings
                    )
                if eligible and not already:
                    candidate = _day_candidate("brief:first-outfit", now)
                    pending, _ = filter_pending_decisions([candidate], settings=settings)
                    if pending and not (
                        trip_today or _trip_in_progress(now, settings, outfit_skips)
                    ):
                        followup = candidate
            except Exception:
                outfit_skips.append("request_error")
            if prep_pending or morning_due or followup:
                try:
                    day_events = get_day_events(now.date())
                except Exception:
                    day_events = None
                if day_events is None:
                    outfit_skips.append("calendar_error")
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
                    brief = None
                    morning_planned = morning_due and not trip_today and morning_brief_wanted(
                        now.date(), day_events, plans, settings
                    )
                    if followup and not morning_planned:
                        try:
                            followup_events = events_with_next_day_alerts(
                                day_events, active_departures, now.date()
                            )
                            outing = first_outing(followup_events)
                            if outing and outing.instance_key in eligible and now < outing.start_time:
                                text, summary, reason = call_day_brief(
                                    day_request(
                                        now.date(), followup_events, plans, settings, include_commute=True
                                    )
                                )
                                if reason:
                                    outfit_skips.append(reason)
                                elif text and datetime.now(now.tzinfo) < outing.start_time:
                                    if summary:
                                        pca_context[followup.dedup_key] = summary
                                    morning_alerts.append(replace(
                                        followup, event_start=outing.start_time,
                                        text="🌤️ 오늘의 날씨와 옷차림\n\n" + text,
                                    ))
                        except Exception:
                            outfit_skips.append("request_error")
                    if morning_due and not trip_today:
                        if not morning_planned:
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
                                    brief = replace(
                                        candidate, text="🌤️ 오늘의 날씨와 옷차림\n\n" + text,
                                    )
                    sent_now = False
                    if brief is not None:
                        if prep_pending:
                            results = _send_and_record(
                                [brief], settings, pca_context=pca_context,
                                record_errors=record_errors,
                            )
                            deliveries.extend(results)
                            sent_now = any(
                                item.dedup_key == morning_brief_key and item.success
                                for item in results
                            )
                        else:
                            morning_alerts.append(brief)
                    if prep_pending:
                        if not already and not sent_now and morning_brief_wanted(
                            now.date(), day_events, plans, settings
                        ):
                            outing = first_outing(sorted(day_events, key=lambda e: e.start_time))
                            if outing:
                                target_skipped = any(
                                    a.plan.instance_key == outing.instance_key
                                    and brief_target(a, outing.event_id)
                                    for a in skipped
                                )
                                full_prep_keys = {
                                    a.dedup_key for a in remaining_alerts
                                    if a.alert_type == "prep"
                                    and a.plan.instance_key == outing.instance_key
                                    and (target_skipped or brief_target(a, outing.event_id))
                                }
                        try:
                            extras, reasons = prepare_alert_extras(
                                remaining_alerts, day_events, plans, settings, now.date(),
                                sealed_alerts=skipped,
                                morning_sent=bool(already) or sent_now,
                                pca_context=pca_context,
                            )
                            outfit_skips.extend(reasons)
                        except Exception:
                            outfit_skips.append("request_error")
        final_results = _send_and_record(
            [*remaining_alerts, *morning_alerts], settings,
            extras=extras, pca_context=pca_context, record_errors=record_errors,
        )
        deliveries.extend(final_results)
        if any(
            item.success and (
                (followup is not None and item.dedup_key == followup.dedup_key)
                or (item.outfit_attached and item.dedup_key in full_prep_keys
                    and item.dedup_key in extras)
            )
            for item in final_results
        ):
            try:
                mark_successful_deliveries(
                    [_day_candidate("brief:day", now)], settings=settings
                )
            except OSError as exc:
                record_errors.append(exc)
        if record_errors:
            print(
                "[smart-departure] record write failed: "
                f"{safe_exception_label(record_errors[0])}",
                file=sys.stderr,
            )
            try:
                if claim_record_warning_day(
                    datetime.now(ZoneInfo("Asia/Seoul")),
                    RUNTIME_DIR / "record_warning_date.txt",
                ):
                    warning = send_record_failure_warning(record_errors[0], settings=settings)
                    if not warning.success:
                        print(
                            "[smart-departure] record warning failed: "
                            "channel=discord error=send_failed",
                            file=sys.stderr,
                        )
            except Exception as warning_exc:
                print(
                    "[smart-departure] record warning failed: "
                    f"{safe_exception_label(warning_exc)}",
                    file=sys.stderr,
                )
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
    if record_errors:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
