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

# Strings the LLM reaches for when it doesn't actually have a value.
# Detecting these up front prevents running SQL with a guaranteed-empty
# result against the user's real database — and the ugly DB error that
# usually follows (e.g. invalid input syntax for type uuid: "YOUR_ID").
# Match case-insensitively; most false positives are harmless since a
# real value wouldn't contain these tokens.
import re as _re
_PLACEHOLDER_PATTERNS = [
    _re.compile(p, _re.IGNORECASE) for p in (
        r"'[^']*(?:specific|your|some|example|placeholder|insert|fill|replace)[-_ ](?:id|uuid|value|here|name)[^']*'",
        r"'<[^>']+>'",            # '<id>', '<customer_name>'
        r"'\{[^}']+\}'",          # '{id}', '{customer_name}'
        r"'xxx+'",                # 'xxx', 'xxxxxx'
        r"'TODO'",
        r"'NULL_PLACEHOLDER'",
        r"'(?:foo|bar|baz)(?:\d+)?'",
    )
]
_PLACEHOLDER_PATTERNS_STRICT = _PLACEHOLDER_PATTERNS + [
    _re.compile(r"'example@example\.com'", _re.IGNORECASE),
]


def _contains_placeholder(sql: str) -> Optional[str]:
    """Return the offending placeholder literal, or None if the SQL is clean."""
    for pat in _PLACEHOLDER_PATTERNS_STRICT:
        m = pat.search(sql)
        if m:
            return m.group(0)
    return None


# Any identifier after FROM / JOIN / INTO / UPDATE / TABLE is a table
# reference. Keywords are matched case-insensitively and we accept
# "schema"."table" or schema.table or plain table, with optional
# double-quotes. Subqueries ("FROM (") are skipped by the next-char check.
_TABLE_REF_RE = _re.compile(
    r"""\b(?:FROM|JOIN|INTO|UPDATE|TABLE)\s+
        (?!(?:ONLY|LATERAL)\b)           # drop keyword-modifiers
        (?!\()                           # skip subqueries: FROM (SELECT ...)
        ("?[A-Za-z_][\w$]*"?             # schema OR bare table
         (?:\."?[A-Za-z_][\w$]*"?)?)     # optional .table part
    """,
    _re.IGNORECASE | _re.VERBOSE,
)

# Words that can follow FROM / JOIN but aren't real table identifiers
# (SQL keywords, CTE aliases we just created, or VALUES clauses).
_NON_TABLE_TOKENS = frozenset({
    "select", "lateral", "values", "unnest", "generate_series",
    "pg_catalog", "information_schema",
})


def _extract_table_refs(sql: str) -> List[str]:
    """Return the distinct table references in a SQL statement.

    Picks up FROM, JOIN, INTO, UPDATE, TABLE targets. Pure regex (no
    sqlglot dep); good enough to catch stale `uploads.<slug>` references
    before they hit the DB. Subqueries and CTEs are skipped.
    """
    cte_names = set()
    # Strip the CTE names (WITH foo AS (...), bar AS (...)) so we don't
    # treat the CTE alias as a "missing" table on the next FROM.
    for m in _re.finditer(
        r"\bWITH\s+(.*?)\s+AS\s*\(", sql, flags=_re.IGNORECASE | _re.DOTALL
    ):
        for n in _re.findall(r"[A-Za-z_][\w$]*", m.group(1)):
            cte_names.add(n.lower())

    refs: List[str] = []
    seen = set()
    for m in _TABLE_REF_RE.finditer(sql):
        ref = m.group(1).replace('"', "").strip()
        low = ref.lower()
        bare = low.split(".")[-1]
        if low in _NON_TABLE_TOKENS or bare in _NON_TABLE_TOKENS:
            continue
        if bare in cte_names:
            continue
        if low in seen:
            continue
        seen.add(low)
        refs.append(ref)
    return refs


