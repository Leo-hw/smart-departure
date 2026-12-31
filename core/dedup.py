"""Persistent deduplication for sent and intentionally skipped alerts."""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from core.privacy import short_id

KST = ZoneInfo("Asia/Seoul")
SENT_ALERTS_PATH = Path(".runtime") / "sent_alerts.json"
HASHED_KEY_PATTERN = re.compile(r"^[0-9a-f]{8}$")


def filter_pending_decisions(
    decisions: Iterable[object],
    settings: dict[str, Any],
    now: datetime | None = None,
) -> tuple[list[object], list[object]]:
    """Split alertable items into pending and dedup-skipped sets."""
    current_time = _ensure_kst(now or _current_time_kst())
    sent_alerts = _load_sent_alerts()
    active_alerts = _prune_expired_records(sent_alerts, current_time)

    pending: list[object] = []
    skipped: list[object] = []
    for decision in decisions:
        if _is_duplicate(decision, active_alerts):
            skipped.append(decision)
        else:
            pending.append(decision)

    _save_pruned_sent_alerts(active_alerts)
    return pending, skipped


def mark_successful_deliveries(
    delivered_decisions: Iterable[object],
    settings: dict[str, Any],
    now: datetime | None = None,
    *, outfit_keys: set[str] | None = None,
) -> None:
    """Persist successful notification records for future dedup checks."""
    current_time = _ensure_kst(now or _current_time_kst())
    sent_alerts = _prune_expired_records(_load_sent_alerts(), current_time)

    for decision in delivered_decisions:
        sent_alerts[_get_dedup_key(decision)] = _build_record(
            decision,
            status="sent",
            outfit_attached=(
                outfit_keys is not None and getattr(decision, "dedup_key", None) in outfit_keys
            ),
            recorded_at=current_time,
        )

    _save_sent_alerts(sent_alerts)


def mark_skipped_deliveries(
    skipped_decisions: Iterable[object],
    settings: dict[str, Any],
    now: datetime | None = None,
) -> None:
    """Persist prep stages superseded by a more recent missed prep alert."""
    current_time = _ensure_kst(now or _current_time_kst())
    sent_alerts = _prune_expired_records(_load_sent_alerts(), current_time)
    for decision in skipped_decisions:
        sent_alerts[_get_dedup_key(decision)] = _build_record(
            decision,
            status="skipped",
            recorded_at=current_time,
        )
    _save_sent_alerts(sent_alerts)


def _record_for(item: object, records: dict[str, dict[str, Any]]) -> dict[str, Any]:
    key = _get_dedup_key(item)
    if key not in records:
        legacy = getattr(item, "legacy_dedup_key", None)
        if legacy:
            old_key = short_id(legacy)
            # New UID-less alerts also use the raw ID. Only unversioned records
            # predate instance identity and qualify for compatibility migration.
            if old_key in records and "identity_version" not in records[old_key]:
                records[key] = records.pop(old_key)
                records[key]["identity_version"] = 1
    return records.get(key, {})


def _is_duplicate(
    decision: object,
    sent_alerts: dict[str, dict[str, Any]],
) -> bool:
    record = _record_for(decision, sent_alerts)
    return isinstance(record, dict) and record.get("status") in {"sent", "skipped"}


def _load_sent_alerts() -> dict[str, dict[str, Any]]:
    try:
        with SENT_ALERTS_PATH.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except FileNotFoundError:
        return {}
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError, OSError):
        return {}

    if not isinstance(payload, dict):
        return {}

    sanitized: dict[str, dict[str, Any]] = {}
    for key, record in payload.items():
        if not isinstance(key, str) or not isinstance(record, dict):
            continue
        persisted_key = (
            key
            if HASHED_KEY_PATTERN.fullmatch(key) and "event_id" not in record
            else short_id(key)
        )
        sanitized[persisted_key] = {
            field: value
            for field, value in record.items()
            if field not in {"event_id", "summary", "location"}
        }
    return sanitized


def _save_sent_alerts(sent_alerts: dict[str, dict[str, Any]]) -> None:
    SENT_ALERTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = SENT_ALERTS_PATH.with_suffix(".json.tmp")
    with tmp_path.open("w", encoding="utf-8") as handle:
        json.dump(sent_alerts, handle, ensure_ascii=False, indent=2)
    tmp_path.replace(SENT_ALERTS_PATH)


def _save_pruned_sent_alerts(sent_alerts: dict[str, dict[str, Any]]) -> None:
    """Best-effort save of the pruned records; decisions are already computed."""
    tmp_path = SENT_ALERTS_PATH.with_suffix(".json.tmp")
    try:
        _save_sent_alerts(sent_alerts)
    except OSError as exc:
        # Cleanup-only write: pending/skipped do not depend on it.
        # Log only the exception class name to keep paths out of logs.
        print(f"sent alerts cleanup write failed: {type(exc).__name__}", file=sys.stderr)
        try:
            tmp_path.unlink()
        except OSError:
            pass


