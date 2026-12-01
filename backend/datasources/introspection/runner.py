"""
Schema Intelligence sync pipeline.

For a given DataSource we:
  1. Open a connector and list every table.
  2. Inspect each table's columns, PKs, FKs, indexes.
  3. Run column-level statistics (null %, min/max, distribution).
  4. Sample a few rows for the LLM to reason over.
  5. Optionally ask an LLM to summarise the table and propose gotchas.
  6. Write everything back into SchemaTable / SchemaColumn rows.

The result is the rich metadata the agent uses to write correct queries.
"""
from __future__ import annotations
import json
import logging
from typing import Dict, List, Any

from django.db import transaction, IntegrityError
from django.utils import timezone

from datasources.models import DataSource, SchemaTable, SchemaColumn
from datasources.connectors import get_connector

logger = logging.getLogger(__name__)


def _upsert_schema_table(datasource: DataSource,
                         schema_name: str,
                         table_name: str,
                         max_attempts: int = 3) -> SchemaTable:
    """Get-or-create a SchemaTable row in a way that survives races with
    other workers (Celery beat + an admin-triggered sync, for example).

    Each attempt runs in its own transaction so an IntegrityError on one
    attempt doesn't poison the caller's outer transaction. The common
    case is one attempt; a race takes two.
    """
    for attempt in range(max_attempts):
        try:
            with transaction.atomic():
                obj, _ = SchemaTable.objects.update_or_create(
                    datasource=datasource,
                    schema_name=schema_name,
                    table_name=table_name,
                    defaults={"last_synced": timezone.now()},
                )
                return obj
        except IntegrityError:
            # Another worker inserted this exact row between our SELECT
            # and INSERT. Re-run the whole update_or_create — this time
            # the SELECT will find it and we'll fall into the UPDATE path.
            if attempt == max_attempts - 1:
                # Last-resort fetch: if the row exists now, use it.
                obj = SchemaTable.objects.filter(
                    datasource=datasource,
                    schema_name=schema_name,
                    table_name=table_name,
                ).first()
                if obj is not None:
                    SchemaTable.objects.filter(pk=obj.pk).update(
                        last_synced=timezone.now()
                    )
                    obj.refresh_from_db()
                    return obj
                raise
            logger.debug(
                "Race on SchemaTable upsert for %s.%s — retrying",
                schema_name, table_name,
            )
            continue


