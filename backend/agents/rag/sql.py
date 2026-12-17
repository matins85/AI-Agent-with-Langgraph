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
from typing import Dict, Any, List, Optional, Tuple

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


def _mongo_collection_refs(spec_text: str) -> List[str]:
    """Collections a MongoDB JSON operation reads: its own collection plus
    any $lookup / $unionWith / $graphLookup sources."""
    try:
        from bson import json_util
        spec = json_util.loads(spec_text)
    except Exception:
        return []
    refs = [spec.get("collection")] if isinstance(spec, dict) else []

    def walk(node):
        if isinstance(node, dict):
            for k, v in node.items():
                if k in ("$lookup", "$graphLookup") and isinstance(v, dict):
                    refs.append(v.get("from"))
                if k == "$unionWith":
                    refs.append(v.get("coll") if isinstance(v, dict) else v)
                walk(v)
        elif isinstance(node, list):
            for x in node:
                walk(x)
    walk(spec.get("pipeline") if isinstance(spec, dict) else None)
    return [r for r in dict.fromkeys(refs) if isinstance(r, str) and r]


def _missing_tables(datasource, sql: str) -> List[str]:
    """Return the table refs in `sql` that don't exist in this datasource.

    We check against SchemaTable (the agent's source of truth for what
    exists) rather than hitting the DB catalog, so this is fast and
    survives transient DB blips. Tables created outside our ETL that
    happen to exist in Postgres are not counted as missing — in that
    case the executor will just run the query and surface any real DB
    error itself.
    """
    refs = _mongo_collection_refs(sql) if sql.lstrip().startswith("{") \
        else _extract_table_refs(sql)
    if not refs:
        return []
    try:
        from datasources.models import SchemaTable
        known = set()
        for t in SchemaTable.objects.filter(
            datasource=datasource
        ).values("schema_name", "table_name"):
            schema = (t["schema_name"] or "").strip()
            name = (t["table_name"] or "").strip()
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
    question_plan: Optional[Dict[str, Any]] = None,
    concept_map: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Produce a SQL query for the question, grounded in Schema Intelligence.

    `tables`: already-matched tables (skips a second search).
    `feedback`: what went wrong with the previous attempt, for a retry."""
    _tables_in = tables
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

    understanding = _understanding_block(question_plan or {}, str(datasource.id))
    concepts = _concept_block(concept_map or [], {t["table_id"] for t in tables})

    def _assemble(tbls, compact, n_examples):
        p = _build_sql_prompt(question, datasource, _render_schema_context(tbls, compact=compact),
                              mode, exhaustive, examples[:n_examples])
        p += "\n" + (confirmed + "\n" if confirmed else "") + _VALUE_RULES
        if mode == "read":
            p += _parts_rule()
        if understanding:
            p += "\n" + understanding
        if concepts:
            p += "\n" + concepts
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

    tables = _order_by_links(tables)
    budget = _sql_prompt_budget(model)
    prompt, used_tables = _fit(budget)
    if len(used_tables) < len(tables):
        from agents.trace import note as _note
        _note(f"query prompt fitted to budget: {len(used_tables)}/{len(tables)} tables kept")
    if len(used_tables) < len(tables) or _tokens(prompt) > 0.9 * budget:
        print(f"[sql] prompt fitted to ~{_tokens(prompt)} tokens "
              f"(budget {budget}, tables {len(used_tables)}/{len(tables)})", flush=True)
    dropped = [t["table"] for t in tables if t not in used_tables]
    tables = used_tables
    try:
        from agents.trace import note as _tn0
        kept = ", ".join(t["table"] for t in tables)
        _tn0(f"query writer given tables: {kept}" + (f" (left out to fit: {', '.join(dropped)})" if dropped else ""))
        link_bits = []
        for t in tables:
            for l in (t.get("intelligence") or {}).get("relationships") or []:
                link_bits.append(f"{t['table']}.{l.get('column')}->{l.get('to_table')}")
        _tn0("links it can join through: " + (", ".join(link_bits[:15]) or "NONE"))
    except Exception:
        pass

    from agents import llm_call
    from agents.trace import note
    try:
        response = llm_call.invoke(llm, prompt, "query writing")
        raw = response.content if hasattr(response, "content") else str(response)
    except Exception as exc:
        if llm_call.is_too_large(exc):
            prompt, tables = _fit(max(budget // 2, 1000))
            note(f"query writing: request too large, prompt shrunk to {len(tables)} tables")
            print(f"[sql] provider said prompt too large; retrying with ~{_tokens(prompt)} tokens",
                  flush=True)
            try:
                response = llm_call.invoke(llm, prompt, "query writing")
                raw = response.content if hasattr(response, "content") else str(response)
            except Exception as exc2:
                logger.exception("SQL generation failed after shrinking prompt")
                return {"success": False, "error": _friendly_llm_error(exc2),
                        "rate_limited": _is_too_large(exc2)}
        else:
            logger.exception("SQL generation failed")
            # A provider limit is not a badly written query: mark it, so
            # nothing re-sends another full request into the same limit.
            return {"success": False, "error": _friendly_llm_error(exc),
                    "rate_limited": _is_too_large(exc)}

    assumptions = _extract_assumptions(raw)
    sql = _extract_sql(raw)
    if not sql:
        return {"success": False, "error": "LLM produced no SQL", "raw": raw[:1000]}

    table_ids = [t["table_id"] for t in tables]
    if sql.lstrip().upper().startswith("CLARIFY"):
        clar = _parse_clarify(sql, table_ids)
        pointer = _points_elsewhere(clar) if clar and not feedback else None
        if pointer:
            # The user named something, and the model looked for it in a
            # column of ids. Asking them "what did you mean" can't help;
            # look it up in the table the ids point to instead.
            note(f"query writing: '{clar['term']}' was looked for in an id column "
                 f"({clar.get('column')}); retrying through the link to {pointer}")
            return generate_sql(
                question, datasource_ids=datasource_ids, mode=mode,
                hint_tables=hint_tables, exhaustive=exhaustive, tables=_tables_in,
                feedback=(f'"{clar["term"]}" is not stored in the column {clar.get("column")}: '
                          f"that column holds ids pointing to {pointer}. Join to {pointer} "
                          f'and find "{clar["term"]}" in the column of that table that holds '
                          "the human-readable name or label (choose it from its columns "
                          "and their meanings)."),
                question_plan=question_plan, concept_map=concept_map)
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

    from agents.trace import note as _tn
    _tn(f"query for {datasource.name}: {' '.join(sql.split())[:1500]}")
    if assumptions:
        _tn(f"assumptions: {assumptions[:200]}")

    # Classify the operation
    operation = _classify_operation(sql)
    if datasource.type == "mongodb" and operation != "select":
        return {"success": False,
                "error": "The model did not produce a valid read-only MongoDB JSON "
                         "operation (find / count / aggregate).",
                "raw": sql[:500]}

    parts = []
    if mode == "read" and not sql.lstrip().upper().startswith(("CLARIFY", "NO_QUERY_NEEDED")):
        for p in _extract_parts(raw)[:_max_parts()]:
            op = _classify_operation(p["sql"])
            if op == "select":          # several parts are only ever reads
                parts.append({**p, "operation": op})
        if len(parts) > 1:
            for i, p in enumerate(parts, 1):
                _tn(f"part {i}/{len(parts)} ({p['label'] or 'unlabelled'}): "
                    f"{' '.join(p['sql'].split())[:600]}")
        else:
            parts = []

    return {
        "success": True,
        "sql": parts[0]["sql"] if parts else sql,
        "parts": parts,
        "datasource_id": str(datasource.id),
        "datasource_name": datasource.name,
        "operation": operation,
        "tables_used": [f"{t['schema']}.{t['table']}" if t["schema"] else t["table"] for t in tables],
        "table_ids": table_ids,
        "assumptions": assumptions,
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

        if op == "select" and _statement_count(sql) > 1:
            # A "read" made of several statements could hide a change after
            # the first one. Refuse; the retry writes it as one query.
            return {"success": False, "operation": op, "sql": sql,
                    "error": "The query contained more than one statement. Only one "
                             "single read query is allowed - write it as one statement."}
        from datasources.connectors.sql import SQLConnector as _SQLConn
        if isinstance(connector, _SQLConn):
            result = connector.execute(sql, parameters, limit=limit, read_only=(op == "select"))
        else:
            result = connector.execute(sql, parameters, limit=limit)
        result.update(success=True, operation=op)
        try:
            from agents.trace import note as _tn
            rows = result.get("rows") or []
            cols = result.get("columns") or (list(rows[0].keys()) if rows and isinstance(rows[0], dict) else [])
            _tn(f"query result: {result.get('rowcount', len(rows))} rows; columns: {', '.join(map(str, cols))[:300]}")
        except Exception:
            pass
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
                "column_help": missing_column_help(datasource_id, sql, msg),
            }
        clean = _clean_db_error(msg)
        # Expected during normal work: the agent retries with the reason.
        # One readable line in the log, not a traceback.
        logger.warning("Query failed on %s (the agent will retry with the reason): %s",
                       getattr(ds, "name", datasource_id), " ".join(clean.split())[:300])
        return {"success": False, "error": clean[:800], "operation": op,
                "sql": sql, "help": query_error_help(datasource_id, sql, msg, ds.get_type_display())}
    finally:
        connector.close()


# Postgres phrases "column \"<name>\" does not exist" in its error. We
# pull the name out so the retrieve node can regenerate SQL without it.
# "Column doesn't exist" as each database words it (database error formats,
# not user words). Each gives (table prefix or "", column name).
_COL_NAME = r'["`\[]?(?:([\w$]+)["`\]]?\.)?["`\[]?([A-Za-z_][\w$]*)["`\]]?'
_MISSING_COL_RES = [
    _re.compile(r'column\s+' + _COL_NAME + r'\s+does not exist', _re.IGNORECASE),      # Postgres
    _re.compile(r"Unknown column '" + _COL_NAME + r"'", _re.IGNORECASE),                # MySQL
    _re.compile(r'no such column:\s*' + _COL_NAME, _re.IGNORECASE),                     # SQLite
    _re.compile(r"Invalid column name '" + _COL_NAME + r"'", _re.IGNORECASE),           # SQL Server
]
_MISSING_COL_RE = _MISSING_COL_RES[0]   # kept for older callers


def _statement_count(sql: str) -> int:
    """Number of statements in a SQL text: semicolons outside quotes and
    comments, ignoring one at the very end."""
    if (sql or "").lstrip().startswith("{"):
        return 1                                    # a MongoDB operation
    count, i, n, quote = 1, 0, len(sql), None
    while i < n:
        ch = sql[i]
        if quote:
            if ch == quote:
                quote = None
        elif ch in ("'", '"', "`"):
            quote = ch
        elif sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j < 0 else j
            continue
        elif sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        elif ch == ";" and sql[i + 1:].strip(" \t\r\n;"):
            count += 1
        i += 1
    return count


def _extract_missing_column(error_text: str) -> Optional[str]:
    if not error_text:
        return None
    m = _missing_col_match(error_text)
    return m.group(2) if m else None


def _missing_col_match(error_text: str):
    for rx in _MISSING_COL_RES:
        m = rx.search(error_text or "")
        if m:
            return m
    return None


def _missing_column_prefix(error_text: str) -> str:
    m = _missing_col_match(error_text)
    return (m.group(1) or "") if m else ""


def _tables_in_sql(sql: str) -> Dict[str, str]:
    """{alias or name -> table name} for every table after FROM / JOIN."""
    out: Dict[str, str] = {}
    pat = (r'\b(?:FROM|JOIN)\s+((?:"?[\w$]+"?\.)?"?[\w$]+"?)'
           r'(?:\s+(?:AS\s+)?"?([A-Za-z_][\w$]*)"?)?')
    stop = {"on", "where", "join", "left", "right", "inner", "outer", "full", "cross",
            "group", "order", "limit", "union", "using", "natural", "lateral", "having"}
    for m in _re.finditer(pat, sql or "", flags=_re.IGNORECASE):
        table = m.group(1).split(".")[-1].strip('"')
        out[table.lower()] = table
        alias = m.group(2)
        if alias and alias.lower() not in stop:
            out[alias.lower()] = table
    return out


def _clean_db_error(msg: str) -> str:
    """The database's own message, without the query text and library
    boilerplate the driver appends."""
    msg = _re.sub(r"\[SQL:.*", "", msg or "", flags=_re.DOTALL)
    msg = _re.sub(r"\(Background on this error.*", "", msg, flags=_re.DOTALL)
    msg = _re.sub(r"^\(\S+\)\s*", "", msg.strip())
    return msg.strip()


def _schema_columns(datasource_id, table_names) -> Dict[str, List[Tuple[str, str]]]:
    from datasources.models import SchemaColumn
    out: Dict[str, List[Tuple[str, str]]] = {}
    for t, c, dtype in SchemaColumn.objects.filter(
            table__datasource_id=datasource_id,
            table__table_name__in=list(table_names)).values_list(
            "table__table_name", "name", "data_type"):
        out.setdefault(t, []).append((c, dtype))
    return out


def query_error_help(datasource_id, sql: str, error_text: str, db_kind: str = "") -> str:
    """Plain guidance for fixing a failed query, built from the database's
    error and the saved schema (real table names, real column names and
    types, verified links). Recognises the error formats of Postgres,
    MySQL, SQLite and SQL Server. Empty when nothing specific applies."""
    # Only the database's own message: the driver appends the query text,
    # and words inside the query (e.g. "GROUP BY") must not trigger advice.
    err = _clean_db_error(error_text or "")
    low = err.lower()
    tips: List[str] = []
    try:
        from datasources.models import SchemaTable
        in_query = _tables_in_sql(sql)
        query_tables = sorted(set(in_query.values()))

        if _missing_col_match(err):
            tips.append(missing_column_help(datasource_id, sql, err))

        m = (_re.search(r'relation "([^"]+)" does not exist', err)
             or _re.search(r"Table '([^']+)' doesn't exist", err)
             or _re.search(r"no such table:\s*(\S+)", err)
             or _re.search(r"Invalid object name '([^']+)'", err))
        if m:
            import difflib
            wanted = m.group(1).split(".")[-1].strip('"`[]')
            real = [(t.schema_name, t.table_name) for t in
                    SchemaTable.objects.filter(datasource_id=datasource_id).only("schema_name", "table_name")]
            names = [f"{sc}.{tn}" if sc else tn for sc, tn in real]
            close = difflib.get_close_matches(wanted.lower(), [tn.lower() for _, tn in real], n=3, cutoff=0.5)
            close_full = [n for n in names if n.split(".")[-1].lower() in close]
            tips.append(f'There is no table "{m.group(1)}". '
                        + (f"Closest real tables: {', '.join(close_full)}. " if close_full else "")
                        + "Always write the full name exactly as listed in the schema"
                        + (f" (real tables include: {', '.join(names[:30])})." if not close_full else "."))

        m = (_re.search(r'column reference "([^"]+)" is ambiguous', err)
             or _re.search(r"Column '([^']+)' in [\w ]+ is ambiguous", err)
             or _re.search(r"ambiguous column name:\s*(\S+)", err)
             or _re.search(r"Ambiguous column name '([^']+)'", err))
        if m:
            col = m.group(1).split(".")[-1]
            cols = _schema_columns(datasource_id, query_tables)
            having = [t for t, cs in cols.items() if any(c.lower() == col.lower() for c, _ in cs)]
            aliases = {t: a for a, t in in_query.items() if a != t.lower()}
            where = ", ".join(f"{t} (written {aliases.get(t, t)}.{col})" for t in having) or "several tables"
            tips.append(f'"{col}" exists on more than one table in the query: {where}. '
                        "Write it with the table's alias every time it appears.")

        type_error = any(k in low for k in (
            "operator does not exist", "invalid input syntax", "out of range",
            "incorrect", "conversion failed", "datatype mismatch", "cannot be matched",
            "could not convert", "invalid input value"))
        if type_error:
            cols = _schema_columns(datasource_id, query_tables)
            used = [f"{t}.{c} is {dtype}" for t, cs in cols.items() for c, dtype in cs
                    if _re.search(r"\b" + _re.escape(c) + r"\b", sql or "", _re.IGNORECASE)]
            tips.append("A value was compared with or converted to the wrong type. "
                        + (f"Types of the columns this query uses: {'; '.join(used[:25])}. " if used else "")
                        + "Compare text columns with quoted text and number columns with numbers; "
                        "write dates as 'YYYY-MM-DD'.")
            m = _re.search(r'invalid input syntax for type (\w+):\s*"([^"]*)"', err)
            if m:
                tips.append(f'The value "{m.group(2)}" is not a valid {m.group(1)}. If it is a name '
                            "or label while the column holds ids, join through the link to the "
                            "table that holds the name and filter there. If stored values are "
                            "written with formatting or words, convert only the values that are "
                            "plain numbers, or treat the column as text.")
                links = []
                for t in SchemaTable.objects.filter(datasource_id=datasource_id,
                                                    table_name__in=query_tables):
                    for l in (t.intelligence or {}).get("relationships") or []:
                        links.append(f"{t.table_name}.{l.get('column')} -> {l.get('to_table')}.{l.get('to_column')}")
                if links:
                    tips.append("Links you can join through: " + ", ".join(links[:12]) + ".")

        m = (_re.search(r"function\s+([\w.]+)\(([^)]*)\)\s+does not exist", err, _re.IGNORECASE)
             or _re.search(r"operator does not exist:\s*(.+?)$", err, _re.IGNORECASE | _re.MULTILINE))
        if m and m.group(m.lastindex).strip():
            what = (f"{m.group(1)}() was given values of type ({m.group(2)})" if m.lastindex == 2
                    else f"the operator {m.group(1).strip()} was used with types it doesn't accept")
            cols = _schema_columns(datasource_id, query_tables)
            used = [f"{t}.{c} is {dtype}" for t, cs in cols.items() for c, dtype in cs
                    if _re.search(r"\b" + _re.escape(c) + r"\b", sql or "", _re.IGNORECASE)]
            tips.append(f"In this database {what}, and it has no version for those types. "
                        "Convert the value to a type it does accept with CAST(<value> AS <type>) "
                        "before applying it."
                        + (f" Types of the columns this query uses: {'; '.join(used[:25])}." if used else ""))
        hint = _re.search(r"^HINT:\s*(.+)$", err, _re.MULTILINE)
        if hint:
            tips.append(f"The database's own hint: {hint.group(1).strip()}")

        if "group by" in low or "aggregate function" in low or "not allowed in where" in low:
            tips.append("Every selected column that is not inside COUNT/SUM/AVG/MIN/MAX must be "
                        "listed in GROUP BY. Conditions on totals or counts go in HAVING, not WHERE.")
        if "division by zero" in low or "divide by zero" in low:
            tips.append("Guard every division: divide by NULLIF(<divisor>, 0).")
        if any(k in low for k in ("statement timeout", "max_execution_time", "exceeded time limit",
                                  "maximum statement execution time", "query_canceled",
                                  "canceling statement")):
            tips.append("The query took too long. Join tables only on their link columns, filter "
                        "as early as possible, and return totals instead of every row when the "
                        "question asks for totals.")
        if "read-only" in low or "read only" in low or "more than one statement" in low:
            tips.append("Only one single reading query is allowed here.")
        if _re.search(r"\bfunction\s+\S+\(.*\)\s+does not exist|no such function|"
                      r"FUNCTION \S+ does not exist|is not a recognized built-in function", err,
                      _re.IGNORECASE) or "syntax error" in low or "syntax to use" in low:
            tips.append(f"This database is {db_kind or 'the one named in the schema'}: use only "
                        "its own functions and syntax.")
    except Exception:
        logger.debug("query error help failed", exc_info=True)
    return " ".join(t for t in tips if t)


def missing_column_help(datasource_id, sql: str, error_text: str) -> str:
    """When a query used a column that doesn't exist: the real columns of
    the table it was looked for in, and which tables DO have a column of
    that name — from the saved schema, so the retry can fix it instead of
    guessing again."""
    col = _extract_missing_column(error_text)
    if not col:
        return ""
    try:
        from datasources.models import SchemaColumn
        prefix = _missing_column_prefix(error_text)
        tables = _tables_in_sql(sql)
        table = tables.get(prefix.lower()) if prefix else None
        lines = []
        if table:
            real = list(SchemaColumn.objects.filter(
                table__datasource_id=datasource_id, table__table_name__iexact=table)
                .values_list("name", flat=True)[:80])
            if real:
                lines.append(f'The table {table} has no column "{col}". Its real columns are: '
                             + ", ".join(real) + ".")
        having = sorted(set(SchemaColumn.objects.filter(
            table__datasource_id=datasource_id, name__iexact=col)
            .values_list("table__table_name", flat=True)))[:8]
        if having:
            lines.append(f'A column named "{col}" exists on: {", ".join(having)} '
                         "- join to that table if that is the value you need.")
        else:
            lines.append(f'No table in this data has a column named "{col}": use the real '
                         "column that holds that information, or leave that condition out.")
        return " ".join(lines)
    except Exception:
        return ""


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
    """Request too big for the provider (413) — or still rate limited after
    waiting (429): either way this attempt failed for size/budget reasons."""
    from agents import llm_call
    return llm_call.is_too_large(exc) or llm_call.is_rate_limited(exc)


def _friendly_llm_error(exc: Exception) -> str:
    code = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    if code in (413, 429):
        return ("The AI provider's usage limit was reached for now. Please try again "
                "in a minute.")
    return f"LLM call failed: {str(exc)[:200]}"


def _concept_block(concept_map: List[Dict[str, Any]], table_ids) -> str:
    """Where each idea in the question most likely lives in THIS source,
    found by meaning and real values (not by column names)."""
    lines = []
    for c in concept_map[:8]:
        hits = [m for m in c.get("matches") or [] if m.get("table_id") in table_ids][:3]
        if not hits:
            continue
        parts = []
        for m in hits:
            tbl = f"{m['schema']}.{m['table']}" if m.get("schema") else m["table"]
            bit = f"{tbl}.{m['column']}"
            if m.get("values"):
                bit += " (values: " + ", ".join(repr(v) for v in m["values"][:6]) + ")"
            parts.append(bit)
        lines.append(f'  - "{c["idea"]}" -> ' + "; ".join(parts))
    if not lines:
        return ""
    return ("Where the question's ideas most likely live in this data (matched by "
            "meaning and real values, best first — the user's words may differ from "
            "column names; a value can stand for an idea):\n" + "\n".join(lines) + "\n")


def _understanding_block(plan: Dict[str, Any], datasource_id: str) -> str:
    """How the question was understood, and (for follow-ups) the lookup
    that produced the previous answer, so the query can build on it."""
    lines = []
    if plan.get("subjects"):
        lines.append("  involves: " + "; ".join(plan["subjects"]))
    if plan.get("filters"):
        lines.append("  conditions: " + "; ".join(plan["filters"]))
    if plan.get("measure"):
        lines.append("  return: " + plan["measure"])
    vis = plan.get("visual") or {}
    if vis.get("wanted"):
        lines.append("  the user wants to SEE this as a chart" +
                     (f" ({vis.get('kind')})" if vis.get("kind") else "") +
                     ": return aggregated data shaped for plotting — one label/category or "
                     "time column plus numeric value column(s) (or label, group, value for "
                     "several series) — not raw records; keep it to a readable number of points. "
                     "If the visual is a map, return what the map needs instead: one row per "
                     "place/area with a readable name, any value to show, and its location — "
                     "latitude and longitude columns, or the shape/geometry column (as GeoJSON "
                     "text where the database supports it, e.g. ST_AsGeoJSON for PostGIS), or "
                     "the area-name column when areas should be shaded by name; for movement "
                     "between places include both ends' coordinates")
    if plan.get("breakdown"):
        lines.append("  compare/group by: " + plan["breakdown"] +
                     "  <- group by the column that holds THIS grouping, not by individual records")
    out = ""
    if lines:
        out = ("How the question was understood (use it to pick tables, joins and "
               "filters):\n" + "\n".join(lines) + "\n")
    recent = [r for r in (plan.get("recent") or []) if r.get("text")][-4:]
    if recent:
        out += ("Recent conversation (to resolve references like 'those' or an answer "
                "to an earlier question; the user question above is what to answer):\n"
                + "\n".join(f"  {'User' if r.get('role') == 'user' else 'Assistant'}: {r['text'][:300]}"
                             for r in recent) + "\n")
    prev = plan.get("previous") or {}
    if plan.get("builds_on_previous") and prev.get("query") \
            and str(prev.get("datasource_id")) == str(datasource_id):
        out += ("This question builds on the previous answer. The previous question was: "
                f"{prev.get('question', '')!r}\nThe lookup that answered it:\n{prev['query']}\n"
                "Start from that lookup and narrow, extend or reuse it as the new question asks.\n")
    return out


def _link_lines(intel: Dict[str, Any], limit: int = 8) -> List[str]:
    out = []
    for l in (intel.get("relationships") or [])[:limit]:
        tgt = f"{l['to_schema']}.{l['to_table']}" if l.get("to_schema") else l["to_table"]
        out.append(f"    - {l['column']} -> {tgt}.{l['to_column']} ({int(l.get('match', 1) * 100)}% of values match)")
    for l in (intel.get("referenced_by") or [])[:limit]:
        src = f"{l['from_schema']}.{l['from_table']}" if l.get("from_schema") else l["from_table"]
        out.append(f"    - {src}.{l['from_column']} -> this.{l['column']}")
    return out


def _order_by_links(tables: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Order tables for the prompt so that, when not all of them fit, the
    ones that are cut are the least useful: start from the best match,
    then take tables linked (verified links) to tables already taken,
    best score first, and only then unlinked tables. A weak match that
    connects to nothing is left out before a table the best match points
    to. Uses only the stored links and scores."""
    if len(tables) < 3:
        return tables
    from datasources.relationships import linked_table_ids
    by_id = {t["table_id"]: t for t in tables}
    links = {t["table_id"]: set(linked_table_ids(t.get("intelligence") or {})) for t in tables}
    ordered, taken = [tables[0]], {tables[0]["table_id"]}
    rest = list(tables[1:])
    while rest:
        nxt = next((t for t in rest
                    if t["table_id"] in set().union(*(links[i] for i in taken))
                    or links[t["table_id"]] & taken), None)
        if nxt is None:
            break
        ordered.append(nxt)
        taken.add(nxt["table_id"])
        rest.remove(nxt)
    return ordered + [t for t in rest if t["table_id"] in by_id]


