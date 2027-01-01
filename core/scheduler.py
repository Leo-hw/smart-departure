"""Daily schedule planning and due-alert extraction."""

from __future__ import annotations

import hashlib
import json
import sys
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from core.calendar_service import CalendarEvent, get_upcoming_events
from core.dedup import get_sent_departure_time
from core.departure_engine import DepartureDecision, build_departure_decisions
from core.maps_service import _DEFAULT_TRAVEL_TIME_MINUTES
from core.route_guide import RouteGuide

KST = ZoneInfo("Asia/Seoul")
SCHEDULE_TODAY_PATH = Path(".runtime") / "schedule_today.json"
SNAPSHOT_VERSION = 3

# 추측 기반 임계값(settings 키 아님). 새 값이 기준의 1.5배와 +30분을 모두 넘으면 이상치.
_TRANSIT_OUTLIER_RATIO = 1.5
_TRANSIT_OUTLIER_MARGIN_MINUTES = 30
_TRANSIT_FIRST_LOOKUP_CAP_MINUTES = 120
# 추측값: 5분 타이머 주기의 2배. 알림 창 앞에서 최소 두 번은 재조회되게 한다.
_DEPARTURE_RECHECK_LEAD_MINUTES = 10
# 추측값(settings 키 아님): 보낸 출발 시각보다 이만큼 이상 앞당겨지면 정정 알림 후보.
_DEPARTURE_UPDATE_THRESHOLD_MINUTES = 10


@dataclass(frozen=True)
class PrepStage:
    label: str
    alert_time: datetime

    @property
    def stage_id(self) -> str:
        return self.label


@dataclass(frozen=True)
class SchedulePlan:
    event_id: str
    summary: str
    location: str
    event_start: datetime
    travel_minutes: int
    is_estimated: bool
    departure_time: datetime
    prep_alert_time: datetime | None
    transport_mode: str
    provider: str
    buffer_minutes: int
    occasion: str = "casual"
    stages: tuple[PrepStage, ...] = ()
    travel_source: str = "api"
    trusted_travel_minutes: int | None = None
    route_guide: RouteGuide | None = None
    current_travel_minutes: int | None = None
    event_end: datetime | None = None
    legacy_event_id: str | None = None

    @property
    def instance_key(self) -> tuple[str, datetime]:
        return self.event_id, self.event_start


@dataclass(frozen=True)
class ScheduledAlert:
    alert_type: str
    alert_time: datetime
    plan: SchedulePlan
    classification: str = "on_time"
    evaluated_at: datetime | None = None
    stage_id: str | None = None
    stage_label: str | None = None
    # departure_update 전용: 이전에 알린 출발 시각(동등성·dedup_key에 영향 없음)
    previous_departure_time: datetime | None = field(default=None, compare=False)

    @property
    def dedup_key(self) -> str:
        return self._key_for(self.plan.event_id)

    @property
    def legacy_dedup_key(self) -> str | None:
        return self._key_for(self.plan.legacy_event_id) if self.plan.legacy_event_id else None

    def _key_for(self, event_id: str) -> str:
        key = f"{event_id}:{self.plan.event_start.isoformat()}:{self.alert_type}"
        return f"{key}:{self.stage_id}" if self.stage_id is not None else key

    @property
    def event_id(self) -> str:
        return self.plan.event_id

    @property
    def is_late(self) -> bool:
        return self.classification == "catch_up"


