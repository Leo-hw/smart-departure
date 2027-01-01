"""Notification routing and delivery."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from core.departure_engine import DepartureDecision
from core.pca import (
    PCA_DEFAULT_TOPIC,
    PCA_TOTAL_BUDGET_SECONDS,
    context_from_summary,
    pca_allow,
    pca_enabled,
    pca_sent,
)
from core.privacy import safe_exception_label
from core.route_guide import RouteGuide
from core.scheduler import SchedulePlan, ScheduledAlert
from shared.config.runtime_config import get_enabled_channels, load_settings

CHANNEL_LABELS = {
    "discord": "Discord",
    "telegram": "Telegram",
}

DISCORD_CONTENT_LIMIT = 2000

TRANSPORT_LABELS = {
    "transit": "대중교통",
    "driving": "자동차",
    "walking": "도보",
}


@dataclass(frozen=True)
class NotificationDelivery:
    channel: str
    event_id: str
    success: bool
    error: str | None = None
    dedup_key: str | None = None
    message_id: str | None = None
    discord_channel_id: str | None = None
    outfit_attached: bool = False


@dataclass(frozen=True)
class PlainTextAlert:
    event_id: str
    dedup_key: str
    event_start: datetime
    text: str
    legacy_dedup_key: str | None = None


def send_notifications(
    decisions: Iterable[ScheduledAlert | DepartureDecision | PlainTextAlert],
    settings: dict[str, Any] | None = None,
    extras: dict[str, str] | None = None,
    pca_context: dict[str, dict[str, Any]] | None = None,
    denied: set[str] | None = None,
) -> list[NotificationDelivery]:
    """Send alerts to all enabled channels and collect delivery results."""
    runtime_settings = settings or load_settings()
    enabled_channels = get_enabled_channels(runtime_settings)
    if not enabled_channels:
        return []

    deliveries: list[NotificationDelivery] = []
    pca_deadline: float | None = None
    if pca_enabled():
        try:
            pca_deadline = time.monotonic() + PCA_TOTAL_BUDGET_SECONDS
        except Exception:
            pca_deadline = None
    for decision in decisions:
        if isinstance(decision, PlainTextAlert):
            message = decision.text
        elif isinstance(decision, ScheduledAlert):
            message = format_scheduled_alert_message(decision)
        else:
            message = format_departure_message(decision)
        extra = (extras or {}).get(_extract_dedup_key(decision))
        rec_id: str | None = None
        context_at, sent_summary = context_from_summary(
            (pca_context or {}).get(_extract_dedup_key(decision))
        )
        entity_id = _pca_entity_id(decision, extra) if pca_enabled() else None
        if entity_id is not None:
            allow, rec_id, _reason = pca_allow(
                entity_id, PCA_DEFAULT_TOPIC, deadline=pca_deadline, context_at=context_at
            )
            if allow is False:
                if isinstance(decision, PlainTextAlert):
                    if denied is not None:
                        denied.add(decision.dedup_key)
                    continue
                extra = None  # prep alert still goes out, without the outfit body
                rec_id = None
        separator = "\n\n"
        for channel in enabled_channels:
            channel_extra = extra
            if channel == "discord" and channel_extra:
                remaining = DISCORD_CONTENT_LIMIT - len(message) - len(separator)
                channel_extra = channel_extra[:max(0, remaining)]
            channel_message = message + separator + channel_extra if channel_extra else message
            if channel == "discord" and rec_id:
                delivery = _send_discord(decision, channel_message, runtime_settings, wait=True)
                if (
                    delivery.success
                    and delivery.message_id
                    and delivery.discord_channel_id
                    and (isinstance(decision, PlainTextAlert) or bool(channel_extra))
                ):
                    pca_sent(
                        rec_id,
                        delivery.message_id,
                        delivery.discord_channel_id,
                        PCA_DEFAULT_TOPIC,
                        deadline=pca_deadline,
                        summary=sent_summary,
                    )
            else:
                delivery = _send_channel(channel, decision, channel_message, runtime_settings)
            if channel_extra and not isinstance(decision, PlainTextAlert):
                delivery = replace(delivery, outfit_attached=True)
            deliveries.append(delivery)
    return deliveries


def _pca_entity_id(
    decision: ScheduledAlert | DepartureDecision | PlainTextAlert, extra: str | None
) -> str | None:
    """Return a private, stable PCA entity id for outfit alerts; None for all others."""
    if isinstance(decision, PlainTextAlert):
        if decision.dedup_key.startswith("brief:"):
            return decision.dedup_key
        return None
    if isinstance(decision, ScheduledAlert) and extra:
        digest = hashlib.sha256(decision.dedup_key.encode("utf-8")).hexdigest()[:16]
        return f"outfit-prep:{digest}"
    return None


def format_departure_message(decision: DepartureDecision) -> str:
    """Render a shared departure alert message for older call sites."""
    transport_label = TRANSPORT_LABELS.get(decision.transport_mode, decision.transport_mode)
    estimate_suffix = " (이동 시간 추정)" if decision.is_estimated else ""
    return "\n".join(
        [
            "🚀 출발할 시간이에요!",
            "",
            f"📅 일정: {decision.event.summary}",
            f"📍 장소: {decision.event.location}",
            f"🕐 시작: {decision.event.start_time.strftime('%Y-%m-%d %H:%M')}",
            f"🚌 이동: {transport_label} 약 {decision.travel_minutes}분{estimate_suffix}",
            f"⏰ 출발: {decision.departure_time.strftime('%Y-%m-%d %H:%M')} (버퍼 {decision.buffer_minutes}분)",
        ] + _format_route_guide(decision.route_guide, decision.provider)
    )


def format_scheduled_alert_message(alert: ScheduledAlert) -> str:
    """Render prep/departure messages from scheduled alert plans."""
    transport_label = TRANSPORT_LABELS.get(alert.plan.transport_mode, alert.plan.transport_mode)
    route_summary = (
        f"{transport_label} 약 {alert.plan.travel_minutes}분"
        f"{_travel_basis_suffix(alert.plan)}"
    )
    guide_lines = _format_route_guide(
        alert.plan.route_guide, alert.plan.provider,
        include_board_time=alert.alert_type == "departure",
        earliest_board_time=alert.plan.departure_time,
    )
    late_marker = _format_late_marker(alert)

    if alert.alert_type == "departure_update":
        return _format_departure_update(alert, route_summary, guide_lines)

    if alert.alert_type == "prep":
        lines = [
            "🧳 준비를 시작할 시간이에요!",
            late_marker,
            "",
            f"📅 일정: {alert.plan.summary}",
            f"👔 지금: {alert.stage_label}" if alert.stage_label else None,
            f"🕐 준비 시작: {alert.alert_time.strftime('%Y-%m-%d %H:%M')}",
            f"⏰ 출발 예정: {alert.plan.departure_time.strftime('%Y-%m-%d %H:%M')}",
            f"🧭 경로 요약: {route_summary}",
        ]
        return "\n".join(line for line in lines if line is not None) + (
            "\n" + "\n".join(guide_lines) if guide_lines else ""
        )

    lines = [
        _departure_heading(alert),
        late_marker,
        "",
        f"📅 일정: {alert.plan.summary}",
        f"📍 장소: {alert.plan.location}",
        f"🕐 시작: {alert.plan.event_start.strftime('%Y-%m-%d %H:%M')}",
        f"🚌 이동: {route_summary}",
        f"⏰ 출발: {alert.plan.departure_time.strftime('%Y-%m-%d %H:%M')} (버퍼 {alert.plan.buffer_minutes}분)",
        f"🧭 경로 요약: {route_summary}",
    ]
    return "\n".join(line for line in lines if line is not None) + (
        "\n" + "\n".join(guide_lines) if guide_lines else ""
    )


def _format_departure_update(
    alert: ScheduledAlert, route_summary: str, guide_lines: list[str]
) -> str:
    plan = alert.plan
    now = alert.evaluated_at
    fmt = "%Y-%m-%d %H:%M"
    previous = alert.previous_departure_time
    change = (
        f"⏰ 출발: {previous.strftime(fmt)} → {plan.departure_time.strftime(fmt)}"
        if previous is not None
        else f"⏰ 출발: {plan.departure_time.strftime(fmt)}"
    )
    lines = [
        "🔄 이동 시간이 늘어 출발 시각이 앞당겨졌어요",
        "🚀 새 출발 시각이 지났어요 — 지금 바로 출발하세요!"
        if now is not None and now >= plan.departure_time else None,
        "",
        f"📅 일정: {plan.summary}",
        f"📍 장소: {plan.location}",
        f"🕐 시작: {plan.event_start.strftime(fmt)}",
        change,
        f"🚌 이동: {route_summary}",
    ]
    return "\n".join(line for line in lines if line is not None) + (
        "\n" + "\n".join(guide_lines) if guide_lines else ""
    )


def _format_route_guide(
    guide: RouteGuide | None, provider: str, include_board_time: bool = True,
    earliest_board_time: datetime | None = None,
) -> list[str]:
    if guide is None or not guide.segments:
        return []
    lines = ["🗺️ 이동 경로 (현재 조회 기준, 출발 전 재확인):"]
    early_boarding = include_board_time and earliest_board_time is not None and any(
        (board_time := _parse_board_time(segment.departure_time)) is not None
        and board_time < earliest_board_time
        for segment in guide.segments
        if segment.mode == "transit"
    )
    transit_count = 0
    for segment in guide.segments[:6]:
        if segment.mode == "walk":
            if segment.distance_meters:
                lines.append(f"  • 도보 약 {segment.distance_meters}m")
        elif segment.mode == "transit":
            transfer = "환승 · " if transit_count else ""
            transit_count += 1
            line = _clean_route_text(segment.line) or "대중교통"
            origin = _clean_route_text(segment.origin)
            destination = _clean_route_text(segment.destination)
            path = f"{origin} → {destination}" if origin and destination else origin or destination
            stop_count = f" ({segment.stop_count}정거장)" if segment.stop_count else ""
            board_time = (
                _format_board_time(segment.departure_time)
                if include_board_time and not early_boarding else ""
            )
            lines.append(
                f"  • {transfer}{board_time}{line}: {path}{stop_count}"
                if path else f"  • {transfer}{board_time}{line}"
            )
    if len(guide.segments) > 6:
        lines.append("  • 나머지 구간은 지도 앱에서 확인")
    if early_boarding:
        lines.append("  • 조회된 탑승편이 출발 예정 시각보다 빨라 탑승 시각을 생략했어요. 지도 앱에서 다시 확인하세요.")
    if provider == "google":
        lines.append("경로 정보: Google Maps")
    return lines


def _clean_route_text(value: str | None) -> str:
    return " ".join(value.split())[:60] if isinstance(value, str) else ""


def _format_board_time(value: str | None) -> str:
    parsed = _parse_board_time(value)
    return parsed.strftime("%H:%M ") if parsed else ""


def _parse_board_time(value: str | None) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(ZoneInfo("Asia/Seoul"))
    except (ValueError, OverflowError):
        return None


def _departure_heading(alert: ScheduledAlert) -> str:
    now = alert.evaluated_at or alert.alert_time
    seconds_until = (alert.alert_time - now).total_seconds()
    if seconds_until > 0:
        minutes_until = int((seconds_until + 59) // 60)
        return f"🚀 출발 예정까지 약 {minutes_until}분 남았어요!"
    if seconds_until < 0:
        return "🚀 출발 예정 시각이 지났어요!"
    return "🚀 출발할 시간이에요!"


def _travel_basis_suffix(plan: SchedulePlan) -> str:
    if (
        plan.travel_source == "api"
        and plan.current_travel_minutes is not None
        and plan.travel_minutes > plan.current_travel_minutes
    ):
        return f" (보수적 계획값; 현재 조회 경로 {plan.current_travel_minutes}분)"
    if plan.travel_source == "cache":
        if plan.trusted_travel_minutes is not None:
            return " (현재 조회 불가 · 이전 정상 조회값 유지)"
        return " (현재 조회 불가 · 최근 캐시 사용)"
    if plan.travel_source == "estimate":
        if plan.trusted_travel_minutes is not None:
            return " (현재 조회 불가 · 이전 정상 조회값 유지)"
        return " (현재 조회 불가 · 기본 이동 시간 추정)"
    return " (이동 시간 추정)" if plan.is_estimated else ""


def _format_late_marker(alert: ScheduledAlert) -> str | None:
    now = alert.evaluated_at
    if now is None or now <= alert.alert_time:
        return None
    return (
        "⚠️ 늦었어요 — 원래 "
        f"{alert.alert_time.strftime('%Y-%m-%d %H:%M')} 예정, "
        f"지금 {now.strftime('%Y-%m-%d %H:%M')}"
    )


def _send_channel(
    channel: str,
    decision: ScheduledAlert | DepartureDecision | PlainTextAlert,
    message: str,
    settings: dict[str, Any],
) -> NotificationDelivery:
    if channel == "discord":
        return _send_discord(decision, message, settings)
    if channel == "telegram":
        return _send_telegram(decision, message, settings)
    return NotificationDelivery(
        channel=channel,
        event_id=_extract_event_id(decision),
        success=False,
        error=f"Unsupported notification channel: {channel}",
    )


def _send_discord(
    decision: ScheduledAlert | DepartureDecision | PlainTextAlert,
    message: str,
    settings: dict[str, Any],
    wait: bool = False,
) -> NotificationDelivery:
    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL")
    if wait and webhook_url:
        webhook_url = _with_wait_param(webhook_url)
    username = str(settings.get("notification", {}).get("discord", {}).get("username", "smart-departure"))
    payload = {
        "content": message[:DISCORD_CONTENT_LIMIT],
        "username": username,
    }
    return _post_json(
        url=webhook_url,
        payload=payload,
        channel="discord",
        event_id=_extract_event_id(decision),
        dedup_key=_extract_dedup_key(decision),
        read_ids=wait,
    )


def _with_wait_param(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True) if k != "wait"]
    query.append(("wait", "true"))
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))


def _read_discord_ids(response: Any) -> tuple[str | None, str | None]:
    """Best-effort parse of Discord's wait=true body; never raises."""
    try:
        body = json.loads(response.read().decode("utf-8"))
        if not isinstance(body, dict):
            return None, None
        ids = []
        for key in ("id", "channel_id"):
            value = body.get(key)
            ids.append(value if isinstance(value, str) and value else None)
        return ids[0], ids[1]
    except Exception:
        return None, None


