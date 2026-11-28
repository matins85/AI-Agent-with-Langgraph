"""Celery tasks for the agent layer."""
import logging
from datetime import timedelta
from celery import shared_task
from django.utils import timezone
from .models import SemanticCacheEntry

logger = logging.getLogger(__name__)


@shared_task
def cleanup_semantic_cache():
    """Drop cache entries that haven't been used in 30 days."""
    cutoff = timezone.now() - timedelta(days=30)
    deleted, _ = SemanticCacheEntry.objects.filter(
        last_used_at__lt=cutoff
    ).delete()
    logger.info("Evicted %d semantic cache entries", deleted)
