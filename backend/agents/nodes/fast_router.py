"""
Fast router — combines query reformulation + intent routing into ONE LLM call.

Replaces the previous two-step `query_reformulation` → `router` chain, saving a
full LLM round-trip per message. Also has keyword shortcuts for obvious
chitchat / greetings that skip the LLM entirely (zero-latency).

The returned state contains everything the downstream nodes need:
    - intent                      (read / analytics / mutation / chitchat / clarify)
    - reformulated_message        (pronouns expanded, typos fixed)
    - reformulation_confidence
"""
from __future__ import annotations
import json
from typing import Dict, Any

from ._emit import run_node


# Instant-reply heuristics — fire before any LLM call.
CHITCHAT_EXACT = {
    "hi", "hello", "hey", "yo", "sup", "hiya", "greetings",
    "thanks", "thank you", "thx", "ty", "cheers",
    "ok", "okay", "cool", "nice", "great",
    "bye", "goodbye", "bye bye", "cya", "see you",
    "who are you", "what are you", "what can you do", "help",
}

DATA_HINTS = (
    "data", "table", "row", "column", "database", "db", "sql",
    "show", "list", "count", "how many", "sum", "average", "trend",
    "report", "chart", "query", "find", "search", "look up",
    "update", "delete", "insert", "add", "remove", "create",
    "schema", "document", "pdf", "file", "upload",
)


PROMPT = """You classify messages for a data agent. Respond with JSON only.

Conversation history (most recent last):
{history}

User message: "{message}"

Return:
{{
  "intent": "read" | "analytics" | "mutation" | "chitchat" | "clarify",
  "reformulated": "<expand pronouns, fix typos, otherwise keep original>",
  "confidence": <0.0-1.0>
}}

Intents:
- read: asking for info, data, or an explanation
- analytics: aggregates, trends, comparisons, charts
- mutation: insert, update, delete, change data
- chitchat: greeting, small talk, meta question about the agent
- clarify: too vague to act on

Rules:
- Copy the original to "reformulated" if the message is already clear
- For chitchat, confidence = 1.0 and reformulated = original
- Confidence < 0.6 means the user must clarify
- JSON only, no prose."""


def fast_router(state: Dict[str, Any]) -> Dict[str, Any]:
    def _work(s):
        msg = (s.get("raw_message") or "").strip()
        lower = msg.lower()

        # ------- Instant paths (no LLM) -------
        if lower in CHITCHAT_EXACT or (len(msg) < 10 and not any(h in lower for h in DATA_HINTS)):
            return {
                "intent": "chitchat",
                "reformulated_message": msg,
                "reformulation_confidence": 1.0,
            }

        # ------- One combined LLM call -------
        history = s.get("history") or []
        transcript = "\n".join(
            f"  {h['role']}: {h['content'][:200]}" for h in history[-4:]
        ) or "  (empty)"

        try:
            from agents.llm_factory import get_llm_for_role
            from llm_models.models import LLMRole
            _, llm = get_llm_for_role(LLMRole.ROUTING)
            # Shrink the output budget — this is a tiny JSON, not an essay.
            for attr in ("num_predict", "max_tokens", "max_output_tokens"):
                if hasattr(llm, attr):
                    try:
                        setattr(llm, attr, 180)
                    except Exception:
                        pass
        except RuntimeError:
            # No model available — pass through as a read
            return {
                "intent": "read",
                "reformulated_message": msg,
                "reformulation_confidence": 0.7,
            }

        try:
            response = llm.invoke(PROMPT.format(history=transcript, message=msg))
            raw = response.content if hasattr(response, "content") else str(response)
            parsed = _parse_json(raw)
        except Exception:
            parsed = {}

        intent = parsed.get("intent", "read")
        if intent not in {"read", "analytics", "mutation", "chitchat", "clarify"}:
            intent = "read"

        return {
            "intent": intent,
            "reformulated_message": parsed.get("reformulated", msg),
            "reformulation_confidence": float(parsed.get("confidence", 0.85)),
        }

    return run_node("fast_router", "Understanding question", _work, state)


def route_from_fast_router(state: Dict[str, Any]) -> str:
    """Conditional edge: where to go after fast_router."""
    intent = state.get("intent", "read")
    if state.get("reformulation_confidence", 1.0) < 0.6:
        return "response_generator"  # clarification path
    return {
        "read": "retrieve",
        "analytics": "retrieve",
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
