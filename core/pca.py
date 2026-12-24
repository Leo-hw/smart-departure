"""Optional personal-assistant (PCA) hooks: ``allow`` before send, ``sent`` after.

Disabled unless ``PCA_CMD`` is set. Failures never raise; only safe reason labels
are returned and subprocess output is never logged.
"""

from __future__ import annotations

import json
import logging
import math
import os
import shlex
import subprocess
import time
from datetime import datetime
from typing import Any

from core.privacy import short_id

PCA_TIMEOUT_SECONDS = 10
PCA_TOTAL_BUDGET_SECONDS = 30
PCA_DEFAULT_TOPIC = "outfit"
LOGGER = logging.getLogger(__name__)


def pca_enabled() -> bool:
    return bool(os.environ.get("PCA_CMD", "").strip())


def _call(
    subcommand: str, request: dict[str, Any], deadline: float | None = None
) -> tuple[dict[str, Any] | None, str | None]:
    """Run ``$PCA_CMD <subcommand>`` with one JSON on stdin; return (response, reason)."""
    try:
        command = shlex.split(os.environ.get("PCA_CMD", "").strip())
        if not command:
            return None, "command_error"
        timeout = PCA_TIMEOUT_SECONDS
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None, "budget_exhausted"
            if remaining < PCA_TIMEOUT_SECONDS:
                timeout = remaining
        result = subprocess.run(
            [*command, subcommand],
            input=json.dumps(request, ensure_ascii=False),
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        if result.returncode != 0:
            return None, "exit_nonzero"
        response = json.loads(result.stdout)
        if not isinstance(response, dict):
            return None, "invalid_response"
        return response, None
    except subprocess.TimeoutExpired:
        return None, "timeout"
    except json.JSONDecodeError:
        return None, "invalid_json"
    except (OSError, ValueError, RecursionError):
        return None, "command_error"
    except Exception:  # never let a hook break notification delivery
        return None, "command_error"


def _is_number(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and (isinstance(value, int) or (isinstance(value, float) and math.isfinite(value)))
    )


def context_from_summary(summary: Any) -> tuple[str | None, dict[str, Any] | None]:
    """Return (context_at, sent_summary) from an outfit-brief ``summary``; invalid parts are None."""
    if not isinstance(summary, dict):
        return None, None
    context_at: str | None = None
    weather_at = summary.get("weather_at")
    if isinstance(weather_at, str):
        try:
            parsed = datetime.fromisoformat(
                weather_at[:-1] + "+00:00" if weather_at.endswith("Z") else weather_at
            )
        except ValueError:
            parsed = None
        if parsed is not None and parsed.tzinfo is not None:
            context_at = weather_at
    sent: dict[str, Any] = {}
    outer = summary.get("outer")
    if isinstance(outer, str) and outer.strip():
        sent["outer"] = outer
    for out_key, legacy in (("feels_min_c", "feels_min"), ("feels_max_c", "feels_max")):
        value = summary.get(out_key)
        if value is None:
            value = summary.get(legacy)
        if _is_number(value):
            sent[out_key] = value
    return context_at, sent or None


def pca_allow(
    entity_id: str,
    topic: str = PCA_DEFAULT_TOPIC,
    priority: str = "normal",
    *,
    deadline: float | None = None,
    context_at: str | None = None,
) -> tuple[bool | None, str | None, str | None]:
    """Return (allow, rec_id, failure_reason). allow is None when the call failed."""
    request: dict[str, Any] = {
        "kind": "outfit_alert", "entity_id": entity_id, "topic": topic, "priority": priority,
    }
    if context_at:
        request["context_at"] = context_at
    response, reason = _call("allow", request, deadline)
    if reason is None:
        allow = response.get("allow") if response is not None else None
        if not isinstance(allow, bool):
            reason = "invalid_response"
        else:
            rec_id = response.get("rec_id")
            return allow, rec_id if isinstance(rec_id, str) and rec_id else None, None
    LOGGER.warning("PCA allow failed (%s) for %s", reason, short_id(entity_id))
    return None, None, reason


def pca_sent(
    rec_id: str,
    message_id: str,
    channel: str,
    topic: str = PCA_DEFAULT_TOPIC,
    *,
    deadline: float | None = None,
    summary: dict[str, Any] | None = None,
) -> str | None:
    """Record a delivered message. Return a failure reason, or None on success."""
    request: dict[str, Any] = {
        "rec_id": rec_id, "message_id": message_id, "channel": channel, "topic": topic,
    }
    if summary:
        request["summary"] = summary
    _, reason = _call("sent", request, deadline)
    if reason:
        LOGGER.warning("PCA sent failed (%s) for %s", reason, short_id(rec_id))
    return reason