def _send_telegram(
    decision: ScheduledAlert | DepartureDecision | PlainTextAlert,
    message: str,
    settings: dict[str, Any],
) -> NotificationDelivery:
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    parse_mode = str(settings.get("notification", {}).get("telegram", {}).get("parse_mode", "Markdown"))
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage" if bot_token else None
    payload = {
        "chat_id": chat_id,
        "text": message,
        "parse_mode": parse_mode,
    }
    return _post_json(
        url=url,
        payload=payload,
        channel="telegram",
        event_id=_extract_event_id(decision),
        dedup_key=_extract_dedup_key(decision),
    )


def _post_json(
    url: str | None,
    payload: dict[str, Any],
    channel: str,
    event_id: str,
    dedup_key: str | None = None,
    read_ids: bool = False,
) -> NotificationDelivery:
    if not url:
        return NotificationDelivery(
            channel=channel,
            event_id=event_id,
            success=False,
            error=f"{CHANNEL_LABELS.get(channel, channel)} configuration is missing",
            dedup_key=dedup_key,
        )

    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "smart-departure/1.0 (+https://github.com/Leo-hw/smart-departure)",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            status_code = getattr(response, "status", 200)
            if 200 <= status_code < 300:
                error = None
                if channel == "telegram":
                    try:
                        body = json.loads(response.read().decode("utf-8"))
                    except (ValueError, RecursionError, http.client.IncompleteRead):
                        error = "Telegram returned an invalid response"
                    else:
                        ok = body.get("ok") if isinstance(body, dict) else None
                        if ok is False:
                            error = "Telegram rejected the message"
                        elif ok is not True:
                            error = "Telegram returned an invalid response"
                message_id = discord_channel_id = None
                if read_ids and channel == "discord" and error is None and status_code != 204:
                    message_id, discord_channel_id = _read_discord_ids(response)
                return NotificationDelivery(
                    channel=channel,
                    event_id=event_id,
                    success=error is None,
                    error=error,
                    dedup_key=dedup_key,
                    message_id=message_id,
                    discord_channel_id=discord_channel_id,
                )
            return NotificationDelivery(
                channel=channel,
                event_id=event_id,
                success=False,
                error=f"{CHANNEL_LABELS.get(channel, channel)} returned status {status_code}",
                dedup_key=dedup_key,
            )
    except urllib.error.HTTPError as exc:
        return NotificationDelivery(
            channel=channel,
            event_id=event_id,
            success=False,
            error=f"{CHANNEL_LABELS.get(channel, channel)} returned status {exc.code}",
            dedup_key=dedup_key,
        )
    except (urllib.error.URLError, OSError, http.client.BadStatusLine, http.client.LineTooLong) as exc:
        return NotificationDelivery(
            channel=channel,
            event_id=event_id,
            success=False,
            error=(
                f"{CHANNEL_LABELS.get(channel, channel)} request failed: "
                f"{safe_exception_label(exc)}"
            ),
            dedup_key=dedup_key,
        )