def load_or_build_daily_schedule(
    settings: dict[str, Any],
    now: datetime | None = None,
) -> list[SchedulePlan]:
    """Rebuild today's plans unless a configured snapshot TTL allows reuse."""
    current_time = _ensure_kst(now or _current_time_kst())
    snapshot_ttl_minutes = int(
        settings.get("schedule", {}).get("snapshot_ttl_minutes", 0)
    )
    snapshot = _load_schedule_snapshot()
    today = current_time.date()
    yesterday = today - timedelta(days=1)
    snapshot_date = snapshot.get("date")
    prior_plans = None
    if (
        snapshot.get("version") == SNAPSHOT_VERSION
        and snapshot_date in (today.isoformat(), yesterday.isoformat())
    ):
        try:
            prior_plans = _deserialize_plans(snapshot["plans"])
        except (KeyError, TypeError, ValueError, OverflowError):
            # A malformed plan invalidates the entire snapshot.
            pass
        if snapshot_date == yesterday.isoformat():
            prior_plans = [
                plan for plan in prior_plans or []
                if plan.transport_mode == "transit" and _ensure_kst(plan.event_start).date() == today
            ]
        elif (
            prior_plans is not None
            and _snapshot_is_fresh(snapshot, current_time, snapshot_ttl_minutes)
            and not _has_plan_in_recheck_window(prior_plans, current_time, settings)
        ):
            return prior_plans

    plans = build_daily_plans(settings, now=current_time, prior_plans=prior_plans or [])
    _save_schedule_snapshot(current_time, plans)
    return plans


def build_daily_plans(
    settings: dict[str, Any],
    now: datetime | None = None,
    events: Iterable[CalendarEvent] | None = None,
    prior_plans: Iterable[SchedulePlan] = (),
) -> list[SchedulePlan]:
    """Create today's plans, including next-day events whose first alert falls today."""
    current_time = _ensure_kst(now or _current_time_kst())
    source_events = list(events) if events is not None else _get_today_events(current_time)
    prior_by_instance = {plan.instance_key: plan for plan in prior_plans}
    # An old record has no UID. Never share it between colliding instances.
    raw_counts = Counter((e.legacy_event_id or e.event_id, e.start_time) for e in source_events)
    decisions = build_departure_decisions(source_events, now=current_time)
    plans: list[SchedulePlan] = []
    for decision in decisions:
        travel_minutes, trusted_minutes, is_estimated = _stable_transit_minutes(
            decision, prior_by_instance.get(decision.event.instance_key)
        )
        departure_time = decision.event.start_time - timedelta(
            minutes=travel_minutes + decision.buffer_minutes
        )
        occasion = classify_occasion(decision.event, settings)
        stages = _build_stages(occasion, departure_time, settings)
        start_date = _ensure_kst(decision.event.start_time).date()
        today = current_time.date()
        if start_date != today:
            if start_date != today + timedelta(days=1):
                continue
            first_alert = min([departure_time, *(stage.alert_time for stage in stages)])
            if _ensure_kst(first_alert).date() != today:
                continue
        plans.append(
            SchedulePlan(
                event_id=decision.event.event_id,
                legacy_event_id=(
                    decision.event.legacy_event_id
                    if raw_counts[decision.event.legacy_event_id, decision.event.start_time] == 1
                    else None
                ),
                summary=decision.event.summary,
                location=decision.event.location,
                event_start=decision.event.start_time,
                travel_minutes=travel_minutes,
                is_estimated=is_estimated,
                departure_time=departure_time,
                prep_alert_time=None,
                transport_mode=decision.transport_mode,
                provider=decision.provider,
                buffer_minutes=decision.buffer_minutes,
                occasion=occasion,
                stages=stages,
                travel_source=decision.travel_source,
                trusted_travel_minutes=trusted_minutes,
                route_guide=decision.route_guide,
                current_travel_minutes=(
                    decision.travel_minutes
                    if decision.travel_source == "api" and not decision.is_estimated
                    else None
                ),
                event_end=decision.event.end_time,
            )
        )

    plans.sort(key=lambda item: item.departure_time)
    return plans


def _is_transit_outlier(value: int, baseline: int) -> bool:
    return (
        value > baseline * _TRANSIT_OUTLIER_RATIO
        and value > baseline + _TRANSIT_OUTLIER_MARGIN_MINUTES
    )


def _log_transit_guard(
    action: str, new: int, trusted: int | None, event_id: str
) -> None:
    event_hash = hashlib.sha1(event_id.encode("utf-8")).hexdigest()[:8]
    trusted_label = "none" if trusted is None else str(trusted)
    print(
        f"[smart-departure] transit-guard: action={action} new={new} "
        f"trusted={trusted_label} event={event_hash}",
        file=sys.stderr,
    )


