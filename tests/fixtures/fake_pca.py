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
    elif mode == "no_rec_id":
        print(json.dumps({"allow": True}))
    else:
        print(json.dumps({"allow": True, "rec_id": "rec-1"}))
else:
    print(json.dumps({"ok": True}))