def send_failure_notification(
    exc: Exception,
    settings: dict[str, Any] | None = None,
) -> NotificationDelivery:
    """Send an execution failure directly to Discord without dedup or recursion."""
    username = str(
        (settings or {}).get("notification", {}).get("discord", {}).get(
            "username", "smart-departure"
        )
    )
    return _post_json(
        url=os.environ.get("DISCORD_WEBHOOK_URL"),
        payload={
            "content": (
                "[smart-departure] 실행 실패: "
                f"{safe_exception_label(exc)}"
            ),
            "username": username,
        },
        channel="discord",
        event_id="runtime-error",
    )


def send_record_failure_warning(
    exc: Exception,
    settings: dict[str, Any] | None = None,
) -> NotificationDelivery:
    """Warn via Discord that delivery records could not be written (class name only)."""
    username = str(
        (settings or {}).get("notification", {}).get("discord", {}).get(
            "username", "smart-departure"
        )
    )
    return _post_json(
        url=os.environ.get("DISCORD_WEBHOOK_URL"),
        payload={
            "content": (
                "[smart-departure] 경고: 발송 기록 저장 실패"
                f"({safe_exception_label(exc)}) — 같은 알림이 반복될 수 있습니다"
            ),
            "username": username,
        },
        channel="discord",
        event_id="record-write-warning",
    )


def send_telegram_alert(decision: DepartureDecision) -> NotificationDelivery:
    """Backward-compatible single-channel Telegram sender."""
    return _send_telegram(decision, format_departure_message(decision), load_settings())


def _extract_event_id(decision: ScheduledAlert | DepartureDecision | PlainTextAlert) -> str:
    if isinstance(decision, PlainTextAlert):
        return decision.event_id
    if isinstance(decision, ScheduledAlert):
        return decision.plan.event_id
    return decision.event.event_id


def _extract_dedup_key(decision: ScheduledAlert | DepartureDecision | PlainTextAlert) -> str:
    if isinstance(decision, PlainTextAlert):
        return decision.dedup_key
    if isinstance(decision, ScheduledAlert):
        return decision.dedup_key
    return decision.event.event_id