def _stable_transit_minutes(
    decision: DepartureDecision, prior: SchedulePlan | None
) -> tuple[int, int | None, bool]:
    if decision.transport_mode != "transit":
        return decision.travel_minutes, None, decision.is_estimated

    same_trip = (
        prior is not None
        and prior.event_start == decision.event.start_time
        and prior.location == decision.event.location
        and prior.transport_mode == decision.transport_mode
        and prior.provider == decision.provider
    )
    trusted = prior.trusted_travel_minutes if same_trip else None
    estimated = decision.is_estimated or decision.travel_source != "api"
    fallback_minutes: int | None = None
    if decision.travel_source == "api" and not decision.is_estimated:
        new = decision.travel_minutes
        if trusted is None:
            if new > _TRANSIT_FIRST_LOOKUP_CAP_MINUTES:
                _log_transit_guard("capped", new, trusted, decision.event.event_id)
                estimated = True
                fallback_minutes = _DEFAULT_TRAVEL_TIME_MINUTES
            else:
                trusted = new
        elif _is_transit_outlier(new, trusted):
            # 튄 값은 trusted에 반영하지 않는다
            _log_transit_guard("rejected", new, trusted, decision.event.event_id)
        elif _is_transit_outlier(trusted, new):
            _log_transit_guard("recovered", new, trusted, decision.event.event_id)
            trusted = new  # 이미 고정된 비정상 trusted 복구
        else:
            trusted = max(trusted, new)

    if trusted is not None:
        effective = trusted
    elif fallback_minutes is not None:
        effective = fallback_minutes
    else:
        effective = decision.travel_minutes
    return effective, trusted, estimated


def get_due_alerts(
    plans: Iterable[SchedulePlan],
    settings: dict[str, Any],
    now: datetime | None = None,
) -> list[ScheduledAlert]:
    """Return deliverable alerts, keeping only the latest missed prep stage."""
    candidates = get_alert_candidates(plans, settings=settings, now=now)
    selected, _ = select_latest_prep_alerts(candidates, now=now)
    return selected


def get_alert_candidates(
    plans: Iterable[SchedulePlan],
    settings: dict[str, Any],
    now: datetime | None = None,
) -> list[ScheduledAlert]:
    """Return on-time and catch-up alert candidates before dedup selection."""
    current_time = _ensure_kst(now or _current_time_kst())

    candidates: list[ScheduledAlert] = []
    for plan in plans:
        for stage in _get_prep_stages(plan):
            alert = ScheduledAlert(
                alert_type="prep", alert_time=stage.alert_time, plan=plan,
                stage_id=stage.stage_id, stage_label=stage.label,
            )
            classification = classify_alert(alert, current_time, settings)
            if classification in {"on_time", "catch_up"}:
                candidates.append(
                    ScheduledAlert(
                        alert_type=alert.alert_type,
                        alert_time=alert.alert_time,
                        plan=alert.plan,
                        classification=classification,
                        evaluated_at=current_time,
                        stage_id=alert.stage_id,
                        stage_label=alert.stage_label,
                    )
                )

        alert = ScheduledAlert(alert_type="departure", alert_time=plan.departure_time, plan=plan)
        classification = classify_alert(alert, current_time, settings)
        if classification in {"on_time", "catch_up"}:
            candidates.append(
                ScheduledAlert(
                    alert_type=alert.alert_type,
                    alert_time=alert.alert_time,
                    plan=alert.plan,
                    classification=classification,
                    evaluated_at=current_time,
                )
            )

    candidates.sort(key=lambda item: item.alert_time)
    return candidates


