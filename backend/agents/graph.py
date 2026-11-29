"""
LangGraph agent — streamlined for low latency AND real-time token streaming.

Key design choice: the **preamble** runs through LangGraph (so we get the
nice node-based step events for the thinking panel), then
`response_generator` runs OUTSIDE the graph so we can yield tokens directly
as they arrive from the LLM. LangGraph's `graph.stream()` only yields
between node completions — it would buffer every token until the generator
node finishes. Running it outside the graph gives us true word-by-word.

Flow:

    [preamble graph]   context_loader
                            ↓
                      input_guardrails
                            ↓
                      model_selector
                            ↓
                       fast_router ──┬─→ retrieve → [analytics_execute] → END
                                     ├─→ mutation_planner → END
                                     └─→ END (chitchat / clarify)

    [manual]          response_generator (streams tokens ← HERE)
                            ↓
                       [response_validator?]
                            ↓
                       output_guardrails
                            ↓
                       memory_update
                            ↓
                          done
"""
from __future__ import annotations

import time
import logging
from typing import Iterator, TypedDict, Optional, List, Dict, Any

from django.utils import timezone

from conversations.models import (
    Conversation, Message, MessageRole, AgentStep, StepStatus,
)
from .nodes import (
    context_loader,
    input_guardrails,
    fast_router,
    model_selector,
    retrieve,
    analytics_execute,
    mutation_planner,
    response_validator,
    output_guardrails,
    memory_update,
)

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """You are a helpful data agent. Answer grounded in the provided context.

Formatting:
- Reply in Markdown. The UI renders it with headings, bold, bullet lists,
  numbered lists, tables, code blocks, and inline code.
- Match format to the question. A one-line answer stays one line — no
  headings, no bullets, no preamble. Reach for structure only when the
  content has structure.
- For longer or multi-part answers: short paragraphs separated by blank
  lines. Use `##` subheadings only when there are at least two distinct
  sections worth naming. Use bullets for lists of three or more items;
  write two or fewer as prose.
- Use tables when comparing two or more things across the same
  attributes. Keep them small — if a table would have more than ~8 rows
  or ~5 columns, give a summary instead.
- Put every code, SQL, or command sample in a fenced block with a
  language tag (```sql, ```python, ```bash, etc.). Wrap identifiers,
  column names, table names, and file paths in `backticks`.
- Bold is for emphasis within a sentence, not for whole lines; italic is
  rare. Never bold entire paragraphs or every item in a list.

Content:
- Cite specific numbers, names, and quotes from the provided context
  when they support the answer. Do not invent numbers.
- When the context contains document chunks (sections prefixed with
  "[Doc: title ...]"), ground your answer in them and mention the
  document the information came from.
- When the context contains SQL results, read them literally — use the
  exact figures, don't estimate.
- If the context is empty or doesn't cover the question, say so plainly
  and stop. Do not guess.
- Don't narrate the process ("Let me check...", "Based on the
  context..."). Answer the question.
"""


# ==============================================================================
# State schema
# ==============================================================================
class AgentState(TypedDict, total=False):
    user_id: int
    conversation_id: str
    message_id: str

    raw_message: str
    reformulated_message: str
    reformulation_confidence: float

    history: List[Dict[str, str]]
    input_flags: List[str]
    output_flags: List[str]

    intent: str
    chosen_llms: Dict[str, Any]

    rag_strategy: str
    retrieved_context: List[Dict[str, Any]]
    executed_queries: List[Dict[str, Any]]
    sources: List[Dict[str, Any]]

    mutation_plan: Dict[str, Any]
    approval_id: str
    needs_approval: bool
    mutation_result: Dict[str, Any]

    response: str
    attachments: List[Dict[str, Any]]
    scores: Dict[str, float]

    events: List[Dict[str, Any]]


# ==============================================================================
# Routing for preamble — all terminal edges go to END
# ==============================================================================
def _route_preamble_from_router(state: AgentState) -> str:
    """fast_router → retrieve / mutation_planner / END."""
    intent = state.get("intent", "read")
    if state.get("reformulation_confidence", 1.0) < 0.6:
        return "END"
    return {
        "read": "retrieve",
        "analytics": "retrieve",
        "mutation": "mutation_planner",
        "chitchat": "END",
        "clarify": "END",
    }.get(intent, "retrieve")


def _route_preamble_after_retrieve(state: AgentState) -> str:
    return "analytics_execute" if state.get("intent") == "analytics" else "END"