def _missing_tables(datasource, sql: str) -> List[str]:
    """Return the table refs in `sql` that don't exist in this datasource.

    We check against SchemaTable (the agent's source of truth for what
    exists) rather than hitting the DB catalog, so this is fast and
    survives transient DB blips. Tables created outside our ETL that
    happen to exist in Postgres are not counted as missing — in that
    case the executor will just run the query and surface any real DB
    error itself.
    """
    refs = _extract_table_refs(sql)
    if not refs:
        return []
    try:
        from datasources.models import SchemaTable
        known = set()
        for t in SchemaTable.objects.filter(
            datasource=datasource
        ).values("schema_name", "name"):
            schema = (t["schema_name"] or "").strip()
            name = (t["name"] or "").strip()
            if not name:
                continue
            if schema:
                known.add(f"{schema}.{name}".lower())
            known.add(name.lower())
    except Exception as exc:
        logger.debug("missing-table check skipped: %s", exc)
        return []

    if not known:
        # No SchemaTable rows for this ds yet (schema hasn't been synced).
        # Don't block execution on that — the DB can decide.
        return []
    return [r for r in refs if r.lower() not in known]


def _evict_stale_learned_queries(datasource_id, missing: List[str]) -> int:
    """Delete any LearnedQuery whose stored SQL still references a now-
    missing table. Returns how many rows were evicted.

    This stops a stale few-shot example from poisoning future SQL
    generations: the LLM would otherwise keep seeing the dead table
    in the prompt and keep writing queries against it.
    """
    if not missing:
        return 0
    try:
        from agents.models import LearnedQuery
        evicted = 0
        for lq in LearnedQuery.objects.filter(datasource_id=datasource_id):
            sql_low = (lq.query_text or "").lower()
            if any(ref.lower() in sql_low for ref in missing):
                lq.delete()
                evicted += 1
        if evicted:
            logger.info(
                "Evicted %d stale learned queries referencing missing tables: %s",
                evicted, missing,
            )
        return evicted
    except Exception as exc:
        logger.debug("stale learned-query eviction failed: %s", exc)
        return 0


