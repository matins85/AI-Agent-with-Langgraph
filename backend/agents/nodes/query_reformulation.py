"""Reformulate the user's raw message into a precise, structured query."""
from __future__ import annotations
import json
from typing import Dict, Any

from django.conf import settings
from ._emit import run_node, finish_step, emit_step


PROMPT = """You turn messy user questions into clean, standalone queries for a data agent.

Conversation history (most recent last):
{history}

User's message: "{message}"

Return JSON only:
{{
  "reformulated_query": "a precise, self-contained version of the question",
  "resolved_references": {{"term": "what it refers to", ...}},
  "ambiguities": ["only list things that are genuinely unclear"],
  "confidence": 0.0 to 1.0
}}

Rules:
- Expand pronouns ("that table", "the same query") using the history.
- Fix obvious typos and shorthand.
- Keep the user's intent verbatim — do not add scope they didn't request.
- If the message is small-talk or has no data intent, set confidence=1.0 and
  copy the message to reformulated_query unchanged.
- Confidence below 0.6 means you cannot resolve the question — the agent will
  ask the user to clarify.
"""


def query_reformulation(state: Dict[str, Any]) -> Dict[str, Any]:
    def _work(s):
        msg = s.get("raw_message", "")
        history = s.get("history", [])
        # Format history as a compact transcript
        transcript = "\n".join(f"  {h['role']}: {h['content'][:300]}" for h in history[-6:])

        try:
            from agents.llm_factory import get_llm_for_role
            from llm_models.models import LLMRole
            _, llm = get_llm_for_role(LLMRole.ROUTING)
        except RuntimeError:
            # No model available — pass the message through unchanged
            return {
                "reformulated_message": msg,
                "reformulation_confidence": 1.0,
                "resolved_references": {},
            }

        try:
            response = llm.invoke(PROMPT.format(history=transcript or "  (empty)", message=msg))
            raw = response.content if hasattr(response, "content") else str(response)
            parsed = _parse_json(raw)
        except Exception:
            parsed = {}

        return {
            "reformulated_message": parsed.get("reformulated_query", msg),
            "reformulation_confidence": float(parsed.get("confidence", 0.8)),
            "resolved_references": parsed.get("resolved_references", {}),
            "ambiguities": parsed.get("ambiguities", []),
        }

    return run_node("query_reformulation",
                    "Understanding your question",
                    _work, state)


def _parse_json(text: str) -> Dict[str, Any]:
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1:
        return {}
    try:
        return json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return {}