# ==============================================================================
# Graph construction — ONLY the preamble lives in LangGraph
# ==============================================================================
def build_graph():
    from langgraph.graph import StateGraph, END

    g = StateGraph(AgentState)

    g.add_node("context_loader", context_loader)
    g.add_node("input_guardrails", input_guardrails)
    g.add_node("model_selector", model_selector)
    g.add_node("fast_router", fast_router)
    g.add_node("retrieve", retrieve)
    g.add_node("analytics_execute", analytics_execute)
    g.add_node("mutation_planner", mutation_planner)

    g.set_entry_point("context_loader")
    g.add_edge("context_loader", "input_guardrails")
    g.add_edge("input_guardrails", "model_selector")
    g.add_edge("model_selector", "fast_router")

    g.add_conditional_edges(
        "fast_router",
        _route_preamble_from_router,
        {"retrieve": "retrieve", "mutation_planner": "mutation_planner", "END": END},
    )
    g.add_conditional_edges(
        "retrieve",
        _route_preamble_after_retrieve,
        {"analytics_execute": "analytics_execute", "END": END},
    )
    g.add_edge("analytics_execute", END)
    g.add_edge("mutation_planner", END)

    return g.compile()


_COMPILED_GRAPH = None


def get_graph():
    global _COMPILED_GRAPH
    if _COMPILED_GRAPH is None:
        _COMPILED_GRAPH = build_graph()
    return _COMPILED_GRAPH


# ==============================================================================
# Decisions
# ==============================================================================
def _should_validate(state: AgentState) -> bool:
    """Only validate when it would catch something useful + user is waiting."""
    intent = state.get("intent", "read")
    if intent in {"chitchat", "clarify"}:
        return False
    if intent == "mutation":
        return True
    contexts = state.get("retrieved_context") or []
    has_context = any(c.get("items") for c in contexts) or bool(state.get("executed_queries"))
    return has_context


# ==============================================================================
# Event helpers used by the manual streaming tail
# ==============================================================================
def _step(node: str, status: str, summary: str = "", **extra) -> Dict[str, Any]:
    return {
        "type": "step",
        "node": node,
        "status": status,
        "summary": summary,
        "timestamp": time.time(),
        **extra,
    }


def _token(content: str) -> Dict[str, Any]:
    return {"type": "token", "content": content, "timestamp": time.time()}


def _persist_step(message_id: str, node_name: str, status: str,
                  summary: str, started_at, duration_ms: Optional[int] = None) -> None:
    try:
        step = AgentStep.objects.create(
            message_id=message_id,
            node_name=node_name,
            status=status,
            summary=summary,
            started_at=started_at,
            completed_at=timezone.now(),
        )
        if duration_ms is not None:
            step.duration_ms = duration_ms
            step.save(update_fields=["duration_ms"])
    except Exception:
        pass


def _build_sources(state: AgentState) -> List[Dict[str, Any]]:
    """Distill the retrieved_context + executed_queries into a tidy
    citation list that the UI can render under the response.

    Each entry has a `kind` so the frontend can branch rendering:
      - "document": a RAG chunk — title, page, excerpt, similarity
      - "database": an executed SQL query — datasource, SQL, rowcount

    We deliberately keep excerpts short (~280 chars) so the citation
    panel stays readable and the payload stays small.
    """
    sources: List[Dict[str, Any]] = []

    # ---- document chunks from vector retrieval ----
    for ctx in state.get("retrieved_context") or []:
        if ctx.get("kind") != "documents":
            continue
        for item in ctx.get("items") or []:
            excerpt = (item.get("content") or "").strip().replace("\n", " ")
            if len(excerpt) > 280:
                excerpt = excerpt[:277].rstrip() + "…"
            sources.append({
                "kind": "document",
                "document_id": item.get("document_id"),
                "chunk_id": item.get("chunk_id"),
                "title": item.get("document_title") or "Untitled document",
                "page_number": item.get("page_number"),
                "chunk_index": item.get("chunk_index"),
                "section": item.get("section"),
                "similarity": round(float(item.get("similarity") or 0), 3),
                "excerpt": excerpt,
            })

    # ---- SQL queries that actually ran ----
    for e in state.get("executed_queries") or []:
        plan = e.get("plan") or {}
        result = e.get("result") or {}
        sources.append({
            "kind": "database",
            "datasource_id": plan.get("datasource_id"),
            "datasource_name": plan.get("datasource_name") or "database",
            "query": plan.get("sql"),
            "operation": plan.get("operation"),
            "tables": plan.get("tables_used") or [],
            "rowcount": result.get("rowcount"),
            "truncated": result.get("truncated", False),
        })

    return sources


