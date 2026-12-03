"""
Router — intent classification via the LLM, no hardcoded word lists.

Every message is classified by the ROUTING-role model, which reads the
message (and recent history) and returns one of:
    read / analytics / mutation / chitchat / clarify

We deliberately do NOT keep keyword lists ("delete"→mutation,
"how many"→analytics, etc.). Hardcoded word matching is brittle: it
misses synonyms, breaks on other languages, and can't use context. The
LLM reads intent the way a person would.

To keep this fast, point the ROUTING role at a quick model (a small
local model, or a hosted one like Groq). The prompt is tiny and the
output is a short JSON object, so a fast model answers in well under a
second. The only non-LLM shortcuts here are purely STRUCTURAL (an empty
message), never based on which words the message contains.

The returned state contains everything downstream nodes need:
    - intent                      (read / analytics / mutation / chitchat / clarify)
    - reformulated_message        (pronouns expanded, typos fixed)
    - reformulation_confidence
"""
from __future__ import annotations
import json
from typing import Dict, Any

from ._emit import run_node

import logging
import concurrent.futures as _futures

logger = logging.getLogger(__name__)

# Long-lived pool used ONLY to put a hard timeout around the routing LLM
# call. A module-level pool (not a `with` block) is deliberate: a
# context-managed pool blocks on exit until the call finishes, defeating
# the timeout. An orphaned slow call keeps running but never blocks the
# user's request.
_ROUTER_POOL = _futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="router")


def _invoke_with_timeout(llm, prompt, timeout_s):
    """Run llm.invoke(prompt); give up after timeout_s seconds."""
    return _ROUTER_POOL.submit(llm.invoke, prompt).result(timeout=timeout_s)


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
- read: asking for information, data, records, or an explanation
- analytics: aggregates, counts, trends, comparisons, rankings, charts
- mutation: changing stored data — adding, editing, or removing records
- chitchat: greeting, small talk, or a meta question about the agent itself
- clarify: too vague or ambiguous to act on

Rules:
- Judge intent from meaning, not from specific trigger words. A request
  phrased politely or indirectly still counts ("could you get rid of the
  old record" is a mutation; "what's our headcount" is analytics).
- Copy the original into "reformulated" if the message is already clear;
  otherwise expand pronouns using the history and fix obvious typos.
- For chitchat, confidence = 1.0 and reformulated = the original message.
- confidence < 0.6 means the user must clarify before you can act.
- JSON only, no prose."""

_VALID_INTENTS = {"read", "analytics", "mutation", "chitchat", "clarify"}


def fast_router(state: Dict[str, Any]) -> Dict[str, Any]:
    def _work(s):
        msg = (s.get("raw_message") or "").strip()

        # Structural-only shortcut (no word matching): an empty message
        # can't be classified — ask the user to say something.
        if not msg:
            return {
                "intent": "clarify",
                "reformulated_message": msg,
                "reformulation_confidence": 0.0,
            }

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
            # No model available — treat as a plain read so the pipeline
            # can still try to answer rather than dead-ending.
            return {
                "intent": "read",
                "reformulated_message": msg,
                "reformulation_confidence": 0.7,
            }

        from django.conf import settings
        timeout_s = float(getattr(settings, "AGENT_ROUTING_TIMEOUT_S", 8))
        try:
            response = _invoke_with_timeout(
                llm, PROMPT.format(history=transcript, message=msg), timeout_s)
            raw = response.content if hasattr(response, "content") else str(response)
            parsed = _parse_json(raw)
        except _futures.TimeoutError:
            logger.warning("Routing timed out after %ss - defaulting to read", timeout_s)
            return {
                "intent": "read",
                "reformulated_message": msg,
                "reformulation_confidence": 0.7,
            }
        except Exception:
            logger.warning("Routing call failed - defaulting to read", exc_info=True)
            parsed = {}

        intent = parsed.get("intent", "read")
        if intent not in _VALID_INTENTS:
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