def _outside_link_lines(intel: Dict[str, Any], shown_ids, limit: int = 4,
                        max_cols: int = 12) -> List[str]:
    """For links that point at a table NOT in the prompt, list that
    table's columns (with meanings, briefly), so the query writer can
    join to it — e.g. to look a record up by its name when this table
    only stores the id that points to it."""
    from datasources.models import SchemaColumn
    out, seen = [], set(shown_ids)
    for l in intel.get("relationships") or []:
        tid = l.get("to_table_id")
        if not tid or tid in seen or len(out) >= limit:
            continue
        seen.add(tid)
        rows = list(SchemaColumn.objects.filter(table_id=tid)
                    .values_list("name", "data_type", "description", "statistics"))
        if not rows:
            continue

        def _readable_first(r):
            # Columns whose stored values are words (names, labels) and
            # mostly distinct come first: they are what a person would
            # use to name a record. Judged from the values, not names.
            st = r[3] or {}
            vals = [str(v) for v in (st.get("sample_values") or st.get("top_values")
                    or list((st.get("distribution") or {}).keys()) or [])[:20]]
            wordy = sum(any(ch.isalpha() for ch in v) for v in vals) / len(vals) if vals else 0
            distinct = st.get("distinct_count") or 0
            return (-round(wordy, 1), -distinct)
        cols = [r[:3] for r in sorted(rows, key=_readable_first)[:max_cols]]
        tgt = f"{l['to_schema']}.{l['to_table']}" if l.get("to_schema") else l["to_table"]
        desc = "; ".join(f"{n} {t}" + (f" ({d[:50]})" if d else "") for n, t, d in cols)
        out.append(f"    - {tgt}: {desc}")
    return out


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

        links = _link_lines(intel)
        if links:
            lines.append("  LINKS to other tables (verified against the data; use for joins):")
            lines.extend(links)
            outside = _outside_link_lines(intel, {x["table_id"] for x in tables})
            if outside:
                lines.append("  Linked tables not listed above (you may join them; their columns):")
                lines.extend(outside)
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
    # Past queries are only reused when explicitly enabled: they were saved
    # whenever a query returned rows — right or wrong — and a wrong one
    # keeps steering similar questions even after caches are cleared.
    if not getattr(settings, "AGENT_USE_LEARNED_QUERIES", False):
        return []
    min_sim = float(getattr(settings, "AGENT_LEARNED_MIN_SIMILARITY", 0.85))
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
            if sim < min_sim:
                continue
            results.append({"question": lq.question, "sql": lq.query_text,
                            "similarity": round(sim, 2)})
        if results:
            from agents.trace import note
            note(f"query writing: reused {len(results)} past example(s) "
                 f"(similarity {', '.join(str(r['similarity']) for r in results)})")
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
    if not getattr(settings, "AGENT_USE_LEARNED_QUERIES", False):
        return   # off while testing: nothing from answers is stored for reuse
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
    if datasource.type == "mongodb":
        return _build_mongo_prompt(question, schema_context, examples)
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
def _build_mongo_prompt(question: str, schema_context: str,
                        examples: Optional[List[Dict[str, Any]]] = None) -> str:
    """MongoDB has no SQL: the connector runs ONE JSON operation."""
    ex = ""
    if examples:
        ex = "\nSimilar past questions (use their shape as a guide):\n" + "\n".join(
            f"  Q: {e['question']}\n  A: {e['sql']}" for e in examples)
    return f"""You are an expert MongoDB developer.

Collections (each TABLE below is a collection; columns are document fields):
{schema_context}
{ex}
User question: {question}

Write ONE read-only MongoDB operation as a JSON object, using one of:
  {{"op": "count", "collection": "<name>", "filter": {{...}}}}
  {{"op": "find", "collection": "<name>", "filter": {{...}}, "projection": {{...}}, "sort": {{"<field>": 1}}, "limit": <n>}}
  {{"op": "aggregate", "collection": "<name>", "pipeline": [ ... ]}}
Rules:
- Use "count" for how-many questions, "aggregate" for grouping, sums,
  averages or joins ($lookup), and "find" to list documents.
- Read only: never use $out or $merge.
- Use MongoDB extended JSON for special values: dates as
  {{"$date": "2024-01-31T00:00:00Z"}}, ids as {{"$oid": "<24 hex chars>"}}.
- Use only collections and fields shown above. Nested fields use dot
  notation ("a.b").
- Only add "limit" when the user asked for a sample or top-N.

Reply with ONLY the JSON inside ```json``` code fences, nothing else.
"""


