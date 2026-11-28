"""Compare current-departure and target-arrival transit routes without changing runtime state."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from core.maps_service import _GOOGLE_ROUTES_ENDPOINT, _GOOGLE_TRANSIT_FIELD_MASK
from shared.config.runtime_config import load_dotenv_file

KST = ZoneInfo("Asia/Seoul")
PUBLIC_ORIGIN = "Seoul Station, Seoul, South Korea"
PUBLIC_DESTINATION = "Gangnam Station, Seoul, South Korea"
ARRIVAL_OFFSET = timedelta(minutes=90)


@dataclass(frozen=True)
class ProbeResult:
    duration_minutes: int
    first_board_time: datetime | None


def _timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _first_board_time(route: dict[str, Any]) -> datetime | None:
    legs = route.get("legs")
    if not isinstance(legs, list):
        return None
    for leg in legs:
        if not isinstance(leg, dict):
            continue
        steps = leg.get("steps")
        if not isinstance(steps, list):
            continue
        for step in steps:
            if not isinstance(step, dict):
                continue
            details = step.get("transitDetails")
            if not isinstance(details, dict):
                continue
            stops = details.get("stopDetails")
            if not isinstance(stops, dict):
                continue
            raw = stops.get("departureTime")
            if not isinstance(raw, str):
                continue
            try:
                parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            except ValueError:
                continue
            if parsed.tzinfo is not None:
                return parsed.astimezone(KST)
    return None


def _parse_response(payload: dict[str, Any]) -> ProbeResult:
    try:
        route = payload["routes"][0]
        if not isinstance(route, dict):
            raise ValueError("invalid route")
        raw_duration = route["duration"]
        if not isinstance(raw_duration, str) or not raw_duration.endswith("s"):
            raise ValueError("invalid duration")
        seconds = float(raw_duration[:-1])
        if seconds < 0:
            raise ValueError("negative duration")
        return ProbeResult(int(seconds // 60), _first_board_time(route))
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise RuntimeError("Routes response has no usable transit route") from exc


def probe_route(api_key: str, arrival_time: datetime | None = None) -> ProbeResult:
    body: dict[str, Any] = {
        "origin": {"address": PUBLIC_ORIGIN},
        "destination": {"address": PUBLIC_DESTINATION},
        "travelMode": "TRANSIT",
        "languageCode": "ko",
        "regionCode": "KR",
    }
    if arrival_time is not None:
        body["arrivalTime"] = _timestamp(arrival_time)
    request = urllib.request.Request(
        _GOOGLE_ROUTES_ENDPOINT,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Goog-Api-Key": api_key,
            "X-Goog-FieldMask": _GOOGLE_TRANSIT_FIELD_MASK,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Routes API HTTP {exc.code}") from None
    except (urllib.error.URLError, OSError, ValueError):
        raise RuntimeError("Routes API request or response failed") from None
    if not isinstance(payload, dict):
        raise RuntimeError("Routes response is not an object")
    return _parse_response(payload)


def compare(now: datetime, api_key: str) -> str:
    target_arrival = now + ARRIVAL_OFFSET
    current = probe_route(api_key)
    targeted = probe_route(api_key, target_arrival)

    def describe(result: ProbeResult) -> str:
        duration_based_departure = target_arrival - timedelta(minutes=result.duration_minutes)
        board = result.first_board_time.strftime("%H:%M") if result.first_board_time else "unavailable"
        return (
            f"duration={result.duration_minutes}m "
            f"duration_based_departure={duration_based_departure:%H:%M} first_board={board}"
        )
    return "\n".join((
        f"target_arrival={target_arrival:%H:%M} KST",
        f"current_departure: {describe(current)}",
        f"target_arrival: {describe(targeted)}",
    ))


def main() -> int:
    load_dotenv_file()
    api_key = os.environ.get("GOOGLE_MAPS_API_KEY")
    if not api_key:
        print("GOOGLE_MAPS_API_KEY is not configured")
        return 1
    try:
        print(compare(datetime.now(KST), api_key))
    except RuntimeError as exc:
        print(str(exc))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
