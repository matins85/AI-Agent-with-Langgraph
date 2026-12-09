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
    """Run the call (waiting through short rate limits); give up after timeout_s."""
    from agents import llm_call
    from agents.trace import submit
    return submit(_ROUTER_POOL, llm_call.invoke, llm, prompt, "understanding").result(timeout=timeout_s)


PROMPT = """You read messages for a data agent and work out what the user wants.
Respond with JSON only.

Conversation so far (most recent last):
{history}
{previous}{waiting}
User message: "{message}"

Return:
{{
  "intent": "read" | "analytics" | "mutation" | "chitchat" | "clarify",
  "reformulated": "<the message as a complete, standalone question>",
  "subjects": ["<each distinct thing/kind of record the question involves>"],
  "filters": ["<each condition the user put on the data, in plain words>"],
  "measure": "<what to return or calculate, in plain words>",
  "breakdown": "<what the results should be grouped or compared by, in the user's words, or empty>",
  "builds_on_previous": true | false,
  "visual": {{"wanted": true | false, "kind": "<the kind of chart/graph the user asked for, in their words, or empty>"}},
  "question_for_user": "<only when intent is clarify: one short, specific question that would resolve what is unclear>",
  "reply_to_question": "answer" | "follow_up" | "new_request" | "none",
  "picked": ["<when the message answers by choosing from options the assistant listed: each chosen option, copied exactly as listed>"],
  "confidence": <0.0-1.0>
}}

Intents:
- read: asking for information, data, records, or an explanation
- analytics: aggregates, counts, trends, comparisons, rankings, charts
- mutation: the user wants you to MAKE a change — add new records, edit
  existing ones, or remove them, in their data or in the app's own items
  (uploaded documents, connected data sources, conversations). An
  instruction or request to make such a change counts however it is
  phrased; asking ABOUT data (even about changes that happened) is read
- chitchat: greeting, small talk, or a meta question about the agent itself
- clarify: too vague or ambiguous to act on even with the conversation

Rules:
- Judge from meaning, not from specific trigger words.
- "reply_to_question": if the assistant's last message asked the user
  something (to clarify, to pick an option, to give a missing value),
  decide from the MEANING of the new message what it is — never from its
  length or position:
    answer      = it gives what was asked (a choice, a value, an
                  explanation of what they meant), even partly;
    follow_up   = it responds to the question but asks something about
                  it or the options (still about the same request);
    new_request = it leaves that question and asks or instructs
                  something else;
    none        = the assistant didn't ask anything.
  For answer: combine it with the user's earlier request into one
  complete request in "reformulated" and keep that request's intent
  (e.g. a change request stays a change request). For new_request:
  handle the message on its own terms and do not mix the unanswered
  question into it. For follow_up: work out what they now want, using
  the earlier request as context.
- "reformulated" must make sense on its own: replace references to earlier
  turns (pronouns, picks from a list shown earlier, "the same but…" style requests) with
  what they refer to, using the conversation and the previous answer. Fix
  obvious typos. Keep the user's own terms for things.
- "subjects": list every separate thing involved, so each can be looked up
  (a question that links three different kinds of records has three
  subjects). Use the user's words.
- "breakdown": when the user compares or ranks GROUPS or KINDS of something,
  name the grouping exactly as they did (not the individual records inside
  those groups). Empty when nothing is being compared.
- "visual": wanted=true when the user asks to SEE the result as a chart,
  graph, plot or visual of any kind (in any wording or language); put the
  kind they named in "kind" exactly as they said it (empty if they didn't
  name one).
- "builds_on_previous": true when the message narrows, extends or reuses
  the previous answer's results.
- For chitchat: confidence = 1.0, reformulated = the original, empty lists.
- confidence < 0.6 only when the request can't be understood even with the
  conversation.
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

        from django.conf import settings
        turns = int(getattr(settings, "AGENT_HISTORY_TURNS", 6))
        history = [h for h in (s.get("history") or [])]
        if history and history[-1].get("role") == "user" and history[-1].get("content") == msg:
            history = history[:-1]   # the current message is passed separately
        transcript = "\n".join(
            f"  {h['role']}: {_clip(h.get('content') or '', 500 if h['role'] == 'user' else 700)}"
            for h in history[-turns:]
        ) or "  (empty)"
        recent = [{"role": h.get("role"), "text": _clip(h.get("content") or "", 400)}
                  for h in history[-int(getattr(settings, "AGENT_PLAN_HISTORY_TURNS", 4)):]]
        prev = _previous_answer(s.get("conversation_id"), s.get("message_id"))
        previous_block = ""
        if prev:
            previous_block = (
                "\nThe previous answer was based on this data lookup "
                f"(source: {prev['source']}; tables: {', '.join(prev['tables']) or '-'}; "
                f"rows found: {prev['rows']}).\n"
                f"Lookup used: {_clip(prev['query'], 600)}\n"
            )

        waiting = s.get("pending_clarification") or {}
        waiting_block = ""
        if waiting.get("asked"):
            earlier = (waiting.get("pending") or {}).get("question") or ""
            waiting_block = (
                "\nThe assistant is waiting for an answer to this question it asked:\n"
                f"{_clip(waiting['asked'], 900)}\n"
                + (f"(It asked this about the user's earlier request: \"{_clip(earlier, 400)}\")\n"
                   if earlier else "")
            )

        try:
            from agents.llm_factory import get_llm_for_role
            from llm_models.models import LLMRole
            _, llm = get_llm_for_role(LLMRole.ROUTING)
            llm = _with_output_cap(llm, int(getattr(settings, "AGENT_ROUTING_MAX_TOKENS", 700)))
        except RuntimeError:
            # No model available — treat as a plain read so the pipeline
            # can still try to answer rather than dead-ending.
            return {
                "intent": "read",
                "reformulated_message": msg,
                "reformulation_confidence": 0.7,
                "question_plan": {"recent": recent},
            }

        timeout_s = float(getattr(settings, "AGENT_ROUTING_TIMEOUT_S", 8))
        try:
            response = _invoke_with_timeout(
                llm, PROMPT.format(history=transcript, previous=previous_block,
                              waiting=waiting_block, message=msg),
                timeout_s)
            raw = response.content if hasattr(response, "content") else str(response)
            parsed = _parse_json(raw)
        except _futures.TimeoutError:
            logger.warning("Routing timed out after %ss - defaulting to read", timeout_s)
            from agents.trace import note
            note(f"understanding: TIMED OUT after {timeout_s}s - question used as typed, no breakdown")
            return {
                "intent": "read",
                "reformulated_message": msg,
                "reformulation_confidence": 0.7,
                "question_plan": {"recent": recent},
            }
        except Exception:
            logger.warning("Routing call failed - defaulting to read", exc_info=True)
            from agents.trace import note
            note("understanding: FAILED - question used as typed, no breakdown")
            parsed = {}

        intent = parsed.get("intent", "read")
        if intent not in _VALID_INTENTS:
            intent = "read"

        def _list(v):
            return [str(x).strip() for x in (v or []) if str(x).strip()][:8] \
                if isinstance(v, list) else []
        plan = {
            "subjects": _list(parsed.get("subjects")),
            "filters": _list(parsed.get("filters")),
            "measure": str(parsed.get("measure") or "").strip(),
            "breakdown": str(parsed.get("breakdown") or "").strip(),
            "visual": {
                "wanted": bool((parsed.get("visual") or {}).get("wanted"))
                if isinstance(parsed.get("visual"), dict) else False,
                "kind": str((parsed.get("visual") or {}).get("kind") or "").strip()
                if isinstance(parsed.get("visual"), dict) else "",
            },
            "builds_on_previous": bool(parsed.get("builds_on_previous")) and bool(prev),
            "previous": prev if (parsed.get("builds_on_previous") and prev) else None,
            "recent": recent,
            "question_for_user": str(parsed.get("question_for_user") or "").strip(),
        }
        from agents.trace import note
        note(f"understood: intent={intent}; subjects={plan['subjects']}; "
             f"breakdown={plan['breakdown']!r}; builds_on_previous={plan['builds_on_previous']}; "
             f"visual={plan['visual']}")
        reply_kind = str(parsed.get("reply_to_question") or "none").strip().lower()
        if reply_kind not in ("answer", "follow_up", "new_request", "none"):
            reply_kind = "none"
        plan["reply_to_question"] = reply_kind
        extra = {}
        if waiting and parsed:   # no decision (model failed) -> question stays open
            extra = _settle_waiting(s, waiting, reply_kind, parsed.get("picked"), msg, plan)
        reformulated = (parsed.get("reformulated") or msg).strip()
        resumed = extra.get("resumed_clarification") or {}
        if resumed.get("values"):
            # Make the exact chosen values visible to the query writer.
            from agents.clarification import question_with_answer
            reformulated = question_with_answer({**resumed, "question": reformulated})
        try:
            conf = float(parsed.get("confidence", 0.85))
        except (TypeError, ValueError):
            conf = 0.85
        return {
            "intent": intent,
            "reformulated_message": reformulated,
            "reformulation_confidence": conf,
            "question_plan": plan,
            **extra,
        }

    return run_node("fast_router", "Understanding question", _work, state)


def _settle_waiting(s, waiting, reply_kind, picked, msg, plan) -> Dict[str, Any]:
    """Close the question the agent was waiting on, as the model decided."""
    from agents.trace import note
    picked = [str(x) for x in picked] if isinstance(picked, list) else []
    try:
        from django.contrib.auth import get_user_model
        from agents.clarification import finalize_pending
        user = get_user_model().objects.filter(pk=s.get("user_id")).first()
        resumed = finalize_pending(waiting, reply_kind, picked, msg, user,
                                   carry_to_message_id=s.get("message_id"))
    except Exception:
        logger.warning("Could not settle the waiting question", exc_info=True)
        return {}
    note(f"reply to the agent's question: {reply_kind}"
         + (f"; picked={picked}" if picked else ""))
    if not resumed:
        return {}
    out = {"resumed_clarification": resumed}
    if resumed.get("datasource_ids"):
        out["datasource_ids"] = resumed["datasource_ids"]
    return out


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


def _clip(text: str, n: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 1] + "…"


def _with_output_cap(llm, cap: int):
    """A COPY of the model with a reply-length cap (the model object is
    shared, so it must never be modified in place). The cap is generous:
    "thinking" models spend part of it reasoning before the JSON."""
    update = {}
    for attr in ("num_predict", "max_tokens", "max_output_tokens"):
        if hasattr(llm, attr):
            update[attr] = cap
    if not update:
        return llm
    try:
        return llm.model_copy(update=update)
    except Exception:
        return llm


def _previous_answer(conversation_id, exclude_message_id=None):
    """What data the last answer in this conversation came from."""
    if not conversation_id:
        return None
    try:
        from conversations.models import Message, MessageRole
        last = (Message.objects.filter(conversation_id=conversation_id, role=MessageRole.ASSISTANT)
                .exclude(pk=exclude_message_id).exclude(content="")
                .order_by("-created_at").first())
        if not last:
            return None
        for src in last.sources or []:
            if isinstance(src, dict) and src.get("kind") == "database" and src.get("query"):
                return {
                    "question": last.original_query or "",
                    "query": src.get("query") or "",
                    "source": src.get("datasource_name") or "",
                    "datasource_id": src.get("datasource_id"),
                    "tables": [str(t) for t in (src.get("tables") or [])][:6],
                    "rows": src.get("rowcount"),
                }
    except Exception:
        logger.debug("previous answer lookup failed", exc_info=True)
    return None