# ======================================================================
# Public entrypoint
# ======================================================================
def sync_datasource_schema(datasource: DataSource,
                           with_statistics: bool = True,
                           with_llm_gotchas: bool = False) -> Dict[str, Any]:
    """Walk a data source, upsert SchemaTable/SchemaColumn rows for every table.

    Returns a summary dict with counts for logging/UI.
    """
    connector = get_connector(datasource)
    summary = {"tables_seen": 0, "tables_updated": 0, "columns_updated": 0, "errors": []}

    try:
        tables = connector.list_tables()
        summary["tables_seen"] = len(tables)
        seen_keys = set()

        for table_info in tables:
            schema_name = table_info.get("schema", "") or ""
            table_name = table_info["name"]
            seen_keys.add((schema_name, table_name))

            try:
                inspection = connector.inspect_table(schema_name, table_name)
                sample = _safe_sample(connector, schema_name, table_name)

                # Upsert the SchemaTable row in its OWN transaction so a
                # race doesn't poison the column-replacement work below.
                table_obj = _upsert_schema_table(
                    datasource, schema_name, table_name,
                )

                # Compute column statistics first, OUTSIDE the DB
                # transaction, because stats calls hit the target DB
                # and can be slow — we don't want to hold a lock on
                # the catalog row for the whole stats pass.
                enriched_cols: List[Dict[str, Any]] = []
                for col in inspection["columns"]:
                    stats: Dict[str, Any] = {}
                    if with_statistics and hasattr(connector, "column_statistics"):
                        try:
                            stats = connector.column_statistics(
                                schema_name, table_name,
                                col["name"], col["type"],
                            )
                        except Exception as exc:
                            logger.debug("stats failed for %s.%s: %s",
                                         table_name, col["name"], exc)
                    enriched_cols.append({**col, "statistics": stats})

                with transaction.atomic():
                    # Lock this SchemaTable row for the duration of the
                    # column replacement. If another worker is already
                    # syncing the same table, this blocks until they
                    # finish and then runs on the up-to-date columns.
                    table_obj = (
                        SchemaTable.objects
                        .select_for_update()
                        .get(pk=table_obj.pk)
                    )

                    # Single-statement upsert: INSERT ... ON CONFLICT
                    # (table_id, name) DO UPDATE. No race window at all
                    # because Postgres handles the conflict atomically.
                    # Also wipes columns that no longer exist on the
                    # source table so the catalog stays in sync.
                    current_names = {c["name"] for c in enriched_cols}
                    SchemaColumn.objects.filter(
                        table=table_obj
                    ).exclude(name__in=current_names).delete()

                    col_objs = [
                        SchemaColumn(
                            table=table_obj,
                            name=c["name"],
                            data_type=c["type"],
                            is_nullable=c.get("nullable", True),
                            is_primary_key=c.get("is_primary_key", False),
                            is_foreign_key=c.get("is_foreign_key", False),
                            foreign_key_ref=c.get("foreign_key_ref", ""),
                            statistics=c["statistics"],
                        )
                        for c in enriched_cols
                    ]
                    if col_objs:
                        SchemaColumn.objects.bulk_create(
                            col_objs,
                            update_conflicts=True,
                            unique_fields=["table", "name"],
                            update_fields=[
                                "data_type", "is_nullable",
                                "is_primary_key", "is_foreign_key",
                                "foreign_key_ref", "statistics",
                            ],
                        )
                    summary["columns_updated"] += len(col_objs)
                    # Grab the last stats block for the row_count seed below.
                    stats = enriched_cols[-1]["statistics"] if enriched_cols else {}

                    # Seed row_count from the first column's statistics if we have it
                    first_stats = stats or {}
                    if first_stats.get("row_count") is not None:
                        table_obj.row_count = first_stats["row_count"]

                    # Build the intelligence payload
                    table_obj.intelligence = _build_intelligence_payload(
                        inspection=inspection,
                        sample=sample,
                    )
                    # Semantic embedding for retrieval (pgvector)
                    try:
                        table_obj.embedding = _embed_table(table_obj, inspection)
                    except Exception as e:
                        logger.warning("Embedding table %s failed: %s", table_name, e)
                    # Auto-description if none was set manually
                    if not table_obj.description and with_llm_gotchas:
                        try:
                            table_obj.description = _auto_describe(
                                table_obj, inspection, sample)
                        except Exception as e:
                            logger.debug("Auto-describe %s failed: %s", table_name, e)
                    table_obj.save(update_fields=[
                        "intelligence", "row_count", "last_synced",
                        "embedding", "description",
                    ])
                summary["tables_updated"] += 1

            except Exception as exc:
                logger.exception("Failed to introspect %s.%s", schema_name, table_name)
                summary["errors"].append(
                    {"table": f"{schema_name}.{table_name}", "error": str(exc)[:300]}
                )

        # Prune tables that no longer exist in the source.
        # Build the "keep" set as an OR of (schema, name) pairs — a plain
        # `schema_name__in=[...], table_name__in=[...]` would keep any row
        # whose schema is in list A AND name is in list B, which keeps
        # cross-product matches that are not real table pairs.
        from django.db.models import Q
        keep_q = Q()
        for schema, name in seen_keys:
            keep_q |= Q(schema_name=schema, table_name=name)
        if seen_keys:
            stale = SchemaTable.objects.filter(
                datasource=datasource
            ).exclude(keep_q)
        else:
            # No tables came back from the connector — be conservative,
            # don't wipe the catalog.
            stale = SchemaTable.objects.none()
        summary["pruned"] = stale.count()
        stale.delete()

        datasource.last_schema_sync = timezone.now()
        datasource.save(update_fields=["last_schema_sync"])
    finally:
        connector.close()

    # Optional second pass: use an LLM to write descriptions and gotchas
    if with_llm_gotchas:
        try:
            for table_obj in SchemaTable.objects.filter(datasource=datasource):
                generate_gotchas_with_llm(table_obj)
        except Exception as exc:
            logger.warning("LLM-powered gotcha generation skipped: %s", exc)

    return summary