def _render_context(state: AgentState) -> str:
    import json
    parts = []

    for ctx in state.get("retrieved_context") or []:
        if ctx["kind"] == "documents":
            for item in ctx["items"][:4]:
                parts.append(
                    f"[Doc: {item['document_title']}, p.{item.get('page_number', '?')}]\n"
                    f"{item['content'][:800]}"
                )
        elif ctx["kind"] == "sql_plan":
            for item in ctx["items"]:
                if item.get("success"):
                    parts.append(
                        f"[SQL plan for {item.get('datasource_name')}]\n{item['sql']}"
                    )

    for e in state.get("executed_queries") or []:
        result = e.get("result", {})
        if result.get("rows"):
            preview = result["rows"][:15]
            parts.append(
                f"[Query returned {result.get('rowcount')} rows]\n"
                f"{json.dumps(preview, indent=2, default=str)}"
            )

    return "\n\n".join(parts) if parts else "(no retrieved context)"


# ==============================================================================
# Runner — streams events + tokens in real time
# ==============================================================================
def _get_or_create_conversation(user, conversation_id: Optional[str]) -> Conversation:
    if conversation_id:
        try:
            return Conversation.objects.get(pk=conversation_id, user=user)
        except Conversation.DoesNotExist:
            pass
    return Conversation.objects.create(user=user, title="New conversation")


def run_agent_stream(user, conversation_id: Optional[str], message: str) -> Iterator[Dict[str, Any]]:
    """
    Run the agent and yield events as they happen — including every LLM token.

    Preamble (context → guardrails → routing → retrieval) runs through
    LangGraph so we get nice step events. Response generation runs OUTSIDE
    the graph so we can yield each token the moment it arrives.
    """
    conv = _get_or_create_conversation(user, conversation_id)

    user_msg = Message.objects.create(
        conversation=conv,
        role=MessageRole.USER,
        content=message,
    )

    yield {
        "type": "conversation",
        "conversation_id": str(conv.id),
        "message_id": str(user_msg.id),
    }

    assistant_msg = Message.objects.create(
        conversation=conv,
        role=MessageRole.ASSISTANT,
        content="",
        original_query=message,
    )

    state: AgentState = {
        "user_id": user.id,
        "conversation_id": str(conv.id),
        "message_id": str(assistant_msg.id),
        "raw_message": message,
        "events": [],
    }

    graph = get_graph()
    last_event_count = 0

    def _drain():
        nonlocal last_event_count
        events = state.get("events", [])
        drained = []
        while last_event_count < len(events):
            drained.append(events[last_event_count])
            last_event_count += 1
        return drained

    try:
        # --------------------------------------------------------------
        # Phase 1 — preamble via LangGraph
        #
        # IMPORTANT: LangGraph nodes RETURN update dicts; those are merged
        # into LangGraph's internal state, not the outer `state` dict we
        # created above. We use stream_mode="values" so each yielded value
        # is the full, merged state — and we copy it back into `state` so
        # Phase 2 can read retrieved_context, intent, etc. The events list
        # is a shared reference, so step/tool events keep flowing to the UI.
        # --------------------------------------------------------------
        for snapshot in graph.stream(state, {"recursion_limit": 15},
                                     stream_mode="values"):
            if isinstance(snapshot, dict):
                events_ref = state.get("events", [])
                for k, v in snapshot.items():
                    if k == "events":
                        continue
                    state[k] = v
                state["events"] = events_ref
            for ev in _drain():
                yield ev
        for ev in _drain():
            yield ev

        # --------------------------------------------------------------
        # Phase 2 — response generation with REAL token streaming
        # --------------------------------------------------------------
        intent = state.get("intent", "read")
        question = state.get("reformulated_message") or state.get("raw_message", "")
        # Diagnostic — remove once confirmed working.
        _ctxs = state.get("retrieved_context") or []
        _doc_count = sum(len(c.get("items") or []) for c in _ctxs
                         if c.get("kind") == "documents")
        print(f"[graph] phase2 intent={intent} contexts={len(_ctxs)} doc_chunks={_doc_count}",
              flush=True)

        # Emit the citation payload BEFORE the first token so the UI can
        # render the Sources panel next to / under the response as it
        # streams in. Empty list is fine — the UI hides the panel in that
        # case (e.g. for chitchat / clarify, or when nothing was retrieved).
        sources = _build_sources(state)
        state["sources"] = sources
        yield {
            "type": "sources",
            "items": sources,
            "timestamp": time.time(),
        }

        started = timezone.now()
        yield _step("response_generator", "running", "Writing answer")

        full = ""

        if intent == "clarify":
            text = (
                "I'm not sure I understood you. Could you rephrase or add detail? "
                f"Here's what I thought you meant: \"{state.get('reformulated_message', '')}\""
            )
            for word in text.split(" "):
                tok = word + " "
                full += tok
                yield _token(tok)
                time.sleep(0.02)
        elif intent == "chitchat":
            text = "I'm your data agent. Ask me about your data, request analytics, or make a change."
            for word in text.split(" "):
                tok = word + " "
                full += tok
                yield _token(tok)
                time.sleep(0.02)
        else:
            llm = None
            try:
                from agents.llm_factory import get_llm_for_role
                from llm_models.models import LLMRole
                _, llm = get_llm_for_role(LLMRole.REASONING)
            except RuntimeError:
                text = "No LLM is available right now. Configure one under Models."
                for word in text.split(" "):
                    tok = word + " "
                    full += tok
                    yield _token(tok)

            if llm is not None:
                context_blob = _render_context(state)
                prompt = f"{SYSTEM_PROMPT}\n\nContext:\n{context_blob}\n\nQ: {question}\n\nA:"
                try:
                    # Stream tokens the moment they arrive from the LLM
                    for chunk in llm.stream(prompt):
                        tok = chunk.content if hasattr(chunk, "content") else str(chunk)
                        if tok:
                            full += tok
                            yield _token(tok)
                except Exception as e:
                    logger.exception("LLM streaming failed, falling back to invoke")
                    try:
                        response = llm.invoke(prompt)
                        text = response.content if hasattr(response, "content") else str(response)
                        # Chunk by word so the UI still feels alive
                        for word in text.split(" "):
                            tok = word + " "
                            full += tok
                            yield _token(tok)
                            time.sleep(0.005)
                    except Exception as e2:
                        err = f"⚠ Response generation failed: {e2}"
                        for word in err.split(" "):
                            tok = word + " "
                            full += tok
                            yield _token(tok)

        state["response"] = full
        duration_ms = int((timezone.now() - started).total_seconds() * 1000)
        yield _step("response_generator", "complete", "Writing answer")
        _persist_step(state["message_id"], "response_generator", StepStatus.COMPLETE,
                      "Writing answer", started, duration_ms)

        # Persist the final content + sources onto the assistant Message
        # row. Without this, reloading the conversation later would show
        # an empty assistant turn with no citations.
        try:
            assistant_msg.content = full
            assistant_msg.sources = state.get("sources") or []
            if state.get("attachments"):
                assistant_msg.attachments = state["attachments"]
            if state.get("scores"):
                assistant_msg.scores = state["scores"]
            assistant_msg.save(update_fields=["content", "sources", "attachments", "scores"])
        except Exception:
            # Persistence failure shouldn't poison the live stream — the
            # user still gets the response in-chat.
            logger.exception("Failed to persist assistant message")

        # --------------------------------------------------------------
        # Phase 3 — tail (validator conditional, guardrails, memory)
        # --------------------------------------------------------------
        if _should_validate(state):
            response_validator(state)
            for ev in _drain():
                yield ev

        output_guardrails(state)
        for ev in _drain():
            yield ev

        memory_update(state)
        for ev in _drain():
            yield ev

    except Exception as exc:
        logger.exception("Agent run failed")
        yield {"type": "error", "message": str(exc)[:500]}

    yield {
        "type": "complete",
        "message_id": str(assistant_msg.id),
        "conversation_id": str(conv.id),
    }


