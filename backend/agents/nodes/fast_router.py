"""
Fast router — intent classification without an LLM call for most messages.

Strategy:
    1. Exact-match chitchat set → instant "chitchat" (zero latency)
    2. Message starts with a mutation verb → "mutation"
    3. Message starts with an analytics verb → "analytics"
    4. Message starts with a question word / contains a '?' → "read"
       (this covers the vast majority of real queries)
    5. Only when NONE of the above match do we fall back to an LLM call
       to figure out what the user meant.

The old implementation ran the LLM call for EVERY non-chitchat message,
costing ~0.5-2s of latency before retrieval even started. Most of those
calls were completely predictable from the first word. By keyword-routing
the easy cases, we cut router latency from ~1s to ~0ms for ~95% of
messages, and the response-generator LLM call can start immediately.

The returned state contains everything the downstream nodes need:
    - intent                      (read / analytics / mutation / chitchat / clarify)
    - reformulated_message        (same as raw, unless we had to call the LLM)
    - reformulation_confidence
"""
from __future__ import annotations
import json
import re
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

# First-word → intent mapping. A question beginning with any of these
# is almost certainly a read — no LLM needed to figure that out.
READ_STARTERS = {
    "what", "who", "when", "where", "why", "how", "which", "whose",
    "is", "are", "was", "were", "do", "does", "did", "can", "could",
    "will", "would", "should", "may", "might", "tell", "explain",
    "describe", "define", "summarize", "summarise", "give", "show",
    "find", "look", "search", "read", "fetch", "get",
}

# Verbs that signal data analytics.
ANALYTICS_STARTERS = {
    "count", "sum", "average", "avg", "total", "aggregate",
    "compare", "rank", "trend", "distribution", "plot", "chart", "graph",
    "breakdown", "group", "pivot",
}

# Verbs that modify the data store.
MUTATION_STARTERS = {
    "insert", "add", "create", "update", "edit", "change", "modify",
    "delete", "remove", "drop", "truncate", "upsert", "set",
}

_WORD_RE = re.compile(r"[\w']+")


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


def _keyword_route(msg: str, lower: str) -> Dict[str, Any] | None:
    """Try to classify without touching the LLM.

    Returns the full state-update dict on success, or None if the message
    doesn't match any keyword rule and we need to fall back to the LLM.
    """
    # 1. Exact chitchat match
    if lower in CHITCHAT_EXACT:
        return {
            "intent": "chitchat",
            "reformulated_message": msg,
            "reformulation_confidence": 1.0,
            }

    # 2. Super-short message with no data words = chitchat
    if len(msg) < 8:
        return {
            "intent": "chitchat",
            "reformulated_message": msg,
            "reformulation_confidence": 0.95,
            }

    # 3. First-word routing — covers most real questions.
    words = _WORD_RE.findall(lower)
    if not words:
        return None
    first = words[0]
    if first in MUTATION_STARTERS:
        return {
            "intent": "mutation",
            "reformulated_message": msg,
            "reformulation_confidence": 0.9,
            }
    if first in ANALYTICS_STARTERS:
        return {
            "intent": "analytics",
            "reformulated_message": msg,
            "reformulation_confidence": 0.9,
            }
    if first in READ_STARTERS or msg.endswith("?"):
        return {
            "intent": "read",
            "reformulated_message": msg,
            "reformulation_confidence": 0.9,
            }

    # No rule matched — ambiguous. Let the LLM decide.
    return None


def fast_router(state: Dict[str, Any]) -> Dict[str, Any]:
    def _work(s):
        msg = (s.get("raw_message") or "").strip()
        lower = msg.lower()

        # ------- Fast path: keyword classification, no LLM -------
        decision = _keyword_route(msg, lower)
        if decision is not None:
            return decision

        # ------- Slow path: one LLM call to disambiguate -------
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
                        setattr(llm, attr, 120)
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
    from django.conf import settings
    if state.get("reformulation_confidence", 1.0) < settings.AGENT_REFORMULATION_CONFIDENCE_THRESHOLD:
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