# ======================================================================
# Intelligence payload builder
# ======================================================================
def _build_intelligence_payload(inspection: Dict[str, Any],
                                sample: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Shape the raw inspection result into the intelligence JSON stored on SchemaTable."""
    # Infer common joins from foreign keys
    common_joins = []
    for col in inspection["columns"]:
        if col.get("is_foreign_key") and col.get("foreign_key_ref"):
            ref = col["foreign_key_ref"]
            common_joins.append({
                "description": f"Join via {col['name']} to {ref}",
                "sql": f"JOIN {ref.rsplit('.', 1)[0]} ON {col['name']} = {ref}",
            })

    # Pre-populate obvious gotchas from the schema alone (LLM pass adds more)
    gotchas: List[str] = []
    for col in inspection["columns"]:
        if col.get("nullable"):
            if any(k in col["type"].lower() for k in ("int", "decimal", "numeric", "float")):
                gotchas.append(
                    f"Column '{col['name']}' is nullable — use COALESCE({col['name']}, 0) in aggregations"
                )

    return {
        "sample_rows": sample,
        "indexes": inspection.get("indexes", []),
        "common_joins": common_joins,
        "gotchas": gotchas,
        "sample_queries": [],
        "business_context": {},
    }


def _safe_sample(connector, schema: str, table: str, limit: int = 3) -> List[Dict[str, Any]]:
    try:
        return connector.sample_rows(schema, table, limit=limit)
    except Exception as exc:
        logger.debug("Sample failed for %s.%s: %s", schema, table, exc)
        return []


# ======================================================================
# LLM-assisted gotcha generation
# ======================================================================
def generate_gotchas_with_llm(table: SchemaTable) -> None:
    """Ask the LLM to describe a table and list gotchas based on its structure + sample.

    This is an enhancement pass — it adds polish on top of the mechanical
    sync but is not required for the agent to function.
    """
    from agents.llm_factory import get_llm_for_role
    from llm_models.models import LLMRole

    try:
        _, llm = get_llm_for_role(LLMRole.REASONING)
    except RuntimeError:
        logger.info("No reasoning model available — skipping LLM gotcha pass for %s", table)
        return

    columns = list(table.columns.values(
        "name", "data_type", "is_nullable", "is_primary_key",
        "is_foreign_key", "foreign_key_ref", "statistics",
    ))
    sample = (table.intelligence or {}).get("sample_rows", [])

    prompt = f"""You are a senior data engineer looking at a database table.
Based on its schema, statistics, and a sample of rows, produce JSON with:
  1. "description": one short sentence describing what this table holds
  2. "gotchas": up to 6 short bullet points about non-obvious things a query writer must know
                (nulls that mean something specific, timezone issues, soft-deletes,
                enum values with special meaning, etc.)
  3. "sample_queries": up to 3 common question + SQL pairs that correctly answer typical questions

Table: {table.schema_name}.{table.table_name} ({table.row_count or 0:,} rows)

Columns:
{json.dumps(columns, indent=2, default=str)}

Sample rows:
{json.dumps(sample, indent=2, default=str)}

Reply with ONLY valid JSON, no surrounding prose.
"""

    try:
        response = llm.invoke(prompt)
        raw = response.content if hasattr(response, "content") else str(response)
        parsed = _extract_json(raw)
    except Exception as exc:
        logger.warning("LLM gotcha generation failed for %s: %s", table, exc)
        return

    intelligence = table.intelligence or {}
    if parsed.get("description") and not table.description:
        table.description = parsed["description"]
    if parsed.get("gotchas"):
        # Combine LLM-generated gotchas with the mechanical ones, dedupe
        existing = set(intelligence.get("gotchas", []))
        for g in parsed["gotchas"]:
            if g not in existing:
                existing.add(g)
        intelligence["gotchas"] = sorted(existing)
    if parsed.get("sample_queries"):
        intelligence["sample_queries"] = parsed["sample_queries"]

    table.intelligence = intelligence
    table.save(update_fields=["description", "intelligence"])


def _extract_json(text: str) -> Dict[str, Any]:
    """Pull a JSON object out of an LLM response that may have leading prose."""
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1:
        return {}
    try:
        return json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return {}


def _embed_table(table_obj, inspection) -> list:
    """Semantic embedding of the table so pgvector can match user questions
    to the right table without keyword matching."""
    from agents.llm_factory import get_embedding_model
    cols = ", ".join(c["name"] for c in inspection.get("columns") or [])
    text = (
        f"Table {table_obj.table_name}. "
        f"Description: {table_obj.description or '(none)'}. "
        f"Columns: {cols}."
    )
    emb = get_embedding_model()
    return emb.embed_query(text)


def _auto_describe(table_obj, inspection, sample) -> str:
    """Ask the LLM to summarise a new table in one sentence, from column
    names + a sample row. Only runs when the admin hasn't set a description."""
    from agents.llm_factory import get_llm_for_role
    from llm_models.models import LLMRole
    try:
        _, llm = get_llm_for_role(LLMRole.REASONING)
    except Exception:
        return ""
    cols = [c["name"] for c in inspection.get("columns") or []]
    sample_row = sample[0] if sample else {}
    prompt = (
        f"In ONE sentence (max 25 words), say what table `{table_obj.table_name}` "
        f"stores. Base the answer on the columns and sample row — don't guess.\n"
        f"Columns: {cols}\n"
        f"Sample row: {sample_row}\n"
        f"Reply with ONLY the sentence, no quotes, no prefix."
    )
    # Keep the output tiny
    for attr in ("num_predict", "max_tokens", "max_output_tokens"):
        if hasattr(llm, attr):
            try: setattr(llm, attr, 60)
            except Exception: pass
    resp = llm.invoke(prompt)
    text = resp.content if hasattr(resp, "content") else str(resp)
    return text.strip().strip('"').strip()[:300]