def generate_sql(
    question: str,
    datasource_ids: Optional[List[str]] = None,
    mode: str = "read",
    hint_tables: Optional[List[str]] = None,
    exhaustive: bool = False,
    tables: Optional[List[Dict[str, Any]]] = None,
    feedback: str = "",
) -> Dict[str, Any]:
    """Produce a SQL query for the question, grounded in Schema Intelligence.

    `tables`: already-matched tables (skips a second search).
    `feedback`: what went wrong with the previous attempt, for a retry."""
    if not tables:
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

    from agents.llm_factory import get_llm_for_role
    from llm_models.models import LLMRole
    try:
        model, llm = get_llm_for_role(LLMRole.SQL)
    except RuntimeError:
        # Fall back to the reasoning model if no dedicated SQL model exists
        model, llm = get_llm_for_role(LLMRole.REASONING)

    examples = _find_similar_learned_queries(question, datasource.id)
    try:
        from datasources.value_hints import aliases_block
        confirmed = aliases_block([t["table_id"] for t in tables])
    except Exception:
        logger.debug("confirmed meanings skipped", exc_info=True)
        confirmed = ""

    def _assemble(tbls, compact, n_examples):
        p = _build_sql_prompt(question, datasource, _render_schema_context(tbls, compact=compact),
                              mode, exhaustive, examples[:n_examples])
        p += "\n" + (confirmed + "\n" if confirmed else "") + _VALUE_RULES
        if feedback:
            p += (
                "\nYour previous attempt did not work:\n"
                f"{feedback}\n"
                "Write a corrected query. Check every column name against the "
                "schema and every literal value against the listed values/samples "
                "(match spelling and case, or compare case-insensitively).\n"
            )
        return p

    def _fit(budget):
        """Largest prompt within budget: full detail first, then fewer
        tables (least relevant dropped first), then compact descriptions."""
        for compact, n_ex in ((False, 3), (True, 1)):
            for n in range(len(tables), 0, -1):
                p = _assemble(tables[:n], compact, n_ex)
                if _tokens(p) <= budget:
                    return p, tables[:n]
        p = _assemble(tables[:1], True, 0)
        return _truncate_tokens(p, budget), tables[:1]

    budget = _sql_prompt_budget(model)
    prompt, used_tables = _fit(budget)
    if len(used_tables) < len(tables) or _tokens(prompt) > 0.9 * budget:
        print(f"[sql] prompt fitted to ~{_tokens(prompt)} tokens "
              f"(budget {budget}, tables {len(used_tables)}/{len(tables)})", flush=True)
    tables = used_tables

    try:
        response = llm.invoke(prompt)
        raw = response.content if hasattr(response, "content") else str(response)
    except Exception as exc:
        if _is_too_large(exc):
            prompt, tables = _fit(max(budget // 2, 1000))
            print(f"[sql] provider said prompt too large; retrying with ~{_tokens(prompt)} tokens",
                  flush=True)
            try:
                response = llm.invoke(prompt)
                raw = response.content if hasattr(response, "content") else str(response)
            except Exception as exc2:
                logger.exception("SQL generation failed after shrinking prompt")
                return {"success": False, "error": _friendly_llm_error(exc2),
                        "rate_limited": _is_too_large(exc2)}
        else:
            logger.exception("SQL generation failed")
            return {"success": False, "error": _friendly_llm_error(exc)}

    sql = _extract_sql(raw)
    if not sql:
        return {"success": False, "error": "LLM produced no SQL", "raw": raw[:1000]}

    table_ids = [t["table_id"] for t in tables]
    if sql.lstrip().upper().startswith("CLARIFY"):
        clar = _parse_clarify(sql, table_ids)
        if clar:
            clar.update(success=False, needs_clarification=True,
                        datasource_id=str(datasource.id), table_ids=table_ids)
            return clar
        return {"success": False, "error": "The model asked for clarification but "
                "gave no usable details.", "raw": raw[:500]}

    # The LLM signalled that this question doesn't actually need SQL
    # (e.g. "how do I delete a document?" is a UI how-to, not a query).
    # Return a non-success result so the response generator ignores this
    # context path entirely and relies on document RAG / general reasoning.
    if "NO_QUERY_NEEDED" in sql.upper():
        return {
            "success": False,
            "no_query_needed": True,
            "reason": "LLM determined no database query is needed for this question.",
        }

    # Guard against the hallucinated-placeholder pattern. The LLM will
    # sometimes write `WHERE id = 'specific-uuid-here'` when the user
    # didn't give it a real id. Running that against a real DB raises
    # cryptic type errors (e.g. invalid input syntax for type uuid).
    offender = _contains_placeholder(sql)
    if offender:
        return {
            "success": False,
            "error": (
                f"The model produced a placeholder value ({offender}) instead "
                f"of a real one. The question probably doesn't contain enough "
                f"detail to identify a specific row. Try asking more generally "
                f"(e.g. 'list recent X') or include the exact id."
            ),
            "sql": sql,
        }

    # Classify the operation
    operation = _classify_operation(sql)

    return {
        "success": True,
        "sql": sql,
        "datasource_id": str(datasource.id),
        "datasource_name": datasource.name,
        "operation": operation,
        "tables_used": [f"{t['schema']}.{t['table']}" if t["schema"] else t["table"] for t in tables],
        "table_ids": table_ids,
        "exhaustive": exhaustive,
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

    # Belt-and-suspenders: even if generate_sql missed a placeholder, or
    # someone calls execute_sql with a hand-crafted query, refuse to run
    # anything that contains an obvious hallucinated literal.
    offender = _contains_placeholder(sql)
    if offender:
        return {
            "success": False,
            "error": f"Refused to execute SQL containing a placeholder literal: {offender}",
            "sql": sql,
        }

    # Stop stale references (deleted upload tables, renamed objects, old
    # learned-query few-shots) BEFORE they hit the DB and produce a
    # cryptic "relation does not exist" error. When we catch one, we
    # also evict the stale learned_query rows that caused it so the
    # same dead table doesn't keep coming back as a few-shot example.
    missing = _missing_tables(ds, sql)
    if missing:
        _evict_stale_learned_queries(datasource_id, missing)
        return {
            "success": False,
            "error": (
                f"SQL references table(s) that no longer exist in this "
                f"data source: {', '.join(missing)}. The data may have "
                f"been re-uploaded with a new name. Ask again so a fresh "
                f"query is generated from the current schema."
            ),
            "sql": sql,
            "operation": _classify_operation(sql),
            "stale_tables": missing,
        }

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
        msg = str(exc)
        # Specific recovery: the LLM asked for a column that doesn't
        # exist on this table. Rather than fail the whole question,
        # surface the missing column so the retrieve node can
        # regenerate SQL without it.
        missing_col = _extract_missing_column(msg)
        if missing_col:
            logger.info("SQL referenced missing column %r — signalling for retry",
                        missing_col)
            return {
                "success": False,
                "error": (
                    f"The query referenced a column '{missing_col}' that "
                    f"does not exist on this table. This can happen when "
                    f"a table was created before some of our helper "
                    f"columns were added."
                ),
                "sql": sql,
                "operation": op,
                "missing_column": missing_col,
            }
        logger.exception("SQL execution failed")
        return {"success": False, "error": msg[:500], "operation": op}
    finally:
        connector.close()


# Postgres phrases "column \"<name>\" does not exist" in its error. We
# pull the name out so the retrieve node can regenerate SQL without it.
_MISSING_COL_RE = _re.compile(
    r'column\s+"?([A-Za-z_][\w$]*)"?\s+does not exist', _re.IGNORECASE,
)


def _extract_missing_column(error_text: str) -> Optional[str]:
    if not error_text:
        return None
    m = _MISSING_COL_RE.search(error_text)
    return m.group(1) if m else None


# ======================================================================
# Prompt construction
# ======================================================================
# ----------------------------------------------------------------------
# Prompt size control (hosted models can have small per-minute limits)
# ----------------------------------------------------------------------
def _tokens(text: str) -> int:
    try:
        import tiktoken
        return len(tiktoken.get_encoding("cl100k_base").encode(text or ""))
    except Exception:
        return int(len(text or "") / 3.5) + 1


def _truncate_tokens(text: str, budget: int) -> str:
    while _tokens(text) > budget and len(text) > 500:
        text = text[: int(len(text) * 0.9)]
    return text


def _sql_prompt_budget(model) -> int:
    """Max prompt tokens for query writing: the configured cap, and never
    more than the model's own window minus room for its reply."""
    cap = int(getattr(settings, "AGENT_SQL_PROMPT_MAX_TOKENS", 5000))
    window = getattr(model, "context_window", None) or 0
    if window:
        cap = min(cap, max(window - 1024, 1000))
    return cap


def _is_too_large(exc: Exception) -> bool:
    code = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    return code in (413, 429) or "413" in str(exc)[:40]


def _friendly_llm_error(exc: Exception) -> str:
    code = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    if code in (413, 429):
        return ("The AI provider's usage limit was reached for now. Please try again "
                "in a minute.")
    return f"LLM call failed: {str(exc)[:200]}"


def _render_schema_context(tables: List[Dict[str, Any]], compact: bool = False) -> str:
    """Turn Schema Intelligence into a prompt chunk. `compact` keeps what
    matters most (columns, meanings, example values, a few pitfalls) and
    drops the rest, for models with tight token limits."""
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
                d = c["description"]
                lines.append(f"        # {d[:90] if compact else d}")
            # Surface column statistics so the LLM writes smarter WHERE
            # clauses: null rate, distinct count, sample values, min/max.
            stats = c.get("statistics") or {}
            hints = []
            if compact:
                vals = list((stats.get("distribution") or {}).keys())[:10] \
                    or list(stats.get("sample_values") or [])[:4]
                if vals:
                    lines.append("        # values: " + ", ".join(repr(v) for v in vals))
                continue
            if stats.get("distinct_count") is not None:
                hints.append(f"distinct={stats['distinct_count']}")
            if stats.get("null_percentage") is not None:
                hints.append(f"null={stats['null_percentage']:.0f}%")
            if stats.get("min") is not None and stats.get("max") is not None:
                hints.append(f"range=[{stats['min']}..{stats['max']}]")
            dist = stats.get("distribution") or {}
            if dist:
                # Few possible values: list them all so filters use real values.
                dv = ", ".join(repr(k) for k in list(dist.keys())[:20])
                hints.append(f"values=[{dv}]")
            elif stats.get("sample_values"):
                sv = ", ".join(repr(v) for v in list(stats["sample_values"])[:8])
                hints.append(f"samples=[{sv}]")
            if hints:
                lines.append(f"        # stats: {'; '.join(hints)}")

        if intel.get("gotchas"):
            lines.append("  GOTCHAS (apply these):")
            for g in (intel["gotchas"][:3] if compact else intel["gotchas"]):
                lines.append(f"    ⚠ {g}")
        if compact:
            parts.append("\n".join(lines))
            continue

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
        .values("id", "name", "data_type", "is_nullable", "is_primary_key",
                "is_foreign_key", "foreign_key_ref", "description",
                "statistics")
    )


def _find_similar_learned_queries(question: str, datasource_id,
                                  top_k: int = 3) -> List[Dict[str, Any]]:
    """Return the top-k most semantically similar past successful
    (question, sql) pairs, used as few-shot examples for the LLM.

    Uses the existing agents.LearnedQuery model (the single source of
    truth for learned queries across the app)."""
    try:
        from agents.models import LearnedQuery
        from agents.llm_factory import get_embedding_model
        from pgvector.django import CosineDistance

        if not LearnedQuery.objects.filter(
                datasource_id=datasource_id, embedding__isnull=False).exists():
            return []
        qvec = get_embedding_model().embed_query(question)
        hits = (
            LearnedQuery.objects
            .filter(datasource_id=datasource_id, embedding__isnull=False)
            .annotate(distance=CosineDistance("embedding", qvec))
            .order_by("distance")[:top_k]
        )
        results = []
        for lq in hits:
            sim = 1.0 - float(lq.distance)
            if sim < 0.6:
                continue
            results.append({"question": lq.question, "sql": lq.query_text,
                            "similarity": round(sim, 2)})
        return results
    except Exception as exc:
        logger.debug("learned-query lookup failed: %s", exc)
        return []


def save_learned_query(question: str, sql: str, datasource_id,
                       table_ids: List[int],
                       source: str = "validator_pass") -> None:
    """Save a successful (question, sql) pair with its embedding so the
    next semantically similar question gets it as a few-shot example.
    Uses agents.LearnedQuery (query_text / times_reused schema)."""
    try:
        from agents.models import LearnedQuery
        from agents.llm_factory import get_embedding_model

        existing = LearnedQuery.objects.filter(
            datasource_id=datasource_id, question=question).first()
        if existing:
            existing.times_reused = (existing.times_reused or 0) + 1
            existing.save(update_fields=["times_reused"])
            return
        emb = get_embedding_model().embed_query(question)
        LearnedQuery.objects.create(
            datasource_id=datasource_id,
            question=question,
            query_text=sql,
            query_language="sql",
            embedding=emb,
            times_reused=0,
        )
    except Exception as exc:
        logger.warning("save_learned_query failed: %s", exc)


def _build_sql_prompt(question: str, datasource: DataSource,
                      schema_context: str, mode: str,
                      exhaustive: bool = False,
                      examples: Optional[List[Dict[str, Any]]] = None) -> str:
    dialect = {
        "postgres": "PostgreSQL",
        "mysql": "MySQL",
        "mssql": "Microsoft SQL Server",
        "sqlite": "SQLite",
    }.get(datasource.type, datasource.type)

    # Teach the SQL LLM to judge for itself whether a LIMIT belongs on
    # the query. We no longer mark "exhaustive" from a keyword list — the
    # LLM reading the user's question is in a better position to decide
    # than any keyword heuristic we'd write.
    exhaustive_rule = (
        "- Return ALL matching rows by default. Only add LIMIT when the "
        "user clearly asked for a sample ('top 10', 'first few', "
        "'show me 5 examples'). For questions that ask for a list, a "
        "count, an aggregate, or anything exhaustive by nature, do NOT "
        "add LIMIT — the executor will cap at a safe ceiling. Always "
        "add ORDER BY a stable column (primary key or name) when there "
        "is no explicit ordering in the question."
    )
    mode_guidance = ""
    if mode == "read":
        mode_guidance = ("You MUST write a read-only query (SELECT only). "
                         "Never use INSERT, UPDATE, DELETE, or DDL.")
    elif mode == "write":
        mode_guidance = ("You may write an INSERT, UPDATE, or DELETE as needed. "
                         "ALWAYS include a WHERE clause on UPDATE/DELETE.")

    examples_block = ""
    if examples:
        lines = ["\nSimilar past questions (use their SQL shape as a guide):"]
        for ex in examples:
            lines.append(f"  Q: {ex['question']}")
            lines.append(f"  A: {ex['sql']}")
        examples_block = "\n".join(lines) + "\n"

    return f"""You are an expert {dialect} developer.

Schema:
{schema_context}
{examples_block}
User question: {question}

Rules:
- Produce ONE query answering the question.
- {mode_guidance}
- Respect every GOTCHA listed above — they are non-negotiable.
- Prefer the sample queries as templates when the question matches their shape.
- Keep the query concise; no comments or explanation.
{exhaustive_rule}

Values:
- Use ONLY literal values the user actually provided in their question,
  or values that come from the schema itself.
- NEVER invent a placeholder literal like 'specific-uuid-here', 'YOUR_VALUE',
  '<id>', 'example@example.com', 'xxx', 123456 or any other made-up value.
  Those always break at execution time because the row doesn't exist.
- If the question asks about a specific thing but gives no identifier,
  write a general query that LISTS candidates (e.g., ORDER BY created_at
  DESC LIMIT 20) so the user can see what's there and then re-ask with
  a real id. Do NOT guess an id.
- If the question doesn't actually need the database at all (e.g.,
  it's asking how to use the app rather than for data), respond with
  exactly the single word NO_QUERY_NEEDED inside the code fence instead
  of SQL.

Reply with ONLY the SQL (or NO_QUERY_NEEDED) inside ```sql``` code
fences, nothing else.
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


_VALUE_RULES = """
Understanding the user:
- Work out what the user means from the schema descriptions, the column
  meanings, the listed sample values/value shares and any confirmed meanings.
  Users often use short forms, abbreviations or other spellings: map them to
  the stored values (include every stored variant that means the same thing,
  with IN (...)). For free-text/name columns, a case-insensitive partial
  match (ILIKE '%...%' or LOWER(...) LIKE ...) is fine.
- Do NOT guess when you genuinely can't tell what a word refers to (it fits
  none of the known values/columns, or fits several different things).
  Instead reply inside the code fence with exactly:
  CLARIFY {"term": "<the user's word>", "column": "<column name>", "options": ["<likely value>", ...]}
  listing up to 8 likely values taken from the schema above.
"""


def _parse_clarify(text: str, table_ids: List[int]) -> Optional[Dict[str, Any]]:
    """Turn the model's CLARIFY reply into a question with options taken
    from the column's known values."""
    import re as _re
    from datasources.models import SchemaColumn
    from datasources.value_hints import closest_values, column_label, known_values
    m = _re.search(r"\{.*\}", text, flags=_re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except Exception:
        return None
    term = str(data.get("term") or "").strip()
    col_name = str(data.get("column") or "").strip().split(".")[-1].strip('"`')
    col = SchemaColumn.objects.filter(table_id__in=table_ids, name__iexact=col_name) \
        .select_related("table").first()
    if not term:
        return None
    if col is None:
        # No identifiable column: still ask, without options.
        return {"term": term, "column_id": None, "column": "", "label": "", "options": []}
    known = known_values(col)
    proposed = [str(o) for o in (data.get("options") or [])]
    options = [o for o in proposed if o in known] or closest_values(term, known) or proposed
    return {"term": term, "column_id": col.id, "column": col.name,
            "label": column_label(col), "options": options[:8]}
