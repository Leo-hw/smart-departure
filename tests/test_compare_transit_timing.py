from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from scripts.compare_transit_timing import _parse_response, compare, probe_route

KST = ZoneInfo("Asia/Seoul")


class _Response:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self):
        return json.dumps({
            "routes": [{
                "duration": "1800s",
                "legs": [{"steps": [{"transitDetails": {
                    "stopDetails": {"departureTime": "2026-11-28T04:00:00Z"}
                }}]}],
            }]
        }).encode("utf-8")


class CompareTransitTimingTests(unittest.TestCase):
    def test_current_and_arrival_requests_use_same_public_route_and_mask(self):
        requests = []
        def fake_open(request, timeout):
            requests.append(request)
            return _Response()
        with patch("scripts.compare_transit_timing.urllib.request.urlopen", side_effect=fake_open):
            current = probe_route("test-key")
            targeted = probe_route("test-key", datetime(2026, 11, 28, 14, 0, tzinfo=KST))
        self.assertEqual(current.duration_minutes, 30)
        self.assertEqual(targeted.first_board_time, datetime(2026, 11, 28, 13, 0, tzinfo=KST))
        bodies = [json.loads(request.data) for request in requests]
        self.assertEqual(bodies[0]["origin"], bodies[1]["origin"])
        self.assertEqual(bodies[0]["destination"], bodies[1]["destination"])
        self.assertNotIn("arrivalTime", bodies[0])
        self.assertEqual(bodies[1]["arrivalTime"], "2026-11-28T05:00:00Z")
        self.assertEqual(requests[0].headers["X-goog-fieldmask"], requests[1].headers["X-goog-fieldmask"])

    def test_missing_route_is_failure(self):
        with self.assertRaisesRegex(RuntimeError, "no usable transit route"):
            _parse_response({"routes": []})
        with self.assertRaisesRegex(RuntimeError, "no usable transit route"):
            _parse_response({"routes": [None]})

    def test_comparison_output_omits_key_and_route_detail(self):
        now = datetime(2026, 11, 28, 12, 0, tzinfo=KST)
        with patch("scripts.compare_transit_timing.probe_route", side_effect=[
            _parse_response({"routes": [{"duration": "1800s"}]}),
            _parse_response({"routes": [{"duration": "2400s"}]}),
        ]) as probe:
            output = compare(now, "test-key")
        self.assertEqual(probe.call_args_list[1].args[1], now + timedelta(minutes=90))
        self.assertIn("current_departure: duration=30m", output)
        self.assertIn("target_arrival: duration=40m", output)
        self.assertIn("duration_based_departure=13:00", output)
        self.assertNotIn("test-key", output)
        self.assertNotIn("Seoul Station", output)