def _extract_assumptions(text: str) -> str:
    """The model's plain-words interpretation line (before the code fence)."""
    import re
    head = (text or "").split("```")[0]
    m = re.search(r"ASSUMPTIONS:\s*(.+)", head, flags=re.IGNORECASE | re.DOTALL)
    if not m:
        return ""
    out = " ".join(m.group(1).split())[:600]
    return "" if out.lower().rstrip(".") in ("none", "n/a", "") else out


def _extract_sql(text: str) -> str:
    """Pull SQL out of a markdown code fence, falling back to the whole string."""
    import re
    m = re.search(r"```(?:[a-zA-Z]+)?\s*(.+?)```", text, flags=re.DOTALL | re.IGNORECASE)
    if m:
        return m.group(1).strip().rstrip(";")
    # No fence: drop a leading ASSUMPTIONS line if the model wrote one.
    lines = [l for l in text.strip().splitlines()
             if not l.strip().upper().startswith("ASSUMPTIONS:")]
    return "\n".join(lines).strip().rstrip(";")


def _classify_operation(sql: str) -> str:
    if sql.lstrip().startswith("{"):
        return _classify_mongo(sql)
    stripped = sql.lstrip().upper()
    for kw in MUTATION_KEYWORDS:
        if stripped.startswith(kw):
            return kw.lower()
    if stripped.startswith("SELECT") or stripped.startswith("WITH"):
        return "select"
    return "other"


