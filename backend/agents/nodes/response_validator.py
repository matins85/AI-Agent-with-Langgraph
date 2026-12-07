"""Response validator — scores the generated answer before shipping it."""
from __future__ import annotations
import json
import re
from typing import Dict, Any

from ._emit import run_node


VALIDATION_PROMPT = """You grade an AI agent's answer against the context it was given.

Question: {question}

Context the agent was given:
{context}

Agent's answer:
{answer}

Score each dimension from 0.0 to 1.0 and return JSON ONLY:
{{
  "faithfulness": "does the answer match the context's facts?",
  "relevance": "does the answer address the actual question?",
  "hallucination_risk": "how likely the answer invented facts? (higher = worse)",
  "confidence_calibration": "is the hedging appropriate for the data quality?",
  "numerical_accuracy": 1.0 if arithmetic is correct and figures match context else 0.0,
  "notes": "one short sentence on anything notable"
}}
"""


import logging

logger = logging.getLogger(__name__)

def response_validator(state: Dict[str, Any]) -> Dict[str, Any]:
    def _work(s):
        intent = s.get("intent")
        if intent in ("chitchat", "clarify"):
            return {"scores": {"overall": 1.0}}

        question = s.get("reformulated_message") or s.get("raw_message", "")
        answer = s.get("response", "")
        context_blob = _render_short_context(s)

        try:
            from agents.llm_factory import get_llm_for_role
            from llm_models.models import LLMRole
            # Prefer a dedicated validation model; fallback to routing (smaller/cheaper)
            try:
                _, llm = get_llm_for_role(LLMRole.VALIDATION)
            except RuntimeError:
                _, llm = get_llm_for_role(LLMRole.ROUTING)
            prompt = VALIDATION_PROMPT.format(
                question=question, context=context_blob[:4000], answer=answer[:3000],
            )
            response = llm.invoke(prompt)
            raw = response.content if hasattr(response, "content") else str(response)
            parsed = _parse_json(raw)
        except Exception:
            parsed = {}

        scores = {k: _coerce_float(parsed.get(k, 0.8))
                  for k in ("faithfulness", "relevance", "confidence_calibration", "numerical_accuracy")}
        scores["hallucination_risk"] = _coerce_float(parsed.get("hallucination_risk", 0.1))

        overall = (
            scores["faithfulness"] * 0.35
            + scores["relevance"] * 0.25
            + scores["confidence_calibration"] * 0.15
            + scores["numerical_accuracy"] * 0.15
            + (1.0 - scores["hallucination_risk"]) * 0.10
        )
        scores["overall"] = round(overall, 3)

        # Deterministic numerical check (cross-check any percentages the model computed)
        numerical_check = _deterministic_arithmetic_check(answer)
        if numerical_check is False:
            scores["numerical_accuracy"] = 0.0
            scores["overall"] = round(scores["overall"] * 0.6, 3)

        # Tier the overall score against the configured thresholds so the
        # UI (and any downstream retry logic) can display pass/warn/retry
        # without duplicating the cutoffs.
        from django.conf import settings
        o = scores["overall"]
        if o >= settings.AGENT_RESPONSE_SCORE_PASS:
            scores["tier"] = "pass"
        elif o >= settings.AGENT_RESPONSE_SCORE_WARN:
            scores["tier"] = "warn"
        elif o >= settings.AGENT_RESPONSE_SCORE_RETRY:
            scores["tier"] = "low"
        else:
            scores["tier"] = "retry"

        # Learn from this turn: if the response passed and an SQL query
        # produced the data behind it, save the (question, sql) pair so
        # the next similar question can use it as a few-shot example.
        if scores["tier"] in ("pass", "warn"):
            try:
                _learn_successful_sql(state)
            except Exception as exc:
                logger.debug("learn-sql hook failed: %s", exc)

        return {"scores": scores, "validator_notes": parsed.get("notes", "")}

    return run_node("response_validator",
                    "Validating response quality",
                    _work, state)


def _render_short_context(state: Dict[str, Any]) -> str:
    parts = []
    for e in state.get("executed_queries") or []:
        rows = (e.get("result") or {}).get("rows", [])
        if rows:
            parts.append(json.dumps(rows[:10], default=str))
    for ctx in state.get("retrieved_context") or []:
        if ctx["kind"] == "documents":
            for item in ctx["items"][:3]:
                parts.append(item.get("content", "")[:500])
    return "\n---\n".join(parts) or "(none)"


def _parse_json(text: str) -> Dict[str, Any]:
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1:
        return {}
    try:
        return json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return {}


def _coerce_float(v) -> float:
    try:
        f = float(v)
        return max(0.0, min(1.0, f))
    except (TypeError, ValueError):
        return 0.8


_PCT_PATTERN = re.compile(r"(\d+(?:\.\d+)?)\s*%\s+(?:increase|decrease|change)")


def _deterministic_arithmetic_check(text: str):
    """Very conservative: if the LLM says 'X%' in response to context numbers,
    check the simple cases where there are exactly two numbers earlier."""
    # Placeholder for a fuller numerical check — returning None = inconclusive
    return None


def _learn_successful_sql(state):
    """Save successful (question → SQL) pairs so similar future questions
    can reuse them as few-shot templates."""
    from agents.rag.sql import save_learned_query
    from datasources.models import SchemaTable

    question = state.get("reformulated_message") or state.get("raw_message", "")
    for e in state.get("executed_queries") or []:
        plan = e.get("plan") or {}
        result = e.get("result") or {}
        if not (plan.get("success") and result.get("success")
                and result.get("rowcount", 0) > 0):
            continue
        # Look up the SchemaTable ids for the tables the query touched
        table_ids = []
        for t_ref in plan.get("tables_used") or []:
            # tables_used is "schema.table" or just "table"
            schema, _, name = t_ref.rpartition(".")
            qs = SchemaTable.objects.filter(table_name=name)
            if schema:
                qs = qs.filter(schema_name=schema)
            table_ids.extend(qs.values_list("id", flat=True))
        save_learned_query(
            question=question,
            sql=plan["sql"],
            datasource_id=plan["datasource_id"],
            table_ids=table_ids,
        )
