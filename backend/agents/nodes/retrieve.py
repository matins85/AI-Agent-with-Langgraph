"""Retrieve node — dispatches to hybrid RAG and executes SQL plans."""
from __future__ import annotations
from typing import Dict, Any

from ._emit import run_node, emit_tool_call
from agents.rag.hybrid import hybrid_retrieve
from agents.rag.sql import execute_sql, generate_sql



def _gen(s: Dict[str, Any], *args, **kwargs):
    """generate_sql with this question's understanding attached (retries too)."""
    kwargs.setdefault("question_plan", s.get("question_plan") or {})
    return generate_sql(*args, **kwargs)

def _settle_sources(executed: list, question: str):
    """When a query ran on more than one candidate source (they were too
    close to call), keep the one that actually has the data. If several
    return different data, ask the user which source they mean."""
    if len({str((e["plan"] or {}).get("datasource_id")) for e in executed}) <= 1:
        return executed, None
    with_rows = [e for e in executed if (e["result"] or {}).get("rows")]
    if len(with_rows) == 1:
        return with_rows, None
    if not with_rows:
        best = min(executed, key=lambda e: (e["plan"] or {}).get("source_rank", 0))
        return [best], None
    first = with_rows[0]["result"].get("rows")
    if all(e["result"].get("rows") == first for e in with_rows[1:]):
        return [with_rows[0]], None
    names = {}
    for e in with_rows:
        p = e["plan"] or {}
        names[p.get("datasource_name") or str(p.get("datasource_id"))] = str(p.get("datasource_id"))
    return [], {"kind": "source", "term": None, "options": list(names.keys()),
                "source_ids": names, "column_id": None, "label": ""}


def _run_sql_with_recovery(
    item: Dict[str, Any], question: str, s: Dict[str, Any]
) -> Dict[str, Any]:
    """Execute a planned SQL and recover from two common LLM mistakes:

    1. Stale table reference — the LLM used a table that no longer
       exists (usually a poisoned learned-query few-shot). We evict
       the bad few-shot and regenerate the SQL.
    2. Missing column reference — the LLM asked for a column that
       isn't on this specific table (e.g., `_row_id` on an old
       upload table that predates our row-id feature). We regenerate
       with a hint telling the LLM to avoid that column.
    """
    import time as _t
    _t0 = _t.monotonic()
    result = execute_sql(item["datasource_id"], item["sql"], limit=10000)
    from agents.trace import note as _tn
    _tn(f"ran on {item.get('datasource_name')}: "
        + (f"{result.get('rowcount')} rows" if result.get("success") else f"ERROR {str(result.get('error'))[:120]}"))
    print(f"[timing]   run query            {int((_t.monotonic()-_t0)*1000):>6d} ms "
          f"({result.get('rowcount')} rows)", flush=True)

    if result.get("stale_tables"):
        # One-shot repair. The old few-shot that caused the dead
        # reference has been deleted inside execute_sql; regenerating
        # from the same question should now produce clean SQL.
        fresh = _gen(s, 
            question,
            datasource_ids=[item["datasource_id"]],
            mode="read",
        )
        if fresh.get("success"):
            emit_tool_call(
                s, "sql_regenerate_after_stale",
                {"stale_tables": result["stale_tables"],
                 "datasource": item.get("datasource_name")},
                {"new_sql": fresh["sql"]},
            )
            item["sql"] = fresh["sql"]
            item["tables_used"] = fresh.get("tables_used", [])
            result = execute_sql(item["datasource_id"], fresh["sql"], limit=10000)
        return result

    if result.get("missing_column"):
        # Add a hint to the question so the regenerated SQL avoids
        # the offending column. The LLM sees the hint as part of the
        # user's question and plans around it.
        bad_col = result["missing_column"]
        hinted = (
            f"{question}\n\n"
            f"(Do NOT use the column '{bad_col}' in your query — it does "
            f"not exist on this table. Use a different column for ordering "
            f"or filtering if needed, or omit that clause entirely.)"
        )
        fresh = _gen(s, 
            hinted,
            datasource_ids=[item["datasource_id"]],
            mode="read",
        )
        if fresh.get("success"):
            emit_tool_call(
                s, "sql_regenerate_after_missing_column",
                {"missing_column": bad_col,
                 "datasource": item.get("datasource_name")},
                {"new_sql": fresh["sql"]},
            )
            item["sql"] = fresh["sql"]
            item["tables_used"] = fresh.get("tables_used", [])
            result = execute_sql(item["datasource_id"], fresh["sql"], limit=10000)

    # General repair: the query errored or found nothing. Give the SQL
    # model one chance to correct itself using what actually happened.
    feedback = ""
    if not result.get("success"):
        feedback = (f"Query:\n{item['sql']}\nDatabase error: "
                    f"{str(result.get('error') or '')[:400]}")
    elif (result.get("rowcount") or 0) == 0:
        feedback = (f"Query:\n{item['sql']}\nIt ran but returned 0 rows. "
                    "A filter value probably doesn't match how the data is "
                    "written, or the wrong column/table was used.")
    if feedback:
        fresh = _gen(s, 
            question,
            datasource_ids=[item["datasource_id"]],
            mode="read",
            feedback=feedback,
        )
        if fresh.get("success") and fresh["sql"].strip() != item["sql"].strip():
            retry = execute_sql(item["datasource_id"], fresh["sql"], limit=10000)
            emit_tool_call(
                s, "sql_self_correct",
                {"reason": "error" if not result.get("success") else "no_rows"},
                {"new_sql": fresh["sql"], "rowcount": retry.get("rowcount")},
            )
            # Keep the retry if it worked; a successful 0-row answer is
            # still better than an error.
            if retry.get("success") and (
                    (retry.get("rowcount") or 0) > 0 or not result.get("success")):
                item["sql"] = fresh["sql"]
                item["tables_used"] = fresh.get("tables_used", [])
                result = retry

    return result


