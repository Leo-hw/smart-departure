from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from core.calendar_service import CalendarEvent
from core.dedup import filter_pending_decisions, mark_successful_deliveries
from core.dedup import mark_skipped_deliveries
from core.departure_engine import DepartureDecision
from core.route_guide import RouteGuide, RouteSegment
from core.privacy import short_id
from core.scheduler import (
    _load_schedule_snapshot,
    get_departure_update_candidates,
    PrepStage,
    SchedulePlan,
    ScheduledAlert,
    build_daily_plans,
    classify_occasion,
    get_alert_candidates,
    classify_alert,
    get_due_alerts,
    load_or_build_daily_schedule,
    select_latest_prep_alerts,
)
from shared.config.runtime_config import load_settings

KST = ZoneInfo("Asia/Seoul")


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.settings = {
            "schedule": {
                "alert_window_minutes": 15,
            }
        }
        self.settings["prep_profiles"] = load_settings()["prep_profiles"]
        self.now = datetime(2026, 4, 19, 9, 0, tzinfo=KST)

    def test_build_daily_plans_adds_casual_stages(self):
        event = CalendarEvent(
            summary="스터디",
            location="강남",
            start_time=datetime(2026, 4, 19, 15, 0, tzinfo=KST),
            event_id="event-1",
            transport_override="transit",
        )
        decision = DepartureDecision(
            event=event,
            transport_mode="transit",
            travel_minutes=35,
            buffer_minutes=10,
            departure_time=datetime(2026, 4, 19, 14, 15, tzinfo=KST),
            should_alert=False,
            is_estimated=False,
            provider="google",
            route_guide=RouteGuide((RouteSegment("walk", distance_meters=120),)),
        )

        with patch("core.scheduler.build_departure_decisions", return_value=[decision]):
            plans = build_daily_plans(self.settings, now=self.now, events=[event])

        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0].occasion, "casual")
        self.assertEqual(plans[0].route_guide, decision.route_guide)
        self.assertEqual(plans[0].stages, (PrepStage("준비 시작", datetime(2026, 4, 19, 13, 15, tzinfo=KST)),))

    def test_occasion_priority_and_override(self):
        event = CalendarEvent("면접 후 데이트", "강남", self.now, "event-1")
        self.assertEqual(classify_occasion(event, self.settings), "interview")
        wedding = CalendarEvent("결혼식", "강남", self.now, "event-4")
        self.assertEqual(classify_occasion(wedding, self.settings), "formal")
        overridden = CalendarEvent("면접", "강남", self.now, "event-2", occasion_override="sports")
        self.assertEqual(classify_occasion(overridden, self.settings), "sports")
        unknown = CalendarEvent("일상", "강남", self.now, "event-3", occasion_override="unknown")
        self.assertEqual(classify_occasion(unknown, self.settings), "casual")

    def test_formal_stages_have_independent_stable_keys(self):
        plan = self._make_plan()
        plan = SchedulePlan(**{**vars(plan), "occasion": "formal", "prep_alert_time": None,
            "stages": (
                PrepStage("샤워 & 준비 시작", plan.departure_time - timedelta(minutes=120)),
                PrepStage("옷 입기 (정장)", plan.departure_time - timedelta(minutes=45)),
            )})
        first = get_alert_candidates([plan], self.settings, now=plan.departure_time - timedelta(minutes=120))
        second = get_alert_candidates([plan], self.settings, now=plan.departure_time - timedelta(minutes=45))
        self.assertEqual(first[0].stage_label, "샤워 & 준비 시작")
        self.assertEqual(second[-1].stage_label, "옷 입기 (정장)")
        self.assertNotEqual(first[0].dedup_key, second[-1].dedup_key)
        moved = SchedulePlan(**{**vars(plan), "departure_time": plan.departure_time - timedelta(minutes=5)})
        moved_alert = get_alert_candidates([moved], self.settings, now=plan.departure_time - timedelta(minutes=120))[0]
        self.assertEqual(first[0].dedup_key, moved_alert.dedup_key)

    def test_stage_profile_offsets(self):
        expected = {
            "interview": [120, 45], "formal": [120, 45], "semi_formal": [90, 30],
            "casual": [60], "travel": [180, 30], "sports": [30],
        }
        from core.scheduler import _build_stages
        departure = datetime(2026, 4, 19, 14, 15, tzinfo=KST)
        for occasion, offsets in expected.items():
            with self.subTest(occasion=occasion):
                stages = _build_stages(occasion, departure, self.settings)
                self.assertEqual(
                    [(departure - stage.alert_time) // timedelta(minutes=1) for stage in stages],
                    sorted(offsets, reverse=True),
                )

    def test_transit_travel_time_only_moves_departure_earlier(self):
        event = CalendarEvent("test", "Gangnam", datetime(2026, 4, 19, 19, 0, tzinfo=KST), "event-1")
        prior = []
        actual = []
        for minutes in (50, 45, 47, 55, 46):
            decision = self._decision(event, minutes)
            with patch("core.scheduler.build_departure_decisions", return_value=[decision]):
                prior = build_daily_plans(self.settings, now=self.now, events=[event], prior_plans=prior)
            actual.append(prior[0].departure_time.strftime("%H:%M"))
        self.assertEqual(actual, ["18:00", "18:00", "18:00", "17:55", "17:55"])
        self.assertEqual(prior[0].trusted_travel_minutes, 55)
        self.assertEqual(prior[0].travel_minutes, 55)
        self.assertEqual(prior[0].current_travel_minutes, 46)
        self.assertFalse(prior[0].is_estimated)

    def test_editing_start_location_or_transport_resets_transit_baseline(self):
        event = CalendarEvent("test", "Gangnam", datetime(2026, 4, 19, 19, 0, tzinfo=KST), "event-1")
        with patch("core.scheduler.build_departure_decisions", return_value=[self._decision(event, 55)]):
            old = build_daily_plans(self.settings, now=self.now, events=[event])
        changes = [
            CalendarEvent("test", "Gangnam", event.start_time + timedelta(minutes=30), "event-1"),
            CalendarEvent("test", "Other", event.start_time, "event-1"),
        ]
        for changed_event in changes:
            with self.subTest(changed_event=changed_event), patch(
                "core.scheduler.build_departure_decisions", return_value=[self._decision(changed_event, 25)]
            ):
                plans = build_daily_plans(self.settings, now=self.now, events=[changed_event], prior_plans=old)
            self.assertEqual(plans[0].travel_minutes, 25)

        driving = self._decision(event, 25, transport="driving")
        with patch("core.scheduler.build_departure_decisions", return_value=[driving]):
            plans = build_daily_plans(self.settings, now=self.now, events=[event], prior_plans=old)
        self.assertEqual(plans[0].travel_minutes, 25)
        self.assertIsNone(plans[0].trusted_travel_minutes)

    def test_cache_and_estimate_cannot_increase_trusted_transit_baseline(self):
        event = CalendarEvent("test", "Gangnam", datetime(2026, 4, 19, 19, 0, tzinfo=KST), "event-1")
        with patch("core.scheduler.build_departure_decisions", return_value=[self._decision(event, 50)]):
            prior = build_daily_plans(self.settings, now=self.now, events=[event])
        for source, minutes in (("cache", 65), ("estimate", 30)):
            with self.subTest(source=source), patch(
                "core.scheduler.build_departure_decisions",
                return_value=[self._decision(event, minutes, source=source)],
            ):
                plans = build_daily_plans(self.settings, now=self.now, events=[event], prior_plans=prior)
            self.assertEqual(plans[0].travel_minutes, 50)
            self.assertEqual(plans[0].trusted_travel_minutes, 50)
            self.assertTrue(plans[0].is_estimated)
            self.assertIsNone(plans[0].current_travel_minutes)

        for source in ("cache", "estimate"):
            with self.subTest(provisional_source=source), patch(
                "core.scheduler.build_departure_decisions",
                return_value=[self._decision(event, 30, source=source)],
            ):
                provisional = build_daily_plans(self.settings, now=self.now, events=[event])
                self.assertIsNone(provisional[0].trusted_travel_minutes)
                with patch("core.scheduler.build_departure_decisions", return_value=[self._decision(event, 20)]):
                    recovered = build_daily_plans(self.settings, now=self.now, events=[event], prior_plans=provisional)
                self.assertEqual(recovered[0].travel_minutes, 20)
                self.assertEqual(recovered[0].trusted_travel_minutes, 20)

    def _lookup(self, event, minutes, prior=()):
        with patch("core.scheduler.build_departure_decisions", return_value=[self._decision(event, minutes)]):
            return build_daily_plans(self.settings, now=self.now, events=[event], prior_plans=prior)

    def _transit_event(self):
        return CalendarEvent("test", "Gangnam", datetime(2026, 4, 19, 19, 0, tzinfo=KST), "event-1")

    def _lookup_logged(self, event, minutes, prior=()):
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            plans = self._lookup(event, minutes, prior)
        return plans, buf.getvalue()

    def test_outlier_rejection_logs_guard_line(self):
        event = self._transit_event()
        prior = self._lookup(event, 26)
        plans, log = self._lookup_logged(event, 134, prior)
        self.assertEqual(plans[0].travel_minutes, 26)
        self.assertEqual(plans[0].current_travel_minutes, 134)
        self.assertEqual(len(log.splitlines()), 1)
        self.assertIn("[smart-departure] transit-guard: action=rejected new=134 trusted=26 event=", log)

    def test_first_lookup_cap_logs_guard_line(self):
        event = self._transit_event()
        plans, log = self._lookup_logged(event, 134)
        self.assertEqual(plans[0].travel_minutes, 30)
        self.assertTrue(plans[0].is_estimated)
        self.assertIn("action=capped new=134 trusted=none", log)

    def test_trusted_recovery_logs_guard_line(self):
        event = self._transit_event()
        pinned = SchedulePlan(**{**vars(self._lookup(event, 26)[0]), "trusted_travel_minutes": 134})
        plans, log = self._lookup_logged(event, 26, [pinned])
        self.assertEqual(plans[0].trusted_travel_minutes, 26)
        self.assertIn("action=recovered new=26 trusted=134", log)

    def test_normal_paths_emit_no_guard_log(self):
        event = self._transit_event()
        _, log = self._lookup_logged(event, 40, self._lookup(event, 26))
        self.assertEqual(log, "")
        _, log = self._lookup_logged(event, 26, self._lookup(event, 26))
        self.assertEqual(log, "")
        _, log = self._lookup_logged(event, 30)  # 첫 조회 정상
        self.assertEqual(log, "")
        with patch("core.scheduler.build_departure_decisions", return_value=[self._decision(event, 134, transport="driving")]):
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                build_daily_plans(self.settings, now=self.now, events=[event])
        self.assertEqual(buf.getvalue(), "")

    def test_guard_log_has_no_event_identifiers(self):
        event = self._transit_event()
        _, log = self._lookup_logged(event, 134, self._lookup(event, 26))
        _, log2 = self._lookup_logged(event, 134)
        for text in (log, log2):
            self.assertNotIn("event-1", text)
            self.assertNotIn("Gangnam", text)
            self.assertNotIn("test", text.replace("transit-guard", ""))

    def test_transit_outlier_does_not_become_trusted(self):
        event = self._transit_event()
        plans = self._lookup(event, 134, self._lookup(event, 26))
        self.assertEqual(plans[0].trusted_travel_minutes, 26)
        self.assertEqual(plans[0].travel_minutes, 26)
        self.assertEqual(plans[0].current_travel_minutes, 134)

    def test_transit_normal_increase_still_uses_max(self):
        event = self._transit_event()
        plans = self._lookup(event, 40, self._lookup(event, 26))
        self.assertEqual(plans[0].trusted_travel_minutes, 40)
        self.assertEqual(plans[0].travel_minutes, 40)

    def test_transit_increase_just_below_threshold_is_accepted(self):
        event = self._transit_event()
        # 기준 40: 1.5배=60, +30=70. 70은 폭 조건을 넘지 못함(비율은 넘음)
        plans = self._lookup(event, 70, self._lookup(event, 40))
        self.assertEqual(plans[0].trusted_travel_minutes, 70)
        # 기준 100: 1.5배=150, +30=130. 150은 비율 조건을 넘지 못함(폭은 넘음)
        plans = self._lookup(event, 150, self._lookup(event, 100))
        self.assertEqual(plans[0].trusted_travel_minutes, 150)

    def test_transit_increase_just_above_threshold_is_outlier(self):
        event = self._transit_event()
        plans = self._lookup(event, 71, self._lookup(event, 40))
        self.assertEqual(plans[0].trusted_travel_minutes, 40)
        plans = self._lookup(event, 151, self._lookup(event, 100))
        self.assertEqual(plans[0].trusted_travel_minutes, 100)

    def test_prior_outlier_trusted_recovers_on_next_normal_lookup(self):
        event = self._transit_event()
        prior = self._lookup(event, 134)  # 첫 조회 상한 초과 -> trusted None
        self.assertIsNone(prior[0].trusted_travel_minutes)
        pinned = SchedulePlan(**{**vars(self._lookup(event, 26)[0]), "trusted_travel_minutes": 134})
        plans = self._lookup(event, 26, [pinned])
        self.assertEqual(plans[0].trusted_travel_minutes, 26)
        self.assertEqual(plans[0].travel_minutes, 26)
        # 복구 뒤에는 다시 max 규칙
        plans = self._lookup(event, 40, plans)
        self.assertEqual(plans[0].trusted_travel_minutes, 40)

    def test_prior_high_trusted_with_high_normal_lookup_is_kept(self):
        event = self._transit_event()
        pinned = SchedulePlan(**{**vars(self._lookup(event, 26)[0]), "trusted_travel_minutes": 134})
        plans = self._lookup(event, 100, [pinned])  # 134 <= 150: 이상치 아님 -> max
        self.assertEqual(plans[0].trusted_travel_minutes, 134)

    def test_first_lookup_above_cap_is_estimated(self):
        event = self._transit_event()
        plans = self._lookup(event, 134)
        self.assertIsNone(plans[0].trusted_travel_minutes)
        self.assertTrue(plans[0].is_estimated)
        self.assertEqual(plans[0].travel_minutes, 30)
        self.assertEqual(plans[0].current_travel_minutes, 134)
        self.assertFalse(self._lookup(event, 120)[0].is_estimated)

    def test_large_travel_increase_is_urgent_until_event_starts(self):
        plan = self._make_plan()
        plan = SchedulePlan(**{**vars(plan), "event_start": datetime(2026, 4, 19, 19, 0, tzinfo=KST),
            "departure_time": datetime(2026, 4, 19, 16, 0, tzinfo=KST)})
        alert = ScheduledAlert("departure", plan.departure_time, plan)
        self.assertEqual(classify_alert(alert, datetime(2026, 4, 19, 17, 0, tzinfo=KST), self.settings), "catch_up")
        self.assertEqual(classify_alert(alert, plan.event_start + timedelta(minutes=1), self.settings), "expired")

    def _decision(self, event, minutes, source="api", transport="transit"):
        return DepartureDecision(
            event=event, transport_mode=transport, travel_minutes=minutes,
            buffer_minutes=10, departure_time=event.start_time - timedelta(minutes=minutes + 10),
            should_alert=False, is_estimated=source == "estimate", provider="google",
            travel_source=source,
        )

    def test_newer_early_window_prep_seals_older_catch_up(self):
        plan = self._make_plan()
        now = datetime(2026, 4, 19, 13, 20, tzinfo=KST)
        old = ScheduledAlert("prep", datetime(2026, 4, 19, 12, 15, tzinfo=KST), plan)
        new = ScheduledAlert("prep", datetime(2026, 4, 19, 13, 30, tzinfo=KST), plan)
        selected, sealed = select_latest_prep_alerts([old, new], now=now)
        self.assertEqual(selected, [new])
        self.assertEqual(sealed, [old])

    def test_get_due_alerts_returns_prep_and_departure(self):
        plan = self._make_plan()

        prep_due = get_due_alerts([plan], self.settings, now=datetime(2026, 4, 19, 13, 10, tzinfo=KST))
        departure_due = get_due_alerts([plan], self.settings, now=datetime(2026, 4, 19, 14, 20, tzinfo=KST))

        self.assertEqual([item.alert_type for item in prep_due], ["prep"])
        self.assertEqual([item.alert_type for item in departure_due], ["departure"])

    def test_early_departure_send_is_not_repeated_at_planned_time(self):
        plan = self._make_plan()
        early_time = plan.departure_time - timedelta(minutes=13)
        with tempfile.TemporaryDirectory() as tempdir, patch(
            "core.dedup.SENT_ALERTS_PATH", Path(tempdir) / "sent_alerts.json"
        ):
            early = [
                alert for alert in get_due_alerts([plan], self.settings, now=early_time)
                if alert.alert_type == "departure"
            ]
            self.assertEqual([alert.alert_type for alert in early], ["departure"])
            pending, _ = filter_pending_decisions(early, self.settings, now=early_time)
            mark_successful_deliveries(pending, self.settings, now=early_time)
            at_departure = [
                alert for alert in get_due_alerts([plan], self.settings, now=plan.departure_time)
                if alert.alert_type == "departure"
            ]
            later_pending, skipped = filter_pending_decisions(
                at_departure, self.settings, now=plan.departure_time
            )
        self.assertEqual(later_pending, [])
        self.assertEqual([alert.dedup_key for alert in skipped], [early[0].dedup_key])

    def test_classify_alert_on_time_catch_up_and_expired(self):
        plan = self._make_plan()
        prep = ScheduledAlert("prep", plan.prep_alert_time, plan)

        self.assertEqual(
            classify_alert(prep, datetime(2026, 4, 19, 13, 10, tzinfo=KST), self.settings),
            "on_time",
        )
        self.assertEqual(
            classify_alert(prep, datetime(2026, 4, 19, 13, 40, tzinfo=KST), self.settings),
            "catch_up",
        )
        self.assertEqual(
            classify_alert(prep, datetime(2026, 4, 19, 14, 16, tzinfo=KST), self.settings),
            "expired",
        )

    def test_departure_catch_up_uses_default_45_minutes(self):
        plan = self._make_plan()
        departure = ScheduledAlert("departure", plan.departure_time, plan)

        self.assertEqual(
            classify_alert(
                departure,
                plan.departure_time + timedelta(minutes=40),
                self.settings,
            ),
            "catch_up",
        )
        self.assertEqual(
            classify_alert(
                departure,
                plan.departure_time + timedelta(minutes=46),
                self.settings,
            ),
            "expired",
        )

    def test_departure_catch_up_respects_configured_minutes(self):
        plan = self._make_plan()
        departure = ScheduledAlert("departure", plan.departure_time, plan)
        settings = {
            "schedule": {
                **self.settings["schedule"],
                "departure_catchup_minutes": 60,
            }
        }

        self.assertEqual(
            classify_alert(
                departure,
                plan.departure_time + timedelta(minutes=50),
                settings,
            ),
            "catch_up",
        )

    def test_prep_at_departure_time_is_sealed_not_sent(self):
        plan = self._make_plan()
        candidates = get_alert_candidates([plan], self.settings, now=plan.departure_time)
        prep, departure = candidates
        self.assertEqual(prep.classification, "catch_up")
        selected, sealed = select_latest_prep_alerts(candidates)
        self.assertEqual([a.alert_type for a in selected], ["departure"])
        self.assertEqual(sealed, [prep])

    def test_prep_stage_inside_window_is_sealed_after_departure(self):
        plan = self._make_plan()
        stage = PrepStage("가짜 단계", plan.departure_time - timedelta(minutes=10))
        plan = replace(plan, stages=(stage,))
        now = plan.departure_time + timedelta(minutes=3)
        prep, departure = get_alert_candidates([plan], self.settings, now=now)
        self.assertEqual(classify_alert(prep, now, self.settings), "on_time")
        selected, sealed = select_latest_prep_alerts([prep, departure])
        self.assertEqual(selected, [departure])
        self.assertEqual(sealed, [prep])

    def test_prep_before_departure_still_selected(self):
        plan = self._make_plan()
        plan = replace(plan, stages=(
            PrepStage("가짜 첫 단계", plan.prep_alert_time),
            PrepStage("가짜 끝 단계", plan.departure_time - timedelta(minutes=30)),
        ))
        now = plan.departure_time - timedelta(minutes=1)
        older, latest, departure = get_alert_candidates([plan], self.settings, now=now)
        selected, sealed = select_latest_prep_alerts([older, latest, departure], now=now)
        self.assertEqual(selected, [latest, departure])
        self.assertEqual(sealed, [older])

    def test_other_event_prep_unaffected_by_departed_event(self):
        first = replace(self._make_plan(), event_id="fake-a")
        second = replace(first, event_id="fake-b",
                         departure_time=first.departure_time + timedelta(minutes=30))
        candidates = get_alert_candidates([first, second], self.settings, now=first.departure_time)
        selected, sealed = select_latest_prep_alerts(candidates)
        self.assertEqual([(a.event_id, a.alert_type) for a in selected],
                         [("fake-b", "prep"), ("fake-a", "departure")])
        self.assertEqual([(a.event_id, a.alert_type) for a in sealed], [("fake-a", "prep")])

    def test_get_due_alerts_at_departure_returns_departure_only(self):
        plan = self._make_plan()
        due = get_due_alerts([plan], self.settings, now=plan.departure_time)
        self.assertEqual([a.alert_type for a in due], ["departure"])

    def test_prep_catch_up_still_expires_at_departure_time(self):
        plan = self._make_plan()
        prep = ScheduledAlert("prep", plan.prep_alert_time, plan)
        settings = {
            "schedule": {
                **self.settings["schedule"],
                "departure_catchup_minutes": 90,
            }
        }

        self.assertEqual(
            classify_alert(prep, plan.departure_time, settings),
            "catch_up",
        )
        self.assertEqual(
            classify_alert(
                prep,
                plan.departure_time + timedelta(minutes=1),
                settings,
            ),
            "expired",
        )

    def test_select_latest_prep_alert_seals_older_stages(self):
        plan = self._make_plan()
        now = datetime(2026, 4, 19, 13, 50, tzinfo=KST)
        alerts = [
            ScheduledAlert(
                "prep",
                datetime(2026, 4, 19, 12, 45, tzinfo=KST),
                plan,
                classification="catch_up",
                evaluated_at=now,
            ),
            ScheduledAlert(
                "prep",
                datetime(2026, 4, 19, 13, 30, tzinfo=KST),
                plan,
                classification="catch_up",
                evaluated_at=now,
            ),
        ]

        selected, sealed = select_latest_prep_alerts(alerts, now=now)

        self.assertEqual([item.alert_time for item in selected], [alerts[1].alert_time])
        self.assertEqual([item.alert_time for item in sealed], [alerts[0].alert_time])

    def test_colliding_calendar_ids_select_prep_independently(self):
        a = self._make_plan()
        b = replace(a, event_start=a.event_start + timedelta(hours=1),
                    departure_time=a.departure_time + timedelta(hours=1))
        alerts = [ScheduledAlert("prep", self.now + timedelta(minutes=i), p, stage_id=str(i))
                  for p in (a, b) for i in (0, 1)]
        for now, expected in [(self.now + timedelta(minutes=2), [1, 3]), (a.departure_time, [3])]:
            selected, sealed = select_latest_prep_alerts(alerts, now=now)
            self.assertCountEqual(selected, [alerts[i] for i in expected])
            self.assertCountEqual(sealed, [a for i, a in enumerate(alerts) if i not in expected])

    def test_colliding_calendar_ids_keep_prior_plans_independent(self):
        from core.scheduler import _serialize_plan, _deserialize_plans
        a = self._transit_event()
        b = replace(a, start_time=a.start_time + timedelta(hours=1))
        prior = self._lookup(b, 43) + self._lookup(a, 26)
        decisions = [self._decision(e, 24) for e in (a, b)]
        with patch("core.scheduler.build_departure_decisions", return_value=decisions):
            plans = build_daily_plans(self.settings, self.now, [a, b], prior)
        self.assertEqual({p.event_start: p.travel_minutes for p in plans},
                         {a.start_time: 26, b.start_time: 43})
        restored = _deserialize_plans([_serialize_plan(p) for p in plans])
        def keys(items):
            return [ScheduledAlert("departure", p.departure_time, p).dedup_key for p in items]
        self.assertEqual(keys(plans), keys(restored))
        self.assertEqual(len(set(keys(restored))), 2)

    def _make_plan(self):
        return SchedulePlan(
            event_id="event-1",
            summary="스터디",
            location="강남",
            event_start=datetime(2026, 4, 19, 15, 0, tzinfo=KST),
            travel_minutes=35,
            is_estimated=False,
            departure_time=datetime(2026, 4, 19, 14, 15, tzinfo=KST),
            prep_alert_time=datetime(2026, 4, 19, 13, 15, tzinfo=KST),
            transport_mode="transit",
            provider="google",
            buffer_minutes=10,
        )

    def test_load_or_build_daily_schedule_rebuilds_today_snapshot_by_default(self):
        with tempfile.TemporaryDirectory() as tempdir:
            schedule_path = Path(tempdir) / "schedule_today.json"
            schedule_path.write_text(
                json.dumps(
                    {
                        "date": "2026-04-19",
                        "built_at": "2026-04-19T08:55:00+09:00",
                        "plans": [],
                    }
                ),
                encoding="utf-8",
            )
            new_plan = self._make_plan()

            with patch("core.scheduler.SCHEDULE_TODAY_PATH", schedule_path), patch(
                "core.scheduler.build_daily_plans",
                return_value=[new_plan],
            ) as mock_build:
                plans = load_or_build_daily_schedule(self.settings, now=self.now)

        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0].event_id, "event-1")
        mock_build.assert_called_once_with(self.settings, now=self.now, prior_plans=[])

    def test_load_or_build_daily_schedule_reuses_fresh_snapshot_when_ttl_enabled(self):
        settings = {
            **self.settings,
            "schedule": {
                **self.settings["schedule"],
                "snapshot_ttl_minutes": 10,
            },
        }
        with tempfile.TemporaryDirectory() as tempdir:
            schedule_path = Path(tempdir) / "schedule_today.json"
            schedule_path.write_text(
                json.dumps(
                    {
                        "date": self.now.date().isoformat(),
                        "version": 3,
                        "built_at": (self.now - timedelta(minutes=5)).isoformat(),
                        "plans": [self._serialized_plan()],
                    }
                ),
                encoding="utf-8",
            )

            with patch("core.scheduler.SCHEDULE_TODAY_PATH", schedule_path), patch(
                "core.scheduler.build_daily_plans"
            ) as mock_build:
                plans = load_or_build_daily_schedule(settings, now=self.now)

        self.assertEqual([plan.event_id for plan in plans], ["event-1"])
        mock_build.assert_not_called()

    def test_load_or_build_daily_schedule_rebuilds_corrupt_snapshots(self):
        valid_plan = self._serialized_plan()
        invalid_plans = {
            "missing plans": {},
            "null plans": {"plans": None},
            "object plans": {"plans": valid_plan},
            "string plans": {"plans": "invalid"},
            "mixed plans": {"plans": [valid_plan, None]},
            "missing required key": {
                "plans": [{key: value for key, value in valid_plan.items() if key != "event_id"}],
            },
        }
        for field, value in (
            ("summary", 123),
            ("is_estimated", 0),
            ("event_start", "invalid"),
            ("departure_time", None),
            ("event_end", ""),
            ("travel_minutes", True),
            ("buffer_minutes", 10.0),
            ("trusted_travel_minutes", False),
            ("current_travel_minutes", "35"),
            ("occasion", None),
            ("travel_source", []),
            ("stages", {}),
            ("stages", [None]),
            ("stages", [{"label": 1, "alert_time": valid_plan["departure_time"]}]),
            ("stages", [{"label": "Test prep", "alert_time": "invalid"}]),
            ("stages", [{"label": "Test prep"}]),
        ):
            invalid_plans[f"{field}={value!r}"] = {
                "plans": [{**valid_plan, field: value}],
            }

        plan = self._make_plan()
        built_at = self.now - timedelta(minutes=5)
        with tempfile.TemporaryDirectory() as tempdir:
            schedule_path = Path(tempdir) / "schedule_today.json"
            for ttl in (10, 0):
                settings = {
                    **self.settings,
                    "schedule": {**self.settings["schedule"], "snapshot_ttl_minutes": ttl},
                }
                for case, payload in invalid_plans.items():
                    with self.subTest(ttl=ttl, case=case):
                        schedule_path.write_text(json.dumps({
                            "date": self.now.date().isoformat(),
                            "version": 3,
                            "built_at": built_at.isoformat(),
                            **payload,
                        }), encoding="utf-8")

                        with patch("core.scheduler.SCHEDULE_TODAY_PATH", schedule_path), patch(
                            "core.scheduler.build_daily_plans", return_value=[plan]
                        ) as mock_build:
                            plans = load_or_build_daily_schedule(settings, now=self.now)

                        mock_build.assert_called_once_with(settings, now=self.now, prior_plans=[])
                        self.assertEqual(plans, [plan])
                        snapshot = json.loads(schedule_path.read_text(encoding="utf-8"))
                        self.assertEqual(snapshot["version"], 3)
                        self.assertEqual(snapshot["date"], self.now.date().isoformat())
                        self.assertEqual(snapshot["built_at"], self.now.isoformat())
                        self.assertEqual(len(snapshot["plans"]), 1)
                        saved_plan = snapshot["plans"][0]
                        self.assertEqual(saved_plan["event_id"], plan.event_id)
                        self.assertEqual(saved_plan["departure_time"], plan.departure_time.isoformat())
                        self.assertEqual(saved_plan["stages"][-1]["label"], "출발")

    def test_load_or_build_daily_schedule_rebuilds_invalid_utf8_snapshot(self):
        plan = self._make_plan()
        with tempfile.TemporaryDirectory() as tempdir:
            schedule_path = Path(tempdir) / "schedule_today.json"
            for ttl in (10, 0):
                settings = {
                    **self.settings,
                    "schedule": {**self.settings["schedule"], "snapshot_ttl_minutes": ttl},
                }
                with self.subTest(ttl=ttl):
                    schedule_path.write_bytes(b"\xff\xfe{\"broken\":")

                    with patch("core.scheduler.SCHEDULE_TODAY_PATH", schedule_path), patch(
                        "core.scheduler.build_daily_plans", return_value=[plan]
                    ) as mock_build:
                        plans = load_or_build_daily_schedule(settings, now=self.now)

                    mock_build.assert_called_once_with(settings, now=self.now, prior_plans=[])
                    self.assertEqual(plans, [plan])
                    snapshot = json.loads(schedule_path.read_text(encoding="utf-8"))
                    self.assertEqual(snapshot["version"], 3)

    def test_load_or_build_daily_schedule_rebuilds_deeply_nested_snapshot(self):
        depth = max(100_000, sys.getrecursionlimit() * 2)
        nested = b"[" * depth + b"0" + b"]" * depth
        with self.assertRaises(RecursionError):
            json.loads(nested)

        plan = self._make_plan()
        with tempfile.TemporaryDirectory() as tempdir:
            schedule_path = Path(tempdir) / "schedule_today.json"
            for ttl in (10, 0):
                settings = {
                    **self.settings,
                    "schedule": {**self.settings["schedule"], "snapshot_ttl_minutes": ttl},
                }
                with self.subTest(ttl=ttl):
                    schedule_path.write_bytes(nested)

                    with patch("core.scheduler.SCHEDULE_TODAY_PATH", schedule_path), patch(
                        "core.scheduler.build_daily_plans", return_value=[plan]
                    ) as mock_build:
                        plans = load_or_build_daily_schedule(settings, now=self.now)

                    mock_build.assert_called_once_with(settings, now=self.now, prior_plans=[])
                    self.assertEqual(plans, [plan])
                    snapshot = json.loads(schedule_path.read_text(encoding="utf-8"))
                    self.assertEqual(snapshot["version"], 3)

    def test_load_or_build_daily_schedule_rebuilds_oversized_integer_snapshot(self):
        oversized = b'{"plans":[{"travel_minutes":' + b"9" * 4301 + b'}]}'
        limit = getattr(sys, "get_int_max_str_digits", lambda: 0)()
        if 0 < limit < 4301:
            with self.assertRaises(ValueError) as error:
                json.loads(oversized)
            self.assertNotIsInstance(error.exception, json.JSONDecodeError)
            load_context = contextlib.nullcontext()
        else:
            json.loads(oversized)
            load_context = patch("core.scheduler.json.load", side_effect=ValueError)

        plan = self._make_plan()
        with tempfile.TemporaryDirectory() as tempdir:
            schedule_path = Path(tempdir) / "schedule_today.json"
            for ttl in (10, 0):
                settings = {
                    **self.settings,
                    "schedule": {**self.settings["schedule"], "snapshot_ttl_minutes": ttl},
                }
                with self.subTest(ttl=ttl):
                    schedule_path.write_bytes(oversized)

                    with load_context, patch("core.scheduler.SCHEDULE_TODAY_PATH", schedule_path), patch(
                        "core.scheduler.build_daily_plans", return_value=[plan]
                    ) as mock_build:
                        self.assertEqual(_load_schedule_snapshot(), {})
                        plans = load_or_build_daily_schedule(settings, now=self.now)

                    mock_build.assert_called_once_with(settings, now=self.now, prior_plans=[])
                    self.assertEqual(plans, [plan])
                    snapshot = json.loads(schedule_path.read_text(encoding="utf-8"))
                    self.assertEqual(snapshot["version"], 3)
                    self.assertEqual(snapshot["date"], self.now.date().isoformat())
                    self.assertEqual(snapshot["built_at"], self.now.isoformat())
                    self.assertEqual(len(snapshot["plans"]), 1)
                    saved_plan = snapshot["plans"][0]
                    self.assertEqual(saved_plan["event_id"], plan.event_id)
                    self.assertEqual(saved_plan["departure_time"], plan.departure_time.isoformat())
                    self.assertEqual(saved_plan["stages"][-1]["label"], "출발")

    def test_load_or_build_daily_schedule_reuses_fresh_empty_snapshot(self):
        settings = {
            **self.settings,
            "schedule": {**self.settings["schedule"], "snapshot_ttl_minutes": 10},
        }
        with tempfile.TemporaryDirectory() as tempdir:
            schedule_path = Path(tempdir) / "schedule_today.json"
            schedule_path.write_text(json.dumps({
                "date": self.now.date().isoformat(),
                "version": 3,
                "built_at": (self.now - timedelta(minutes=5)).isoformat(),
                "plans": [],
            }), encoding="utf-8")
            with patch("core.scheduler.SCHEDULE_TODAY_PATH", schedule_path), patch(
                "core.scheduler.build_daily_plans"
            ) as mock_build:
                plans = load_or_build_daily_schedule(settings, now=self.now)

        self.assertEqual(plans, [])
        mock_build.assert_not_called()

    def test_schedule_snapshot_recovery_preserves_departure_dedup(self):
        plan = self._make_plan()
        departure = ScheduledAlert("departure", plan.departure_time, plan)
        cached_plan = self._serialized_plan()
        self.assertEqual(cached_plan["stages"][-1]["alert_key"], departure.dedup_key)
        with tempfile.TemporaryDirectory() as tempdir:
            schedule_path = Path(tempdir) / "schedule_today.json"
            schedule_path.write_text(json.dumps({
                "date": self.now.date().isoformat(),
                "version": 3,
                "built_at": self.now.isoformat(),
                "plans": [cached_plan, None],
            }), encoding="utf-8")
            sent_alerts_path = Path(tempdir) / "sent_alerts.json"
            sent_alerts_path.write_text(json.dumps({
                short_id(departure.dedup_key): {
                    "status": "sent",
                    "sent_at": departure.alert_time.isoformat(),
                    "event_start": plan.event_start.isoformat(),
                },
            }, indent=2), encoding="utf-8")
            original_bytes = sent_alerts_path.read_bytes()

            with patch("core.scheduler.SCHEDULE_TODAY_PATH", schedule_path), patch(
                "core.scheduler.build_daily_plans", return_value=[plan]
            ) as mock_build, patch("core.dedup.SENT_ALERTS_PATH", sent_alerts_path):
                recovered = load_or_build_daily_schedule(self.settings, now=self.now)
                mock_build.assert_called_once_with(self.settings, now=self.now, prior_plans=[])
                self.assertEqual(sent_alerts_path.read_bytes(), original_bytes)
                candidates = [
                    alert for alert in get_alert_candidates(
                        recovered, self.settings, now=plan.departure_time
                    )
                    if alert.alert_type == "departure"
                ]
                self.assertEqual([alert.dedup_key for alert in candidates], [departure.dedup_key])
                pending, skipped = filter_pending_decisions(
                    candidates, self.settings, now=plan.departure_time
                )

        self.assertEqual(pending, [])
        self.assertEqual(skipped, candidates)

    def test_stage_snapshot_round_trip_keeps_alert_keys(self):
        plan = self._make_plan()
        stage = PrepStage("준비 시작", plan.departure_time - timedelta(minutes=60))
        plan = SchedulePlan(**{**vars(plan), "prep_alert_time": None, "stages": (stage,)})
        with tempfile.TemporaryDirectory() as tempdir:
            schedule_path = Path(tempdir) / "schedule_today.json"
            with patch("core.scheduler.SCHEDULE_TODAY_PATH", schedule_path), patch(
                "core.scheduler.build_daily_plans", return_value=[plan]
            ):
                load_or_build_daily_schedule(self.settings, now=self.now)
            snapshot = json.loads(schedule_path.read_text(encoding="utf-8"))
            cached_settings = {**self.settings, "schedule": {**self.settings["schedule"], "snapshot_ttl_minutes": 10}}
            with patch("core.scheduler.SCHEDULE_TODAY_PATH", schedule_path), patch(
                "core.scheduler.build_daily_plans"
            ) as mock_build:
                restored = load_or_build_daily_schedule(cached_settings, now=self.now + timedelta(minutes=5))
        self.assertEqual(restored[0].stages, (stage,))
        self.assertEqual(
            snapshot["plans"][0]["stages"][0]["alert_key"],
            ScheduledAlert("prep", stage.alert_time, plan, stage_id=stage.stage_id).dedup_key,
        )
        mock_build.assert_not_called()

    def test_route_guide_is_not_persisted_to_snapshot(self):
        plan = SchedulePlan(**{
            **vars(self._make_plan()),
            "route_guide": RouteGuide((RouteSegment("transit", line="2호선", origin="강남역"),)),
        })
        with tempfile.TemporaryDirectory() as tempdir:
            schedule_path = Path(tempdir) / "schedule_today.json"
            with patch("core.scheduler.SCHEDULE_TODAY_PATH", schedule_path), patch(
                "core.scheduler.build_daily_plans", return_value=[plan]
            ):
                loaded = load_or_build_daily_schedule(self.settings, now=self.now)
            snapshot = json.loads(schedule_path.read_text(encoding="utf-8"))

        self.assertIsNotNone(loaded[0].route_guide)
        self.assertNotIn("route_guide", snapshot["plans"][0])
        self.assertNotIn("강남역", json.dumps(snapshot, ensure_ascii=False))

    def test_transit_baseline_survives_schedule_rebuild(self):
        event = CalendarEvent("test", "Gangnam", datetime(2026, 4, 19, 19, 0, tzinfo=KST), "event-1")
        with tempfile.TemporaryDirectory() as tempdir:
            schedule_path = Path(tempdir) / "schedule_today.json"
            with patch("core.scheduler.SCHEDULE_TODAY_PATH", schedule_path), patch(
                "core.scheduler._get_today_events", return_value=[event]
            ), patch("core.scheduler.build_departure_decisions", side_effect=[
                [self._decision(event, 50)], [self._decision(event, 45)],
            ]):
                first = load_or_build_daily_schedule(self.settings, now=self.now)
                second = load_or_build_daily_schedule(self.settings, now=self.now + timedelta(minutes=5))
            snapshot = json.loads(schedule_path.read_text(encoding="utf-8"))
        self.assertEqual(first[0].travel_minutes, 50)
        self.assertEqual(second[0].travel_minutes, 50)
        self.assertEqual(second[0].current_travel_minutes, 45)
        self.assertFalse(second[0].is_estimated)
        self.assertEqual(snapshot["plans"][0]["trusted_travel_minutes"], 50)
        self.assertEqual(snapshot["plans"][0]["current_travel_minutes"], 45)
        self.assertEqual(snapshot["plans"][0]["departure_time"], "2026-04-19T18:00:00+09:00")

    def test_load_or_build_daily_schedule_returns_plans_when_snapshot_write_fails(self):
        plan = self._make_plan()
        stderr = io.StringIO()
        with tempfile.TemporaryDirectory() as tempdir:
            schedule_path = Path(tempdir) / "schedule_today.json"
            with patch("core.scheduler.SCHEDULE_TODAY_PATH", schedule_path), patch(
                "core.scheduler.build_daily_plans", return_value=[plan]
            ), patch(
                "core.scheduler.json.dump", side_effect=OSError("secret-path-detail")
            ), contextlib.redirect_stderr(stderr):
                plans = load_or_build_daily_schedule(self.settings, now=self.now)
            leftovers = list(Path(tempdir).iterdir())

        self.assertEqual(plans, [plan])
        self.assertEqual(leftovers, [])
        self.assertIn("OSError", stderr.getvalue())
        self.assertNotIn("secret-path-detail", stderr.getvalue())
        self.assertNotIn(tempdir, stderr.getvalue())

    def test_load_or_build_daily_schedule_survives_unwritable_snapshot_path(self):
        event = CalendarEvent("test", "Gangnam", datetime(2026, 4, 19, 19, 0, tzinfo=KST), "event-1")
        with tempfile.TemporaryDirectory() as tempdir:
            blocker = Path(tempdir) / "blocker"
            blocker.write_text("x", encoding="utf-8")
            schedule_path = blocker / "schedule_today.json"
            with patch("core.scheduler.SCHEDULE_TODAY_PATH", schedule_path), patch(
                "core.scheduler._get_today_events", return_value=[event]
            ), patch("core.scheduler.build_departure_decisions", return_value=[
                self._decision(event, 50)
            ]), contextlib.redirect_stderr(io.StringIO()):
                plans = load_or_build_daily_schedule(self.settings, now=self.now)

        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0].event_id, "event-1")
        self.assertEqual(plans[0].travel_minutes, 50)

    def test_snapshot_write_failure_does_not_swallow_other_errors(self):
        with tempfile.TemporaryDirectory() as tempdir:
            schedule_path = Path(tempdir) / "schedule_today.json"
            with patch("core.scheduler.SCHEDULE_TODAY_PATH", schedule_path), patch(
                "core.scheduler.build_daily_plans", return_value=[self._make_plan()]
            ), patch("core.scheduler._save_schedule_snapshot", side_effect=ValueError):
                with self.assertRaises(ValueError):
                    load_or_build_daily_schedule(self.settings, now=self.now)

    def test_schedule_rebuild_does_not_modify_dedup_state(self):
        with tempfile.TemporaryDirectory() as tempdir:
            schedule_path = Path(tempdir) / "schedule_today.json"
            sent_alerts_path = Path(tempdir) / "sent_alerts.json"
            plan = self._make_plan()
            departure_alert = ScheduledAlert(
                alert_type="departure",
                alert_time=plan.departure_time,
                plan=plan,
            )
            original_dedup = {
                departure_alert.dedup_key: {
                    "status": "sent",
                    "sent_at": "2026-04-19T14:15:00+09:00",
                    "event_start": plan.event_start.isoformat(),
                }
            }
            sent_alerts_path.write_text(
                json.dumps(original_dedup),
                encoding="utf-8",
            )

            with patch("core.scheduler.SCHEDULE_TODAY_PATH", schedule_path), patch(
                "core.scheduler.build_daily_plans",
                return_value=[plan],
            ), patch("core.dedup.SENT_ALERTS_PATH", sent_alerts_path):
                load_or_build_daily_schedule(self.settings, now=self.now)
                pending, skipped = filter_pending_decisions(
                    [departure_alert],
                    self.settings,
                    now=plan.departure_time,
                )

            persisted_dedup = json.loads(sent_alerts_path.read_text(encoding="utf-8"))
            snapshot = json.loads(schedule_path.read_text(encoding="utf-8"))

        self.assertEqual(
            persisted_dedup,
            {short_id(departure_alert.dedup_key): original_dedup[departure_alert.dedup_key]},
        )
        self.assertEqual(snapshot["built_at"], self.now.isoformat())
        self.assertEqual(snapshot["version"], 3)
        self.assertEqual(snapshot["plans"][0]["stages"][-1]["label"], "출발")
        self.assertEqual(snapshot["plans"][0]["stages"][-1]["alert_key"], departure_alert.dedup_key)
        self.assertNotIn("prep_alert_time", snapshot["plans"][0])
        self.assertEqual(pending, [])
        self.assertEqual(skipped, [departure_alert])

    def _ttl_settings(self):
        return {**self.settings, "schedule": {**self.settings["schedule"], "snapshot_ttl_minutes": 10}}

    def _write_snapshot(self, path, now):
        path.write_text(json.dumps({
            "date": now.date().isoformat(), "version": 3,
            "built_at": (now - timedelta(minutes=5)).isoformat(),
            "plans": [self._serialized_plan()],
        }), encoding="utf-8")

    def test_fresh_snapshot_is_rechecked_inside_departure_window(self):
        now = datetime(2026, 4, 19, 14, 0, tzinfo=KST)
        rebuilt = self._make_plan()
        with tempfile.TemporaryDirectory() as tempdir:
            path = Path(tempdir) / "schedule_today.json"
            self._write_snapshot(path, now)
            with patch("core.scheduler.SCHEDULE_TODAY_PATH", path), patch(
                "core.scheduler.build_daily_plans", return_value=[rebuilt]
            ) as mock_build:
                plans = load_or_build_daily_schedule(self._ttl_settings(), now=now)
        mock_build.assert_called_once()
        prior = mock_build.call_args.kwargs["prior_plans"]
        self.assertEqual([p.event_id for p in prior], ["event-1"])
        self.assertEqual(prior[0].departure_time, datetime(2026, 4, 19, 14, 15, tzinfo=KST))
        self.assertEqual(plans, [rebuilt])

    def test_fresh_snapshot_is_reused_outside_departure_window(self):
        departure = datetime(2026, 4, 19, 14, 15, tzinfo=KST)
        start = departure - timedelta(minutes=25)
        cases = [
            ("too early", start - timedelta(minutes=1), False),
            ("window start inclusive", start, True),
            ("window end inclusive", departure + timedelta(minutes=15), True),
            ("after window", departure + timedelta(minutes=16), False),
            ("at event start", datetime(2026, 4, 19, 15, 0, tzinfo=KST), False),
        ]
        for name, now, expect_rebuild in cases:
            with self.subTest(name), tempfile.TemporaryDirectory() as tempdir:
                path = Path(tempdir) / "schedule_today.json"
                self._write_snapshot(path, now)
                with patch("core.scheduler.SCHEDULE_TODAY_PATH", path), patch(
                    "core.scheduler.build_daily_plans", return_value=[self._make_plan()]
                ) as mock_build:
                    load_or_build_daily_schedule(self._ttl_settings(), now=now)
                self.assertEqual(mock_build.called, expect_rebuild)

    def _recheck(self, first_minutes, second_minutes, event=None):
        event = event or self._transit_event()
        settings = self._ttl_settings()
        t1 = datetime(2026, 4, 19, 10, 0, tzinfo=KST)
        # event 19:00, first departure = 19:00 - (first+10): inside window at t2
        t2 = datetime(2026, 4, 19, 19, 0, tzinfo=KST) - timedelta(minutes=first_minutes + 10 + 5)
        with tempfile.TemporaryDirectory() as tempdir:
            path = Path(tempdir) / "schedule_today.json"
            with patch("core.scheduler.SCHEDULE_TODAY_PATH", path), patch(
                "core.scheduler._get_today_events", return_value=[event]
            ), patch("core.scheduler.build_departure_decisions", side_effect=[
                [self._decision(event, first_minutes)], [self._decision(event, second_minutes)],
            ]) as mock_decisions:
                first = load_or_build_daily_schedule(settings, now=t1)
                # keep snapshot fresh relative to t2
                snap = json.loads(path.read_text(encoding="utf-8"))
                snap["built_at"] = (t2 - timedelta(minutes=5)).isoformat()
                path.write_text(json.dumps(snap), encoding="utf-8")
                second = load_or_build_daily_schedule(settings, now=t2)
            self.assertEqual(mock_decisions.call_count, 2)
        return first[0], second[0]

    def test_recheck_increase_moves_departure_earlier_and_keeps_alert_key(self):
        first, second = self._recheck(50, 58)
        self.assertLess(second.departure_time, first.departure_time)
        self.assertEqual(second.travel_minutes, 58)
        self.assertEqual(second.trusted_travel_minutes, 58)
        before = ScheduledAlert("departure", first.departure_time, first)
        after = ScheduledAlert("departure", second.departure_time, second)
        self.assertEqual(before.dedup_key, after.dedup_key)

    def test_recheck_decrease_and_outlier_do_not_delay_departure(self):
        first, second = self._recheck(50, 45)
        self.assertEqual(second.departure_time, first.departure_time)
        self.assertEqual(second.current_travel_minutes, 45)
        first, second = self._recheck(26, 134)
        self.assertEqual(second.trusted_travel_minutes, 26)
        self.assertEqual(second.departure_time, first.departure_time)

    def test_recheck_after_sent_departure_alert_is_not_resent(self):
        first, second = self._recheck(50, 58)
        sent_time = first.departure_time
        with tempfile.TemporaryDirectory() as tempdir, patch(
            "core.dedup.SENT_ALERTS_PATH", Path(tempdir) / "sent_alerts.json"
        ):
            sent = [ScheduledAlert("departure", first.departure_time, first)]
            pending, _ = filter_pending_decisions(sent, self.settings, now=sent_time)
            mark_successful_deliveries(pending, self.settings, now=sent_time)
            again = [ScheduledAlert("departure", second.departure_time, second)]
            later, skipped = filter_pending_decisions(again, self.settings, now=sent_time)
        self.assertEqual(len(pending), 1)
        self.assertEqual(later, [])
        self.assertEqual(len(skipped), 1)

    def _after_midnight_event(self):
        return CalendarEvent(
            "test", "Gangnam", datetime(2027, 1, 1, 0, 20, tzinfo=KST), "event-midnight",
        )

    def test_next_day_after_midnight_event_included_when_departure_today(self):
        event = self._after_midnight_event()
        now = datetime(2026, 12, 31, 23, 0, tzinfo=KST)
        with patch("core.scheduler.build_departure_decisions", return_value=[
            self._decision(event, 30)
        ]):
            plans = build_daily_plans(self.settings, now=now, events=[event])
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0].event_id, "event-midnight")
        self.assertEqual(plans[0].departure_time, datetime(2026, 12, 31, 23, 40, tzinfo=KST))
        departure_now = datetime(2026, 12, 31, 23, 40, tzinfo=KST)
        candidates = [
            alert for alert in get_alert_candidates(plans, self.settings, now=departure_now)
            if alert.alert_type == "departure"
        ]
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].classification, "on_time")

    def test_next_day_event_with_next_day_alerts_excluded(self):
        late_morning = CalendarEvent(
            "test", "Gangnam", datetime(2027, 1, 1, 10, 0, tzinfo=KST), "event-morning",
        )
        early_morning = CalendarEvent(
            "test", "Gangnam", datetime(2027, 1, 1, 5, 0, tzinfo=KST), "event-dawn",
        )
        now = datetime(2026, 12, 31, 23, 0, tzinfo=KST)
        decisions = [
            self._decision(late_morning, 30),
            self._decision(early_morning, 150, transport="car"),
        ]
        with patch("core.scheduler.build_departure_decisions", return_value=decisions):
            plans = build_daily_plans(self.settings, now=now, events=[late_morning, early_morning])
            # 05:00 일정의 가장 이른 준비 단계가 내일 01시대인지 확인용으로 직접 계산한다.
            dawn_departure = early_morning.start_time - timedelta(minutes=160)
        self.assertEqual(plans, [])
        self.assertEqual(dawn_departure, datetime(2027, 1, 1, 2, 20, tzinfo=KST))
        self.assertEqual((dawn_departure - timedelta(minutes=60)).hour, 1)

    @contextlib.contextmanager
    def _midnight_transit_snapshot(self, minutes_before=5):
        midnight = datetime(2027, 1, 1, tzinfo=KST)
        event = CalendarEvent("Test", "A", midnight + timedelta(hours=1), "test-transit")
        self.settings["prep_profiles"] = {
            "casual": {"stages": [{"label": "Test prep", "minutes_before_departure": 10}]}
        }
        with tempfile.TemporaryDirectory() as tempdir:
            path = Path(tempdir) / "schedule_today.json"
            with patch("core.scheduler.SCHEDULE_TODAY_PATH", path), patch(
                "core.scheduler._get_today_events", return_value=[event]
            ) as calendar, patch("core.scheduler.build_departure_decisions") as decisions:
                decisions.return_value = [self._decision(event, 50)]
                now = midnight - timedelta(minutes=minutes_before)
                first, = load_or_build_daily_schedule(self.settings, now)
                self.assertEqual(first.trusted_travel_minutes, 50)
                self.assertEqual(first.stages[0].alert_time, midnight - timedelta(minutes=10))
                decisions.return_value = [self._decision(event, 40, "cache")]
                yield midnight, event, path, calendar, decisions

    def test_transit_baseline_survives_midnight_cache_fallback(self):
        with self._midnight_transit_snapshot(10) as (midnight, event, path, _, decisions):
            decisions.return_value = [self._decision(event, 40)]
            prior, = load_or_build_daily_schedule(self.settings, midnight - timedelta(minutes=5))
            self.assertEqual(prior.trusted_travel_minutes, 50)
            self.assertEqual(prior.current_travel_minutes, 40)
            decisions.return_value = [self._decision(event, 40, "cache")]
            plans = load_or_build_daily_schedule(self.settings, midnight)
            plan, = plans
            self.assertEqual(plan.trusted_travel_minutes, 50)
            self.assertEqual(plan.travel_minutes, 50)
            self.assertEqual(plan.departure_time, midnight)
            self.assertEqual(plan.travel_source, "cache")
            self.assertTrue(plan.is_estimated)
            self.assertIsNone(plan.current_travel_minutes)
            alerts = get_alert_candidates(plans, self.settings, now=midnight)
            self.assertEqual([a.alert_time for a in alerts if a.alert_type == "departure"], [midnight])
            snapshot = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(snapshot["date"], "2027-01-01")
            self.assertEqual(snapshot["plans"][0]["trusted_travel_minutes"], 50)

    def test_midnight_destination_change_resets_transit_baseline(self):
        with self._midnight_transit_snapshot() as (midnight, event, _, calendar, decisions):
            changed = replace(event, location="B")
            calendar.return_value = [changed]
            decisions.return_value = [self._decision(changed, 40, "cache")]
            plan, = load_or_build_daily_schedule(self.settings, midnight)
            self.assertIsNone(plan.trusted_travel_minutes)
            self.assertEqual(plan.travel_minutes, 40)
            self.assertEqual(plan.departure_time, midnight + timedelta(minutes=10))

    def test_previous_day_snapshot_never_reused_as_today_with_ttl(self):
        self.settings["schedule"]["snapshot_ttl_minutes"] = 30
        with self._midnight_transit_snapshot() as (midnight, _, path, calendar, decisions):
            calendar.reset_mock()
            calendar.return_value = []
            decisions.return_value = []
            self.assertEqual(load_or_build_daily_schedule(self.settings, midnight), [])
            calendar.assert_called_once_with(midnight)
            snapshot = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(snapshot["date"], "2027-01-01")
            self.assertEqual(snapshot["plans"], [])

    def test_transit_baseline_ignores_snapshot_older_than_yesterday(self):
        with self._midnight_transit_snapshot() as (midnight, _, path, _, _):
            snapshot = json.loads(path.read_text(encoding="utf-8"))
            snapshot["date"] = "2026-12-30"
            path.write_text(json.dumps(snapshot), encoding="utf-8")
            plan, = load_or_build_daily_schedule(self.settings, midnight)
            self.assertIsNone(plan.trusted_travel_minutes)
            self.assertEqual(plan.travel_minutes, 40)

    def test_after_midnight_departure_not_resent_after_rebuild(self):
        event = self._after_midnight_event()
        sent_time = datetime(2026, 12, 31, 23, 40, tzinfo=KST)
        rebuild_time = datetime(2027, 1, 1, 0, 5, tzinfo=KST)
        with tempfile.TemporaryDirectory() as tempdir:
            schedule_path = Path(tempdir) / "schedule_today.json"
            with patch("core.scheduler.SCHEDULE_TODAY_PATH", schedule_path), patch(
                "core.dedup.SENT_ALERTS_PATH", Path(tempdir) / "sent_alerts.json"
            ), patch("core.scheduler._get_today_events", return_value=[event]), patch(
                "core.scheduler.build_departure_decisions",
                side_effect=lambda events, now=None: [self._decision(event, 30)],
            ):
                first = load_or_build_daily_schedule(self.settings, now=sent_time)
                sent = [
                    alert for alert in get_alert_candidates(first, self.settings, now=sent_time)
                    if alert.alert_type == "departure"
                ]
                pending, _ = filter_pending_decisions(sent, self.settings, now=sent_time)
                mark_successful_deliveries(pending, self.settings, now=sent_time)
                rebuilt = load_or_build_daily_schedule(self.settings, now=rebuild_time)
                again = get_alert_candidates(rebuilt, self.settings, now=rebuild_time)
                later, skipped = filter_pending_decisions(again, self.settings, now=rebuild_time)
            snapshot = json.loads(schedule_path.read_text(encoding="utf-8"))
        self.assertEqual(len(pending), 1)
        self.assertEqual(len(rebuilt), 1)
        self.assertEqual([alert.alert_type for alert in later if alert.alert_type == "departure"], [])
        self.assertIn(pending[0].dedup_key, [alert.dedup_key for alert in skipped])
        self.assertEqual(snapshot["date"], "2027-01-01")

    @contextlib.contextmanager
    def _mock_driving_calendar(self, current_time, events, minutes):
        def upcoming(lookahead_hours):
            end = current_time + timedelta(hours=lookahead_hours)
            return [event for event in events if current_time <= event.start_time < end]

        def decisions(selected, now):
            return [self._decision(event, minutes, transport="driving") for event in selected]

        with patch("core.scheduler.get_upcoming_events", side_effect=upcoming), patch(
            "core.scheduler.build_departure_decisions", side_effect=decisions
        ):
            yield

    def _morning_travel_event(self):
        return CalendarEvent(
            "test", "place", datetime(2027, 1, 1, 6, 30, tzinfo=KST), "travel-1",
            occasion_override="travel",
        )

    def test_next_day_morning_travel_prep_due_today(self):
        now = datetime(2026, 12, 31, 23, 50, tzinfo=KST)
        query_time = now.replace(minute=0)
        with self._mock_driving_calendar(query_time, [self._morning_travel_event()], 210):
            plans = build_daily_plans(self.settings, now=query_time)
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0].departure_time, datetime(2027, 1, 1, 2, 50, tzinfo=KST))
        alerts = get_alert_candidates(plans, self.settings, now=now)
        self.assertEqual(
            [(a.alert_type, a.alert_time, a.classification) for a in alerts],
            [("prep", now, "on_time")],
        )

    def test_next_day_after_six_departure_due_today(self):
        now = datetime(2026, 12, 31, 23, 50, tzinfo=KST)
        query_time = now.replace(minute=0)
        event = CalendarEvent(
            "test", "place", datetime(2027, 1, 1, 6, 10, tzinfo=KST), "drive-1",
        )
        with self._mock_driving_calendar(query_time, [event], 370):
            plans = build_daily_plans(self.settings, now=query_time)
        alerts = get_alert_candidates(plans, self.settings, now=now)
        self.assertEqual(
            [(a.alert_time, a.classification) for a in alerts if a.alert_type == "departure"],
            [(now, "on_time")],
        )

    def test_extended_lookahead_excludes_unrelated_future_events(self):
        now = datetime(2026, 12, 31, 23, 5, tzinfo=KST)
        events = [
            CalendarEvent("test", "place", start, event_id)
            for start, event_id in (
                (now.replace(minute=55), "today"),
                (datetime(2027, 1, 1, 6, tzinfo=KST), "boundary"),
                (datetime(2027, 1, 1, 12, tzinfo=KST), "noon"),
                (datetime(2027, 1, 2, 0, 2, tzinfo=KST), "rounded"),
            )
        ]
        with self._mock_driving_calendar(now, events, 30):
            plans = build_daily_plans(self.settings, now=now)
        self.assertEqual([plan.event_id for plan in plans], ["today"])

    def test_previous_night_travel_prep_not_resent_after_midnight(self):
        sent = datetime(2026, 12, 31, 23, 50, tzinfo=KST)
        rebuild_time = datetime(2027, 1, 1, 0, 5, tzinfo=KST)
        events = [self._morning_travel_event()]
        with tempfile.TemporaryDirectory() as tempdir:
            snapshot = Path(tempdir) / "schedule_today.json"
            with patch("core.scheduler.SCHEDULE_TODAY_PATH", snapshot), patch(
                "core.dedup.SENT_ALERTS_PATH", Path(tempdir) / "sent_alerts.json"
            ):
                with self._mock_driving_calendar(sent, events, 210):
                    first = load_or_build_daily_schedule(self.settings, now=sent)
                alerts = get_alert_candidates(first, self.settings, now=sent)
                pending, _ = filter_pending_decisions(alerts, self.settings, now=sent)
                self.assertEqual([a.alert_type for a in pending], ["prep"])
                mark_successful_deliveries(pending, self.settings, now=sent)
                with self._mock_driving_calendar(rebuild_time, events, 210):
                    rebuilt = load_or_build_daily_schedule(self.settings, now=rebuild_time)
                again = get_alert_candidates(rebuilt, self.settings, now=rebuild_time)
                later, skipped = filter_pending_decisions(again, self.settings, now=rebuild_time)
            self.assertEqual(json.loads(snapshot.read_text(encoding="utf-8"))["date"], "2027-01-01")
        self.assertEqual(later, [])
        self.assertIn(pending[0].dedup_key, [a.dedup_key for a in skipped])
        self.assertIn(
            datetime(2027, 1, 1, 2, 20, tzinfo=KST),
            [stage.alert_time for stage in rebuilt[0].stages],
        )

    def test_today_events_lookahead_covers_full_next_day(self):
        from core.scheduler import _get_today_events

        for now, hours in (
            (datetime(2026, 12, 31, 23, 0, tzinfo=KST), 25),
            (datetime(2026, 12, 31, 9, 0, tzinfo=KST), 39),
            (datetime(2026, 12, 31, 23, 5, tzinfo=KST), 25),
        ):
            with self.subTest(now=now), patch(
                "core.scheduler.get_upcoming_events", return_value=[]
            ) as upcoming:
                _get_today_events(now)
            upcoming.assert_called_once_with(lookahead_hours=hours)

    def _sent_departure(self, tempdir, first, drop_time=False, skipped=False):
        path = Path(tempdir) / "sent_alerts.json"
        patcher = patch("core.dedup.SENT_ALERTS_PATH", path)
        patcher.start()
        self.addCleanup(patcher.stop)
        alert = ScheduledAlert("departure", first.departure_time, first)
        marker = mark_skipped_deliveries if skipped else mark_successful_deliveries
        marker([alert], self.settings, now=first.departure_time)
        if drop_time:
            data = json.loads(path.read_text(encoding="utf-8"))
            for record in data.values():
                record.pop("departure_time", None)
            path.write_text(json.dumps(data), encoding="utf-8")
        return alert

    def _update_candidates(self, first_minutes, second_minutes, **kwargs):
        first, second = self._recheck(first_minutes, second_minutes)
        with tempfile.TemporaryDirectory() as tempdir:
            self._sent_departure(tempdir, first, **kwargs)
            now = kwargs.pop("now", None) or second.departure_time - timedelta(minutes=1)
            return second, get_departure_update_candidates([second], self.settings, now=now)

    def test_departure_update_candidate_when_departure_moves_10min_earlier(self):
        first, second = self._recheck(50, 60)
        self.assertEqual(first.departure_time - second.departure_time, timedelta(minutes=10))
        with tempfile.TemporaryDirectory() as tempdir:
            self._sent_departure(tempdir, first)
            now = second.departure_time - timedelta(minutes=1)
            found = get_departure_update_candidates([second], self.settings, now=now)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].alert_type, "departure_update")
        self.assertEqual(found[0].previous_departure_time, first.departure_time)
        self.assertTrue(found[0].dedup_key.endswith(":departure_update"))

    def test_departure_update_not_created_below_threshold(self):
        _, found = self._update_candidates(50, 59)
        self.assertEqual(found, [])

    def test_departure_update_not_created_on_decrease_or_outlier(self):
        for pair in ((50, 45), (26, 134)):
            with self.subTest(pair=pair):
                _, found = self._update_candidates(*pair)
                self.assertEqual(found, [])

    def test_departure_update_requires_sent_departure_with_recorded_time(self):
        first, second = self._recheck(50, 60)
        now = second.departure_time - timedelta(minutes=1)
        cases = {
            "unsent": {},
            "legacy_record": {"drop_time": True},
            "skipped": {"skipped": True},
        }
        for name, kwargs in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as tempdir:
                if name == "unsent":
                    path = Path(tempdir) / "sent_alerts.json"
                    with patch("core.dedup.SENT_ALERTS_PATH", path):
                        found = get_departure_update_candidates([second], self.settings, now=now)
                else:
                    self._sent_departure(tempdir, first, **kwargs)
                    found = get_departure_update_candidates([second], self.settings, now=now)
                self.assertEqual(found, [])
        with tempfile.TemporaryDirectory() as tempdir:
            self._sent_departure(tempdir, first)
            found = get_departure_update_candidates(
                [second], self.settings, now=second.event_start + timedelta(minutes=1)
            )
        self.assertEqual(found, [])

    def test_departure_update_sent_once(self):
        first, second = self._recheck(50, 60)
        now = second.departure_time - timedelta(minutes=1)
        with tempfile.TemporaryDirectory() as tempdir:
            self._sent_departure(tempdir, first)
            found = get_departure_update_candidates([second], self.settings, now=now)
            pending, _ = filter_pending_decisions(found, self.settings, now=now)
            self.assertEqual(len(pending), 1)
            mark_successful_deliveries(pending, self.settings, now=now)
            again = get_departure_update_candidates([second], self.settings, now=now)
            pending, skipped = filter_pending_decisions(again, self.settings, now=now)
            self.assertEqual((pending, len(skipped)), ([], 1))
            later = replace(second, departure_time=second.departure_time - timedelta(minutes=10))
            again = get_departure_update_candidates([later], self.settings, now=now)
            pending, _ = filter_pending_decisions(again, self.settings, now=now)
            self.assertEqual(pending, [])

    def _serialized_plan(self):
        return {
            "event_id": "event-1",
            "summary": "스터디",
            "location": "강남",
            "event_start": "2026-04-19T15:00:00+09:00",
            "travel_minutes": 35,
            "is_estimated": False,
            "departure_time": "2026-04-19T14:15:00+09:00",
            "occasion": "casual",
            "stages": [{"label": "준비 시작", "alert_time": "2026-04-19T13:15:00+09:00", "alert_key": "event-1:2026-04-19T15:00:00+09:00:prep:준비 시작"}, {"label": "출발", "alert_time": "2026-04-19T14:15:00+09:00", "alert_key": "event-1:2026-04-19T15:00:00+09:00:departure"}],
            "transport_mode": "transit",
            "provider": "google",
            "buffer_minutes": 10,
        }
