"""Offline day-brief CLI fixture; no credentials or network access."""

import json
import os
import sys
import time

request = json.load(sys.stdin)
mode = os.environ.get("FAKE_BRIEF_MODE", "ok")
if mode == "exit":
    raise SystemExit(1)
if mode == "sleep":
    time.sleep(1)
if mode == "broken":
    print("not-json")
elif mode == "deep_json":
    depth = sys.getrecursionlimit() * 100
    print("[" * depth + '"FAKE_DEEP_JSON_MARKER"' + "]" * depth)
elif mode == "not_ok":
    print(json.dumps({"version": 1, "ok": False, "text": "ignored"}))
else:
    summary = {"outer": "가디건", "feels_min": 9, "feels_max": 15}
    if os.environ.get("FAKE_BRIEF_WEATHER_AT"):
        summary["weather_at"] = os.environ["FAKE_BRIEF_WEATHER_AT"]
    print(json.dumps({
        "version": 1,
        "ok": True,
        "text": "가짜 날씨: 가벼운 외투를 준비하세요.",
        "summary": summary,
        "used_gemini": False,
        "seen_kind": request.get("kind"),
    }, ensure_ascii=False))
