from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from core import pca
from core.notifier import PlainTextAlert, send_notifications
from core.scheduler import SchedulePlan, ScheduledAlert

KST = ZoneInfo("Asia/Seoul")
FIXTURE = Path(__file__).parent / "fixtures" / "fake_pca.py"
WEBHOOK = "https://discord.test/api/webhooks/1/fake-token"
BODY = "가짜 코디 본문"
EVENT_ID = "fake-event-secret-id"


class _Resp:
    def __init__(self, status=204, body=b""):
        self.status, self.body = status, body

    def read(self):
        if self.status == 204:
            raise AssertionError("HTTP 204 response body must not be read")
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None


def _brief(key="brief:day:2026-12-23"):
    return PlainTextAlert("brief-day", key, datetime(2026, 12, 23, 8, 0, tzinfo=KST), "가짜 아침 브리프")


def _prep():
    plan = SchedulePlan(
        event_id=EVENT_ID, summary="가짜 일정", location="가짜 장소",
        event_start=datetime(2026, 12, 23, 15, 0, tzinfo=KST), travel_minutes=30,
        is_estimated=False, departure_time=datetime(2026, 12, 23, 14, 20, tzinfo=KST),
        prep_alert_time=datetime(2026, 12, 23, 13, 30, tzinfo=KST),
        transport_mode="transit", provider="google", buffer_minutes=10,
    )
    return ScheduledAlert("prep", plan.prep_alert_time, plan)


def _departure():
    prep = _prep()
    return ScheduledAlert("departure", prep.plan.departure_time, prep.plan)


class PcaOutfitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log = Path(tmp.name) / "calls.jsonl"
        self.requests = []

    def _env(self, mode="ok", cmd=True, webhook=WEBHOOK):
        values = {"DISCORD_WEBHOOK_URL": webhook, "FAKE_PCA_MODE": mode, "FAKE_PCA_LOG": str(self.log)}
        if cmd:
            values["PCA_CMD"] = f"{shlex.quote(sys.executable)} {shlex.quote(str(FIXTURE))}"
        return patch.dict(os.environ, values, clear=False)

    def _send(self, alerts, channels=("discord",), response=None, mode="ok", cmd=True, extras=None, webhook=WEBHOOK, pca_context=None, denied=None):
        response = response or _Resp(200, json.dumps({"id": "m1", "channel_id": "c1"}).encode())

        def fake_urlopen(request, timeout=10):
            self.requests.append(request)
            return response

        settings = {"notification": {"enabled_channels": list(channels)}}
        env = self._env(mode, cmd, webhook)
        if not cmd:
            env = patch.dict(os.environ, {"DISCORD_WEBHOOK_URL": webhook, "PCA_CMD": ""})
        with env, patch("core.notifier.urllib.request.urlopen", side_effect=fake_urlopen):
            return send_notifications(alerts, settings, extras, pca_context=pca_context, denied=denied)

    def _calls(self, sub=None):
        if not self.log.exists():
            return []
        rows = [json.loads(line) for line in self.log.read_text().splitlines()]
        return [r for r in rows if sub is None or r["sub"] == sub]

    def _prep_extras(self):
        return {_prep().dedup_key: BODY}

    def test_unset_pca_cmd_identical(self):
        with patch("core.pca.subprocess.run") as run:
            result = self._send([_brief()], response=_Resp(204), cmd=False)
            result += self._send([_prep()], response=_Resp(204), cmd=False, extras=self._prep_extras())
        run.assert_not_called()
        self.assertTrue(all(d.success for d in result))
        self.assertEqual([r.full_url for r in self.requests], [WEBHOOK, WEBHOOK])

    def test_allow_true_then_sent_with_ids(self):
        result = self._send([_brief()])
        self.assertTrue(result[0].success)
        self.assertEqual(len(self.requests), 1)
        self.assertIn("wait=true", self.requests[0].full_url)
        self.assertEqual(len(self._calls("allow")), 1)
        sent = self._calls("sent")
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["input"], {"rec_id": "rec-1", "message_id": "m1", "channel": "c1", "topic": "outfit"})

    def test_prep_extra_fully_truncated_skips_sent(self):
        prep = _prep()
        message = "가" * 1998
        with patch("core.notifier.format_scheduled_alert_message", return_value=message):
            [delivery] = self._send([prep], extras=self._prep_extras())
        self.assertTrue(delivery.success)
        self.assertEqual(delivery.dedup_key, prep.dedup_key)
        self.assertEqual((delivery.message_id, delivery.discord_channel_id), ("m1", "c1"))
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(json.loads(self.requests[0].data)["content"], message)
        self.assertEqual(len(self._calls("allow")), 1)
        self.assertEqual(len(self._calls("sent")), 0)

    def test_prep_extra_one_character_remaining_records_sent(self):
        message = "가" * 1997
        with patch("core.notifier.format_scheduled_alert_message", return_value=message):
            self._send([_prep()], extras=self._prep_extras())
        content = json.loads(self.requests[0].data)["content"]
        self.assertEqual(len(content), 2000)
        self.assertEqual(content, message + "\n\n" + BODY[0])
        self.assertEqual(len(self._calls("sent")), 1)

    def test_prep_extra_fully_attached_records_sent(self):
        message = "가짜 준비 알림"
        with patch("core.notifier.format_scheduled_alert_message", return_value=message):
            self._send([_prep()], extras=self._prep_extras())
        self.assertEqual(json.loads(self.requests[0].data)["content"], message + "\n\n" + BODY)
        self.assertEqual(len(self._calls("allow")), 1)
        sent = self._calls("sent")
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["input"], {"rec_id": "rec-1", "message_id": "m1", "channel": "c1", "topic": "outfit"})

    def test_sent_request_has_all_four_required_fields(self):
        self._send([_brief()])
        sent = self._calls("sent")
        self.assertEqual(len(sent), 1)
        request = sent[0]["input"]
        self.assertEqual(set(request), {"rec_id", "message_id", "channel", "topic"})
        self.assertEqual(request["topic"], "outfit")
        for value in request.values():
            self.assertIsInstance(value, str)
            self.assertTrue(value)

    def test_sent_topic_matches_allow_topic(self):
        self._send([_brief()])
        self._send([_prep()], extras=self._prep_extras())
        allows, sents = self._calls("allow"), self._calls("sent")
        self.assertEqual(len(allows), 2)
        self.assertEqual(len(sents), 2)
        for allow, sent in zip(allows, sents):
            self.assertEqual(allow["input"]["topic"], sent["input"]["topic"])

    def test_pca_sent_explicit_topic(self):
        with self._env(), patch("core.pca._call", return_value=({}, None)) as call:
            self.assertIsNone(pca.pca_sent("r", "m", "c", "x"))
        self.assertEqual(call.call_args.args[1]["topic"], "x")

    def test_fake_pca_rejects_sent_missing_field(self):
        full = {"rec_id": "rec-1", "message_id": "m1", "channel": "c1", "topic": "outfit"}
        with self._env():
            response, reason = pca._call("sent", full)
            self.assertIsNone(reason)
            for key in full:
                with self.subTest(missing=key):
                    partial = {k: v for k, v in full.items() if k != key}
                    self.assertEqual(pca._call("sent", partial), (None, "exit_nonzero"))
                with self.subTest(empty=key):
                    self.assertEqual(pca._call("sent", {**full, key: ""}), (None, "exit_nonzero"))

    def test_allow_false_reports_denied_key(self):
        denied = set()
        brief = _brief()
        self.assertEqual(self._send([brief], mode="deny", denied=denied), [])
        self.assertEqual(denied, {brief.dedup_key})

    def test_denied_not_reported_for_prep_or_allowed(self):
        denied = set()
        self._send([_prep()], mode="deny", extras=self._prep_extras(), denied=denied)
        self.assertEqual(denied, set())
        self._send([_brief()], denied=denied)
        self.assertEqual(denied, set())

    def test_allow_false_blocks_brief(self):
        result = self._send([_brief()], mode="deny")
        self.assertEqual(result, [])
        self.assertEqual(self.requests, [])
        self.assertEqual(self._calls("sent"), [])

    def test_allow_false_prep_alert_drops_extra_only(self):
        result = self._send([_prep()], mode="deny", extras=self._prep_extras(), response=_Resp(204))
        self.assertEqual(len(result), 1)
        self.assertTrue(result[0].success)
        self.assertEqual(len(self.requests), 1)
        self.assertNotIn(BODY, self.requests[0].data.decode())
        self.assertNotIn("wait", self.requests[0].full_url)
        self.assertEqual(self._calls("sent"), [])

    def test_allow_exit_nonzero_still_sends_no_sent(self):
        result = self._send([_brief()], mode="exit")
        self.assertEqual(len(self.requests), 1)
        self.assertTrue(result[0].success)
        self.assertEqual(self._calls("sent"), [])

    def test_allow_timeout_still_sends(self):
        with patch.object(pca, "PCA_TIMEOUT_SECONDS", 0.3):
            result = self._send([_brief()], mode="sleep")
        self.assertEqual(len(self.requests), 1)
        self.assertTrue(result[0].success)
        self.assertEqual(self._calls("sent"), [])
        with patch(
            "core.pca.subprocess.run", side_effect=subprocess.TimeoutExpired("x", 10)
        ), patch.dict(os.environ, {"PCA_CMD": "fake"}):
            self.assertEqual(pca.pca_allow("e"), (None, None, "timeout"))

    def test_allow_invalid_json_or_missing_fields_still_sends(self):
        for mode in ("broken", "missing"):
            with self.subTest(mode=mode):
                self.requests.clear()
                result = self._send([_brief()], mode=mode)
                self.assertEqual(len(self.requests), 1)
                self.assertTrue(result[0].success)
                self.assertEqual(self._calls("sent"), [])

    def test_reason_labels(self):
        with patch.dict(os.environ, {"PCA_CMD": "/nonexistent/fake-pca"}):
            self.assertEqual(pca.pca_allow("e")[2], "command_error")
        with self._env("broken"):
            self.assertEqual(pca.pca_allow("e")[2], "invalid_json")
            self.assertEqual(pca.pca_sent("r", "m", "c"), "invalid_json")
        with self._env("missing"):
            self.assertEqual(pca.pca_allow("e")[2], "invalid_response")
        with self._env("exit"):
            self.assertEqual(pca.pca_allow("e")[2], "exit_nonzero")

    def test_missing_message_id_or_channel_skips_sent(self):
        for body in ({"channel_id": "c1"}, {"id": "m1"}, ["x"], "garbage"):
            with self.subTest(body=body):
                self.requests.clear()
                resp = _Resp(200, body.encode() if isinstance(body, str) else json.dumps(body).encode())
                result = self._send([_brief()], response=resp)
                self.assertEqual(len(self.requests), 1)
                self.assertTrue(result[0].success)
        self.assertEqual(self._calls("sent"), [])

    def test_missing_rec_id_skips_sent(self):
        result = self._send([_brief()], mode="no_rec_id")
        self.assertEqual(len(self.requests), 1)
        self.assertTrue(result[0].success)
        self.assertEqual(self._calls("sent"), [])

    def test_sent_failure_does_not_resend_or_fail_delivery(self):
        result = self._send([_brief()], mode="sent_fail")
        self.assertEqual(len(self.requests), 1)
        self.assertTrue(result[0].success)
        self.assertEqual(result[0].dedup_key, "brief:day:2026-12-23")
        with patch.object(pca, "PCA_TIMEOUT_SECONDS", 0.3):
            self.requests.clear()
            with patch(
                "core.notifier.pca_sent", side_effect=lambda *a, **k: pca.pca_sent(*a, **k)
            ):
                result = self._send([_brief()], mode="ok")
        self.assertTrue(result[0].success)

    def test_non_outfit_alerts_never_call_pca(self):
        alerts = [_departure(), _prep(), _brief("brief-fail:day:2026-12-23")]
        update = ScheduledAlert("departure_update", _prep().plan.departure_time, _prep().plan)
        alerts.append(update)
        with patch("core.pca.subprocess.run") as run:
            result = self._send(alerts, response=_Resp(204), extras={})
        run.assert_not_called()
        self.assertEqual(len(result), 4)
        self.assertEqual([r.full_url for r in self.requests], [WEBHOOK] * 4)
        self.assertEqual(self._calls(), [])

    def test_entity_id_stable_and_private(self):
        extras = self._prep_extras()
        self._send([_prep(), _prep(), _brief()], extras=extras)
        allows = self._calls("allow")
        self.assertEqual(len(allows), 3)
        self.assertEqual(allows[0]["input"]["entity_id"], allows[1]["input"]["entity_id"])
        self.assertTrue(allows[0]["input"]["entity_id"].startswith("outfit-prep:"))
        self.assertNotIn(EVENT_ID, json.dumps(allows))
        self.assertEqual(allows[2]["input"]["entity_id"], "brief:day:2026-12-23")
        self.assertEqual(
            set(allows[0]["input"]), {"kind", "entity_id", "topic", "priority"}
        )

    def test_pca_inputs_exclude_text_and_webhook(self):
        with patch("core.pca.subprocess.run", wraps=subprocess.run) as run:
            self._send([_brief(), _prep()], extras=self._prep_extras())
        self.assertTrue(run.called)
        for call in run.call_args_list:
            dump = json.dumps(call.args[0]) + call.kwargs["input"]
            for secret in (WEBHOOK, "fake-token", "가짜 아침 브리프", BODY, "가짜 일정", EVENT_ID):
                self.assertNotIn(secret, dump)
            self.assertTrue(call.kwargs["capture_output"])
            self.assertEqual(call.kwargs["timeout"], 10)
            self.assertNotIn("shell", call.kwargs)
        for row in self._calls():
            self.assertNotIn(WEBHOOK, json.dumps(row))

    def _ctx(self, summary):
        return {_brief().dedup_key: summary}

    def test_allow_gets_context_at_from_summary(self):
        for value in ("2026-12-24T08:00:00+09:00", "2026-12-24T08:00:00Z"):
            with self.subTest(value=value):
                self.log.unlink(missing_ok=True)
                self._send([_brief()], pca_context=self._ctx({"weather_at": value}))
                allows = self._calls("allow")
                self.assertEqual(allows[0]["input"]["context_at"], value)

    def test_allow_omits_context_at_when_missing_or_invalid(self):
        for value in (None, 12345, "2026-12-24T08:00:00", "쓰레기", True, ""):
            with self.subTest(value=value):
                self.log.unlink(missing_ok=True)
                self._send([_brief()], pca_context=self._ctx({"weather_at": value}))
                self.assertNotIn("context_at", self._calls("allow")[0]["input"])
        self.log.unlink(missing_ok=True)
        self._send([_brief()], pca_context=self._ctx({"outer": "가디건"}))
        self.assertNotIn("context_at", self._calls("allow")[0]["input"])

    def test_sent_summary_includes_only_present_values(self):
        self._send([_brief()], pca_context=self._ctx({"outer": "가디건", "feels_max_c": 15.5}))
        sent = self._calls("sent")[0]["input"]
        self.assertEqual(sent["summary"], {"outer": "가디건", "feels_max_c": 15.5})
        self.assertNotIn("null", json.dumps(sent))

    def test_sent_summary_omitted_when_no_valid_value(self):
        cases = (
            None, {}, {"weather_at": "2026-12-24T08:00:00+09:00"},
            {"outer": "", "feels_min_c": True, "feels_max_c": float("nan")},
            {"outer": None, "feels_min": float("inf"), "feels_max": None},
        )
        for summary in cases:
            with self.subTest(summary=summary):
                self.log.unlink(missing_ok=True)
                self._send([_brief()], pca_context=self._ctx(summary) if summary is not None else None)
                self.assertNotIn("summary", self._calls("sent")[0]["input"])

    def test_summary_legacy_feels_keys_mapped(self):
        self._send([_brief()], pca_context=self._ctx({"feels_min": 9, "feels_max": 15}))
        self.assertEqual(
            self._calls("sent")[0]["input"]["summary"], {"feels_min_c": 9, "feels_max_c": 15}
        )

    def test_feels_c_keys_preferred_over_legacy(self):
        self.assertEqual(
            pca.context_from_summary({"feels_min_c": 1, "feels_min": 2})[1], {"feels_min_c": 1}
        )

    def test_context_outdated_brief_blocked(self):
        ctx = self._ctx({"weather_at": "2026-12-24T08:00:00+09:00", "outer": "가디건"})
        result = self._send([_brief()], mode="outdated", pca_context=ctx)
        self.assertEqual(result, [])
        self.assertEqual(self.requests, [])
        self.assertEqual(self._calls("sent"), [])

    def test_context_outdated_prep_drops_body_only(self):
        ctx = {_prep().dedup_key: {"weather_at": "2026-12-24T08:00:00+09:00"}}
        result = self._send(
            [_prep()], mode="outdated", extras=self._prep_extras(), response=_Resp(204),
            pca_context=ctx,
        )
        self.assertEqual(len(result), 1)
        self.assertTrue(result[0].success)
        self.assertEqual(len(self.requests), 1)
        self.assertNotIn(BODY, self.requests[0].data.decode())
        self.assertNotIn("wait", self.requests[0].full_url)
        self.assertEqual(self._calls("sent"), [])

    def test_no_pca_context_requests_unchanged(self):
        self._send([_brief()])
        self.assertEqual(
            set(self._calls("allow")[0]["input"]), {"kind", "entity_id", "topic", "priority"}
        )
        self.assertEqual(
            set(self._calls("sent")[0]["input"]), {"rec_id", "message_id", "channel", "topic"}
        )

    def test_pca_inputs_exclude_text_and_webhook_with_summary(self):
        summary = {"weather_at": "2026-12-24T08:00:00+09:00", "outer": "가디건",
                   "feels_min_c": 9, "feels_max_c": 15, "text": BODY, "location": "가짜 장소"}
        ctx = {_brief().dedup_key: summary, _prep().dedup_key: summary}
        with patch("core.pca.subprocess.run", wraps=subprocess.run) as run:
            self._send([_brief(), _prep()], extras=self._prep_extras(), pca_context=ctx)
        self.assertTrue(run.called)
        for call in run.call_args_list:
            dump = json.dumps(call.args[0]) + call.kwargs["input"]
            for secret in (WEBHOOK, "fake-token", "가짜 아침 브리프", BODY, "가짜 일정",
                           EVENT_ID, "가짜 장소"):
                self.assertNotIn(secret, dump)

    def test_fake_pca_rejects_bad_context_and_summary(self):
        with self._env():
            for sub, req in (
                ("allow", {"context_at": "2026-12-24T08:00:00"}),
                ("sent", {"rec_id": "r", "message_id": "m", "channel": "c", "topic": "t",
                          "summary": {"outer": None}}),
            ):
                result = subprocess.run(
                    [sys.executable, str(FIXTURE), sub], input=json.dumps(req),
                    text=True, capture_output=True,
                )
                self.assertEqual(result.returncode, 2)

    def test_telegram_only_calls_allow_not_sent(self):
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "1"}):
            result = self._send(
                [_brief()], channels=("telegram",), response=_Resp(200, b'{"ok": true}')
            )
        self.assertTrue(result[0].success)
        self.assertEqual(len(self._calls("allow")), 1)
        self.assertEqual(self._calls("sent"), [])
        self.assertNotIn("wait", self.requests[0].full_url)

    def test_wait_true_preserves_existing_query(self):
        url = WEBHOOK + "?thread_id=99"
        self._send([_brief()], webhook=url)
        self.assertEqual(
            self.requests[0].full_url, url + "&wait=true"
        )
        self.assertEqual(len(self._calls("sent")), 1)

    def test_budget_exhausted_skips_subprocess(self):
        with patch.dict(os.environ, {"PCA_CMD": "fake"}), patch(
            "core.pca.subprocess.run"
        ) as run, patch("core.pca.time.monotonic", return_value=100.0):
            self.assertEqual(
                pca.pca_allow("e", deadline=99.0), (None, None, "budget_exhausted")
            )
            self.assertEqual(pca.pca_sent("r", "m", "c", deadline=99.0), "budget_exhausted")
        run.assert_not_called()

    def test_budget_exhausted_still_sends_without_sent(self):
        ticks = iter([0.0, 1.0])

        def fake_clock():
            return next(ticks, 1000.0)

        alerts = [_brief("brief:day:a"), _brief("brief:day:b")]
        with patch("core.notifier.time.monotonic", side_effect=fake_clock), patch(
            "core.pca.time.monotonic", side_effect=fake_clock
        ):
            result = self._send(alerts)
        self.assertEqual(len(result), 2)
        self.assertTrue(all(d.success for d in result))
        self.assertEqual(self._calls("sent"), [])

    def test_remaining_budget_shrinks_timeout(self):
        with patch.dict(os.environ, {"PCA_CMD": "fake"}), patch(
            "core.pca.subprocess.run", side_effect=subprocess.TimeoutExpired("x", 1)
        ) as run, patch("core.pca.time.monotonic", return_value=100.0):
            pca.pca_allow("e", deadline=103.0)
            self.assertLessEqual(run.call_args.kwargs["timeout"], 3)
            pca.pca_allow("e", deadline=200.0)
            self.assertEqual(run.call_args.kwargs["timeout"], 10)

    def test_allow_false_prep_two_channels_drops_body_everywhere(self):
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "1"}):
            result = self._send(
                [_prep()], channels=("discord", "telegram"), mode="deny",
                extras=self._prep_extras(), response=_Resp(200, b'{"ok": true}'),
            )
        self.assertEqual(len(result), 2)
        self.assertTrue(all(d.success for d in result))
        self.assertTrue(all(d.dedup_key == _prep().dedup_key for d in result))
        self.assertEqual(len(self.requests), 2)
        for request in self.requests:
            self.assertNotIn(BODY, request.data.decode())
            self.assertNotIn("wait", request.full_url)
        self.assertEqual(self._calls("sent"), [])


if __name__ == "__main__":
    unittest.main()