def get_departure_update_candidates(
    plans: Iterable[SchedulePlan],
    settings: dict[str, Any],
    now: datetime | None = None,
) -> list[ScheduledAlert]:
    """Return one-shot correction candidates for already-sent departure alerts."""
    current_time = _ensure_kst(now or _current_time_kst())
    threshold = timedelta(minutes=_DEPARTURE_UPDATE_THRESHOLD_MINUTES)
    candidates: list[ScheduledAlert] = []
    for plan in plans:
        if current_time >= plan.event_start:
            continue
        sent_alert = ScheduledAlert("departure", plan.departure_time, plan)
        previous = get_sent_departure_time(sent_alert, now=current_time)
        if previous is None:
            continue
        previous = _ensure_kst(previous)
        if _ensure_kst(plan.departure_time) > previous - threshold:
            continue
        candidates.append(
            ScheduledAlert(
                alert_type="departure_update",
                alert_time=plan.departure_time,
                plan=plan,
                classification="on_time",
                evaluated_at=current_time,
                previous_departure_time=previous,
            )
        )
    candidates.sort(key=lambda item: item.alert_time)
    return candidates


def classify_alert(
    alert: ScheduledAlert,
    now: datetime,
    settings: dict[str, Any],
) -> str:
    """Classify an alert relative to its on-time window and catch-up expiry."""
    current_time = _ensure_kst(now)
    target_time = _ensure_kst(alert.alert_time)
    window_minutes = int(settings.get("schedule", {}).get("alert_window_minutes", 0))
    window_delta = timedelta(minutes=window_minutes)
    on_time_start = target_time - window_delta
    on_time_end = target_time + window_delta
    departure_catchup_minutes = int(
        settings.get("schedule", {}).get("departure_catchup_minutes", 45)
    )
    expiry = (
        alert.plan.departure_time
        if alert.alert_type == "prep"
        else max(
            alert.plan.departure_time + timedelta(minutes=departure_catchup_minutes),
            alert.plan.event_start,
        )
    )

    if current_time < on_time_start:
        return "pending"
    if current_time <= on_time_end:
        return "on_time"
    if current_time <= expiry:
        return "catch_up"
    return "expired"


def select_latest_prep_alerts(
    alerts: Iterable[ScheduledAlert],
    now: datetime | None = None,
) -> tuple[list[ScheduledAlert], list[ScheduledAlert]]:
    """Select the latest eligible prep per event and seal older prep stages.

    Seal all prep alerts once the event reaches its departure time.
    Without an evaluation time, keep the latest prep per event.
    """
    alerts_list = list(alerts)
    selected: list[ScheduledAlert] = [alert for alert in alerts_list if alert.alert_type != "prep"]
    sealed: list[ScheduledAlert] = []

    prep_by_event: dict[tuple[str, datetime], list[ScheduledAlert]] = {}
    for alert in alerts_list:
        if alert.alert_type == "prep":
            prep_by_event.setdefault(alert.plan.instance_key, []).append(alert)

    for event_alerts in prep_by_event.values():
        eligible = []
        for alert in event_alerts:
            current_time = now if now is not None else alert.evaluated_at
            if current_time is not None and _ensure_kst(current_time) >= _ensure_kst(alert.plan.departure_time):
                sealed.append(alert)
            else:
                eligible.append(alert)

        if not eligible:
            continue
        latest = max(eligible, key=lambda item: item.alert_time)
        selected.append(latest)
        sealed.extend(alert for alert in eligible if alert is not latest)

    selected.sort(key=lambda item: item.alert_time)
    sealed.sort(key=lambda item: item.alert_time)
    return selected, sealed


def classify_occasion(event: CalendarEvent, settings: dict[str, Any]) -> str:
    profiles = settings.get("prep_profiles", {})
    override = event.occasion_override
    if override in profiles:
        return override
    for name in ("interview", "formal", "semi_formal", "travel", "sports"):
        keywords = profiles.get(name, {}).get("keywords", [])
        if any(str(keyword).casefold() in event.summary.casefold() for keyword in keywords):
            return name
    return "casual"


