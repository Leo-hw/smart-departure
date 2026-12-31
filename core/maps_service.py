"""Travel-time provider selection and lookup."""

from __future__ import annotations

import http.client
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from typing import Any, Dict, Optional

from core.route_guide import RouteGuide, RouteSegment


# Routes API (Directions API Legacy는 새 키로 호출할 수 없음 — T-015)
_GOOGLE_ROUTES_ENDPOINT = "https://routes.googleapis.com/directions/v2:computeRoutes"
_GOOGLE_ROUTES_FIELD_MASK = "routes.duration"
_GOOGLE_TRANSIT_FIELD_MASK = ",".join(
    (
        _GOOGLE_ROUTES_FIELD_MASK,
        "routes.legs.steps.travelMode",
        "routes.legs.steps.distanceMeters",
        "routes.legs.steps.transitDetails.stopDetails.departureStop.name",
        "routes.legs.steps.transitDetails.stopDetails.arrivalStop.name",
        "routes.legs.steps.transitDetails.stopDetails.departureTime",
        "routes.legs.steps.transitDetails.transitLine.name",
        "routes.legs.steps.transitDetails.transitLine.nameShort",
        "routes.legs.steps.transitDetails.stopCount",
    )
)
_GOOGLE_TRAVEL_MODES = {"transit": "TRANSIT", "driving": "DRIVE", "walking": "WALK"}
_KAKAO_ADDRESS_ENDPOINT = "https://dapi.kakao.com/v2/local/search/address.json"
_KAKAO_DIRECTIONS_ENDPOINT = "https://apis-navi.kakaomobility.com/v1/directions"
_CACHE_PATH = Path(".runtime") / "travel_cache.json"
_CACHE_TTL = timedelta(hours=6)
_DEFAULT_TRAVEL_TIME_MINUTES = 30
# 날짜 연산 보호용 상한으로, 대중교통 보정 기준과 별개다.
_MAX_TRAVEL_TIME_MINUTES = 36_500 * 24 * 60
_KST = ZoneInfo("Asia/Seoul")


@dataclass(frozen=True)
class TravelResult:
    duration_minutes: int
    is_estimated: bool
    provider: str
    source: str = "api"
    route_guide: RouteGuide | None = None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse_datetime(value: str) -> datetime:
    normalized = value.replace("Z", "+00:00")
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _cache_key(origin: str, destination: str, transport_mode: str) -> str:
    return f"{origin}|{destination}|{transport_mode}"


def _load_cache() -> Dict[str, Dict[str, Any]]:
    try:
        with _CACHE_PATH.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except FileNotFoundError:
        return {}
    except (json.JSONDecodeError, UnicodeDecodeError, OSError, RecursionError):
        return {}

    return payload if isinstance(payload, dict) else {}


def _save_cache(cache: Dict[str, Dict[str, Any]]) -> None:
    _CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = _CACHE_PATH.with_suffix(".json.tmp")
    with tmp_path.open("w", encoding="utf-8") as handle:
        json.dump(cache, handle, ensure_ascii=False, indent=2)
    tmp_path.replace(_CACHE_PATH)


def _within_travel_time_limit(minutes: int) -> bool:
    return minutes <= _MAX_TRAVEL_TIME_MINUTES


def _read_fresh_cache(origin: str, destination: str, transport_mode: str) -> Optional[int]:
    cache = _load_cache()
    entry = cache.get(_cache_key(origin, destination, transport_mode))
    if not isinstance(entry, dict):
        return None

    duration = entry.get("duration_minutes")
    cached_at = entry.get("cached_at")
    if isinstance(duration, bool) or not isinstance(duration, int) or duration <= 0:
        return None
    if not _within_travel_time_limit(duration):
        return None
    if not isinstance(cached_at, str):
        return None

    try:
        cached_at_dt = _parse_datetime(cached_at)
    except ValueError:
        return None

    elapsed = _utcnow() - cached_at_dt.astimezone(timezone.utc)
    if elapsed < timedelta(0) or elapsed > _CACHE_TTL:
        return None

    return duration


def _write_cache(origin: str, destination: str, transport_mode: str, duration_minutes: int) -> None:
    cache = _load_cache()
    cache[_cache_key(origin, destination, transport_mode)] = {
        "duration_minutes": duration_minutes,
        "cached_at": _utcnow().isoformat(),
    }
    try:
        _save_cache(cache)
    except OSError as exc:
        # 캐시는 부가 기능이다. 방금 받은 조회 결과를 버리지 않는다.
        # 개인정보 보호를 위해 예외 클래스 이름만 남긴다.
        print(f"travel cache write failed: {type(exc).__name__}", file=sys.stderr)
        try:
            _CACHE_PATH.with_suffix(".json.tmp").unlink()
        except OSError:
            pass


def _request_timeout(deadline: float | None) -> float | None:
    if deadline is None:
        return 10
    remaining = deadline - time.monotonic()
    return min(10, remaining) if remaining > 0 else None