def _classify_mongo(spec_text: str) -> str:
    """A MongoDB JSON operation: 'select' for reads, 'other' otherwise."""
    try:
        from bson import json_util
        spec = json_util.loads(spec_text)
    except Exception:
        return "other"
    if not isinstance(spec, dict) or spec.get("op") not in ("find", "count", "aggregate"):
        return "other"
    text = json.dumps(spec.get("pipeline") or [], default=str)
    if '"$out"' in text or '"$merge"' in text:
        return "other"
    return "select"


_VALUE_RULES = """
Understanding the user — think like an analyst:
- Users speak in business terms, not column names. Map each idea to the data
  using the table/column meanings, the real values, the links between tables
  and the "where the ideas live" hints. An idea may be a column (under any
  name), a VALUE stored inside a column (a kind, state or label), or a
  combination (records filtered by a value, then grouped by another column).
- Derive measures the user names from the data itself: decide which real
  stored values represent the outcome the user is asking about, and compute
  rates as (records with that outcome) / (all relevant records).
  When the question compares groups, group by the column that holds them.
- Match the level the user asked about: when they compare groups or kinds,
  GROUP BY the column that holds those groups (it may sit in a linked table
  — join to it). Never answer a question about groups with individual records.
- Results are read by people: when a result identifies records or groups by
  an internal id/code, join to the linked table and return its human-readable
  name/title/label column (pick it from meanings and values) instead of the id.
- For comparisons and rankings, return EVERY group with ALL requested
  measures (plus the count of records behind each), sorted best first.
- Users use short forms, abbreviations or other spellings: map them to the
  stored values (include every stored variant that means the same thing:
  IN (...) in SQL, $in in MongoDB). For free-text/name fields, a
  case-insensitive partial match is fine (ILIKE '%...%' in SQL,
  {"$regex": "...", "$options": "i"} in MongoDB).
- When the user names a specific record (a person, item, place, ...) by a
  name, handle or label, but the column you would filter holds ids that
  point to another table, join through the link to that table and filter
  on its readable column there. Never compare a name to an id column.
- Prefer a reasonable interpretation over asking. Ask ONLY when nothing in
  the data plausibly fits an idea, or when two readings are about equally
  likely AND would give very different answers. Then reply inside the code
  fence with exactly:
  CLARIFY {"term": "<the user's word>", "column": "<column name>", "options": ["<likely value>", ...]}
  listing up to 8 likely values taken from the schema above.

Output format (this overrides any earlier format instruction):
  First one line starting with "ASSUMPTIONS:" saying, in plain everyday words
  (no table or column names, no code), how you interpreted the user's terms
  and what you counted (or "ASSUMPTIONS: none"). Then the code fence.
"""


