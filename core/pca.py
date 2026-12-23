"""Optional personal-assistant (PCA) hooks: ``allow`` before send, ``sent`` after.

Disabled unless ``PCA_CMD`` is set. Failures never raise; only safe reason labels
are returned and subprocess output is never logged.
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import subprocess
import time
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


def pca_allow(
    entity_id: str,
    topic: str = PCA_DEFAULT_TOPIC,
    priority: str = "normal",
    *,
    deadline: float | None = None,
) -> tuple[bool | None, str | None, str | None]:
    """Return (allow, rec_id, failure_reason). allow is None when the call failed."""
    response, reason = _call(
        "allow",
        {"kind": "outfit_alert", "entity_id": entity_id, "topic": topic, "priority": priority},
        deadline,
    )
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
) -> str | None:
    """Record a delivered message. Return a failure reason, or None on success."""
    _, reason = _call(
        "sent",
        {"rec_id": rec_id, "message_id": message_id, "channel": channel, "topic": topic},
        deadline,
    )
    if reason:
        LOGGER.warning("PCA sent failed (%s) for %s", reason, short_id(rec_id))
    return reason
