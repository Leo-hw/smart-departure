from __future__ import annotations

import io
import json
import unittest
import urllib.error
from contextlib import redirect_stdout
from unittest.mock import patch

from scripts import compare_providers as cp

FAKE_ADDRESS = "123 Fake-ro, Testville"
FAKE_PLACE = "Fake Place Station"
FAKE_X, FAKE_Y = "127.111111", "37.222222"


def google(minutes):
    return {"routes": [{"duration": f"{minutes * 60}s"}]}


def kakao(*seconds, status="OK"):
    return {
        "status": status,
        "routes": [{"properties": {"totalTime": s, "type": "SUBWAY", "name": FAKE_PLACE}}
                   for s in seconds],
    }


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return json.dumps(self._payload).encode("utf-8")


def run_main(argv):
    out = io.StringIO()
    with redirect_stdout(out):
        code = cp.main(argv)
    return code, out.getvalue()


class CompareProvidersTests(unittest.TestCase):
    def test_single_measurement_diff_sign_and_ratio(self):
        m = cp.build_measurement("P1", google(28), kakao(29 * 60, 29 * 60))
        self.assertEqual(m["diff_first"], 1)
        self.assertEqual(m["kakao_min_minutes"], 29)
        self.assertAlmostEqual(m["ratio"], 29 / 28)
        self.assertEqual(m["calls"], {"google": 1, "kakao": 3})
        self.assertFalse(m["unit_suspect"])
        m = cp.build_measurement("P2", google(57), kakao(60 * 60, 55 * 60, 58 * 60))
        self.assertEqual(m["diff_first"], 3)
        self.assertEqual(m["diff_min"], -2)
        self.assertEqual(m["first_vs_min"], 5)

    def test_unit_suspect_flag(self):
        self.assertFalse(cp.build_measurement("P1", google(28), kakao(29 * 60))["unit_suspect"])
        self.assertTrue(cp.build_measurement("P1", google(28), kakao(29))["unit_suspect"])
        self.assertTrue(cp.build_measurement("P1", google(28), kakao(29 * 3600))["unit_suspect"])

    def test_shortest_ignores_invalid_routes(self):
        payload = {"routes": [
            {"properties": {"totalTime": True}},
            {"properties": {"totalTime": "600"}},
            {"properties": {"totalTime": float("nan")}},
            {"properties": {"totalTime": -60}},
            {"properties": {"totalTime": 1800}},
            {"properties": {"totalTime": 2400}},
        ]}
        self.assertEqual(cp.kakao_shortest_minutes(payload), 30)
        self.assertIsNone(cp.kakao_first_minutes(payload))
        m = cp.build_measurement("P1", google(28), payload)
        self.assertIsNone(m["kakao_first_minutes"])
        self.assertTrue(m["failed"])

    def test_kakao_failure_counts_as_failed_not_zero(self):
        for bad in (None, {}, {"routes": []}, [], {"routes": [{"properties": {}}]}):
            m = cp.build_measurement("P1", google(28), bad)
            self.assertTrue(m["failed"])
            self.assertIsNone(m["kakao_first_minutes"])
            self.assertIsNone(m["diff_first"])
        # totalTime=0 은 0분으로 기록한다. 0분 처리 방침은 T-049c.
        m = cp.build_measurement("P1", google(28), kakao(0))
        self.assertFalse(m["failed"])
        self.assertEqual(m["kakao_first_minutes"], 0)
        self.assertEqual(cp.summarize([m, cp.build_measurement("P2", google(28), None)])["failed"], 1)

    def test_call_counts_per_provider(self):
        counts = cp.call_counts()
        self.assertEqual((counts["google"], counts["kakao"]), (1, 3))
        self.assertEqual(counts["kakao_quota_text"], "3/1000")
        self.assertAlmostEqual(counts["kakao_quota_ratio"], 0.003)
        self.assertIsNone(cp.estimated_google_cost(1, None))
        self.assertEqual(cp.estimated_google_cost(2, 0.5), 1.0)

    def test_summary_aggregates(self):
        ms = [
            cp.build_measurement("P1", google(28), kakao(29 * 60)),
            cp.build_measurement("P2", google(47), kakao(45 * 60)),
            cp.build_measurement("P3", google(57), kakao(60 * 60)),
            cp.build_measurement("P4", google(30), None),
        ]
        s = cp.summarize(ms)
        self.assertEqual((s["count"], s["failed"]), (4, 1))
        self.assertEqual((s["diff_min"], s["diff_max"]), (-2, 3))
        self.assertAlmostEqual(s["diff_mean"], 2 / 3)
        self.assertEqual(s["kakao_shorter"], 1)

    def test_shape_summary_redacts_strings(self):
        payload = {
            "status": "OK",
            "routes": [{"properties": {"totalTime": 100, "type": "BUS", "name": FAKE_PLACE},
                        "origin": FAKE_ADDRESS, "x": FAKE_X, "y": FAKE_Y}],
            "message": FAKE_ADDRESS,
        }
        text = json.dumps(cp.summarize_shape(payload))
        for secret in (FAKE_ADDRESS, FAKE_X, FAKE_Y, FAKE_PLACE):
            self.assertNotIn(secret, text)
        shape = cp.summarize_shape(payload)
        self.assertEqual(shape["status"], {"type": "str", "value": "OK"})
        self.assertEqual(shape["first_properties"]["name"], "<str>")
        self.assertEqual(shape["first_properties"]["type"], "BUS")
        self.assertEqual(shape["first_properties"]["totalTime"], "int")
        self.assertEqual(shape["routes_count"], 1)
        weird = cp.summarize_shape({"status": FAKE_ADDRESS})
        self.assertEqual(weird["status"]["value"], "<str>")

    def test_shape_summary_http_error_and_empty(self):
        http = cp.summarize_shape({"errorType": "x", "message": FAKE_ADDRESS}, 429)
        self.assertEqual(http["http_status"], 429)
        self.assertNotIn(FAKE_ADDRESS, json.dumps(http))
        self.assertNotIn("routes_count", http)
        empty = cp.summarize_shape({"status": "OK", "routes": []})
        self.assertEqual(empty["routes_count"], 0)
        self.assertEqual(cp.summarize_shape({})["top_keys"], [])
        self.assertEqual(cp.summarize_shape([1, 2])["body"], "list")
        results = [json.dumps(x, sort_keys=True) for x in (http, empty, cp.summarize_shape({}), cp.summarize_shape([]))]
        self.assertEqual(len(set(results)), 4)

    def test_table_row_has_no_secrets_or_addresses(self):
        m = cp.build_measurement(FAKE_ADDRESS, google(28), kakao(29 * 60))
        row = cp.table_row(m)
        self.assertNotIn(FAKE_ADDRESS, row)
        self.assertNotIn(FAKE_PLACE, row)
        row = cp.table_row(cp.build_measurement("P1", google(28), kakao(29 * 60)))
        self.assertEqual(row, "| P1 | 28 | 29 | 29 | +1 | 1.04 | 1/3 |")

    def test_live_flag_required_no_network(self):
        with patch("scripts.compare_providers.urllib.request.urlopen") as urlopen:
            code, out = run_main([])
            self.assertEqual(code, 0)
            self.assertEqual(urlopen.call_count, 0)
            self.assertIn("--live", out)
            with patch("scripts.compare_providers.load_dotenv_file"), \
                    patch.dict("os.environ", {}, clear=True):
                code, _ = run_main(["--live"])
            self.assertEqual(code, 1)
            self.assertEqual(urlopen.call_count, 0)

    def test_live_kakao_http_error_preserves_code(self):
        def fake_open(request, timeout):
            url = request.full_url
            if "routes.googleapis" in url:
                return _Resp(google(28))
            if "address.json" in url:
                return _Resp({"documents": [{"x": FAKE_X, "y": FAKE_Y}]})
            raise urllib.error.HTTPError(url, 429, "Too Many", {},
                                         io.BytesIO(json.dumps({"message": FAKE_ADDRESS, "code": -9}).encode()))
        with patch("scripts.compare_providers.urllib.request.urlopen", side_effect=fake_open), \
                patch("scripts.compare_providers.load_dotenv_file"), \
                patch("scripts.compare_providers.time.sleep"), \
                patch.dict("os.environ", {"GOOGLE_MAPS_API_KEY": "g-key", "KAKAO_REST_API_KEY": "k-key"}, clear=True):
            code, out = run_main(["--live"])
        self.assertEqual(code, 0)
        self.assertIn('"http_status": 429', out)
        self.assertIn("FAIL", out)
        for secret in (FAKE_ADDRESS, FAKE_X, "g-key", "k-key"):
            self.assertNotIn(secret, out)

    def test_live_point_limit(self):
        calls = []

        def fake_open(request, timeout):
            calls.append(request.full_url)
            if "routes.googleapis" in request.full_url:
                return _Resp(google(28))
            if "address.json" in request.full_url:
                return _Resp({"documents": [{"x": FAKE_X, "y": FAKE_Y}]})
            return _Resp(kakao(29 * 60))
        points = [("o", f"d{i}") for i in range(cp.MAX_POINTS + 3)]
        with patch("scripts.compare_providers.urllib.request.urlopen", side_effect=fake_open), \
                patch("scripts.compare_providers.time.sleep") as sleep:
            out = cp.run_live(points, "g", "k", interval=0)
        self.assertEqual(len(calls), cp.MAX_POINTS * 4)
        self.assertEqual(sum("publictraffic" in c for c in calls), cp.MAX_POINTS)
        self.assertNotIn(f"P{cp.MAX_POINTS + 1}", out)
        self.assertGreaterEqual(sleep.call_args.args[0], cp.MIN_INTERVAL_SECONDS)


if __name__ == "__main__":
    unittest.main()