def _points_elsewhere(clar: Dict[str, Any]) -> Optional[str]:
    """If the column the model wanted to ask about only holds ids that
    point to another table (a verified link or a declared foreign key),
    return that table's name; otherwise None."""
    if not clar or not clar.get("column_id"):
        return None
    try:
        from datasources.models import SchemaColumn
        col = SchemaColumn.objects.select_related("table").get(pk=clar["column_id"])
    except Exception:
        return None
    for l in (col.table.intelligence or {}).get("relationships") or []:
        if l.get("column") == col.name and l.get("to_table"):
            return f"{l['to_schema']}.{l['to_table']}" if l.get("to_schema") else l["to_table"]
    if col.is_foreign_key and col.foreign_key_ref:
        return ".".join(col.foreign_key_ref.split(".")[:-1]) or None
    return None


def _max_parts() -> int:
    return max(1, int(getattr(settings, "AGENT_MAX_QUERY_PARTS", 4)))


def _parts_rule() -> str:
    n = _max_parts()
    if n < 2:
        return ""
    return f"""
Questions that ask for several different results:
- When the question asks for several DIFFERENT results that do not fit in one
  result table (for example details per record AND totals across them, or
  measures at different levels or groupings), write up to {n} separate
  read-only queries instead of forcing them into one. Put each in its own
  code fence, and on the line right above each fence write:
  PART: <what this query answers, in plain words, no table or column names>
- When one result table can answer everything, write ONE query and no PART lines.
- Each query must stand on its own (it cannot use another query's results).
"""


def _extract_parts(text: str) -> List[Dict[str, str]]:
    """Every fenced query in the reply, with the PART label written above
    it (empty when the model wrote a single query without labels)."""
    import re as _re
    out, last_end = [], 0
    for m in _re.finditer(r"```(?:[a-zA-Z]+)?\s*(.+?)```", text or "", flags=_re.DOTALL):
        before = text[last_end:m.start()]
        labels = _re.findall(r"^\s*PART\s*:\s*(.+?)\s*$", before, flags=_re.MULTILINE | _re.IGNORECASE)
        out.append({"label": labels[-1] if labels else "", "sql": m.group(1).strip().rstrip(";")})
        last_end = m.end()
    return out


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
