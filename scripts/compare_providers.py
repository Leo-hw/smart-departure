"""Compare Google Routes and Kakao public-transit durations (T-048).

Pure functions are tested with fake responses. The live wrapper only runs with
--live and never prints keys, addresses, coordinates or place names.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from core.maps_service import (
    _GOOGLE_ROUTES_ENDPOINT,
    _GOOGLE_TRANSIT_FIELD_MASK,
    _KAKAO_ADDRESS_ENDPOINT,
    _parse_kakao_transit_minutes,
)
from scripts.compare_transit_timing import PUBLIC_DESTINATION, PUBLIC_ORIGIN, _parse_response
from shared.config.runtime_config import load_dotenv_file

# --- 비교 기준 (deploy/provider_comparison.md 와 같이 유지) -------------------
# 차이 = kakao_first_minutes - google_minutes (부호 유지, 음수면 Kakao가 더 짧음).
KAKAO_PUBLICTRAFFIC_ENDPOINT = "https://dapi.kakao.com/v2/routing/publictraffic"
GOOGLE_CALLS_PER_MEASUREMENT = 1
KAKAO_CALLS_PER_MEASUREMENT = 3  # 주소 변환 2회 + 경로 1회
KAKAO_DAILY_QUOTA = 1000  # T-015 기록 기준, 미검증
UNIT_SUSPECT_FACTOR = 30  # 비율이 30배 이상 또는 1/30 이하이면 단위 의심 (정상은 약 1)
MAX_POINTS = 5
MIN_INTERVAL_SECONDS = 1.0
REQUEST_TIMEOUT = 10

_ENUM_RE = re.compile(r"^[A-Za-z0-9_]{1,32}$")
_ENUM_KEYS = {"status", "type"}


# --- 순수 함수 --------------------------------------------------------------
def google_minutes(payload: Any) -> int | None:
    """Google computeRoutes 응답 -> 분. 사용할 수 없으면 None."""
    if not isinstance(payload, dict):
        return None
    try:
        return _parse_response(payload).duration_minutes
    except RuntimeError:
        return None


def kakao_first_minutes(payload: Any) -> int | None:
    """Kakao routes[0] -> 분 (기존 파서 재사용)."""
    return _parse_kakao_transit_minutes(payload)


def kakao_shortest_minutes(payload: Any) -> int | None:
    """routes[*].properties.totalTime 최솟값(분). 유효하지 않은 값은 거른다."""
    if not isinstance(payload, dict):
        return None
    routes = payload.get("routes")
    if not isinstance(routes, list):
        return None
    best: int | None = None
    for route in routes:
        if not isinstance(route, dict):
            continue
        properties = route.get("properties")
        if not isinstance(properties, dict):
            continue
        seconds = properties.get("totalTime")
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
            continue
        if not math.isfinite(seconds) or seconds < 0:
            continue
        minutes = int(seconds // 60)
        if best is None or minutes < best:
            best = minutes
    return best


def _safe_key(key: Any) -> str:
    return key if isinstance(key, str) and _ENUM_RE.match(key) else "<key>"


def _redact_value(key: str, value: Any) -> Any:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, str):
        return value if key in _ENUM_KEYS and _ENUM_RE.match(value) else "<str>"
    return type(value).__name__


def summarize_shape(payload: Any, http_status: int | None = None) -> dict[str, Any]:
    """구조만 남긴 응답 요약. 주소·좌표·장소명 같은 문자열 값은 넣지 않는다."""
    summary: dict[str, Any] = {}
    if http_status is not None:
        summary["http_status"] = http_status
    if isinstance(payload, list):
        summary["body"] = "list"
        summary["length"] = len(payload)
        return summary
    if not isinstance(payload, dict):
        summary["body"] = type(payload).__name__
        return summary
    summary["body"] = "object"
    summary["top_keys"] = sorted(_safe_key(k) for k in payload)
    if http_status is not None:
        return summary
    if "status" in payload:
        status = payload["status"]
        summary["status"] = {
            "type": type(status).__name__,
            "value": _redact_value("status", status),
        }
    routes = payload.get("routes")
    if isinstance(routes, list):
        summary["routes_count"] = len(routes)
        first = routes[0] if routes else None
        props = first.get("properties") if isinstance(first, dict) else None
        if isinstance(props, dict):
            summary["first_properties"] = {
                _safe_key(k): _redact_value(k if isinstance(k, str) else "", v)
                for k, v in props.items()
            }
    elif "routes" in payload:
        summary["routes_type"] = type(routes).__name__
    return summary


def call_counts(points: int = 1) -> dict[str, Any]:
    kakao = KAKAO_CALLS_PER_MEASUREMENT * points
    return {
        "google": GOOGLE_CALLS_PER_MEASUREMENT * points,
        "kakao": kakao,
        # T-015 기록 기준, 미검증
        "kakao_quota_text": f"{kakao}/{KAKAO_DAILY_QUOTA}",
        "kakao_quota_ratio": kakao / KAKAO_DAILY_QUOTA,
    }


def estimated_google_cost(google_calls: int, unit_price: float | None) -> float | None:
    """단가는 저장소에 근거가 없다. 인자가 없으면 계산하지 않는다."""
    if unit_price is None:
        return None
    return google_calls * unit_price


def build_measurement(
    label: str,
    google_payload: Any,
    kakao_payload: Any,
    calls: dict[str, int] | None = None,
) -> dict[str, Any]:
    g = google_minutes(google_payload)
    k_first = kakao_first_minutes(kakao_payload)
    k_min = kakao_shortest_minutes(kakao_payload)
    calls = calls or {
        "google": GOOGLE_CALLS_PER_MEASUREMENT,
        "kakao": KAKAO_CALLS_PER_MEASUREMENT,
    }
    failed = g is None or k_first is None
    # totalTime=0 은 0분으로 기록한다. 0분 처리 방침은 T-049c.
    diff_first = k_first - g if not failed else None
    diff_min = k_min - g if g is not None and k_min is not None else None
    first_vs_min = k_first - k_min if k_first is not None and k_min is not None else None
    ratio = k_first / g if not failed and g > 0 else None
    suspect = ratio is not None and (
        ratio >= UNIT_SUSPECT_FACTOR or ratio <= 1 / UNIT_SUSPECT_FACTOR
    )
    return {
        "label": label,
        "google_minutes": g,
        "kakao_first_minutes": k_first,
        "kakao_min_minutes": k_min,
        "diff_first": diff_first,
        "diff_min": diff_min,
        "first_vs_min": first_vs_min,
        "ratio": ratio,
        "unit_suspect": suspect,
        "calls": dict(calls),
        "failed": failed,
    }


def summarize(measurements: list[dict[str, Any]]) -> dict[str, Any]:
    diffs = [m["diff_first"] for m in measurements if m["diff_first"] is not None]
    return {
        "count": len(measurements),
        "failed": sum(1 for m in measurements if m["failed"]),
        "diff_min": min(diffs) if diffs else None,
        "diff_max": max(diffs) if diffs else None,
        "diff_mean": sum(diffs) / len(diffs) if diffs else None,
        "kakao_shorter": sum(1 for d in diffs if d < 0),
    }


TABLE_HEADER = (
    "| 라벨 | Google 분 | Kakao 첫 경로 분 | Kakao 최단 분 | 차이(첫-G) | 비율 | 호출(G/K) |\n"
    "|---|---|---|---|---|---|---|"
)


def _cell(value: Any) -> str:
    return "-" if value is None else str(value)


def table_row(m: dict[str, Any]) -> str:
    diff = "-" if m["diff_first"] is None else f"{m['diff_first']:+d}"
    ratio = "-" if m["ratio"] is None else f"{m['ratio']:.2f}"
    if m["unit_suspect"]:
        ratio += " (단위 의심)"
    label = m["label"] if re.match(r"^P\d{1,2}$", str(m["label"])) else "P?"
    status = " FAIL" if m["failed"] else ""
    return (
        f"| {label}{status} | {_cell(m['google_minutes'])} | {_cell(m['kakao_first_minutes'])} "
        f"| {_cell(m['kakao_min_minutes'])} | {diff} | {ratio} "
        f"| {m['calls']['google']}/{m['calls']['kakao']} |"
    )


# --- 실호출 래퍼 (--live 에서만) ---------------------------------------------
class ProviderHTTPError(RuntimeError):
    def __init__(self, code: int, body: Any):
        super().__init__(f"HTTP {code}")
        self.code = code
        self.body = body


def _read_error_body(exc: urllib.error.HTTPError) -> Any:
    try:
        return json.loads(exc.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 - 본문은 구조 요약용일 뿐
        return None


def _kakao_get(endpoint: str, params: dict[str, str], key: str) -> Any:
    request = urllib.request.Request(
        f"{endpoint}?{urllib.parse.urlencode(params)}",
        headers={"Authorization": f"KakaoAK {key}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise ProviderHTTPError(exc.code, _read_error_body(exc)) from None
    except (urllib.error.URLError, OSError, ValueError):
        raise RuntimeError("request or response failed") from None


def _google_post(origin: str, destination: str, key: str) -> Any:
    # arrivalTime 없이 현재 출발 기준 (Kakao와 같은 조건)
    body = {
        "origin": {"address": origin},
        "destination": {"address": destination},
        "travelMode": "TRANSIT",
        "languageCode": "ko",
        "regionCode": "KR",
    }
    request = urllib.request.Request(
        _GOOGLE_ROUTES_ENDPOINT,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Goog-Api-Key": key,
            "X-Goog-FieldMask": _GOOGLE_TRANSIT_FIELD_MASK,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise ProviderHTTPError(exc.code, _read_error_body(exc)) from None
    except (urllib.error.URLError, OSError, ValueError):
        raise RuntimeError("request or response failed") from None


def _geocode(address: str, key: str) -> str | None:
    payload = _kakao_get(_KAKAO_ADDRESS_ENDPOINT, {"query": address}, key)
    try:
        doc = payload["documents"][0]
        x, y = doc["x"], doc["y"]
    except (KeyError, IndexError, TypeError):
        return None
    if not isinstance(x, str) or not isinstance(y, str):
        return None
    return f"{x},{y}"


def measure_point(label: str, origin: str, destination: str,
                  google_key: str, kakao_key: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """한 지점을 측정한다. 반환: (측정 결과, 응답 모양 요약 목록)."""
    shapes: list[dict[str, Any]] = []
    calls = {"google": 0, "kakao": 0}
    google_payload: Any = None
    kakao_payload: Any = None

    def guarded(provider: str, fn):
        calls[provider] += 1
        try:
            return fn()
        except ProviderHTTPError as exc:
            shapes.append({"label": label, "provider": provider, **summarize_shape(exc.body, exc.code)})
        except RuntimeError as exc:
            shapes.append({"label": label, "provider": provider, "error": str(exc)})
        return None

    # 주소 변환을 먼저 끝내고 Google·Kakao 경로 호출을 연달아 한다.
    coords_o = guarded("kakao", lambda: _geocode(origin, kakao_key))
    coords_d = guarded("kakao", lambda: _geocode(destination, kakao_key)) if coords_o else None
    google_payload = guarded("google", lambda: _google_post(origin, destination, google_key))
    if coords_o and coords_d:
        kakao_payload = guarded("kakao", lambda: _kakao_get(
            KAKAO_PUBLICTRAFFIC_ENDPOINT,
            {"origin": coords_o, "destination": coords_d},
            kakao_key,
        ))
    if kakao_payload is not None:
        shapes.append({"label": label, "provider": "kakao", **summarize_shape(kakao_payload)})
    return build_measurement(label, google_payload, kakao_payload, calls), shapes


def points_from_env() -> list[tuple[str, str]]:
    origin = os.environ.get("COMPARE_ORIGIN")
    destinations = os.environ.get("COMPARE_DESTINATIONS")
    if origin and destinations:
        return [(origin, d.strip()) for d in destinations.split(";") if d.strip()]
    return [(PUBLIC_ORIGIN, PUBLIC_DESTINATION)]


def run_live(points: list[tuple[str, str]], google_key: str, kakao_key: str,
             interval: float = MIN_INTERVAL_SECONDS,
             google_unit_price: float | None = None) -> str:
    points = points[:MAX_POINTS]
    interval = max(interval, MIN_INTERVAL_SECONDS)
    measurements: list[dict[str, Any]] = []
    shapes: list[dict[str, Any]] = []
    for index, (origin, destination) in enumerate(points, start=1):
        if index > 1:
            time.sleep(interval)
        m, s = measure_point(f"P{index}", origin, destination, google_key, kakao_key)
        measurements.append(m)
        shapes.extend(s)
    total_google = sum(m["calls"]["google"] for m in measurements)
    total_kakao = sum(m["calls"]["kakao"] for m in measurements)
    lines = [TABLE_HEADER, *(table_row(m) for m in measurements), "",
             "summary: " + json.dumps(summarize(measurements), ensure_ascii=False),
             f"calls: google={total_google} kakao={total_kakao}/{KAKAO_DAILY_QUOTA} (T-015 기록 기준, 미검증)"]
    cost = estimated_google_cost(total_google, google_unit_price)
    if cost is not None:
        lines.append(f"google_cost_estimate: {cost}")
    for shape in shapes:
        lines.append("shape: " + json.dumps(shape, ensure_ascii=False, sort_keys=True))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="실제 API를 호출한다 (쿼터 소모)")
    parser.add_argument("--interval", type=float, default=MIN_INTERVAL_SECONDS)
    parser.add_argument("--google-unit-price", type=float, default=None)
    args = parser.parse_args(argv)
    if not args.live:
        print("dry run: 네트워크 호출 없음. 실측하려면 --live (Kakao 지점당 3회, 최대 "
              f"{MAX_POINTS}지점). 사용법은 deploy/provider_comparison.md 참고.")
        return 0
    load_dotenv_file()
    google_key = os.environ.get("GOOGLE_MAPS_API_KEY")
    kakao_key = os.environ.get("KAKAO_REST_API_KEY")
    if not google_key or not kakao_key:
        print("GOOGLE_MAPS_API_KEY and KAKAO_REST_API_KEY must be configured")
        return 1
    print(run_live(points_from_env(), google_key, kakao_key,
                   args.interval, args.google_unit_price))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
