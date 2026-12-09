"""Calling a model without letting provider rate limits change the answer.

HTTP 429 means "your per-minute budget is used up right now". The right
response is to wait briefly and send the SAME request again — not to fall
back to a default, shrink the prompt or switch strategy, which silently
changes the answer. (HTTP 413 = this single request is too big; that one
is handled by shrinking, elsewhere.)
"""
from __future__ import annotations

import logging
import time

from django.conf import settings

from agents.trace import note

logger = logging.getLogger(__name__)


def status_code(exc) -> int | None:
    return getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)


def is_rate_limited(exc) -> bool:
    return status_code(exc) == 429


def is_too_large(exc) -> bool:
    return status_code(exc) == 413 or "request too large" in str(exc).lower()


def retry_wait_seconds(exc) -> float:
    """Provider's suggested wait (Retry-After), capped by a setting."""
    cap = float(getattr(settings, "AGENT_RATE_LIMIT_MAX_WAIT_S", 15))
    wait = 2.0
    try:
        headers = getattr(getattr(exc, "response", None), "headers", {}) or {}
        ra = headers.get("retry-after") or headers.get("Retry-After")
        if ra:
            wait = float(ra)
    except Exception:
        pass
    return max(0.5, min(wait, cap))


def invoke(llm, prompt, what: str = "model"):
    """llm.invoke with up to AGENT_RATE_LIMIT_RETRIES waits on 429."""
    tries = int(getattr(settings, "AGENT_RATE_LIMIT_RETRIES", 2))
    for attempt in range(tries + 1):
        try:
            return llm.invoke(prompt)
        except Exception as exc:
            if is_rate_limited(exc) and attempt < tries:
                wait = retry_wait_seconds(exc)
                note(f"{what}: provider rate limit, waited {wait:.1f}s and retried")
                time.sleep(wait)
                continue
            raise
