"""Celery tasks for LLM health monitoring.

The health check asks ONE question: "is this model reachable and loaded
on the provider?" — it does NOT run real inference. Previously we called
`llm.invoke("ping")` which forced Ollama to cold-load the model (5-30s
for a 7B, longer for first embedding call after a chat model eviction),
which would trip the Celery SoftTimeLimit and show false "error" status
even though the model itself was fine.

New approach:
    Ollama       → GET /api/tags, check our model_id is in the list
    OpenAI/etc.  → short HEAD/list-models call

This runs in ~50ms on any provider and reports the right thing.
"""
import logging
import time
import httpx
from celery import shared_task
from django.conf import settings
from django.utils import timezone
from .models import LLMModel, LLMRole, LLMProvider

logger = logging.getLogger(__name__)


@shared_task
def check_llm_health():
    for model in LLMModel.objects.filter(is_active=True):
        check_single_model_health.delay(model.id)


@shared_task(soft_time_limit=30, time_limit=45)
def check_single_model_health(model_id):
    try:
        model = LLMModel.objects.get(pk=model_id)
    except LLMModel.DoesNotExist:
        return

    start = time.monotonic()
    status, latency = _reachable(model)
    LLMModel.objects.filter(pk=model.pk).update(
        last_health_status=status,
        last_latency_ms=latency,
        last_health_check=timezone.now(),
    )


def _reachable(model) -> tuple[str, int | None]:
    """Fast reachability check — does NOT run inference."""
    try:
        if model.provider == LLMProvider.OLLAMA:
            return _ollama_tags_check(model)
        if model.provider == LLMProvider.OPENAI:
            return _openai_check(model)
        if model.provider in (LLMProvider.ANTHROPIC, LLMProvider.GOOGLE):
            # No cheap "is model available" endpoint on these — if the
            # row has an API key assume healthy (the real request will
            # fail loudly if the key is bad).
            return ("healthy", None) if (model.api_key or _env_key(model)) else ("error: no API key", None)
        return ("unknown", None)
    except Exception as exc:
        logger.warning("Health check for %s failed: %s", model.name, exc)
        return (f"error: {exc.__class__.__name__}", None)


def _ollama_tags_check(model) -> tuple[str, int]:
    """Hit /api/tags on Ollama and look for the model in the list."""
    base = (model.base_url or settings.OLLAMA_BASE_URL or "").rstrip("/")
    if not base:
        return ("error: no base_url", None)
    start = time.monotonic()
    with httpx.Client(timeout=10) as client:
        resp = client.get(f"{base}/api/tags")
    latency = int((time.monotonic() - start) * 1000)
    if resp.status_code != 200:
        return (f"error: HTTP {resp.status_code}", latency)

    names = {m.get("name") for m in resp.json().get("models", [])}
    wanted = model.model_id
    # Ollama's `name` includes the :tag; match on bare name or exact.
    if (wanted in names
        or f"{wanted}:latest" in names
        or any(n.split(":", 1)[0] == wanted.split(":", 1)[0] for n in names)):
        return ("healthy", latency)
    return (f"error: not pulled ({wanted})", latency)


def _openai_check(model) -> tuple[str, int]:
    key = model.api_key or _env_key(model)
    if not key:
        return ("error: no API key", None)
    base = (model.base_url or "https://api.openai.com/v1").rstrip("/")
    start = time.monotonic()
    with httpx.Client(timeout=10) as client:
        resp = client.get(f"{base}/models", headers={"Authorization": f"Bearer {key}"})
    latency = int((time.monotonic() - start) * 1000)
    if resp.status_code in (200, 401):
        # 200 = good; 401 = reachable but bad key
        if resp.status_code == 401:
            return ("error: bad API key", latency)
        return ("healthy", latency)
    return (f"error: HTTP {resp.status_code}", latency)


def _env_key(model):
    if model.provider == LLMProvider.OPENAI:
        return getattr(settings, "OPENAI_API_KEY", None)
    if model.provider == LLMProvider.ANTHROPIC:
        return getattr(settings, "ANTHROPIC_API_KEY", None)
    if model.provider == LLMProvider.GOOGLE:
        return getattr(settings, "GOOGLE_API_KEY", None)
    return None