def _select_provider(transport_mode: str):
    if transport_mode == "driving":
        return _KakaoMapsProvider()
    return _GoogleMapsProvider()


class _BaseProvider:
    provider_name = "google"

    def calculate(
        self, origin: str, destination: str, transport_mode: str,
        arrival_time: datetime | None = None,
        deadline: float | None = None,
    ) -> TravelResult:
        raise NotImplementedError


class _GoogleMapsProvider(_BaseProvider):
    provider_name = "google"

    def calculate(
        self, origin: str, destination: str, transport_mode: str,
        arrival_time: datetime | None = None,
        deadline: float | None = None,
    ) -> TravelResult:
        fetched = self._fetch_route_from_api(
            origin, destination, transport_mode, arrival_time, deadline=deadline
        )
        if fetched is not None:
            duration_minutes, route_guide = fetched
            _write_cache(origin, destination, transport_mode, duration_minutes)
            return TravelResult(
                duration_minutes=duration_minutes,
                is_estimated=False,
                provider=self.provider_name,
                route_guide=route_guide,
            )

        cached_duration = _read_fresh_cache(origin, destination, transport_mode)
        if cached_duration is not None:
            return TravelResult(
                duration_minutes=cached_duration,
                is_estimated=False,
                provider=self.provider_name,
                source="cache",
            )

        return TravelResult(
            duration_minutes=_DEFAULT_TRAVEL_TIME_MINUTES,
            is_estimated=True,
            provider=self.provider_name,
            source="estimate",
        )

    def _fetch_route_from_api(
        self, origin: str, destination: str, transport_mode: str,
        arrival_time: datetime | None = None,
        deadline: float | None = None,
    ) -> tuple[int, RouteGuide | None] | None:
        api_key = os.environ.get("GOOGLE_MAPS_API_KEY")
        if not api_key:
            return None

        body = {
            "origin": {"address": origin},
            "destination": {"address": destination},
            "travelMode": _GOOGLE_TRAVEL_MODES.get(transport_mode, "TRANSIT"),
            "languageCode": "ko",
            "regionCode": "KR",
        }
        if transport_mode == "transit" and arrival_time is not None:
            target = arrival_time if arrival_time.tzinfo else arrival_time.replace(tzinfo=_KST)
            if target > _utcnow():
                body["arrivalTime"] = target.astimezone(_KST).isoformat()
        request = urllib.request.Request(
            _GOOGLE_ROUTES_ENDPOINT,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "X-Goog-Api-Key": api_key,
                "X-Goog-FieldMask": (
                    _GOOGLE_TRANSIT_FIELD_MASK if transport_mode == "transit"
                    else _GOOGLE_ROUTES_FIELD_MASK
                ),
            },
            method="POST",
        )

        timeout = _request_timeout(deadline)
        if timeout is None:
            return None
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError, RecursionError):
            return None

        if not isinstance(payload, dict):
            return None

        # 경로가 없으면 Routes API는 빈 객체 {}를 돌려준다. duration은 "2100s" 형식 문자열
        try:
            route = payload["routes"][0]
            duration = route["duration"]
        except (KeyError, IndexError, TypeError):
            return None
        if not isinstance(duration, str) or not duration.endswith("s"):
            return None
        try:
            seconds = float(duration[:-1])
        except ValueError:
            return None
        if not math.isfinite(seconds) or seconds < 0:
            return None
        minutes = int(seconds // 60)
        if not _within_travel_time_limit(minutes):
            return None
        guide = _parse_google_transit_guide(route) if transport_mode == "transit" else None
        return minutes, guide


def _parse_google_transit_guide(route: dict[str, Any]) -> RouteGuide | None:
    segments: list[RouteSegment] = []
    legs = route.get("legs")
    if not isinstance(legs, list):
        return None
    for leg in legs:
        if not isinstance(leg, dict) or not isinstance(leg.get("steps"), list):
            continue
        for step in leg["steps"]:
            if not isinstance(step, dict):
                continue
            mode = step.get("travelMode")
            if mode == "WALK":
                distance = step.get("distanceMeters")
                if not isinstance(distance, int) or distance <= 0:
                    continue
                if segments and segments[-1].mode == "walk":
                    previous = segments.pop()
                    segments.append(RouteSegment("walk", (previous.distance_meters or 0) + distance))
                else:
                    segments.append(RouteSegment("walk", distance))
            elif mode == "TRANSIT":
                details = step.get("transitDetails") or {}
                if not isinstance(details, dict):
                    continue
                stops = details.get("stopDetails") or {}
                line = details.get("transitLine") or {}
                if not isinstance(stops, dict) or not isinstance(line, dict):
                    continue
                departure = stops.get("departureStop") or {}
                arrival = stops.get("arrivalStop") or {}
                if not isinstance(departure, dict) or not isinstance(arrival, dict):
                    continue
                departure_time = stops.get("departureTime")
                segments.append(RouteSegment(
                    mode="transit",
                    line=line.get("nameShort") or line.get("name"),
                    origin=departure.get("name"),
                    destination=arrival.get("name"),
                    stop_count=details.get("stopCount"),
                    departure_time=departure_time if isinstance(departure_time, str) else None,
                ))
    return RouteGuide(tuple(segments)) if segments else None


def _parse_kakao_transit_minutes(payload: Any) -> int | None:
    """Kakao 대중교통 응답의 추천 경로(routes[0]) 소요 시간을 분으로 바꾼다.

    운영 코드에서는 아직 호출하지 않는다(T-049a). 형식이 어긋나면 None.
    routes[0]이 잘못돼도 다른 경로로 넘어가지 않는다.

    실응답 미검증 항목: 필드 근거는 T-015(2026-11-13) 기록뿐이고 실응답으로
    확인하지 않았다. status 값은 읽지 않는다. routes[0]이 추천 경로라는 가정과
    totalTime 단위(초)는 T-048 실측에서 확인한다. 그 전에는 틀릴 수 있다.
    """
    if not isinstance(payload, dict):
        return None
    routes = payload.get("routes")
    if not isinstance(routes, list) or not routes:
        return None
    route = routes[0]
    if not isinstance(route, dict):
        return None
    properties = route.get("properties")
    if not isinstance(properties, dict):
        return None
    seconds = properties.get("totalTime")
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return int(seconds // 60)


class _KakaoMapsProvider(_BaseProvider):
    provider_name = "kakao"

    def calculate(
        self, origin: str, destination: str, transport_mode: str,
        arrival_time: datetime | None = None,
        deadline: float | None = None,
    ) -> TravelResult:
        duration_minutes = self._fetch_duration_from_api(origin, destination, deadline=deadline)
        if duration_minutes is not None:
            _write_cache(origin, destination, transport_mode, duration_minutes)
            return TravelResult(
                duration_minutes=duration_minutes,
                is_estimated=False,
                provider=self.provider_name,
            )

        cached_duration = _read_fresh_cache(origin, destination, transport_mode)
        if cached_duration is not None:
            return TravelResult(
                duration_minutes=cached_duration,
                is_estimated=False,
                provider=self.provider_name,
                source="cache",
            )

        return TravelResult(
            duration_minutes=_DEFAULT_TRAVEL_TIME_MINUTES,
            is_estimated=True,
            provider=self.provider_name,
            source="estimate",
        )

    def _fetch_duration_from_api(
        self, origin: str, destination: str, deadline: float | None = None,
    ) -> Optional[int]:
        api_key = os.environ.get("KAKAO_REST_API_KEY")
        if not api_key:
            return None

        origin_coordinates = self._geocode(origin, api_key, deadline=deadline)
        if origin_coordinates is None:
            return None

        destination_coordinates = self._geocode(destination, api_key, deadline=deadline)
        if destination_coordinates is None:
            return None

        params = {
            "origin": f"{origin_coordinates[0]},{origin_coordinates[1]}",
            "destination": f"{destination_coordinates[0]},{destination_coordinates[1]}",
            "priority": "RECOMMEND",
        }
        payload = self._request_json(_KAKAO_DIRECTIONS_ENDPOINT, params, api_key, deadline=deadline)
        if payload is None:
            return None

        try:
            duration_seconds = payload["routes"][0]["summary"]["duration"]
            if isinstance(duration_seconds, bool) or not isinstance(duration_seconds, (int, float)):
                return None
            if isinstance(duration_seconds, float) and not math.isfinite(duration_seconds):
                return None
            if duration_seconds < 0:
                return None
            minutes = int(duration_seconds // 60)
            return minutes if _within_travel_time_limit(minutes) else None
        except (KeyError, IndexError, TypeError):
            return None

    def _geocode(
        self, address: str, api_key: str, deadline: float | None = None,
    ) -> Optional[tuple[str, str]]:
        payload = self._request_json(
            _KAKAO_ADDRESS_ENDPOINT,
            {"query": address},
            api_key,
            deadline=deadline,
        )
        if payload is None:
            return None

        try:
            document = payload["documents"][0]
            longitude = document["x"]
            latitude = document["y"]
        except (KeyError, IndexError, TypeError):
            return None

        if not isinstance(longitude, str) or not isinstance(latitude, str):
            return None
        return longitude, latitude

    def _request_json(
        self,
        endpoint: str,
        params: Dict[str, str],
        api_key: str,
        deadline: float | None = None,
    ) -> Optional[Dict[str, Any]]:
        query_string = urllib.parse.urlencode(params)
        request = urllib.request.Request(
            f"{endpoint}?{query_string}",
            headers={"Authorization": f"KakaoAK {api_key}"},
        )
        timeout = _request_timeout(deadline)
        if timeout is None:
            return None
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError, RecursionError):
            return None

        return payload if isinstance(payload, dict) else None


def get_travel_time(
    origin: str, destination: str, transport_mode: str,
    arrival_time: datetime | None = None,
    deadline: float | None = None,
) -> TravelResult:
    """Return travel time information for the given transport mode."""
    provider = _select_provider(transport_mode)
    return provider.calculate(origin, destination, transport_mode, arrival_time, deadline=deadline)