def retrieve(state: Dict[str, Any]) -> Dict[str, Any]:
    def _work(s):
        question = s.get("reformulated_message") or s.get("raw_message", "")
        user_id = s.get("user_id")
        from agents.rag.source_choice import previous_source
        plan = hybrid_retrieve(
            question, user_id=user_id,
            datasource_ids=s.get("datasource_ids"),
            document_ids=s.get("document_ids"),
            prefer_ds_id=previous_source(s.get("conversation_id"), s.get("message_id")),
            question_plan=s.get("question_plan") or {},
        )
        emit_tool_call(s, "hybrid_rag", {"question": question}, {"strategy": plan["strategy"]})

        # For each sql_plan, execute it if the operation is SELECT
        executed: list = []
        clarification = None
        for ctx in plan.get("contexts", []):
            if ctx["kind"] == "sql_plan":
                for idx, item in enumerate(ctx["items"]):
                    if item.get("needs_clarification"):
                        clarification = item
                        continue
                    if (not item.get("success") and not item.get("no_query_needed")
                            and not item.get("rate_limited") and item.get("error")):
                        # Writing the query itself failed: one retry with the reason.
                        again = _gen(s, 
                            question, mode="read",
                            feedback=f"Problem: {str(item.get('error'))[:300]}"
                                     + (f"\nYour reply was: {item.get('raw', '')[:300]}"
                                        if item.get("raw") else ""),
                        )
                        emit_tool_call(s, "sql_regenerate_after_failure",
                                       {"error": str(item.get("error"))[:200]},
                                       {"success": again.get("success")})
                        if again.get("needs_clarification"):
                            clarification = again
                            continue
                        if again.get("success"):
                            ctx["items"][idx] = item = again
                    if item.get("success") and item.get("operation") == "select":
                        # High safety ceiling. The LLM that wrote the SQL
                        # decides whether to use LIMIT based on the user's
                        # question; we only cap at a level that protects
                        # against runaway memory, not at one that artificially
                        # chops legitimate list results.
                        result = _run_sql_with_recovery(item, question, s)
                        if result.get("needs_clarification"):
                            clarification = result["clarification"]
                            continue
                        emit_tool_call(s, "sql_execute",
                                       {"datasource": item.get("datasource_name"),
                                        "sql": item["sql"]},
                                       {"rowcount": result.get("rowcount"),
                                        "truncated": result.get("truncated")})
                        executed.append({"plan": item, "result": result})

        executed, source_question = _settle_sources(executed, question)
        if source_question and not clarification:
            clarification = source_question

        out = {
            "rag_strategy": plan["strategy"],
            "retrieved_context": plan["contexts"],
            "executed_queries": executed,
        }
        if clarification and not any((e["result"] or {}).get("rows") for e in executed):
            out["value_clarification"] = {
                k: clarification.get(k)
                for k in ("kind", "term", "column_id", "column", "label", "options", "source_ids")
            }
            out["value_clarification"]["question"] = question
        return out

    return run_node("retrieve",
                    "Fetching relevant context",
                    _work, state)
