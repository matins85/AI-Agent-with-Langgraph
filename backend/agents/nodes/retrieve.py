"""Retrieve node — dispatches to hybrid RAG and executes SQL plans."""
from __future__ import annotations
from typing import Dict, Any

from ._emit import run_node, emit_tool_call
from agents.rag.hybrid import hybrid_retrieve
from agents.rag.sql import execute_sql


def retrieve(state: Dict[str, Any]) -> Dict[str, Any]:
    def _work(s):
        question = s.get("reformulated_message") or s.get("raw_message", "")
        user_id = s.get("user_id")
        plan = hybrid_retrieve(question, user_id=user_id)
        emit_tool_call(s, "hybrid_rag", {"question": question}, {"strategy": plan["strategy"]})

        # For each sql_plan, execute it if the operation is SELECT
        executed: list = []
        for ctx in plan.get("contexts", []):
            if ctx["kind"] == "sql_plan":
                for item in ctx["items"]:
                    if item.get("success") and item.get("operation") == "select":
                        # High safety ceiling. The LLM that wrote the SQL
                        # decides whether to use LIMIT based on the user's
                        # question; we only cap at a level that protects
                        # against runaway memory, not at one that artificially
                        # chops legitimate list results.
                        result = execute_sql(
                            item["datasource_id"],
                            item["sql"],
                            limit=10000,
                        )
                        emit_tool_call(s, "sql_execute",
                                       {"datasource": item.get("datasource_name"),
                                        "sql": item["sql"]},
                                       {"rowcount": result.get("rowcount"),
                                        "truncated": result.get("truncated")})
                        executed.append({"plan": item, "result": result})

        return {
            "rag_strategy": plan["strategy"],
            "retrieved_context": plan["contexts"],
            "executed_queries": executed,
        }

    return run_node("retrieve",
                    "Fetching relevant context",
                    _work, state)