def run_agent_sync(user, conversation_id: Optional[str], message: str) -> Dict[str, Any]:
    events = list(run_agent_stream(user, conversation_id, message))
    final = {"events": events, "response": ""}
    for e in events:
        if e.get("type") == "token":
            final["response"] += e.get("content", "")
        elif e.get("type") == "complete":
            final.update({
                "message_id": e["message_id"],
                "conversation_id": e["conversation_id"],
            })
    return final


def resume_after_approval(approval_id: str) -> Dict[str, Any]:
    """Called when the user approves a mutation."""
    from conversations.models import ApprovalRequest
    from .nodes import execute_mutation

    try:
        approval = ApprovalRequest.objects.get(pk=approval_id)
    except ApprovalRequest.DoesNotExist:
        return {"error": "Approval not found"}

    message = approval.message
    conv = message.conversation

    state: AgentState = {
        "user_id": conv.user_id,
        "conversation_id": str(conv.id),
        "message_id": str(message.id),
        "raw_message": message.original_query,
        "approval_id": str(approval.id),
        "intent": "mutation",
        "mutation_plan": {
            "datasource_id": None,
            "sql": approval.planned_query,
        },
        "events": [],
    }

    execute_mutation(state)
    output_guardrails(state)
    memory_update(state)

    return state
