"""Router node — classify intent + conditional edge function."""
from __future__ import annotations
import json
from typing import Dict, Any

from ._emit import run_node

ROUTER_PROMPT = """Classify the user's message into ONE category:
  - "read"      : asking for data, information, a lookup or an explanation
  - "analytics" : asking for aggregations, trends, comparisons or charts
  - "mutation"  : asking to insert, update, delete or change data
  - "chitchat"  : small talk, greetings, meta questions about the agent
  - "clarify"   : question is too vague or confidence below threshold

Message: "{message}"

Reply with JSON: {{"intent": "<one of above>", "reason": "<one short sentence>"}}
"""


def router(state: Dict[str, Any]) -> Dict[str, Any]:
    def _work(s):
        # Short-circuit: low reformulation confidence → clarify
        confidence = s.get("reformulation_confidence", 1.0)
        if confidence < 0.6:
            return {"intent": "clarify", "router_reason": "Reformulation confidence below threshold"}

        msg = s.get("reformulated_message") or s.get("raw_message", "")
        try:
            from agents.llm_factory import get_llm_for_role
            from llm_models.models import LLMRole
            _, llm = get_llm_for_role(LLMRole.ROUTING)
            response = llm.invoke(ROUTER_PROMPT.format(message=msg))
            raw = response.content if hasattr(response, "content") else str(response)
            parsed = _parse_json(raw)
            intent = parsed.get("intent", "read")
            if intent not in {"read", "analytics", "mutation", "chitchat", "clarify"}:
                intent = "read"
            return {"intent": intent, "router_reason": parsed.get("reason", "")}
        except Exception:
            # Fallback to keyword classification
            low = msg.lower()
            if any(k in low for k in ("delete", "remove", "update", "insert", "create ", "change ")):
                return {"intent": "mutation", "router_reason": "mutation keywords detected"}
            if any(k in low for k in ("how many", "count", "average", "chart", "trend", "compare")):
                return {"intent": "analytics", "router_reason": "aggregation keywords"}
            if any(k in low for k in ("hi ", "hello", "thanks", "thank you", "who are you")):
                return {"intent": "chitchat", "router_reason": "greeting / meta"}
            return {"intent": "read", "router_reason": "default (read)"}

    return run_node("router", "Classifying request type", _work, state)


def route_from_router(state: Dict[str, Any]) -> str:
    """Conditional edge: return the next node name based on intent."""
    intent = state.get("intent", "read")
    return {
        "read": "retrieve",
        "analytics": "retrieve",       # analytics still needs retrieval first
        "mutation": "mutation_planner",
        "chitchat": "response_generator",
        "clarify": "response_generator",
    }.get(intent, "retrieve")


def _parse_json(text: str) -> Dict[str, Any]:
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1:
        return {}
    try:
        return json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return {}
