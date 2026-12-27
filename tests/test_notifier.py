from __future__ import annotations

import http.client
import json
import os
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import main
from core.departure_engine import DepartureDecision
from core.notifier import (
    NotificationDelivery,
    send_record_failure_warning,
    PlainTextAlert,
    format_departure_message,
    format_scheduled_alert_message,
    send_failure_notification,
    send_notifications,
)
from core.calendar_service import CalendarEvent
from core.scheduler import SchedulePlan, ScheduledAlert
from core.route_guide import RouteGuide, RouteSegment

KST = ZoneInfo("Asia/Seoul")


class _FakeResponse:
    def __init__(self, status: int = 204, body: bytes = b""):
        self.status = status
        self.body = body

    def read(self) -> bytes:
        if self.status == 204:
            raise AssertionError("HTTP 204 response body must not be read")
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return None


class _InterruptedTelegramResponse(_FakeResponse):
    def __init__(self):
        super().__init__(status=200)

    def read(self) -> bytes:
        raise http.client.IncompleteRead(b"SYNTHETIC_PARTIAL_MARKER", 10)


class NotifierTests(unittest.TestCase):
    def setUp(self):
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

    def test_format_departure_message_contains_core_fields(self):
        message = format_departure_message(self.decision)
        self.assertIn("출발할 시간이에요", message)
        self.assertIn("스터디 모임", message)
        self.assertIn("강남구 역삼동 OO카페", message)
        self.assertIn("대중교통 약 35분", message)
        self.assertIn("버퍼 10분", message)

    def test_route_guide_is_shown_with_provider_attribution(self):
        guide = RouteGuide((
            RouteSegment("walk", distance_meters=200),
            RouteSegment(
                "transit", line="2호선", origin="강남역", destination="시청역",
                stop_count=8, departure_time="2026-04-16T05:30:00Z",
            ),
            RouteSegment(
                "transit", line="1호선", origin="시청역", destination="서울역",
                stop_count=1, departure_time="2026-04-16T05:48:00Z",
            ),
        ))
        decision = replace(self.decision, route_guide=guide)
        message = format_departure_message(decision)
        self.assertIn("도보 약 200m", message)
        self.assertIn("14:30 2호선: 강남역 → 시청역 (8정거장)", message)
        self.assertIn("환승 · 14:48 1호선: 시청역 → 서울역", message)
        self.assertIn("경로 정보: Google Maps", message)

        plan = SchedulePlan(
            event_id="event-1", summary="스터디 모임", location="강남",
            event_start=decision.event.start_time, travel_minutes=35,
            is_estimated=False, departure_time=decision.departure_time,
            prep_alert_time=None, transport_mode="transit", provider="google",
            buffer_minutes=10, route_guide=guide,
        )
        for alert_type in ("prep", "departure"):
            with self.subTest(alert_type=alert_type):
                alert = ScheduledAlert(alert_type, decision.departure_time, plan)
                text = format_scheduled_alert_message(alert)
                self.assertIn("강남역 → 시청역", text)
                self.assertIn("경로 정보: Google Maps", text)
                if alert_type == "prep":
                    self.assertNotIn("14:30 2호선", text)
                else:
                    self.assertIn("14:30 2호선", text)

    def test_format_scheduled_alert_message_supports_prep_and_departure(self):
        plan = SchedulePlan(
            event_id="event-1",
            summary="스터디 모임",
            location="강남구 역삼동 OO카페",
            event_start=datetime(2026, 4, 16, 15, 0, tzinfo=KST),
            travel_minutes=35,
            is_estimated=True,
            departure_time=datetime(2026, 4, 16, 14, 15, tzinfo=KST),
            prep_alert_time=datetime(2026, 4, 16, 13, 15, tzinfo=KST),
            transport_mode="transit",
            provider="google",
            buffer_minutes=10,
        )
        prep_alert = ScheduledAlert(alert_type="prep", alert_time=plan.prep_alert_time, plan=plan)
        departure_alert = ScheduledAlert(alert_type="departure", alert_time=plan.departure_time, plan=plan)

        prep_message = format_scheduled_alert_message(prep_alert)
        departure_message = format_scheduled_alert_message(departure_alert)

        self.assertIn("준비를 시작할 시간", prep_message)
        self.assertIn("출발 예정", prep_message)
        self.assertIn("(이동 시간 추정)", prep_message)
        self.assertIn("출발할 시간", departure_message)
        self.assertIn("강남구 역삼동 OO카페", departure_message)
        self.assertIn("경로 요약", departure_message)

    def _update_alert(self, now, travel=60):
        plan = SchedulePlan(
            event_id="event-1", summary="스터디 모임", location="강남구 역삼동 OO카페",
            event_start=datetime(2026, 4, 16, 15, 0, tzinfo=KST), travel_minutes=travel,
            is_estimated=False, departure_time=datetime(2026, 4, 16, 13, 50, tzinfo=KST),
            prep_alert_time=None, transport_mode="transit", provider="google",
            buffer_minutes=10,
        )
        return ScheduledAlert(
            "departure_update", plan.departure_time, plan, evaluated_at=now,
            previous_departure_time=datetime(2026, 4, 16, 14, 0, tzinfo=KST),
        )

    def test_departure_update_message_shows_old_and_new_departure(self):
        text = format_scheduled_alert_message(
            self._update_alert(datetime(2026, 4, 16, 13, 30, tzinfo=KST))
        )
        self.assertIn("이동 시간이 늘어 출발 시각이 앞당겨졌어요", text)
        self.assertIn("2026-04-16 14:00 → 2026-04-16 13:50", text)
        self.assertIn("약 60분", text)
        self.assertNotIn("남았어요", text)
        self.assertNotIn("지금 바로 출발", text)
        self.assertLess(len(text), 2000)

    def test_departure_update_message_when_new_departure_already_passed(self):
        text = format_scheduled_alert_message(
            self._update_alert(datetime(2026, 4, 16, 13, 55, tzinfo=KST))
        )
        self.assertIn("지금 바로 출발", text)
        self.assertNotIn("남았어요", text)

    def test_prep_stage_message_names_action(self):
        plan = SchedulePlan(
            event_id="event-1", summary="면접", location="강남",
            event_start=datetime(2026, 4, 16, 15, 0, tzinfo=KST),
            travel_minutes=35, is_estimated=False,
            departure_time=datetime(2026, 4, 16, 14, 15, tzinfo=KST),
            prep_alert_time=None, transport_mode="transit", provider="google", buffer_minutes=10,
        )
        alert = ScheduledAlert("prep", datetime(2026, 4, 16, 12, 15, tzinfo=KST), plan,
            stage_id="샤워 & 준비 시작", stage_label="샤워 & 준비 시작")
        self.assertIn("지금: 샤워 & 준비 시작", format_scheduled_alert_message(alert))

    def test_format_scheduled_alert_message_marks_catch_up(self):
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
        alert = ScheduledAlert(
            alert_type="prep",
            alert_time=plan.prep_alert_time,
            plan=plan,
            classification="catch_up",
            evaluated_at=datetime(2026, 4, 16, 13, 40, tzinfo=KST),
        )

        message = format_scheduled_alert_message(alert)

        self.assertIn("⚠️ 늦었어요 — 원래 2026-04-16 13:15 예정, 지금 2026-04-16 13:40", message)

    def test_departure_copy_distinguishes_early_exact_and_late_delivery(self):
        plan = SchedulePlan(
            event_id="event-1", summary="스터디", location="강남",
            event_start=self.decision.event.start_time, travel_minutes=35,
            is_estimated=False, departure_time=self.decision.departure_time,
            prep_alert_time=None, transport_mode="transit", provider="google",
            buffer_minutes=10,
        )
        departure = plan.departure_time
        cases = (
            (departure - timedelta(minutes=13), "출발 예정까지 약 13분", "늦었어요", False),
            (departure, "출발할 시간이에요", "늦었어요", False),
            (departure + timedelta(minutes=5), "출발 예정 시각이 지났어요", "늦었어요", True),
        )
        for evaluated_at, heading, marker, has_marker in cases:
            with self.subTest(evaluated_at=evaluated_at):
                alert = ScheduledAlert("departure", departure, plan, evaluated_at=evaluated_at)
                message = format_scheduled_alert_message(alert)
                self.assertIn(heading, message)
                self.assertEqual(marker in message, has_marker)

    def test_conservative_minutes_are_not_called_api_estimate(self):
        plan = SchedulePlan(
            event_id="event-1", summary="스터디", location="강남",
            event_start=self.decision.event.start_time, travel_minutes=35,
            is_estimated=False, departure_time=self.decision.departure_time,
            prep_alert_time=None, transport_mode="transit", provider="google",
            buffer_minutes=10, current_travel_minutes=28,
        )
        for alert_type in ("prep", "departure"):
            with self.subTest(alert_type=alert_type):
                message = format_scheduled_alert_message(
                    ScheduledAlert(alert_type, plan.departure_time, plan)
                )
                self.assertIn("보수적 계획값; 현재 조회 경로 28분", message)
                self.assertNotIn("이동 시간 추정", message)

    def test_fallback_copy_distinguishes_cache_and_default_estimate(self):
        plan = SchedulePlan(
            event_id="event-1", summary="스터디", location="강남",
            event_start=self.decision.event.start_time, travel_minutes=35,
            is_estimated=True, departure_time=self.decision.departure_time,
            prep_alert_time=None, transport_mode="transit", provider="google",
            buffer_minutes=10,
        )
        cases = (
            ("cache", None, "최근 캐시 사용"),
            ("estimate", None, "기본 이동 시간 추정"),
            ("cache", 35, "이전 정상 조회값 유지"),
            ("estimate", 35, "이전 정상 조회값 유지"),
        )
        for source, trusted, expected in cases:
            with self.subTest(source=source, trusted=trusted):
                changed = replace(plan, travel_source=source, trusted_travel_minutes=trusted)
                message = format_scheduled_alert_message(
                    ScheduledAlert("departure", changed.departure_time, changed)
                )
                self.assertIn(expected, message)

    def _departure_alert(self, name, segments):
        plan = SchedulePlan(
            event_id=name, summary=name, location="테스트 장소",
            event_start=self.decision.event.start_time, travel_minutes=35,
            is_estimated=False, departure_time=self.decision.departure_time,
            prep_alert_time=None, transport_mode="transit", provider="google",
            buffer_minutes=10, route_guide=RouteGuide(segments),
        )
        return ScheduledAlert("departure", plan.departure_time, plan)

    def test_invalid_board_time_omits_only_affected_segment_time(self):
        for value in (12345, {"bad": 1}, ["bad"], "", "invalid", "2026-04-16T05:30:00",
                      "9999-12-31T23:59:59+00:00", "0001-01-01T00:00:00+14:00"):
            with self.subTest(value=value):
                alert = self._departure_alert("혼합 일정", (
                    RouteSegment("transit", line="A선", origin="가역", destination="나역",
                                 departure_time=value),
                    RouteSegment("transit", line="B선", origin="나역", destination="다역",
                                 departure_time="2026-04-16T05:30:00Z"),
                ))
                message = format_scheduled_alert_message(alert)
                self.assertIn("• A선: 가역 → 나역", message)
                self.assertIn("환승 · 14:30 B선: 나역 → 다역", message)
                self.assertIn("대중교통 약 35분", message)
                self.assertIn("경로 정보: Google Maps", message)
                self.assertNotIn("탑승 시각을 생략", message)
                if value:
                    self.assertNotIn(str(value), message)

    def test_send_notifications_continues_after_invalid_board_time(self):
        settings = {"notification": {"enabled_channels": ["discord"]}}
        second = self._departure_alert("일정 B", (
            RouteSegment("transit", line="B선", departure_time="2026-04-16T05:30:00Z"),
        ))
        for value in (12345, {"bad": 1}, ["bad"]):
            with self.subTest(value=value):
                first = self._departure_alert("일정 A", (
                    RouteSegment("transit", line="A선", departure_time=value),
                ))
                with patch.dict(os.environ, {"DISCORD_WEBHOOK_URL": "https://discord.test/webhook"},
                                clear=True), patch("core.notifier.pca_enabled", return_value=False), patch(
                    "core.notifier.urllib.request.urlopen", return_value=_FakeResponse()
                ) as post:
                    results = send_notifications([first, second], settings=settings)

                self.assertEqual([result.success for result in results], [True, True])
                self.assertEqual(post.call_count, 2)
                messages = [json.loads(call.args[0].data)["content"] for call in post.call_args_list]
                self.assertIn("일정 A", messages[0])
                self.assertIn("• A선", messages[0])
                self.assertIn("일정 B", messages[1])
                self.assertIn("14:30 B선", messages[1])

    def test_boarding_before_planned_departure_is_not_presented_as_catchable(self):
        guide = RouteGuide((
            RouteSegment("transit", line="2호선", origin="합정", destination="구로디지털단지",
                         departure_time="2026-04-16T05:10:00Z"),
            RouteSegment("transit", line="1호선", origin="구로디지털단지", destination="서울역",
                         departure_time="2026-04-16T05:30:00Z"),
        ))
        plan = SchedulePlan(
            event_id="event-1", summary="스터디", location="강남",
            event_start=self.decision.event.start_time, travel_minutes=35,
            is_estimated=False, departure_time=self.decision.departure_time,
            prep_alert_time=None, transport_mode="transit", provider="google",
            buffer_minutes=10, route_guide=guide,
        )
        message = format_scheduled_alert_message(ScheduledAlert(
            "departure", plan.departure_time, plan,
            evaluated_at=plan.departure_time - timedelta(minutes=10),
        ))
        self.assertIn("합정 → 구로디지털단지", message)
        self.assertNotIn("14:10 2호선", message)
        self.assertNotIn("14:30 1호선", message)
        self.assertIn("탑승 시각을 생략", message)

    def test_send_notifications_posts_to_enabled_channels(self):
        settings = {
            "notification": {
                "enabled_channels": ["discord", "telegram"],
                "discord": {"username": "smart-departure"},
                "telegram": {"parse_mode": "Markdown"},
            }
        }
        requests: list[object] = []

        def fake_urlopen(request, timeout=10):
            requests.append(request)
            if request.full_url.startswith("https://api.telegram.org/"):
                return _FakeResponse(status=200, body=b'{"ok":true}')
            return _FakeResponse()

        env_patch = {
            "DISCORD_WEBHOOK_URL": "https://discord.test/webhook",
            "TELEGRAM_BOT_TOKEN": "bot-token",
            "TELEGRAM_CHAT_ID": "chat-id",
        }
        with patch.dict(os.environ, env_patch, clear=False), patch(
            "core.notifier.urllib.request.urlopen",
            side_effect=fake_urlopen,
        ):
            deliveries = send_notifications([self.decision], settings=settings)

        self.assertEqual(len(deliveries), 2)
        self.assertTrue(all(item.success for item in deliveries))
        self.assertEqual(len(requests), 2)

        discord_request = requests[0]
        telegram_request = requests[1]
        self.assertEqual(discord_request.full_url, "https://discord.test/webhook")
        self.assertEqual(telegram_request.full_url, "https://api.telegram.org/botbot-token/sendMessage")

        discord_payload = json.loads(discord_request.data.decode("utf-8"))
        telegram_payload = json.loads(telegram_request.data.decode("utf-8"))
        self.assertEqual(discord_payload["username"], "smart-departure")
        self.assertEqual(telegram_payload["chat_id"], "chat-id")

    def _send_plain_text_alert(self, alert, channels, extra=None):
        settings = {"notification": {"enabled_channels": channels}}
        env_patch = {
            "DISCORD_WEBHOOK_URL": "https://discord.test/webhook",
            "TELEGRAM_BOT_TOKEN": "synthetic-token",
            "TELEGRAM_CHAT_ID": "synthetic-chat",
        }
        responses = {
            "discord": _FakeResponse(),
            "telegram": _FakeResponse(status=200, body=b'{"ok":true}'),
        }
        with patch.dict(os.environ, env_patch), patch(
            "core.notifier.urllib.request.urlopen",
            side_effect=[responses[channel] for channel in channels],
        ) as urlopen:
            deliveries = send_notifications(
                [alert], settings=settings,
                extras={alert.dedup_key: extra} if extra is not None else None,
            )

        self.assertEqual(urlopen.call_count, len(channels))
        self.assertEqual([delivery.channel for delivery in deliveries], channels)
        for delivery in deliveries:
            self.assertTrue(delivery.success)
            self.assertEqual(delivery.event_id, alert.event_id)
            self.assertEqual(delivery.dedup_key, alert.dedup_key)
        return [json.loads(call.args[0].data) for call in urlopen.call_args_list]

    def test_discord_complete_message_length_boundary(self):
        base = "가" * 1990
        for total_length in (1999, 2000, 2001):
            with self.subTest(total_length=total_length):
                extra = "나" * (total_length - len(base) - 2)
                alert = PlainTextAlert(
                    f"event-total-{total_length}", f"key-total-{total_length}",
                    self.decision.event.start_time, base,
                )
                (discord,) = self._send_plain_text_alert(alert, ["discord"], extra)
                self.assertEqual(discord["content"], (base + "\n\n" + extra)[:2000])

    def test_outfit_attached_flag(self):
        alert = ScheduledAlert("prep", self.decision.departure_time, SchedulePlan(
            "event-1", "test", "test", self.decision.event.start_time, 30,
            False, self.decision.departure_time, self.decision.departure_time,
            "transit", "fake", 0,
        ), stage_id="준비 시작")
        plain = PlainTextAlert("e", "k", self.decision.event.start_time, "text")
        ok = lambda channel, decision, message, settings: NotificationDelivery(
            channel, decision.event_id, True, dedup_key=decision.dedup_key)
        settings = {"notification": {"enabled_channels": ["discord"]}}
        cases = (
            ("extra", True, {alert.dedup_key: "x", "k": "x"}, True, True),
            ("denied", False, {alert.dedup_key: "x"}, False, False),
            ("none", True, {}, False, False),
        )
        for name, allow, extras, prep_flag, plain_flag in cases:
            with self.subTest(name), patch("core.notifier._send_channel", side_effect=ok), \
                    patch("core.notifier.pca_enabled", return_value=True), \
                    patch("core.notifier.pca_allow", return_value=(allow, None, None)):
                result = send_notifications([alert], settings=settings, extras=extras)
                self.assertEqual([d.outfit_attached for d in result], [prep_flag])
        with patch("core.notifier._send_channel", side_effect=ok), \
                patch("core.notifier.pca_enabled", return_value=False):
            (result,) = send_notifications([plain], settings=settings, extras={"k": "x"})
            self.assertFalse(result.outfit_attached)

    def test_discord_adds_separator_only_when_extra_character_fits(self):
        extra = "나" * 100
        for base_length in (1997, 1998, 1999, 2000):
            with self.subTest(base_length=base_length):
                base = "가" * base_length
                alert = PlainTextAlert(
                    f"event-base-{base_length}", f"key-base-{base_length}",
                    self.decision.event.start_time, base,
                )
                (discord,) = self._send_plain_text_alert(alert, ["discord"], extra)
                expected = base + "\n\n" + extra[0] if base_length == 1997 else base
                self.assertEqual(discord["content"], expected)

    def test_discord_truncates_oversized_base_in_one_request(self):
        base = "가" * 1999 + "나다"
        alert = PlainTextAlert(
            "event-oversized", "key-oversized", self.decision.event.start_time, base,
        )
        (discord,) = self._send_plain_text_alert(alert, ["discord"])
        self.assertEqual(discord["content"], base[:2000])

    def test_telegram_preserves_full_message_with_discord_enabled(self):
        base = "가짜 알림"
        extra = "가짜 코디 문구 " * 250
        alert = PlainTextAlert(
            "event-multichannel", "key-multichannel", self.decision.event.start_time, base,
        )
        full_message = base + "\n\n" + extra
        discord, telegram = self._send_plain_text_alert(alert, ["discord", "telegram"], extra)
        (telegram_only,) = self._send_plain_text_alert(alert, ["telegram"], extra)

        self.assertEqual(discord["content"], full_message[:2000])
        self.assertEqual(telegram["text"], full_message)
        self.assertEqual(telegram_only["text"], full_message)

    def test_send_notifications_continues_when_one_channel_fails(self):
        settings = {
            "notification": {
                "enabled_channels": ["discord", "telegram"],
                "discord": {"username": "smart-departure"},
                "telegram": {"parse_mode": "Markdown"},
            }
        }

        def fake_urlopen(request, timeout=10):
            if "discord" in request.full_url:
                raise OSError("network issue")
            return _FakeResponse(status=200, body=b'{"ok":true}')

        env_patch = {
            "DISCORD_WEBHOOK_URL": "https://discord.test/webhook",
            "TELEGRAM_BOT_TOKEN": "bot-token",
            "TELEGRAM_CHAT_ID": "chat-id",
        }
        with patch.dict(os.environ, env_patch, clear=False), patch(
            "core.notifier.urllib.request.urlopen",
            side_effect=fake_urlopen,
        ):
            deliveries = send_notifications([self.decision], settings=settings)

        self.assertEqual(len(deliveries), 2)
        self.assertFalse(deliveries[0].success)
        self.assertTrue(deliveries[1].success)

    def test_telegram_rejection_does_not_prevent_discord_delivery(self):
        settings = {"notification": {"enabled_channels": ["telegram", "discord"]}}
        env_patch = {
            "DISCORD_WEBHOOK_URL": "https://discord.test/webhook",
            "TELEGRAM_BOT_TOKEN": "synthetic-token",
            "TELEGRAM_CHAT_ID": "synthetic-chat",
        }
        responses = [
            _FakeResponse(status=200, body=b'{"ok":false,"description":"SYNTHETIC_BODY_MARKER"}'),
            _FakeResponse(),
        ]
        with patch.dict(os.environ, env_patch), patch(
            "core.notifier.urllib.request.urlopen", side_effect=responses
        ) as urlopen:
            telegram, discord = send_notifications([self.decision], settings=settings)

        self.assertEqual(
            [call.args[0].full_url for call in urlopen.call_args_list],
            [
                "https://api.telegram.org/botsynthetic-token/sendMessage",
                "https://discord.test/webhook",
            ],
        )
        self.assertEqual(telegram.channel, "telegram")
        self.assertEqual(telegram.event_id, "event-1")
        self.assertEqual(telegram.dedup_key, "event-1")
        self.assertFalse(telegram.success)
        self.assertEqual(telegram.error, "Telegram rejected the message")
        self.assertEqual(discord.channel, "discord")
        self.assertTrue(discord.success)

    def test_telegram_incomplete_read_continues_and_records_only_success(self):
        settings = {"notification": {"enabled_channels": ["telegram"]}}
        env_patch = {
            "TELEGRAM_BOT_TOKEN": "synthetic-token",
            "TELEGRAM_CHAT_ID": "synthetic-chat",
        }
        start = self.decision.event.start_time
        first = PlainTextAlert("event-1", "key-1", start, "first")
        second = PlainTextAlert("event-2", "key-2", start, "second")
        responses = [
            _InterruptedTelegramResponse(),
            _FakeResponse(status=200, body=b'{"ok":true}'),
        ]
        with patch.dict(os.environ, env_patch), patch(
            "core.notifier.urllib.request.urlopen", side_effect=responses
        ) as urlopen, patch("main.mark_successful_deliveries") as record:
            failed, sent = main._send_and_record([first, second], settings=settings)

        self.assertEqual(
            [json.loads(call.args[0].data)["text"] for call in urlopen.call_args_list],
            [first.text, second.text],
        )
        self.assertFalse(failed.success)
        self.assertEqual(failed.channel, "telegram")
        self.assertEqual(failed.event_id, first.event_id)
        self.assertEqual(failed.dedup_key, first.dedup_key)
        self.assertEqual(failed.error, "Telegram returned an invalid response")
        self.assertTrue(sent.success)
        record.assert_called_once_with([second], settings=settings)

    def test_http_response_format_error_continues_and_records_only_success(self):
        env = {
            "DISCORD_WEBHOOK_URL": "https://discord.test/webhook",
            "TELEGRAM_BOT_TOKEN": "synthetic-token",
            "TELEGRAM_CHAT_ID": "synthetic-chat",
        }
        start = self.decision.event.start_time
        first = PlainTextAlert("event-1", "key-1", start, "first")
        second = PlainTextAlert("event-2", "key-2", start, "second")
        marker = "SYNTHETIC_HTTP_MARKER"
        for channel, field, response in (
            ("discord", "content", _FakeResponse(status=204)),
            ("telegram", "text", _FakeResponse(status=200, body=b'{"ok":true}')),
        ):
            settings = {"notification": {"enabled_channels": [channel]}}
            for error in (http.client.BadStatusLine, http.client.LineTooLong):
                with self.subTest(channel=channel, error=error.__name__):
                    with patch.dict(os.environ, env), patch(
                        "core.notifier.urllib.request.urlopen",
                        side_effect=[error(marker), response],
                    ) as urlopen, patch("main.mark_successful_deliveries") as record:
                        failed, sent = main._send_and_record([first, second], settings=settings)

                    self.assertEqual(urlopen.call_count, 2)
                    self.assertEqual(
                        [json.loads(call.args[0].data)[field] for call in urlopen.call_args_list],
                        [first.text, second.text],
                    )
                    self.assertFalse(failed.success)
                    self.assertEqual(failed.channel, channel)
                    self.assertEqual(failed.event_id, first.event_id)
                    self.assertEqual(failed.dedup_key, first.dedup_key)
                    self.assertEqual(
                        failed.error, f"{channel.title()} request failed: {error.__name__}"
                    )
                    for value in (marker, *env.values()):
                        self.assertNotIn(value, failed.error)
                    self.assertTrue(sent.success)
                    self.assertEqual(sent.dedup_key, second.dedup_key)
                    record.assert_called_once_with([second], settings=settings)

    def test_http_response_format_error_does_not_prevent_next_channel(self):
        env = {
            "DISCORD_WEBHOOK_URL": "https://discord.test/webhook",
            "TELEGRAM_BOT_TOKEN": "synthetic-token",
            "TELEGRAM_CHAT_ID": "synthetic-chat",
        }
        urls = {
            "discord": env["DISCORD_WEBHOOK_URL"],
            "telegram": "https://api.telegram.org/botsynthetic-token/sendMessage",
        }
        alert = PlainTextAlert("event-1", "key-1", self.decision.event.start_time, "first")
        for channels, error, response in (
            (["telegram", "discord"], http.client.BadStatusLine, _FakeResponse(status=204)),
            (["discord", "telegram"], http.client.LineTooLong, _FakeResponse(200, b'{"ok":true}')),
        ):
            with self.subTest(channels=channels, error=error.__name__):
                settings = {"notification": {"enabled_channels": channels}}
                with patch.dict(os.environ, env), patch(
                    "core.notifier.urllib.request.urlopen",
                    side_effect=[error("SYNTHETIC_HTTP_MARKER"), response],
                ) as urlopen, patch("main.mark_successful_deliveries") as record:
                    deliveries = main._send_and_record([alert], settings=settings)

                self.assertEqual(urlopen.call_count, 2)
                self.assertEqual(
                    [call.args[0].full_url for call in urlopen.call_args_list],
                    [urls[channel] for channel in channels],
                )
                self.assertEqual([item.channel for item in deliveries], channels)
                self.assertEqual([item.success for item in deliveries], [False, True])
                record.assert_called_once_with([alert], settings=settings)

    def test_telegram_incomplete_read_does_not_prevent_discord_delivery(self):
        settings = {"notification": {"enabled_channels": ["telegram", "discord"]}}
        env_patch = {
            "DISCORD_WEBHOOK_URL": "https://discord.test/webhook",
            "TELEGRAM_BOT_TOKEN": "synthetic-token",
            "TELEGRAM_CHAT_ID": "synthetic-chat",
        }
        with patch.dict(os.environ, env_patch), patch(
            "core.notifier.urllib.request.urlopen",
            side_effect=[_InterruptedTelegramResponse(), _FakeResponse()],
        ) as urlopen:
            telegram, discord = send_notifications([self.decision], settings=settings)

        self.assertEqual(
            [call.args[0].full_url for call in urlopen.call_args_list],
            [
                "https://api.telegram.org/botsynthetic-token/sendMessage",
                "https://discord.test/webhook",
            ],
        )
        self.assertEqual(telegram.channel, "telegram")
        self.assertFalse(telegram.success)
        self.assertEqual(telegram.error, "Telegram returned an invalid response")
        for value in ("SYNTHETIC_PARTIAL_MARKER", "synthetic-token", "synthetic-chat"):
            self.assertNotIn(value, telegram.error)
        self.assertEqual(discord.channel, "discord")
        self.assertTrue(discord.success)

    def test_telegram_invalid_success_response_returns_safe_failure(self):
        settings = {"notification": {"enabled_channels": ["telegram"]}}
        env_patch = {
            "TELEGRAM_BOT_TOKEN": "synthetic-token",
            "TELEGRAM_CHAT_ID": "synthetic-chat",
        }
        for body in (b"", b'{"SYNTHETIC_BODY_MARKER"', b"\xff", b"[]", b"{}",
                     b'{"ok":1}', b'{"ok":"true"}'):
            with self.subTest(body=body), patch.dict(os.environ, env_patch), patch(
                "core.notifier.urllib.request.urlopen",
                return_value=_FakeResponse(status=200, body=body),
            ):
                (delivery,) = send_notifications([self.decision], settings=settings)

                self.assertEqual(delivery.channel, "telegram")
                self.assertEqual(delivery.event_id, "event-1")
                self.assertEqual(delivery.dedup_key, "event-1")
                self.assertFalse(delivery.success)
                self.assertEqual(delivery.error, "Telegram returned an invalid response")

    def test_send_notifications_reports_unsupported_channel(self):
        settings = {
            "notification": {
                "enabled_channels": ["kakao"],
            }
        }

        deliveries = send_notifications([self.decision], settings=settings)
        self.assertEqual(len(deliveries), 1)
        self.assertFalse(deliveries[0].success)
        self.assertIn("Unsupported", deliveries[0].error)

    def test_send_failure_notification_posts_directly_to_discord(self):
        requests: list[object] = []

        def fake_urlopen(request, timeout=10):
            requests.append(request)
            return _FakeResponse()

        with patch.dict(
            os.environ,
            {"DISCORD_WEBHOOK_URL": "https://discord.test/webhook"},
            clear=False,
        ), patch(
            "core.notifier.urllib.request.urlopen",
            side_effect=fake_urlopen,
        ):
            delivery = send_failure_notification(RuntimeError("calendar timed out"))

        self.assertTrue(delivery.success)
        self.assertEqual(len(requests), 1)
        payload = json.loads(requests[0].data.decode("utf-8"))
        self.assertEqual(
            payload["content"],
            "[smart-departure] 실행 실패: RuntimeError",
        )
        self.assertNotIn("calendar timed out", payload["content"])

    def test_send_record_failure_warning_posts_class_name_only(self):
        requests: list[object] = []

        def fake_urlopen(request, timeout=10):
            requests.append(request)
            return _FakeResponse()

        with patch.dict(
            os.environ,
            {"DISCORD_WEBHOOK_URL": "https://discord.test/webhook"},
            clear=False,
        ), patch(
            "core.notifier.urllib.request.urlopen",
            side_effect=fake_urlopen,
        ):
            delivery = send_record_failure_warning(OSError("fake-secret-path"))

        self.assertTrue(delivery.success)
        self.assertEqual(len(requests), 1)
        content = json.loads(requests[0].data.decode("utf-8"))["content"]
        self.assertIn("경고", content)
        self.assertIn("OSError", content)
        self.assertNotIn("fake-secret-path", content)


if __name__ == "__main__":
    unittest.main()
