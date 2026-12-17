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

from django.db import transaction
from django.utils import timezone

from datasources.models import DataSource, SchemaTable, SchemaColumn
from datasources.connectors import get_connector

logger = logging.getLogger(__name__)


from common.jsonsafe import to_json_safe

def _upsert_schema_table(datasource: DataSource,
                         schema_name: str,
                         table_name: str) -> SchemaTable:
    """Get-or-create a SchemaTable row with a SINGLE INSERT ... ON CONFLICT
    DO UPDATE statement, so a race between sync workers produces NO
    duplicate-key error (not in the app, not in the Postgres log)."""
    now = timezone.now()
    SchemaTable.objects.bulk_create(
        [SchemaTable(
            datasource=datasource,
            schema_name=schema_name,
            table_name=table_name,
            last_synced=now,
        )],
        update_conflicts=True,
        unique_fields=["datasource", "schema_name", "table_name"],
        update_fields=["last_synced"],
    )
    return SchemaTable.objects.get(
        datasource=datasource,
        schema_name=schema_name,
        table_name=table_name,
    )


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
                                kind=col.get("kind"),
                                compare_as_text=col.get("compare_as_text"),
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
                            statistics=to_json_safe(c["statistics"]),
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
                    elif inspection.get("row_count") is not None:
                        table_obj.row_count = inspection["row_count"]

                    # Build the intelligence payload
                    # Merge, don't replace: keep what enrichment and upload
                    # import stored earlier (document link, AI notes, etc.).
                    previous = table_obj.intelligence or {}
                    fresh = _build_intelligence_payload(
                        inspection=inspection,
                        sample=sample,
                    )
                    for k, v in previous.items():
                        if k == "gotchas":
                            fresh["gotchas"] = sorted(set(fresh.get("gotchas") or []) | set(v or []))
                        elif k not in fresh or fresh[k] in (None, [], {}, ""):
                            fresh[k] = v
                    table_obj.intelligence = to_json_safe(fresh)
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

    # Second pass: semantic enrichment. Give each table (and its columns)
    # real MEANING via the LLM, incrementally — already-enriched tables are
    # skipped, so re-syncing a big DB doesn't re-run the LLM every time.
    # This is what turns raw metadata into actual Schema Intelligence.
    if with_llm_gotchas:
        enriched = 0
        for table_obj in SchemaTable.objects.filter(datasource=datasource):
            try:
                if enrich_table_semantics(table_obj):
                    enriched += 1
            except Exception as exc:
                logger.warning("Enrichment skipped for %s: %s", table_obj, exc)
        summary["enriched"] = enriched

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
            numeric = (col["kind"] == "number" if col.get("kind") is not None
                       else any(k in col["type"].lower() for k in ("int", "decimal", "numeric", "float")))
            if numeric:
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


def _safe_sample(connector, schema: str, table: str, limit: int = 5) -> List[Dict[str, Any]]:
    try:
        return connector.sample_rows(schema, table, limit=limit)
    except Exception as exc:
        logger.debug("Sample failed for %s.%s: %s", schema, table, exc)
        return []


# ======================================================================
# LLM-assisted gotcha generation
# ======================================================================
def _has_placeholder_text(table: SchemaTable) -> bool:
    """Was this table's description written by our own ingest (not a person)
    and not yet replaced by enrichment? Decided from markers we store, never
    by matching text: new uploads carry description_source="placeholder";
    uploads made before that marker existed are recognised by living in the
    uploads schema with no description_source at all."""
    intel = table.intelligence or {}
    src = intel.get("description_source")
    if src == "placeholder":
        return True
    if src is None:
        try:
            from documents.tabular_ingest import UPLOADS_SCHEMA
        except Exception:
            return False
        return table.schema_name == UPLOADS_SCHEMA
    return False


def _needs_descriptions(table: SchemaTable) -> bool:
    """Has this table been semantically enriched yet? We enrich once and
    skip on later syncs, so re-syncing a big DB doesn't re-run the LLM on
    every table every time. A table counts as enriched when it has a
    description AND its columns carry descriptions."""
    if not (table.description or "").strip():
        return True
    if _has_placeholder_text(table):
        return True
    # If any column lacks a description, enrich (covers newly added columns).
    return table.columns.filter(description="").exists()


