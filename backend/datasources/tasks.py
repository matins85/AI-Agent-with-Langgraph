"""Celery tasks for data source maintenance."""
import logging
from celery import shared_task
from django.db import transaction, connection
from django.utils import timezone

from .models import DataSource, SchemaTable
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
    """Introspect a single data source and update SchemaTable rows.

    The mechanical pass (metadata + stats + sample rows) runs here and
    returns fast so the tables are queryable immediately. Semantic
    enrichment (LLM-written descriptions, column meanings, gotchas,
    example queries) is chained as a SEPARATE follow-up task so it never
    blocks the sync — it fills in the "understanding" in the background,
    incrementally.
    """
    try:
        ds = DataSource.objects.get(pk=datasource_id)
    except DataSource.DoesNotExist:
        return {"error": "Data source not found"}

    logger.info("Syncing schema for %s (%s)", ds.name, ds.type)
    # with_llm_gotchas stays False here on purpose — enrichment runs in
    # its own task below so the mechanical sync returns quickly.
    summary = sync_datasource_schema(ds, with_statistics=True,
                                     with_llm_gotchas=False)
    logger.info("Schema sync for %s complete: %s", ds.name, summary)

    # Kick off semantic enrichment in the background (incremental —
    # already-understood tables are skipped).
    enrich_schema_semantics.delay(str(ds.id))
    return summary


@shared_task
def enrich_schema_semantics(datasource_id, force=False):
    """Second pass: give each table real MEANING with the LLM — a
    description of what it holds, a plain-English meaning for every
    column, gotchas, and example queries — then re-embed for better
    semantic matching. Incremental: only touches tables not yet enriched,
    so it's cheap to re-run.

    This is what makes Schema Intelligence actually intelligent instead of
    a dump of column names.
    """
    from .introspection.runner import enrich_table_semantics, table_needs_enrichment
    try:
        ds = DataSource.objects.get(pk=datasource_id)
    except DataSource.DoesNotExist:
        return {"error": "Data source not found"}

    import time as _time
    from django.conf import settings as _settings
    pause = float(getattr(_settings, "AGENT_ENRICHMENT_PAUSE_S", 1.0))
    enriched, skipped, failed = 0, 0, 0
    for table in SchemaTable.objects.filter(datasource=ds).order_by("table_name"):
        if not force and not table_needs_enrichment(table):
            skipped += 1
            continue
        try:
            # No transaction around this: the LLM call can take minutes and
            # an open transaction that long holds locks and goes stale.
            # enrich_table_semantics does its own short writes.
            if enrich_table_semantics(table, force=force):
                enriched += 1
            else:
                failed += 1
        except Exception as exc:
            if not SchemaTable.objects.filter(pk=table.pk).exists():
                logger.info("Table %s.%s was removed during enrichment; skipped",
                            table.schema_name, table.table_name)
                continue
            failed += 1
            logger.warning("Enrichment failed for %s.%s (id=%s)",
                           table.schema_name, table.table_name, table.pk,
                           exc_info=True)
            try:
                connection.close()
            except Exception:
                pass
        # Breathing room so live questions aren't starved on a shared model.
        _time.sleep(pause)
    # Fingerprints for anything still missing them (tables and columns).
    try:
        from .column_index import index_columns, embed_table, tables_missing_fingerprints
        for t in tables_missing_fingerprints(SchemaTable.objects.filter(datasource=ds)):
            if t.embedding is None:
                embed_table(t)
            index_columns([t])
    except Exception:
        logger.warning("Fingerprinting failed for %s", ds.name, exc_info=True)

    # How the tables connect (verified against the data).
    try:
        from .relationships import discover_relationships
        rel = discover_relationships(ds)
    except Exception:
        logger.warning("Relationship discovery failed for %s", ds.name, exc_info=True)
        rel = {}
    result = {"enriched": enriched, "skipped": skipped, "failed": failed, "links": rel.get("found")}
    logger.info("Semantic enrichment for %s complete: %s", ds.name, result)
    return result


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



@shared_task
def embed_missing_tables(datasource_id):
    """Create the meaning embedding for tables that don't have one, so the
    agent can match questions to them."""
    from .column_index import embed_table, index_columns, tables_missing_fingerprints
    done, failed = 0, 0
    for t in tables_missing_fingerprints(SchemaTable.objects.filter(datasource_id=datasource_id)):
        try:
            if t.embedding is None:
                embed_table(t)
            index_columns([t])
            done += 1
        except Exception:
            failed += 1
            logger.warning("Embedding table %s.%s failed", t.schema_name, t.table_name, exc_info=True)
    logger.info("embed_missing_tables %s: %d embedded, %d failed", datasource_id, done, failed)
    return {"embedded": done, "failed": failed}


# ----------------------------------------------------------------------
# Database dump restores (see datasources/dumps/)
# ----------------------------------------------------------------------
# A big dump can take hours: this task gets a week instead of the global
# 30-minute limit. It runs on its own "restore" queue and worker.
_A_WEEK = 7 * 24 * 3600


@shared_task(time_limit=_A_WEEK, soft_time_limit=_A_WEEK - 60)
def restore_database_dump(import_id):
    from .dumps.runner import run_import
    run_import(import_id)


@shared_task
def drop_restored_database(engine, name):
    """Remove the database a dump was restored into (when its data source
    is deleted)."""
    from .dumps import targets
    if engine in targets.DROP:
        targets.DROP[engine](name)


@shared_task
def cleanup_stale_dump_uploads():
    """Uploads that stopped part-way and were never resumed are removed
    after DUMP_STALE_UPLOAD_DAYS days, so they don't fill the disk."""
    import os
    from datetime import timedelta
    from django.conf import settings
    from .models import DatabaseImport, ImportStatus
    cutoff = timezone.now() - timedelta(days=settings.DUMP_STALE_UPLOAD_DAYS)
    for imp in DatabaseImport.objects.filter(status=ImportStatus.UPLOADING, updated_at__lt=cutoff):
        if imp.file_path and os.path.exists(imp.file_path):
            os.remove(imp.file_path)
        imp.status = ImportStatus.CANCELLED
        imp.stage = "The upload was not finished and has been removed."
        imp.save(update_fields=["status", "stage", "updated_at"])