def _build_stages(
    occasion: str, departure_time: datetime, settings: dict[str, Any]
) -> tuple[PrepStage, ...]:
    raw_stages = settings.get("prep_profiles", {}).get(occasion, {}).get("stages", [])
    stages: list[PrepStage] = []
    seen_labels: set[str] = set()
    for raw in raw_stages:
        label = str(raw["label"]).strip()
        minutes = int(raw["minutes_before_departure"])
        if not label or label in seen_labels or minutes < 0:
            raise ValueError(f"Invalid prep stage in profile {occasion}")
        seen_labels.add(label)
        if minutes > 0:
            stages.append(PrepStage(label, departure_time - timedelta(minutes=minutes)))
    return tuple(sorted(stages, key=lambda stage: stage.alert_time))


def _get_prep_stages(plan: SchedulePlan) -> list[PrepStage]:
    if plan.stages:
        return list(plan.stages)
    return [PrepStage("준비 시작", plan.prep_alert_time)] if plan.prep_alert_time else []


def _get_today_events(current_time: datetime) -> list[CalendarEvent]:
    # 다음 날 전체를 조회하고 최초 알림 날짜는 계획 생성 시 확인한다.
    end_of_day = datetime.combine(
        current_time.date() + timedelta(days=2),
        time.min,
        tzinfo=KST,
    )
    remaining_seconds = max(0, int((end_of_day - current_time).total_seconds()))
    remaining_hours = max(1, int((remaining_seconds + 3599) / 3600))
    return get_upcoming_events(lookahead_hours=remaining_hours)


def _load_schedule_snapshot() -> dict[str, Any]:
    try:
        with SCHEDULE_TODAY_PATH.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except FileNotFoundError:
        return {}
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError, OSError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _has_plan_in_recheck_window(
    plans: Iterable[SchedulePlan],
    now: datetime,
    settings: dict[str, Any],
) -> bool:
    """True if any plan is near departure, so the travel time should be re-fetched."""
    window = int(settings.get("schedule", {}).get("alert_window_minutes", 0))
    now = _ensure_kst(now)
    for plan in plans:
        if now >= _ensure_kst(plan.event_start):
            continue
        departure = _ensure_kst(plan.departure_time)
        start = departure - timedelta(minutes=window + _DEPARTURE_RECHECK_LEAD_MINUTES)
        end = departure + timedelta(minutes=window)
        if start <= now <= end:
            return True
    return False


def _snapshot_is_fresh(
    snapshot: dict[str, Any],
    now: datetime,
    ttl_minutes: int,
) -> bool:
    if ttl_minutes <= 0 or snapshot.get("date") != now.date().isoformat() or snapshot.get("version") != SNAPSHOT_VERSION:
        return False

    built_at = snapshot.get("built_at")
    if not isinstance(built_at, str):
        return False

    try:
        built_at_time = _parse_datetime(built_at)
    except ValueError:
        return False

    age = now - built_at_time
    return timedelta(0) <= age <= timedelta(minutes=ttl_minutes)


def _save_schedule_snapshot(built_at: datetime, plans: list[SchedulePlan]) -> None:
    payload = {
        "version": SNAPSHOT_VERSION,
        "date": built_at.date().isoformat(),
        "built_at": built_at.isoformat(),
        "plans": [_serialize_plan(plan) for plan in plans],
    }
    tmp_path = SCHEDULE_TODAY_PATH.with_suffix(".json.tmp")
    try:
        SCHEDULE_TODAY_PATH.parent.mkdir(parents=True, exist_ok=True)
        with tmp_path.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        tmp_path.replace(SCHEDULE_TODAY_PATH)
    except OSError as exc:
        # 스냅샷은 부가 기능이다. 계산한 일정으로 알림을 계속 처리한다.
        # 개인정보 보호를 위해 예외 클래스 이름만 남긴다.
        print(f"schedule snapshot write failed: {type(exc).__name__}", file=sys.stderr)
        try:
            tmp_path.unlink()
        except OSError:
            pass


