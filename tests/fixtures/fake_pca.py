"""Offline PCA CLI fixture; no credentials or network access."""

import json
import os
import sys
import time

sub = sys.argv[1] if len(sys.argv) > 1 else ""
request = json.load(sys.stdin)
mode = os.environ.get("FAKE_PCA_MODE", "ok")
log_path = os.environ.get("FAKE_PCA_LOG")
if log_path:
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"sub": sub, "argv": sys.argv[1:], "input": request}) + "\n")

if sub == "allow" and isinstance(request, dict) and "context_at" in request:
    value = request["context_at"]
    ok = False
    if isinstance(value, str):
        from datetime import datetime
        try:
            ok = datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is not None
        except ValueError:
            ok = False
    if not ok:
        sys.stderr.write("invalid request: context_at\n")
        raise SystemExit(2)

if sub == "sent" and isinstance(request, dict) and "summary" in request:
    summary = request["summary"]
    allowed = {"outer", "feels_min_c", "feels_max_c"}
    if (
        not isinstance(summary, dict)
        or not summary
        or set(summary) - allowed
        or any(v is None for v in summary.values())
    ):
        sys.stderr.write("invalid request: summary\n")
        raise SystemExit(2)

if sub == "sent":
    for field in ("rec_id", "channel", "message_id", "topic"):
        value = request.get(field) if isinstance(request, dict) else None
        if not isinstance(value, str) or not value:
            sys.stderr.write("invalid request: " + field + "\n")
            raise SystemExit(2)

if mode == "exit" or (mode == "sent_fail" and sub == "sent"):
    raise SystemExit(1)
if mode == "sleep":
    time.sleep(2)
if mode == "broken":
    print("not-json")
elif mode == "missing":
    print(json.dumps({}))
elif sub == "allow":
    if mode == "deny":
        print(json.dumps({"allow": False, "rec_id": "rec-1"}))
    elif mode == "outdated":
        print(json.dumps({"allow": False, "reason": "CONTEXT_OUTDATED", "rec_id": "rec-1"}))
    elif mode == "no_rec_id":
        print(json.dumps({"allow": True}))
    else:
        print(json.dumps({"allow": True, "rec_id": "rec-1"}))
else:
    print(json.dumps({"ok": True}))