def _compact_columns(columns: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Shrink raw column stats to what a model needs to infer meaning."""
    out = []
    for c in columns:
        st = c.get("statistics") or {}
        item = {"name": c["name"], "type": str(c.get("data_type") or "")}
        samples = (st.get("sample_values") or st.get("top_values")
                   or list((st.get("distribution") or {}).keys()) or [])
        if samples:
            vals = []
            for v in samples[:6]:
                if isinstance(v, dict):
                    v = v.get("value", v)
                vals.append(str(v)[:40])
            item["examples"] = vals
        if st.get("distribution"):
            item["share_%"] = dict(list(st["distribution"].items())[:6])
        for k in ("null_percentage", "distinct_count", "min", "max"):
            if st.get(k) is not None:
                item[k] = st[k] if not isinstance(st[k], str) else st[k][:40]
        if st.get("original_header") and st["original_header"] != c["name"]:
            item["original_header"] = st["original_header"]
        if c.get("is_primary_key"):
            item["primary_key"] = True
        if c.get("foreign_key_ref"):
            item["references"] = str(c["foreign_key_ref"])
        out.append(item)
    return out


def _clean_llm_json(raw: str) -> Dict[str, Any]:
    """Parse JSON out of a model reply that may contain thinking tags,
    code fences or prose around it."""
    import re as _re
    text = _re.sub(r"<think>.*?</think>", "", raw or "", flags=_re.S)
    text = text.replace("```json", "").replace("```", "")
    parsed = _extract_json(text)
    if parsed:
        return parsed
    # Trailing commas are the commonest small-model mistake.
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end != -1:
        try:
            return json.loads(_re.sub(r",\s*([}\]])", r"\1", text[start:end + 1]))
        except json.JSONDecodeError:
            pass
    return {}


def _invoke_with_timeout(llm, prompt: str, timeout_s: int) -> str:
    from concurrent.futures import ThreadPoolExecutor, TimeoutError as _TO
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        fut = pool.submit(llm.invoke, prompt)
        resp = fut.result(timeout=timeout_s)
        return resp.content if hasattr(resp, "content") else str(resp)
    except _TO:
        raise TimeoutError(f"model did not answer within {timeout_s}s")
    finally:
        pool.shutdown(wait=False)


def _json_mode(llm):
    """Ask the provider for strict JSON output where it supports it."""
    try:
        if hasattr(llm, "format"):          # Ollama
            return llm.model_copy(update={"format": "json"})
        if hasattr(llm, "model_kwargs"):    # OpenAI-compatible (Groq etc.)
            return llm.bind(response_format={"type": "json_object"})
    except Exception:
        pass
    return llm


def _mark_enrichment(table: SchemaTable, status: str, detail: str = "") -> None:
    from django.utils import timezone
    intel = table.intelligence or {}
    intel["enrichment"] = {"status": status, "detail": detail[:300],
                           "at": timezone.now().isoformat()}
    table.intelligence = to_json_safe(intel)
    SchemaTable.objects.filter(pk=table.pk).update(intelligence=table.intelligence)


def _enrich_descriptions(table: SchemaTable, force: bool = False) -> bool:
    """Give a table meaning: a plain-English description, a meaning for each
    column and notes a query-writer must know, then re-embed it so questions
    match on meaning rather than column names. Returns True if it enriched.

    Descriptions an admin typed are never overwritten; ones the model wrote
    earlier are refreshed. Every outcome is recorded in
    intelligence["enrichment"] so failures are visible instead of silent."""
    from django.conf import settings
    if not force and not _needs_descriptions(table):
        return False

    from agents.llm_factory import get_llm_for_role
    role = _enrichment_role()
    try:
        model, llm = get_llm_for_role(role)
    except RuntimeError:
        logger.warning(
            "Schema enrichment skipped for %s.%s: no active model is assigned "
            "to the '%s' role. Assign one in LLM Models.",
            table.schema_name, table.table_name, role)
        _mark_enrichment(table, "skipped", f"no model for role {role}")
        return False

    intelligence = table.intelligence or {}
    columns = list(table.columns.values(
        "name", "data_type", "is_primary_key", "foreign_key_ref", "statistics"))
    col_names = [c["name"] for c in columns]
    sample = (intelligence.get("sample_rows") or [])[:3]
    sample = [{k: (str(v)[:60] if v is not None else None) for k, v in r.items()}
              for r in sample if isinstance(r, dict)]
    timeout_s = int(getattr(settings, "AGENT_ENRICHMENT_TIMEOUT_S", 180))
    batch = int(getattr(settings, "AGENT_ENRICHMENT_COL_BATCH", 40))
    compact = _compact_columns(columns)

    description, meanings, gotchas, errors = "", {}, set(), []
    jllm = _json_mode(llm)
    for i in range(0, max(len(compact), 1), batch):
        part = compact[i:i + batch]
        prompt = (
            "You document database tables so an assistant can answer questions "
            "about them. Use the column names, example values and sample rows to "
            "work out what the data MEANS. Do not invent facts the data doesn't show.\n\n"
            f"Table: {table.table_name} ({table.row_count or 0} rows)\n"
            f"Columns: {json.dumps(part, default=str)}\n"
            f"Sample rows: {json.dumps(sample, default=str)}\n\n"
            "Reply with ONE JSON object and nothing else:\n"
            '{"description": "one sentence: what each row represents",\n'
            ' "column_meanings": {"<column>": "short plain-English meaning", ...},\n'
            ' "gotchas": ["short note about codes, units, nulls or traps", ...]}\n'
            "Give a meaning for EVERY column listed. At most 5 gotchas."
        )
        try:
            raw = _invoke_with_timeout(jllm, prompt, timeout_s)
        except Exception as exc:
            errors.append(str(exc))
            logger.warning("Enrichment call failed for %s.%s: %s",
                           table.schema_name, table.table_name, exc)
            continue
        parsed = _clean_llm_json(raw)
        if not parsed:
            errors.append("reply was not JSON")
            logger.warning("Enrichment reply for %s.%s was not JSON; got: %r",
                           table.schema_name, table.table_name, (raw or "")[:300])
            continue
        if not description and parsed.get("description"):
            description = str(parsed["description"]).strip()
        m = parsed.get("column_meanings") or {}
        if isinstance(m, dict):
            lower = {k.lower(): k for k in col_names}
            for k, v in m.items():
                real = k if k in col_names else lower.get(str(k).lower())
                if real and v:
                    meanings[real] = str(v).strip()
        for g in parsed.get("gotchas") or []:
            if g:
                gotchas.add(str(g).strip())

    if not description and not meanings:
        # Heavy pass failed: at least get a one-line description (ROUTING).
        try:
            description = _auto_describe(
                table, {"columns": [{"name": n} for n in col_names]}, sample)
        except Exception as exc:
            errors.append(f"auto-describe: {exc}")
        if not description:
            _mark_enrichment(table, "failed", "; ".join(errors) or "empty reply")
            return False

    # Replace text we wrote ourselves; keep anything a person typed.
    placeholder_table = _has_placeholder_text(table)
    llm_owned = intelligence.get("description_source") == "llm" or placeholder_table
    if description and (llm_owned or not (table.description or "").strip()):
        table.description = description[:500]
        intelligence["description_source"] = "llm"
    if gotchas:
        intelligence["gotchas"] = sorted(set(intelligence.get("gotchas") or []) | gotchas)
    llm_cols = set(intelligence.get("llm_described_columns") or [])
    for col in table.columns.all():
        meaning = meanings.get(col.name)
        if meaning and (col.name in llm_cols or placeholder_table
                        or not (col.description or "").strip()):
            col.description = meaning[:300]
            col.save(update_fields=["description"])
            llm_cols.add(col.name)
    intelligence["llm_described_columns"] = sorted(llm_cols)
    from django.utils import timezone
    intelligence["enrichment"] = {
        "status": "ok" if not errors else "partial",
        "detail": "; ".join(errors)[:300],
        "model": getattr(model, "name", "") or getattr(model, "model_id", ""),
        "at": timezone.now().isoformat(),
    }
    table.intelligence = to_json_safe(intelligence)
    # The AI call can take a while; the table may have been removed
    # meanwhile (re-sync, or the data source deleted). Skip quietly.
    if not SchemaTable.objects.filter(pk=table.pk).exists():
        logger.info("Table %s.%s was removed during enrichment; skipped",
                    table.schema_name, table.table_name)
        return False
    table.save(update_fields=["description", "intelligence"])
    # Meanings changed: rebuild the table's and its columns' fingerprints
    # from names + meanings + real values.
    try:
        from datasources.column_index import refresh_table
        refresh_table(table)
    except Exception:
        logger.warning("Fingerprint refresh failed for %s.%s",
                       table.schema_name, table.table_name, exc_info=True)
    logger.info("Enriched %s.%s: %d/%d columns described",
                table.schema_name, table.table_name, len(meanings), len(col_names))
    return True


def table_needs_enrichment(table: SchemaTable) -> bool:
    return _needs_descriptions(table)


def enrich_table_semantics(table: SchemaTable, force: bool = False) -> bool:
    """Describe the table and its columns (see _enrich_descriptions)."""
    return _enrich_descriptions(table, force=force)


# Back-compat alias — older callers used this name.
def generate_gotchas_with_llm(table: SchemaTable) -> None:
    enrich_table_semantics(table, force=True)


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


def _embed_table_text(table_name: str, description: str,
                      col_names: List[str]) -> list:
    """Embed a table from its name + description + columns. Kept separate
    so the enrichment pass can re-embed AFTER it writes a real description
    (the first mechanical embedding has no description to work with)."""
    from agents.llm_factory import get_embedding_model
    cols = ", ".join(col_names)
    text = (
        f"Table {table_name}. "
        f"Description: {description or '(none)'}. "
        f"Columns: {cols}."
    )
    return get_embedding_model().embed_query(text)


def _embed_table(table_obj, inspection) -> list:
    """Semantic embedding of the table so pgvector can match user questions
    to the right table. Built from names, meanings AND real example values
    (same text as after enrichment, so a re-sync never downgrades it)."""
    from agents.llm_factory import get_embedding_model
    from datasources.column_index import table_profile
    return get_embedding_model().embed_query(table_profile(table_obj))


def _enrichment_role() -> str:
    """The LLM role used for background schema enrichment. Configurable via
    AGENT_ENRICHMENT_ROLE (default 'routing') so the smart/expensive model
    can be reserved for live user queries."""
    from django.conf import settings
    from llm_models.models import LLMRole
    role = getattr(settings, "AGENT_ENRICHMENT_ROLE", "vision")
    valid = {r.value for r in LLMRole}
    return role if role in valid else LLMRole.VISION


def _auto_describe(table_obj, inspection, sample) -> str:
    """Ask the LLM to summarise a new table in one sentence, from column
    names + a sample row. Only runs when the admin hasn't set a description."""
    from agents.llm_factory import get_llm_for_role
    try:
        _, llm = get_llm_for_role("routing")  # auto-describe stays on ROUTING
    except Exception:
        return ""
    cols = [c["name"] for c in inspection.get("columns") or []]
    sample_row = sample[0] if sample else {}
    prompt = (
        f"In ONE plain-English sentence (max 25 words), say what each row of table {table_obj.table_name} represents. "
        f"stores. Base the answer on the columns and sample row — don't guess.\n"
        f"Columns: {cols}\n"
        f"Sample row: {sample_row}\n"
        f"Reply with ONLY the sentence, no quotes, no prefix."
    )
    # Keep the output tiny
    # Work on a copy: the routing model object is shared with live queries.
    text = _invoke_with_timeout(llm, prompt, 60)
    import re as _re
    text = _re.sub(r"<think>.*?</think>", "", text or "", flags=_re.S)
    return text.strip().strip('"').strip().replace("`", "")[:300]
