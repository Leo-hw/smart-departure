import http.client
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from core import maps_service


class MapsServiceTests(unittest.TestCase):
    def setUp(self):
        self._tempdir = tempfile.TemporaryDirectory()
        self.cache_path = Path(self._tempdir.name) / "travel_cache.json"
        self.fixed_now = datetime(2026, 4, 15, 12, 0, tzinfo=timezone.utc)

    def tearDown(self):
        self._tempdir.cleanup()

    def _patch_context(self):
        return patch.multiple(
            maps_service,
            _CACHE_PATH=self.cache_path,
            _utcnow=Mock(return_value=self.fixed_now),
        )

    def _routes_response(self, payload):
        response = MagicMock()
        response.read.return_value = json.dumps(payload).encode("utf-8")
        response.__enter__.return_value = response
        response.__exit__.return_value = None
        return response

    def _post_body(self, mode, arrival_time):
        response = self._routes_response({"routes": [{"duration": "1800s"}]})
        with self._patch_context(), patch.dict(
            "os.environ", {"GOOGLE_MAPS_API_KEY": "test-key"}, clear=False
        ), patch.object(maps_service.urllib.request, "urlopen", return_value=response) as mock_urlopen:
            maps_service.get_travel_time("Home", "Office", mode, arrival_time=arrival_time)
        return json.loads(mock_urlopen.call_args.args[0].data.decode("utf-8"))

    def test_google_and_kakao_share_remaining_time_across_requests(self):
        address = {"documents": [{"x": "1", "y": "2"}]}
        step = {"travelMode": "WALK", "distanceMeters": 120}
        responses = iter([
            (8, {"routes": [{"duration": "1200s", "legs": [{"steps": [step]}]}]}),
            (2, address),
            (3, address),
            (1, {"routes": [{"summary": {"duration": 1980}}]}),
        ])

        def fetch(request, timeout):
            elapsed, payload = next(responses)
            clock.return_value += elapsed
            return self._routes_response(payload)

        with self._patch_context(), patch.dict(
            "os.environ", GOOGLE_MAPS_API_KEY="test-key", KAKAO_REST_API_KEY="test-key"
        ), patch("time.monotonic", return_value=100) as clock, patch(
            "urllib.request.urlopen", side_effect=fetch
        ) as http:
            google = maps_service.get_travel_time("A", "B", "transit", deadline=115)
            kakao = maps_service.get_travel_time("A", "C", "driving", deadline=115)
            self.assertEqual([c.kwargs["timeout"] for c in http.call_args_list], [10, 7, 5, 2])
            self.assertEqual((google.source, google.duration_minutes), ("api", 20))
            self.assertEqual(google.route_guide.segments[0].distance_meters, 120)
            self.assertEqual((kakao.source, kakao.duration_minutes), ("api", 33))
            self.assertEqual(maps_service._read_fresh_cache("A", "B", "transit"), 20)
            self.assertEqual(maps_service._read_fresh_cache("A", "C", "driving"), 33)

    def test_kakao_stops_after_geocoding_exhausts_deadline(self):
        for stages in (1, 2):
            with self.subTest(stages=stages), self._patch_context(), patch.dict(
                "os.environ", KAKAO_REST_API_KEY="test-key"
            ), patch("time.monotonic", return_value=100) as clock:
                def fetch(request, timeout):
                    clock.return_value += 5
                    return self._routes_response({"documents": [{"x": "1", "y": "2"}]})

                if stages == 2:
                    maps_service._write_cache("A", "B", "driving", 25)
                with patch("urllib.request.urlopen", side_effect=fetch) as http:
                    result = maps_service.get_travel_time("A", "B", "driving", deadline=100 + stages * 5)
                self.assertEqual(http.call_count, stages)
                expected = ("estimate", 30, True) if stages == 1 else ("cache", 25, False)
                self.assertEqual((result.source, result.duration_minutes, result.is_estimated), expected)

    def test_request_timeout_boundaries_for_both_providers(self):
        with self._patch_context(), patch.dict(
            "os.environ", GOOGLE_MAPS_API_KEY="test-key", KAKAO_REST_API_KEY="test-key"
        ), patch("time.monotonic", return_value=100):
            for mode in ("transit", "driving"):
                for deadline, expected in ((100, []), (99, []), (100.25, [0.25]), (None, [10])):
                    with self.subTest(mode=mode, deadline=deadline), patch(
                        "urllib.request.urlopen", side_effect=TimeoutError
                    ) as http:
                        kwargs = {} if deadline is None else {"deadline": deadline}
                        result = maps_service.get_travel_time("A", "B", mode, **kwargs)
                        self.assertEqual(result.source, "estimate")
                        self.assertEqual([c.kwargs["timeout"] for c in http.call_args_list], expected)

    def test_transit_request_includes_arrival_time_in_kst(self):
        future = self.fixed_now + timedelta(hours=3)
        body = self._post_body("transit", future)
        self.assertEqual(body["arrivalTime"], "2026-04-16T00:00:00+09:00")
        self.assertTrue(body["arrivalTime"].endswith("+09:00"))
        self.assertNotIn("departureTime", body)

    def test_transit_request_omits_arrival_time_when_missing_or_past(self):
        for value in (None, self.fixed_now - timedelta(minutes=1)):
            with self.subTest(value=value):
                body = self._post_body("transit", value)
                self.assertNotIn("arrivalTime", body)
                self.assertNotIn("departureTime", body)

    def test_naive_arrival_time_is_treated_as_kst(self):
        body = self._post_body("transit", datetime(2026, 4, 15, 23, 0))
        self.assertEqual(body["arrivalTime"], "2026-04-15T23:00:00+09:00")

    def test_non_transit_request_omits_arrival_time(self):
        future = self.fixed_now + timedelta(hours=3)
        for mode in ("driving", "walking"):
            with self.subTest(mode=mode):
                response = self._routes_response({"routes": [{"duration": "1800s"}]})
                with self._patch_context(), patch.dict(
                    "os.environ", {"GOOGLE_MAPS_API_KEY": "test-key"}, clear=False
                ), patch.object(maps_service.urllib.request, "urlopen", return_value=response) as m:
                    maps_service._GoogleMapsProvider().calculate("Home", "Office", mode, future)
                self.assertNotIn("arrivalTime", json.loads(m.call_args.args[0].data.decode("utf-8")))

    def test_cache_key_ignores_arrival_time(self):
        for hours in (3, 5):
            self._post_body("transit", self.fixed_now + timedelta(hours=hours))
        cache = json.loads(self.cache_path.read_text(encoding="utf-8"))
        self.assertEqual(len(cache), 1)

    def test_get_travel_time_uses_google_routes_api_and_writes_cache(self):
        response = self._routes_response({"routes": [{"duration": "2100s"}]})

        with self._patch_context(), patch.dict(
            "os.environ", {"GOOGLE_MAPS_API_KEY": "test-key"}, clear=False
        ), patch.object(maps_service.urllib.request, "urlopen", return_value=response) as mock_urlopen:
            result = maps_service.get_travel_time("Seoul Station", "Gangnam Station", "transit")

        self.assertEqual(result.duration_minutes, 35)
        self.assertFalse(result.is_estimated)
        self.assertEqual(result.provider, "google")
        self.assertEqual(result.source, "api")
        mock_urlopen.assert_called_once()
        request = mock_urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://routes.googleapis.com/directions/v2:computeRoutes")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("X-goog-api-key"), "test-key")
        field_mask = request.get_header("X-goog-fieldmask")
        self.assertIn("routes.duration", field_mask)
        self.assertIn("routes.legs.steps.transitDetails.stopDetails.departureStop.name", field_mask)
        self.assertNotIn("test-key", request.full_url)
        body = json.loads(request.data.decode("utf-8"))
        self.assertEqual(body["origin"], {"address": "Seoul Station"})
        self.assertEqual(body["destination"], {"address": "Gangnam Station"})
        self.assertEqual(body["travelMode"], "TRANSIT")
        self.assertEqual(body["languageCode"], "ko")
        self.assertEqual(mock_urlopen.call_args.kwargs["timeout"], 10)

        cache_data = json.loads(self.cache_path.read_text(encoding="utf-8"))
        self.assertEqual(
            cache_data["Seoul Station|Gangnam Station|transit"]["duration_minutes"], 35
        )

    def test_transit_route_normalizes_segments(self):
        response = self._routes_response({"routes": [{
            "duration": "2100s",
            "legs": [{"steps": [
                {"travelMode": "WALK", "distanceMeters": 120},
                {"travelMode": "WALK", "distanceMeters": 80},
                {"travelMode": "TRANSIT", "transitDetails": {
                    "transitLine": {"nameShort": "2호선"},
                    "stopDetails": {
                        "departureStop": {"name": "강남역"},
                        "arrivalStop": {"name": "시청역"},
                        "departureTime": "2026-04-16T05:30:00Z",
                    },
                    "stopCount": 8,
                }},
                {"travelMode": "WALK", "distanceMeters": 250},
            ]}],
        }]})
        with self._patch_context(), patch.dict(
            "os.environ", {"GOOGLE_MAPS_API_KEY": "test-key"}, clear=False
        ), patch.object(maps_service.urllib.request, "urlopen", return_value=response) as mock_urlopen:
            result = maps_service.get_travel_time("Home", "Office", "transit")

        body = json.loads(mock_urlopen.call_args.args[0].data.decode("utf-8"))
        self.assertNotIn("arrivalTime", body)
        self.assertEqual([segment.mode for segment in result.route_guide.segments], ["walk", "transit", "walk"])
        self.assertEqual(result.route_guide.segments[0].distance_meters, 200)
        self.assertEqual(result.route_guide.segments[1].line, "2호선")
        self.assertEqual(result.route_guide.segments[1].origin, "강남역")
        self.assertEqual(result.route_guide.segments[1].stop_count, 8)
        cache_text = self.cache_path.read_text(encoding="utf-8")
        self.assertNotIn("강남역", cache_text)
        self.assertNotIn("route_guide", cache_text)

    def test_transit_invalid_departure_time_keeps_route_and_duration(self):
        valid = "2026-04-16T05:30:00Z"
        for index, value in enumerate((12345, {"bad": 1}, ["bad"], None, valid)):
            with self.subTest(value=value):
                response = self._routes_response({"routes": [{
                    "duration": "2100s",
                    "legs": [{"steps": [
                        {"travelMode": "WALK", "distanceMeters": 120},
                        {"travelMode": "TRANSIT", "transitDetails": {
                            "transitLine": {"nameShort": "A선"},
                            "stopDetails": {
                                "departureStop": {"name": "가역"},
                                "arrivalStop": {"name": "나역"},
                                "departureTime": value,
                            },
                            "stopCount": 8,
                        }},
                        {"travelMode": "WALK", "distanceMeters": 250},
                    ]}],
                }]})
                with self._patch_context(), patch.dict(
                    "os.environ", {"GOOGLE_MAPS_API_KEY": "test-key"}, clear=True
                ), patch.object(maps_service.urllib.request, "urlopen", return_value=response):
                    result = maps_service.get_travel_time(f"Home{index}", "Office", "transit")

                self.assertEqual(result.duration_minutes, 35)
                segments = result.route_guide.segments
                self.assertEqual([s.mode for s in segments], ["walk", "transit", "walk"])
                self.assertEqual((segments[0].distance_meters, segments[2].distance_meters), (120, 250))
                transit = segments[1]
                self.assertEqual(transit.departure_time, valid if value == valid else None)
                self.assertEqual((transit.line, transit.origin, transit.destination, transit.stop_count),
                                 ("A선", "가역", "나역", 8))

    def test_transit_without_steps_keeps_duration_only(self):
        response = self._routes_response({"routes": [{"duration": "2100s"}]})
        with self._patch_context(), patch.dict(
            "os.environ", {"GOOGLE_MAPS_API_KEY": "test-key"}, clear=False
        ), patch.object(maps_service.urllib.request, "urlopen", return_value=response):
            result = maps_service.get_travel_time("Home", "Office", "transit")
        self.assertEqual(result.duration_minutes, 35)
        self.assertIsNone(result.route_guide)

    def test_transit_malformed_steps_do_not_discard_duration(self):
        response = self._routes_response({"routes": [{"duration": "2100s", "legs": [None, {"steps": [None]}]}]})
        with self._patch_context(), patch.dict(
            "os.environ", {"GOOGLE_MAPS_API_KEY": "test-key"}, clear=False
        ), patch.object(maps_service.urllib.request, "urlopen", return_value=response):
            result = maps_service.get_travel_time("Home", "Office", "transit")
        self.assertEqual(result.duration_minutes, 35)
        self.assertIsNone(result.route_guide)

    def test_transit_cache_fallback_has_no_stale_instructions(self):
        cache_payload = {
            maps_service._cache_key("Home", "Office", "transit"): {
                "duration_minutes": 42, "cached_at": self.fixed_now.isoformat(),
            }
        }
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps(cache_payload), encoding="utf-8")
        with self._patch_context(), patch.dict(
            "os.environ", {"GOOGLE_MAPS_API_KEY": "test-key"}, clear=False
        ), patch.object(maps_service.urllib.request, "urlopen", side_effect=OSError("offline")):
            result = maps_service.get_travel_time("Home", "Office", "transit")
        self.assertEqual(result.duration_minutes, 42)
        self.assertEqual(result.source, "cache")
        self.assertIsNone(result.route_guide)

    def test_routes_api_maps_walking_and_unknown_modes(self):
        for mode, expected in (("walking", "WALK"), ("bicycling", "TRANSIT")):
            response = self._routes_response({"routes": [{"duration": "600s"}]})
            with self.subTest(mode=mode), self._patch_context(), patch.dict(
                "os.environ", {"GOOGLE_MAPS_API_KEY": "test-key"}, clear=False
            ), patch.object(maps_service.urllib.request, "urlopen", return_value=response) as mock_urlopen:
                result = maps_service.get_travel_time("Home", "Office", mode)
                body = json.loads(mock_urlopen.call_args.args[0].data.decode("utf-8"))
                self.assertEqual(body["travelMode"], expected)
                self.assertEqual(result.duration_minutes, 10)

    def test_routes_api_empty_or_malformed_response_is_estimated(self):
        for payload in ({}, {"routes": []}, {"routes": [{"duration": 2100}]}, {"routes": [{"duration": "abc"}]},
                        {"error": {"code": 403, "status": "PERMISSION_DENIED"}}):
            response = self._routes_response(payload)
            with self.subTest(payload=payload), self._patch_context(), patch.dict(
                "os.environ", {"GOOGLE_MAPS_API_KEY": "test-key"}, clear=False
            ), patch.object(maps_service.urllib.request, "urlopen", return_value=response):
                result = maps_service.get_travel_time("Nowhere", "Elsewhere", "transit")
                self.assertEqual(result.duration_minutes, 30)
                self.assertTrue(result.is_estimated)

    def test_get_travel_time_falls_back_to_cache_when_api_fails(self):
        cache_payload = {
            "Home|Office|transit": {
                "duration_minutes": 42,
                "cached_at": self.fixed_now.isoformat(),
            }
        }
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps(cache_payload), encoding="utf-8")

        with self._patch_context(), patch.dict(
            "os.environ", {"GOOGLE_MAPS_API_KEY": "test-key"}, clear=False
        ), patch.object(
            maps_service.urllib.request,
            "urlopen",
            side_effect=maps_service.urllib.error.URLError("network down"),
        ):
            result = maps_service.get_travel_time("Home", "Office", "transit")

        self.assertEqual(result.duration_minutes, 42)
        self.assertFalse(result.is_estimated)
        self.assertEqual(result.provider, "google")
        self.assertEqual(result.source, "cache")

    def _check_deep_json_fallback(self, mode, provider, stage):
        depth = max(100_000, sys.getrecursionlimit() * 2)
        body = b"[" * depth + b"0" + b"]" * depth
        with self.assertRaises(RecursionError):
            json.loads(body)
        address = {"documents": [{"x": "1", "y": "2"}]}
        for cached, expected in ((True, ("cache", 42, False)), (False, ("estimate", 30, True))):
            responses = [self._routes_response(address) for _ in range(stage - 1)]
            failure = self._routes_response({})
            failure.read.return_value = body
            responses.append(failure)
            with self.subTest(stage=stage, cached=cached), self._patch_context(), patch.dict(
                "os.environ", GOOGLE_MAPS_API_KEY="test-key", KAKAO_REST_API_KEY="test-key"
            ), patch("urllib.request.urlopen", side_effect=responses) as urlopen:
                self.cache_path.unlink(missing_ok=True)
                if cached:
                    maps_service._write_cache("Test origin", "Test destination A", mode, 42)
                result = maps_service.get_travel_time("Test origin", "Test destination A", mode)
                self.assertEqual(urlopen.call_count, stage)
                self.assertEqual(result.provider, provider)
                self.assertEqual(
                    (result.source, result.duration_minutes, result.is_estimated), expected
                )

    def test_google_deep_json_falls_back_to_cache_or_estimate(self):
        self._check_deep_json_fallback("transit", "google", 1)

    def test_kakao_deep_json_at_each_stage_falls_back(self):
        for stage in (1, 2, 3):
            self._check_deep_json_fallback("driving", "kakao", stage)

    def _incomplete_response(self):
        response = MagicMock()
        response.read.side_effect = http.client.IncompleteRead(b'{"rou', 40)
        response.__enter__.return_value = response
        response.__exit__.return_value = None
        return response

    def test_google_incomplete_read_falls_back_to_cache_or_estimate(self):
        for cached, expected in ((True, ("cache", 42, False)), (False, ("estimate", 30, True))):
            with self.subTest(cached=cached), self._patch_context(), patch.dict(
                "os.environ", {"GOOGLE_MAPS_API_KEY": "test-key"}, clear=False
            ), patch.object(
                maps_service.urllib.request, "urlopen", return_value=self._incomplete_response()
            ) as mock_urlopen:
                if self.cache_path.exists():
                    self.cache_path.unlink()
                if cached:
                    maps_service._write_cache("Test origin", "Test destination A", "transit", 42)
                result = maps_service.get_travel_time("Test origin", "Test destination A", "transit")
                self.assertEqual(mock_urlopen.call_count, 1)
                self.assertEqual(
                    (result.source, result.duration_minutes, result.is_estimated), expected
                )
                self.assertEqual(result.provider, "google")

    def test_kakao_incomplete_read_at_each_stage_falls_back(self):
        address = {"documents": [{"x": "1", "y": "2"}]}
        for stage in (1, 2, 3):
            responses = [self._routes_response(address) for _ in range(stage - 1)]
            responses.append(self._incomplete_response())
            with self.subTest(stage=stage), self._patch_context(), patch.dict(
                "os.environ", {"KAKAO_REST_API_KEY": "test-key"}, clear=False
            ), patch.object(
                maps_service.urllib.request, "urlopen", side_effect=responses
            ) as mock_urlopen:
                result = maps_service.get_travel_time("Test origin", "Test destination A", "driving")
                self.assertEqual(mock_urlopen.call_count, stage)
                self.assertEqual(
                    (result.source, result.duration_minutes, result.is_estimated),
                    ("estimate", 30, True),
                )
                self.assertEqual(result.provider, "kakao")

    def test_google_invalid_api_duration_falls_back(self):
        for duration in ("NaNs", "Infinitys", "-Infinitys", "1e20s", f"{10**10 * 60}s", f"{52_560_001 * 60}s"):
            for has_cache in (True, False):
                with self.subTest(duration=duration, has_cache=has_cache):
                    response = self._routes_response({"routes": [{"duration": duration}]})
                    self._assert_invalid_api_duration_falls_back(
                        "transit", "google", "GOOGLE_MAPS_API_KEY", [response],
                        42 if has_cache else None,
                    )

    def test_kakao_invalid_api_duration_falls_back(self):
        for duration in (float("nan"), float("inf"), float("-inf"), True, False,
                         1e20, 10**100, 10**400, 10**10 * 60, 52_560_001 * 60):
            for has_cache in (True, False):
                with self.subTest(duration=duration, has_cache=has_cache):
                    responses = [
                        self._json_response({"documents": [{"x": "120.0", "y": "30.0"}]}),
                        self._json_response({"documents": [{"x": "121.0", "y": "31.0"}]}),
                        self._json_response({"routes": [{"summary": {"duration": duration}}]}),
                    ]
                    self._assert_invalid_api_duration_falls_back(
                        "driving", "kakao", "KAKAO_REST_API_KEY", responses,
                        42 if has_cache else None,
                    )

    def test_api_duration_limit_after_flooring(self):
        limit = 52_560_000
        address = {"documents": [{"x": "1", "y": "2"}]}
        for mode in ("transit", "driving"):
            for seconds in (0, limit * 60, limit * 60 + 59):
                payloads = [{"routes": [{"duration": f"{seconds}s"}]}]
                if mode == "driving":
                    payloads = [address, address, {"routes": [{"summary": {"duration": seconds}}]}]
                with self.subTest(mode=mode, seconds=seconds), self._patch_context(), patch.dict(
                    "os.environ", GOOGLE_MAPS_API_KEY="test-key", KAKAO_REST_API_KEY="test-key"
                ), patch("urllib.request.urlopen", side_effect=[self._routes_response(p) for p in payloads]):
                    result = maps_service.get_travel_time("A", "B", mode)
                    self.assertEqual((result.source, result.duration_minutes, result.is_estimated),
                                     ("api", seconds // 60, False))

    def test_cached_duration_limit_after_api_failure(self):
        for minutes in (52_560_000, 52_560_001, 10**10, 10**20):
            with self.subTest(minutes=minutes), self._patch_context(), patch.dict(
                "os.environ", GOOGLE_MAPS_API_KEY="test-key"
            ), patch("urllib.request.urlopen", side_effect=TimeoutError):
                maps_service._write_cache("A", "B", "transit", minutes)
                result = maps_service.get_travel_time("A", "B", "transit")
                expected = ("cache", minutes, False) if minutes == 52_560_000 else ("estimate", 30, True)
                self.assertEqual((result.source, result.duration_minutes, result.is_estimated), expected)

    def _assert_invalid_api_duration_falls_back(self, mode, provider, api_key, responses, cached_minutes):
        origin, destination = "Test Origin", "Test Destination"
        self.cache_path.unlink(missing_ok=True)
        has_cache = cached_minutes is not None
        if has_cache:
            cache_payload = {
                maps_service._cache_key(origin, destination, mode): {
                    "duration_minutes": cached_minutes,
                    "cached_at": (self.fixed_now - timedelta(minutes=1)).isoformat(),
                }
            }
            original_cache = json.dumps(cache_payload).encode("utf-8")
            self.cache_path.write_bytes(original_cache)

        with self._patch_context(), patch.dict(
            "os.environ", {api_key: "test-key"}, clear=True
        ), patch.object(
            maps_service.urllib.request, "urlopen", side_effect=responses
        ) as mock_urlopen:
            result = maps_service.get_travel_time(origin, destination, mode)

        self.assertEqual(mock_urlopen.call_count, len(responses))
        self.assertEqual(result.provider, provider)
        self.assertIsNone(result.route_guide)
        self.assertIs(result.is_estimated, not has_cache)
        if has_cache:
            self.assertEqual(result.duration_minutes, cached_minutes)
            self.assertEqual(result.source, "cache")
            self.assertEqual(self.cache_path.read_bytes(), original_cache)
        else:
            self.assertEqual(result.duration_minutes, 30)
            self.assertEqual(result.source, "estimate")
            self.assertFalse(self.cache_path.exists())

    def test_deep_json_cache_falls_back_to_estimate(self):
        depth = max(100_000, sys.getrecursionlimit() * 2)
        body = b"[" * depth + b"0" + b"]" * depth
        with self.assertRaises(RecursionError):
            json.loads(body)

        origin = "Test Origin"
        destination = "Test Destination"
        environment = {
            "GOOGLE_MAPS_API_KEY": "test-key",
            "KAKAO_REST_API_KEY": "test-key",
        }

        with self._patch_context(), patch.dict(
            "os.environ", environment, clear=True
        ), patch.object(
            maps_service.urllib.request,
            "urlopen",
            side_effect=maps_service.urllib.error.URLError("network down"),
        ):
            self.cache_path.write_bytes(body)
            self.assertEqual(maps_service._load_cache(), {})

            for mode, provider in (("transit", "google"), ("driving", "kakao")):
                with self.subTest(mode=mode):
                    result = maps_service.get_travel_time(origin, destination, mode)

                    self.assertEqual(result.duration_minutes, 30)
                    self.assertIs(result.is_estimated, True)
                    self.assertEqual(result.source, "estimate")
                    self.assertIsNone(result.route_guide)
                    self.assertEqual(result.provider, provider)

    _OVERSIZED_CACHE = b'{"entry":{"duration_minutes":' + b"9" * 4301 + b'}}'

    def test_oversized_integer_cache_falls_back_to_estimate(self):
        with self.assertRaises(ValueError) as raised:
            json.loads(self._OVERSIZED_CACHE)
        self.assertNotIsInstance(raised.exception, json.JSONDecodeError)

        origin = "Test Origin"
        destination = "Test Destination"
        environment = {
            "GOOGLE_MAPS_API_KEY": "test-key",
            "KAKAO_REST_API_KEY": "test-key",
        }

        with self._patch_context(), patch.dict(
            "os.environ", environment, clear=True
        ), patch.object(
            maps_service.urllib.request,
            "urlopen",
            side_effect=maps_service.urllib.error.URLError("network down"),
        ):
            self.cache_path.write_bytes(self._OVERSIZED_CACHE)
            self.assertEqual(maps_service._load_cache(), {})

            for mode, provider in (("transit", "google"), ("driving", "kakao")):
                with self.subTest(mode=mode):
                    result = maps_service.get_travel_time(origin, destination, mode)

                    self.assertEqual(result.duration_minutes, 30)
                    self.assertIs(result.is_estimated, True)
                    self.assertEqual(result.source, "estimate")
                    self.assertIsNone(result.route_guide)
                    self.assertEqual(result.provider, provider)

    def test_cache_timestamp_validity_boundaries(self):
        route = ("Test Origin", "Test Destination", "transit")
        key = maps_service._cache_key(*route)
        now = self.fixed_now
        cases = (
            ((now + timedelta(seconds=1)).isoformat(), None),
            ("2099-01-01T00:00:00Z", None),
            (now.isoformat(), 20),
            ((now - timedelta(minutes=1)).isoformat(), 20),
            ((now - timedelta(hours=6)).isoformat(), 20),
            ((now - timedelta(hours=6, seconds=1)).isoformat(), None),
            (now.astimezone(timezone(timedelta(hours=9))).isoformat(), 20),
        )
        with self._patch_context():
            for cached_at, expected in cases:
                with self.subTest(cached_at=cached_at):
                    entry = {"duration_minutes": 20, "cached_at": cached_at}
                    self.cache_path.write_text(json.dumps({key: entry}), encoding="utf-8")
                    self.assertEqual(maps_service._read_fresh_cache(*route), expected)

    def test_future_cached_at_falls_back_to_estimate_when_api_fails(self):
        origin = "Test Origin"
        destination = "Test Destination"
        environment = {
            "GOOGLE_MAPS_API_KEY": "test-key",
            "KAKAO_REST_API_KEY": "test-key",
        }

        with self._patch_context(), patch.dict(
            "os.environ", environment, clear=True
        ), patch.object(
            maps_service.urllib.request,
            "urlopen",
            side_effect=maps_service.urllib.error.URLError("network down"),
        ):
            cases = (
                (self.fixed_now + timedelta(seconds=1), 30, "estimate", True),
                (self.fixed_now - timedelta(minutes=1), 20, "cache", False),
            )
            for mode, provider in (("transit", "google"), ("driving", "kakao")):
                key = maps_service._cache_key(origin, destination, mode)
                for cached_at, duration, source, estimated in cases:
                    with self.subTest(mode=mode, cached_at=cached_at):
                        entry = {"duration_minutes": 20, "cached_at": cached_at.isoformat()}
                        self.cache_path.write_text(json.dumps({key: entry}), encoding="utf-8")

                        result = maps_service.get_travel_time(origin, destination, mode)

                        self.assertEqual(result.duration_minutes, duration)
                        self.assertEqual(result.source, source)
                        self.assertIs(result.is_estimated, estimated)
                        self.assertEqual(result.provider, provider)
                        self.assertIsNone(result.route_guide)

    def test_invalid_cached_duration_falls_back_to_estimate(self):
        origin = "Test Origin"
        destination = "Test Destination"
        environment = {
            "GOOGLE_MAPS_API_KEY": "test-key",
            "KAKAO_REST_API_KEY": "test-key",
        }

        with self._patch_context(), patch.dict(
            "os.environ", environment, clear=True
        ), patch.object(
            maps_service.urllib.request,
            "urlopen",
            side_effect=maps_service.urllib.error.URLError("network down"),
        ):
            for mode, provider in (("transit", "google"), ("driving", "kakao")):
                for duration in (0, -1, True, False):
                    with self.subTest(mode=mode, duration=duration):
                        cache_payload = {
                            maps_service._cache_key(origin, destination, mode): {
                                "duration_minutes": duration,
                                "cached_at": self.fixed_now.isoformat(),
                            }
                        }
                        self.cache_path.write_text(json.dumps(cache_payload), encoding="utf-8")

                        result = maps_service.get_travel_time(origin, destination, mode)

                        self.assertEqual(result.duration_minutes, 30)
                        self.assertIs(result.is_estimated, True)
                        self.assertEqual(result.source, "estimate")
                        self.assertIsNone(result.route_guide)
                        self.assertEqual(result.provider, provider)

    _BROKEN_CACHE = b"\xff\xfe{\"broken\":"

    def test_load_cache_ignores_invalid_utf8(self):
        self.cache_path.write_bytes(self._BROKEN_CACHE)

        with self._patch_context():
            self.assertEqual(maps_service._load_cache(), {})

    def test_invalid_utf8_cache_falls_back_to_estimate_when_api_fails(self):
        environment = {
            "GOOGLE_MAPS_API_KEY": "test-key",
            "KAKAO_REST_API_KEY": "test-key",
        }

        with self._patch_context(), patch.dict(
            "os.environ", environment, clear=True
        ), patch.object(
            maps_service.urllib.request,
            "urlopen",
            side_effect=maps_service.urllib.error.URLError("network down"),
        ):
            for mode, provider in (("transit", "google"), ("driving", "kakao")):
                with self.subTest(mode=mode):
                    self.cache_path.write_bytes(self._BROKEN_CACHE)

                    result = maps_service.get_travel_time(
                        "Test Origin", "Test Destination", mode
                    )

                    self.assertEqual(result.duration_minutes, 30)
                    self.assertIs(result.is_estimated, True)
                    self.assertEqual(result.source, "estimate")
                    self.assertEqual(result.provider, provider)

    def test_invalid_utf8_cache_is_replaced_after_successful_lookup(self):
        self.cache_path.write_bytes(self._BROKEN_CACHE)
        response = self._routes_response({"routes": [{"duration": "1800s"}]})

        with self._patch_context(), patch.dict(
            "os.environ", {"GOOGLE_MAPS_API_KEY": "test-key"}, clear=True
        ), patch.object(maps_service.urllib.request, "urlopen", return_value=response):
            result = maps_service.get_travel_time(
                "Test Origin", "Test Destination", "transit"
            )

        self.assertEqual(result.duration_minutes, 30)
        self.assertIs(result.is_estimated, False)
        self.assertEqual(result.source, "api")
        cache_data = json.loads(self.cache_path.read_text(encoding="utf-8"))
        key = maps_service._cache_key("Test Origin", "Test Destination", "transit")
        self.assertEqual(cache_data[key]["duration_minutes"], 30)

    def test_oversized_integer_cache_is_replaced_after_successful_lookup(self):
        self.cache_path.write_bytes(self._OVERSIZED_CACHE)
        response = self._routes_response({"routes": [{"duration": "1800s"}]})

        with self._patch_context(), patch.dict(
            "os.environ", {"GOOGLE_MAPS_API_KEY": "test-key"}, clear=True
        ), patch.object(maps_service.urllib.request, "urlopen", return_value=response):
            result = maps_service.get_travel_time(
                "Test Origin", "Test Destination", "transit"
            )

        self.assertEqual(result.duration_minutes, 30)
        self.assertIs(result.is_estimated, False)
        self.assertEqual(result.source, "api")
        cache_data = json.loads(self.cache_path.read_text(encoding="utf-8"))
        key = maps_service._cache_key("Test Origin", "Test Destination", "transit")
        self.assertEqual(cache_data[key]["duration_minutes"], 30)

    def test_get_travel_time_returns_default_when_api_and_cache_fail(self):
        stale_cache_payload = {
            "Home|Office|transit": {
                "duration_minutes": 42,
                "cached_at": (self.fixed_now - timedelta(hours=7)).isoformat(),
            }
        }
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps(stale_cache_payload), encoding="utf-8")

        with self._patch_context(), patch.dict(
            "os.environ", {"GOOGLE_MAPS_API_KEY": "test-key"}, clear=False
        ), patch.object(
            maps_service.urllib.request,
            "urlopen",
            side_effect=maps_service.urllib.error.URLError("network down"),
        ):
            result = maps_service.get_travel_time("Home", "Office", "transit")

        self.assertEqual(result.duration_minutes, 30)
        self.assertTrue(result.is_estimated)
        self.assertEqual(result.provider, "google")
        self.assertEqual(result.source, "estimate")

    def test_get_travel_time_returns_default_when_api_key_missing(self):
        with self._patch_context(), patch.dict("os.environ", {}, clear=True):
            result = maps_service.get_travel_time("Home", "Office", "transit")

        self.assertEqual(result.duration_minutes, 30)
        self.assertTrue(result.is_estimated)
        self.assertEqual(result.provider, "google")
        self.assertEqual(result.source, "estimate")

    def test_driving_selects_kakao_provider(self):
        provider = maps_service._select_provider("driving")

        self.assertIsInstance(provider, maps_service._KakaoMapsProvider)
        self.assertIsInstance(maps_service._select_provider("transit"), maps_service._GoogleMapsProvider)
        self.assertIsInstance(maps_service._select_provider("walking"), maps_service._GoogleMapsProvider)

    def test_transit_still_selects_google_provider(self):
        self.assertIsInstance(maps_service._select_provider("transit"), maps_service._GoogleMapsProvider)

    def test_kakao_transit_minutes_is_unverified_note_present(self):
        doc = maps_service._parse_kakao_transit_minutes.__doc__ or ""

        self.assertIn("T-048", doc)
        self.assertIn("미검증", doc)

    @staticmethod
    def _kakao_transit(*totals):
        return {"routes": [{"properties": {"totalTime": t}} for t in totals]}

    def test_kakao_transit_minutes_uses_first_recommended_route(self):
        self.assertEqual(maps_service._parse_kakao_transit_minutes(self._kakao_transit(3600, 3300)), 60)

    def test_kakao_transit_parser_is_not_wired_into_production(self):
        # T-049c에서 파서를 운영에 연결하면 이 테스트를 의도적으로 갱신해야 한다.
        root = Path(maps_service.__file__).resolve().parent.parent
        files = sorted((root / "core").glob("*.py")) + [root / "main.py"]
        hits = []
        for path in files:
            if not path.exists():
                continue
            for line in path.read_text(encoding="utf-8").splitlines():
                if "_parse_kakao_transit_minutes" in line:
                    hits.append((path.name, line.strip()))
        self.assertEqual(len(hits), 1, hits)
        name, line = hits[0]
        self.assertEqual(name, "maps_service.py")
        self.assertTrue(line.startswith("def _parse_kakao_transit_minutes"), line)

    def test_kakao_transit_minutes_ignores_extra_fields(self):
        payload = {
            "status": "OK",
            "routes": [
                {"properties": {
                    "totalTime": 3600 if i == 0 else 3300,
                    "totalDistance": 12000,
                    "fare": 1500,
                    "transfers": 1,
                    "type": "BUS_AND_SUBWAY",
                }}
                for i in range(15)
            ],
        }
        parse = maps_service._parse_kakao_transit_minutes
        self.assertEqual(parse(payload), 60)
        del payload["status"]
        self.assertEqual(parse(payload), 60)

    def test_kakao_transit_minutes_floors_seconds(self):
        parse = maps_service._parse_kakao_transit_minutes
        self.assertEqual(parse(self._kakao_transit(3599)), 59)
        self.assertEqual(parse(self._kakao_transit(0)), 0)
        self.assertEqual(parse(self._kakao_transit(1830.0)), 30)

    def test_kakao_transit_minutes_rejects_invalid_total_time(self):
        parse = maps_service._parse_kakao_transit_minutes
        for bad in (True, "3600", float("nan"), float("inf"), -60):
            with self.subTest(total_time=bad):
                self.assertIsNone(parse(self._kakao_transit(bad)))
        self.assertIsNone(parse({"routes": [{"properties": {}}]}))

    def test_kakao_transit_minutes_rejects_malformed_payload(self):
        parse = maps_service._parse_kakao_transit_minutes
        for bad in (None, [], {}, {"routes": []}, {"routes": "x"},
                    {"routes": [None]}, {"routes": [{"properties": []}]}):
            with self.subTest(payload=bad):
                self.assertIsNone(parse(bad))

    def test_kakao_transit_minutes_does_not_skip_to_second_route(self):
        payload = {"routes": [{"properties": []}, {"properties": {"totalTime": 1200}}]}
        self.assertIsNone(maps_service._parse_kakao_transit_minutes(payload))

    def test_driving_uses_kakao_geocoding_and_directions(self):
        responses = [
            self._json_response({"documents": [{"x": "126.9707", "y": "37.5547"}]}),
            self._json_response({"documents": [{"x": "127.0276", "y": "37.4979"}]}),
            self._json_response({"routes": [{"summary": {"duration": 1980}}]}),
        ]

        with self._patch_context(), patch.dict(
            "os.environ", {"KAKAO_REST_API_KEY": "kakao-key"}, clear=False
        ), patch.object(
            maps_service.urllib.request,
            "urlopen",
            side_effect=responses,
        ) as mock_urlopen:
            result = maps_service.get_travel_time(
                "서울역",
                "강남역",
                "driving",
            )

        self.assertEqual(result.duration_minutes, 33)
        self.assertFalse(result.is_estimated)
        self.assertEqual(result.provider, "kakao")
        self.assertEqual(mock_urlopen.call_count, 3)

        requests = [call.args[0] for call in mock_urlopen.call_args_list]
        self.assertEqual(requests[0].get_header("Authorization"), "KakaoAK kakao-key")
        self.assertEqual(
            requests[0].full_url,
            "https://dapi.kakao.com/v2/local/search/address.json?"
            "query=%EC%84%9C%EC%9A%B8%EC%97%AD",
        )
        self.assertEqual(
            requests[1].full_url,
            "https://dapi.kakao.com/v2/local/search/address.json?"
            "query=%EA%B0%95%EB%82%A8%EC%97%AD",
        )
        self.assertEqual(
            requests[2].full_url,
            "https://apis-navi.kakaomobility.com/v1/directions?"
            "origin=126.9707%2C37.5547&destination=127.0276%2C37.4979"
            "&priority=RECOMMEND",
        )

        cache_data = json.loads(self.cache_path.read_text(encoding="utf-8"))
        self.assertEqual(cache_data["서울역|강남역|driving"]["duration_minutes"], 33)

    def _kakao_driving_responses(self):
        return [
            self._json_response({"documents": [{"x": "126.9707", "y": "37.5547"}]}),
            self._json_response({"documents": [{"x": "127.0276", "y": "37.4979"}]}),
            self._json_response({"routes": [{"summary": {"duration": 1980}}]}),
        ]

    def test_google_cache_write_failure_still_returns_api_result(self):
        response = self._routes_response({"routes": [{"duration": "1800s"}]})
        with self._patch_context(), patch.dict(
            "os.environ", {"GOOGLE_MAPS_API_KEY": "test-key"}, clear=True
        ), patch.object(
            maps_service.urllib.request, "urlopen", return_value=response
        ), patch.object(maps_service, "_save_cache", side_effect=OSError):
            result = maps_service.get_travel_time(
                "Test Origin", "Test Destination", "transit"
            )

        self.assertEqual(result.duration_minutes, 30)
        self.assertIs(result.is_estimated, False)
        self.assertEqual(result.source, "api")

    def test_kakao_cache_write_failure_still_returns_api_result(self):
        with self._patch_context(), patch.dict(
            "os.environ", {"KAKAO_REST_API_KEY": "kakao-key"}, clear=False
        ), patch.object(
            maps_service.urllib.request,
            "urlopen",
            side_effect=self._kakao_driving_responses(),
        ), patch.object(maps_service, "_save_cache", side_effect=OSError):
            result = maps_service.get_travel_time(
                "Test Origin", "Test Destination", "driving"
            )

        self.assertEqual(result.duration_minutes, 33)
        self.assertIs(result.is_estimated, False)
        self.assertEqual(result.provider, "kakao")
        self.assertEqual(result.source, "api")

    def test_unwritable_cache_path_still_returns_api_result(self):
        blocker = Path(self._tempdir.name) / "not_a_dir"
        blocker.write_text("x", encoding="utf-8")
        response = self._routes_response({"routes": [{"duration": "1800s"}]})
        with patch.multiple(
            maps_service,
            _CACHE_PATH=blocker / "travel_cache.json",
            _utcnow=Mock(return_value=self.fixed_now),
        ), patch.dict(
            "os.environ", {"GOOGLE_MAPS_API_KEY": "test-key"}, clear=True
        ), patch.object(
            maps_service.urllib.request, "urlopen", return_value=response
        ):
            result = maps_service.get_travel_time(
                "Test Origin", "Test Destination", "transit"
            )

        self.assertEqual(result.duration_minutes, 30)
        self.assertIs(result.is_estimated, False)
        self.assertEqual(result.source, "api")

    def test_cache_write_does_not_swallow_non_oserror(self):
        with self._patch_context(), patch.object(
            maps_service, "_save_cache", side_effect=ValueError
        ):
            with self.assertRaises(ValueError):
                maps_service._write_cache("Test Origin", "Test Destination", "transit", 30)

    def test_driving_failures_fall_back_to_fresh_cache(self):
        cache_payload = {
            "Home|Office|driving": {
                "duration_minutes": 24,
                "cached_at": self.fixed_now.isoformat(),
            }
        }
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps(cache_payload), encoding="utf-8")

        failure_cases = {
            "missing key": (
                {},
                [],
            ),
            "geocode failure": (
                {"KAKAO_REST_API_KEY": "kakao-key"},
                [self._json_response({"documents": []})],
            ),
            "directions failure": (
                {"KAKAO_REST_API_KEY": "kakao-key"},
                [
                    self._json_response({"documents": [{"x": "126.9", "y": "37.5"}]}),
                    self._json_response({"documents": [{"x": "127.0", "y": "37.4"}]}),
                    maps_service.urllib.error.URLError("network down"),
                ],
            ),
        }

        for name, (environment, side_effects) in failure_cases.items():
            with self.subTest(name=name), self._patch_context(), patch.dict(
                "os.environ", environment, clear=True
            ), patch.object(
                maps_service.urllib.request,
                "urlopen",
                side_effect=side_effects,
            ):
                result = maps_service.get_travel_time("Home", "Office", "driving")

            self.assertEqual(result.duration_minutes, 24)
            self.assertFalse(result.is_estimated)
            self.assertEqual(result.provider, "kakao")

    def test_driving_returns_estimate_when_api_and_cache_fail(self):
        with self._patch_context(), patch.dict(
            "os.environ", {"KAKAO_REST_API_KEY": "kakao-key"}, clear=True
        ), patch.object(
            maps_service.urllib.request,
            "urlopen",
            return_value=self._json_response({"documents": []}),
        ):
            result = maps_service.get_travel_time("Home", "Office", "driving")

        self.assertEqual(result.duration_minutes, 30)
        self.assertTrue(result.is_estimated)
        self.assertEqual(result.provider, "kakao")

    @staticmethod
    def _json_response(payload):
        response = MagicMock()
        response.read.return_value = json.dumps(payload).encode("utf-8")
        response.__enter__.return_value = response
        response.__exit__.return_value = None
        return response


if __name__ == "__main__":
    unittest.main()