def _prune_expired_records(
    sent_alerts: dict[str, dict[str, Any]],
    now: datetime,
) -> dict[str, dict[str, Any]]:
    active_records: dict[str, dict[str, Any]] = {}
    for dedup_key, record in sent_alerts.items():
        if not isinstance(record, dict):
            continue
        status = record.get("status")
        if not isinstance(status, str) or status not in {"sent", "skipped"}:
            continue
        event_start = record.get("event_start")
        if not isinstance(event_start, str):
            continue
        try:
            expires_at = _parse_datetime(event_start) + timedelta(minutes=60)
        except (ValueError, OverflowError):
            continue
        if now <= expires_at:
            active_records[dedup_key] = record
    return active_records


def get_record_statuses(
    items: Iterable[object], now: datetime | None = None,
) -> list[str | None]:
    """Return active statuses in input order using one read of the dedup file."""
    return [status for status, _ in get_delivery_records(items, now)]


def get_delivery_records(
    items: Iterable[object], now: datetime | None = None,
) -> list[tuple[str | None, bool | None]]:
    """Read active statuses and attachment flags together. None means unknown."""
    current_time = _ensure_kst(now or _current_time_kst())
    active = _prune_expired_records(_load_sent_alerts(), current_time)
    results = []
    for item in items:
        record = _record_for(item, active)
        attached = record.get("outfit_attached")
        results.append((record.get("status"), attached if isinstance(attached, bool) else None))
    return results


def get_sent_departure_time(
    item: object,
    now: datetime | None = None,
) -> datetime | None:
    """Return the departure time recorded when the item's alert was sent, if any."""
    current_time = _ensure_kst(now or _current_time_kst())
    active = _prune_expired_records(_load_sent_alerts(), current_time)
    record = _record_for(item, active)
    if not isinstance(record, dict) or record.get("status") != "sent":
        return None
    value = record.get("departure_time")
    if not isinstance(value, str):
        return None
    try:
        return _parse_datetime(value)
    except (ValueError, OverflowError):
        return None


def _build_record(
    item: object, status: str, recorded_at: datetime, *, outfit_attached: bool = False,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "status": status,
        "sent_at": recorded_at.isoformat(),
        "event_start": _get_event_start(item).isoformat(),
    }
    if getattr(item, "plan", None) is not None:
        record["identity_version"] = 1
    if status == "sent" and getattr(item, "alert_type", None) == "prep":
        record["outfit_attached"] = outfit_attached
    if getattr(item, "alert_type", None) == "departure":
        departure = getattr(getattr(item, "plan", None), "departure_time", None)
        if isinstance(departure, datetime):
            record["departure_time"] = _ensure_kst(departure).isoformat()
    return record


def _current_time_kst() -> datetime:
    return datetime.now(tz=KST)


def _ensure_kst(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=KST)
    return value.astimezone(KST)


def _parse_datetime(value: str) -> datetime:
    return _ensure_kst(datetime.fromisoformat(value.replace("Z", "+00:00")))


def _get_dedup_key(item: object) -> str:
    dedup_key = getattr(item, "dedup_key", None)
    if isinstance(dedup_key, str) and dedup_key:
        return short_id(dedup_key)
    return short_id(_get_event_id(item))


def _get_event_id(item: object) -> str:
    direct_event_id = getattr(item, "event_id", None)
    if isinstance(direct_event_id, str) and direct_event_id:
        return direct_event_id

    event = getattr(item, "event", None)
    nested_event_id = getattr(event, "event_id", None)
    if isinstance(nested_event_id, str) and nested_event_id:
        return nested_event_id

    raise RuntimeError("Dedup item does not contain an event_id")


def _get_departure_time(item: object) -> datetime:
    direct_departure = getattr(item, "departure_time", None)
    if isinstance(direct_departure, datetime):
        return _ensure_kst(direct_departure)

    plan = getattr(item, "plan", None)
    planned_departure = getattr(plan, "departure_time", None)
    if isinstance(planned_departure, datetime):
        return _ensure_kst(planned_departure)

    raise RuntimeError("Dedup item does not contain a departure_time")


def _get_event_start(item: object) -> datetime:
    direct_event_start = getattr(item, "event_start", None)
    if isinstance(direct_event_start, datetime):
        return _ensure_kst(direct_event_start)

    plan = getattr(item, "plan", None)
    planned_event_start = getattr(plan, "event_start", None)
    if isinstance(planned_event_start, datetime):
        return _ensure_kst(planned_event_start)

    event = getattr(item, "event", None)
    nested_event_start = getattr(event, "start_time", None)
    if isinstance(nested_event_start, datetime):
        return _ensure_kst(nested_event_start)

    raise RuntimeError("Dedup item does not contain an event_start")
