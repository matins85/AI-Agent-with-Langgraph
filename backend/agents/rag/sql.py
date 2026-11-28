"""
Text-to-SQL RAG (the vectorless strategy).

The agent gets a natural-language question. We:
  1. Pick the relevant tables via Schema Intelligence.
  2. Serialise their rich metadata (columns, gotchas, sample_queries,
     business_context) into a compact prompt.
  3. Ask the SQL-specialist LLM to write the query.
  4. Return it plus the datasource to run it against.

The actual execution is wrapped in `execute_sql()` with a hard LIMIT
and a read-only transaction when the mode is retrieval.
"""
from __future__ import annotations
import json
import logging
from typing import Dict, Any, List, Optional

from django.conf import settings

from datasources.models import DataSource, SchemaTable
from datasources.connectors import get_connector
from agents.rag.vector import find_relevant_tables

logger = logging.getLogger(__name__)

# Keywords in a generated query that force it through the mutation path
MUTATION_KEYWORDS = ("INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "CREATE", "TRUNCATE")


def generate_sql(
    question: str,
    datasource_ids: Optional[List[str]] = None,
    mode: str = "read",
) -> Dict[str, Any]:
    """Produce a SQL query for the question, grounded in Schema Intelligence."""
    tables = find_relevant_tables(question, datasource_ids=datasource_ids, limit=5)
    if not tables:
        return {
            "success": False,
            "error": "No relevant tables found. Try syncing the schema or adding descriptions.",
        }

    # All picked tables should be from the same datasource for a single query.
    # When they're not, prefer the one with the most hits.
    primary_ds_id = tables[0]["datasource_id"]
    tables = [t for t in tables if t["datasource_id"] == primary_ds_id]

    try:
        datasource = DataSource.objects.get(pk=primary_ds_id)
    except DataSource.DoesNotExist:
        return {"success": False, "error": "Data source gone"}

    schema_context = _render_schema_context(tables)
    prompt = _build_sql_prompt(question, datasource, schema_context, mode)

    from agents.llm_factory import get_llm_for_role
    from llm_models.models import LLMRole
    try:
        _, llm = get_llm_for_role(LLMRole.SQL)
    except RuntimeError:
        # Fall back to the reasoning model if no dedicated SQL model exists
        _, llm = get_llm_for_role(LLMRole.REASONING)

    try:
        response = llm.invoke(prompt)
        raw = response.content if hasattr(response, "content") else str(response)
    except Exception as exc:
        logger.exception("SQL generation failed")
        return {"success": False, "error": f"LLM call failed: {exc}"}

    sql = _extract_sql(raw)
    if not sql:
        return {"success": False, "error": "LLM produced no SQL", "raw": raw[:1000]}

    # Classify the operation
    operation = _classify_operation(sql)

    return {
        "success": True,
        "sql": sql,
        "datasource_id": str(datasource.id),
        "datasource_name": datasource.name,
        "operation": operation,
        "tables_used": [f"{t['schema']}.{t['table']}" if t["schema"] else t["table"] for t in tables],
    }


def execute_sql(
    datasource_id: str,
    sql: str,
    parameters: Optional[Dict[str, Any]] = None,
    limit: int = 500,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Run a SQL statement against the given data source.

    For mutation statements with dry_run=True, we wrap in a transaction
    and roll back so nothing is actually persisted — useful for the
    approval preview.
    """
    try:
        ds = DataSource.objects.get(pk=datasource_id)
    except DataSource.DoesNotExist:
        return {"success": False, "error": "Data source not found"}

    op = _classify_operation(sql)
    connector = get_connector(ds)

    try:
        if dry_run and op != "select":
            # Simulate the write by wrapping in a transaction we roll back.
            from sqlalchemy import text
            with connector.engine.connect() as conn:
                trans = conn.begin()
                try:
                    preview = conn.execute(text(sql), parameters or {})
                    affected = preview.rowcount
                    return {"success": True, "dry_run": True,
                            "estimated_rowcount": affected, "operation": op}
                finally:
                    trans.rollback()

        result = connector.execute(sql, parameters, limit=limit)
        result.update(success=True, operation=op)
        return result
    except Exception as exc:
        logger.exception("SQL execution failed")
        return {"success": False, "error": str(exc)[:500], "operation": op}
    finally:
        connector.close()


# ======================================================================
# Prompt construction
# ======================================================================
def _render_schema_context(tables: List[Dict[str, Any]]) -> str:
    """Turn Schema Intelligence into a compact prompt chunk."""
    parts = []
    for t in tables:
        table_name = f"{t['schema']}.{t['table']}" if t["schema"] else t["table"]
        intel = t.get("intelligence") or {}
        columns = _fetch_columns(t["table_id"])

        lines = [f"TABLE {table_name} ({t.get('row_count') or 0:,} rows)"]
        if t.get("description"):
            lines.append(f"  Description: {t['description']}")
        lines.append("  Columns:")
        for c in columns:
            flags = []
            if c["is_primary_key"]: flags.append("PK")
            if c["is_foreign_key"]: flags.append(f"FK→{c['foreign_key_ref']}")
            if not c["is_nullable"]: flags.append("NOT NULL")
            flag_str = f" [{', '.join(flags)}]" if flags else ""
            lines.append(f"    - {c['name']} {c['data_type']}{flag_str}")
            if c.get("description"):
                lines.append(f"        # {c['description']}")

        if intel.get("gotchas"):
            lines.append("  GOTCHAS (apply these):")
            for g in intel["gotchas"]:
                lines.append(f"    ⚠ {g}")

        if intel.get("sample_queries"):
            lines.append("  Sample questions + proven SQL:")
            for q in intel["sample_queries"][:3]:
                lines.append(f"    Q: {q.get('question', '')}")
                lines.append(f"    A: {q.get('sql', '')}")

        if intel.get("common_joins"):
            lines.append("  Common joins:")
            for j in intel["common_joins"][:3]:
                lines.append(f"    - {j.get('description', '')}: {j.get('sql', '')}")

        parts.append("\n".join(lines))
    return "\n\n".join(parts)


def _fetch_columns(table_id: int) -> List[Dict[str, Any]]:
    from datasources.models import SchemaColumn
    return list(
        SchemaColumn.objects
        .filter(table_id=table_id)
        .values("name", "data_type", "is_nullable", "is_primary_key",
                "is_foreign_key", "foreign_key_ref", "description")
    )


def _build_sql_prompt(question: str, datasource: DataSource,
                      schema_context: str, mode: str) -> str:
    dialect = {
        "postgres": "PostgreSQL",
        "mysql": "MySQL",
        "mssql": "Microsoft SQL Server",
        "sqlite": "SQLite",
    }.get(datasource.type, datasource.type)

    mode_guidance = ""
    if mode == "read":
        mode_guidance = ("You MUST write a read-only query (SELECT only). "
                         "Never use INSERT, UPDATE, DELETE, or DDL.")
    elif mode == "write":
        mode_guidance = ("You may write an INSERT, UPDATE, or DELETE as needed. "
                         "ALWAYS include a WHERE clause on UPDATE/DELETE.")

    return f"""You are an expert {dialect} developer.

Schema:
{schema_context}

User question: {question}

Rules:
- Produce ONE query answering the question.
- {mode_guidance}
- Respect every GOTCHA listed above — they are non-negotiable.
- Prefer the sample queries as templates when the question matches their shape.
- Keep the query concise; no comments or explanation.
- Reply with ONLY the SQL inside ```sql``` code fences, nothing else.
"""


# ======================================================================
# Response parsing
# ======================================================================
def _extract_sql(text: str) -> str:
    """Pull SQL out of a markdown code fence, falling back to the whole string."""
    import re
    m = re.search(r"```(?:sql)?\s*(.+?)```", text, flags=re.DOTALL | re.IGNORECASE)
    if m:
        return m.group(1).strip().rstrip(";")
    return text.strip().rstrip(";")


def _classify_operation(sql: str) -> str:
    stripped = sql.lstrip().upper()
    for kw in MUTATION_KEYWORDS:
        if stripped.startswith(kw):
            return kw.lower()
    if stripped.startswith("SELECT") or stripped.startswith("WITH"):
        return "select"
    return "other"