def _serialize_plan(plan: SchedulePlan) -> dict[str, Any]:
    payload = asdict(plan)
    # Route instructions are transient Google Maps content, not snapshot data.
    payload.pop("route_guide")
    payload["event_start"] = plan.event_start.isoformat()
    payload["event_end"] = plan.event_end.isoformat() if plan.event_end else None
    payload["departure_time"] = plan.departure_time.isoformat()
    payload.pop("prep_alert_time")
    payload["stages"] = [
        {
            "label": stage.label,
            "alert_time": stage.alert_time.isoformat(),
            "alert_key": ScheduledAlert("prep", stage.alert_time, plan, stage_id=stage.stage_id).dedup_key,
        }
        for stage in plan.stages
    ] + [{
        "label": "출발",
        "alert_time": plan.departure_time.isoformat(),
        "alert_key": ScheduledAlert("departure", plan.departure_time, plan).dedup_key,
    }]
    return payload


def _deserialize_plans(raw_plans: Any) -> list[SchedulePlan]:
    if not isinstance(raw_plans, list):
        raise TypeError("Snapshot plans must be a list")

    plans: list[SchedulePlan] = []
    for raw_plan in raw_plans:
        if not isinstance(raw_plan, dict):
            raise TypeError("Snapshot plan must be an object")

        for key in (
            "event_id", "summary", "location", "event_start", "departure_time",
            "transport_mode", "provider",
        ):
            if not isinstance(raw_plan[key], str):
                raise TypeError("Invalid snapshot plan string")
        occasion = raw_plan.get("occasion", "casual")
        travel_source = raw_plan.get("travel_source", "api")
        if not isinstance(occasion, str) or not isinstance(travel_source, str):
            raise TypeError("Invalid snapshot plan string")

        for key in ("travel_minutes", "buffer_minutes"):
            if type(raw_plan[key]) is not int:
                raise TypeError("Invalid snapshot plan minutes")
        for key in ("trusted_travel_minutes", "current_travel_minutes"):
            value = raw_plan.get(key)
            if value is not None and type(value) is not int:
                raise TypeError("Invalid snapshot plan minutes")
        if not isinstance(raw_plan["is_estimated"], bool):
            raise TypeError("Invalid snapshot plan boolean")

        event_end = raw_plan.get("event_end")
        if event_end is not None and not isinstance(event_end, str):
            raise TypeError("Invalid snapshot plan end time")

        raw_stages = raw_plan.get("stages", [])
        if not isinstance(raw_stages, list):
            raise TypeError("Snapshot stages must be a list")
        stages = []
        for stage in raw_stages:
            if not isinstance(stage, dict) or not isinstance(stage.get("label"), str):
                raise TypeError("Invalid snapshot stage label")
            if stage["label"] == "출발":
                continue
            alert_time = stage["alert_time"]
            if not isinstance(alert_time, str):
                raise TypeError("Invalid snapshot stage time")
            stages.append(PrepStage(stage["label"], _parse_datetime(alert_time)))

        plans.append(
            SchedulePlan(
                event_id=raw_plan["event_id"],
                legacy_event_id=raw_plan.get("legacy_event_id"),
                summary=raw_plan["summary"],
                location=raw_plan["location"],
                event_start=_parse_datetime(raw_plan["event_start"]),
                travel_minutes=raw_plan["travel_minutes"],
                is_estimated=raw_plan["is_estimated"],
                departure_time=_parse_datetime(raw_plan["departure_time"]),
                prep_alert_time=None,
                transport_mode=raw_plan["transport_mode"],
                provider=raw_plan["provider"],
                buffer_minutes=raw_plan["buffer_minutes"],
                occasion=occasion,
                stages=tuple(stages),
                travel_source=travel_source,
                trusted_travel_minutes=raw_plan.get("trusted_travel_minutes"),
                current_travel_minutes=raw_plan.get("current_travel_minutes"),
                event_end=_parse_datetime(event_end) if event_end is not None else None,
            )
        )
    return plans


def _current_time_kst() -> datetime:
    return datetime.now(tz=KST)


def _ensure_kst(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=KST)
    return value.astimezone(KST)


def _parse_datetime(value: str) -> datetime:
    return _ensure_kst(datetime.fromisoformat(value.replace("Z", "+00:00")))
