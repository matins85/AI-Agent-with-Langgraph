"""Celery tasks for conversation maintenance."""
import logging
from datetime import timedelta
from celery import shared_task
from django.utils import timezone
from .models import Conversation

logger = logging.getLogger(__name__)


@shared_task
def archive_old_conversations():
    """Archive conversations older than 90 days with no recent activity."""
    cutoff = timezone.now() - timedelta(days=90)
    count = Conversation.objects.filter(
        updated_at__lt=cutoff, is_archived=False, is_pinned=False
    ).update(is_archived=True)
    logger.info("Archived %d old conversations", count)
