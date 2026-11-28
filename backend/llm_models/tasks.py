"""Celery tasks for LLM health monitoring."""
import time
import logging
from celery import shared_task
from django.utils import timezone
from .models import LLMModel

logger = logging.getLogger(__name__)


@shared_task
def check_llm_health():
    """Ping every active model to confirm it answers."""
    for model in LLMModel.objects.filter(is_active=True):
        check_single_model_health.delay(model.id)


@shared_task
def check_single_model_health(model_id):
    """Run a tiny test prompt against one model and record latency."""
    try:
        model = LLMModel.objects.get(pk=model_id)
    except LLMModel.DoesNotExist:
        return

    start = time.monotonic()
    try:
        # Keep this import lazy so the worker doesn't load every provider on boot
        from agents.llm_factory import get_llm_instance
        llm = get_llm_instance(model)
        _ = llm.invoke("ok")
        latency_ms = int((time.monotonic() - start) * 1000)
        model.last_health_status = "healthy"
        model.last_latency_ms = latency_ms
    except Exception as exc:
        logger.warning("Health check failed for %s: %s", model, exc)
        model.last_health_status = f"error: {exc.__class__.__name__}"
        model.last_latency_ms = None

    model.last_health_check = timezone.now()
    model.save(update_fields=["last_health_status", "last_latency_ms", "last_health_check"])
