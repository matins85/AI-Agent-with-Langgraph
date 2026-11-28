"""Celery tasks for data source maintenance."""
import logging
from celery import shared_task
from django.utils import timezone

from .models import DataSource
from .connectors import get_connector
from .introspection import sync_datasource_schema

logger = logging.getLogger(__name__)


@shared_task
def sync_all_schemas():
    """Re-introspect schema for every active data source."""
    for ds in DataSource.objects.filter(is_active=True):
        sync_schema.delay(str(ds.id))


@shared_task
def sync_schema(datasource_id, with_llm_gotchas: bool = False):
    """Introspect a single data source and update SchemaTable rows."""
    try:
        ds = DataSource.objects.get(pk=datasource_id)
    except DataSource.DoesNotExist:
        return {"error": "Data source not found"}

    logger.info("Syncing schema for %s (%s)", ds.name, ds.type)
    summary = sync_datasource_schema(ds, with_statistics=True, with_llm_gotchas=with_llm_gotchas)
    logger.info("Schema sync for %s complete: %s", ds.name, summary)
    return summary


@shared_task
def profile_all_datasources():
    """Refresh statistical profiles nightly (deeper than the quick sync pass)."""
    for ds in DataSource.objects.filter(is_active=True):
        # The regular sync job already runs column-level stats; this is where
        # an expensive full-table ANALYZE or percentile pass would live.
        sync_schema.delay(str(ds.id), False)


def test_connection(datasource_id):
    """Synchronous connection test — called from the API."""
    try:
        ds = DataSource.objects.get(pk=datasource_id)
    except DataSource.DoesNotExist:
        return {"success": False, "error": "Data source not found"}

    connector = get_connector(ds)
    try:
        result = connector.test()
    finally:
        connector.close()

    ds.last_connection_test = timezone.now()
    ds.last_connection_status = "ok" if result.get("success") else "failed"
    ds.save(update_fields=["last_connection_test", "last_connection_status"])
    return result
