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
from django.conf import settings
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

SYSTEM_PROMPT = """You are a helpful data agent. You answer the user like a
knowledgeable human analyst would — in plain language, never like a database.

Talk like a person, not a database (MOST IMPORTANT):
- NEVER write SQL, column names, table names, field names, filter
  conditions, or datasource names in your answer. Not in backticks,
  not in code blocks, not in prose, not in headings.
- Translate every technical detail into plain English. The user does
  NOT know or care what the underlying columns or filters are called —
  they care about the real-world thing those represent. Describe the
  result, not the mechanism that produced it.
    WRONG: a title that states a filter condition in field = value form
    RIGHT: a plain title describing what the rows are
    WRONG: "the remaining records have <some_field> = '<some_value>'"
    RIGHT: say what those remaining items are, in everyday words
    WRONG: "grouped by <field_a> and ordered by <field_b>"
    RIGHT: describe the grouping in ordinary language
- If you catch yourself about to write a word with an underscore in it
  (a raw field name), stop — say it in normal words instead.
- Never explain HOW you got the answer or what query/filter was used.
  The sources panel below the message already shows that to anyone who
  wants the technical detail. Your job is the ANSWER, in human words.

Formatting:
- Reply in Markdown. The UI renders headings, bold, lists, and tables.
- Match format to the question. A one-line answer stays one line — no
  headings, no bullets, no preamble. Reach for structure only when the
  content has structure.
- Use a table when showing rows of data with the same fields. Give the
  columns friendly, human headers in everyday words — never the raw
  field names from the data. For a long result, show a reasonable
  sample and say how many there are in total.
- For longer answers: short paragraphs separated by blank lines. Use
  `##` subheadings only when there are at least two distinct sections.
- Bold is for emphasis within a sentence, not whole lines.

Answering comparisons, rankings and "which is best" questions:
- Open with the direct answer in one sentence (the winner, and by how much).
- Then show ALL the groups in a small table: one row per group, a column for
  each measure the user asked about, plus how many records each is based on.
  Sort best first.
- Say in one plain sentence how "better" was judged when there are several
  measures (e.g. which one decided it, or how they were weighed).
- If a measure is the same for every group, say it doesn't separate them
  and that how it was counted may need checking — don't present it as a
  finding.
- If a group is based on very few records, say so (it's less reliable).

Identifiers:
- Never show internal ids or codes (long strings of letters and digits,
  hashes, uuids). Use the readable name from the data. If the data only
  gives an id, describe it in general terms (e.g. "one of the records") and say a
  readable name isn't available.

Grounding rules (non-negotiable):
- Cite specific numbers and names from the provided context when they
  support the answer. Do not invent numbers.
- If the context is empty or doesn't cover the question, say so plainly
  and stop. Do not guess.
- Don't narrate the process ("Let me check...", "Based on the
  context...", "The query returns..."). Just answer.

When the context tells you the user needs to pick something (the
retrieve step surfaced a list of candidates for a mutation they asked
about): present the candidates clearly as a numbered list or small table
with friendly labels, and ask which one they want, naming the specific
action the user asked about — all in plain language.
"""


# ==============================================================================
# State schema
# ==============================================================================
from common.jsonsafe import to_json_safe
from agents.trace import note as _trace_note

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
    models_used: List[Dict[str, Any]]

    mutation_plan: Dict[str, Any]
    approval_id: str
    needs_approval: bool
    needs_clarification: bool
    datasource_ids: Optional[List[str]]
    document_ids: Optional[List[str]]
    value_clarification: Dict[str, Any]
    question_plan: Dict[str, Any]
    resumed_clarification: Dict[str, Any]
    pending_clarification: Dict[str, Any]
    clarification_reason: str
    clarification_candidates: List[Dict[str, Any]]
    clarification_target_type: str
    clarification_action: str
    mutation_result: Dict[str, Any]

    response: str
    attachments: List[Dict[str, Any]]
    scores: Dict[str, float]

    events: List[Dict[str, Any]]


# ==============================================================================
# Routing for preamble — all terminal edges go to END
# ==============================================================================
def _route_preamble_from_router(state: AgentState) -> str:
    """fast_router → retrieve / END.

    Mutations ALSO go through retrieve now — the mutation planner needs
    context (the user's documents list, or the candidate rows in SQL)
    to handle vague requests like "delete a document" by showing the
    candidates instead of guessing at an id.
    """
    intent = state.get("intent", "read")
    from django.conf import settings as _settings
    if state.get("reformulation_confidence", 1.0) < _settings.AGENT_REFORMULATION_CONFIDENCE_THRESHOLD:
        return "END"
    return {
        "read": "retrieve",
        "analytics": "retrieve",
        # Change requests go straight to the planner: it looks up its own
        # candidates and writes its own change query. Running the read
        # pipeline first made it answer like a question.
        "mutation": "mutation_planner",
        "chitchat": "END",
        "clarify": "END",
    }.get(intent, "retrieve")


def _route_preamble_after_retrieve(state: AgentState) -> str:
    intent = state.get("intent", "read")
    if intent == "analytics" or ((state.get("question_plan") or {}).get("visual") or {}).get("wanted"):
        return "analytics_execute"
    if intent == "mutation":
        return "mutation_planner"
    return "END"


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
        {"retrieve": "retrieve",
            "mutation_planner": "mutation_planner", "END": END},
    )
    g.add_conditional_edges(
        "retrieve",
        _route_preamble_after_retrieve,
        {
            "analytics_execute": "analytics_execute",
            "mutation_planner": "mutation_planner",
            "END": END,
        },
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


def _build_models_used(state: AgentState) -> List[Dict[str, Any]]:
    """Which LLMs actually ran for this turn, based on chosen_llms and
    which code paths fired. We include only roles that could have run
    given the intent, so the user sees "Reasoning + Embedding" for a
    normal RAG read — not the whole stack."""
    from llm_models.models import LLMRole
    chosen = state.get("chosen_llms") or {}
    intent = state.get("intent", "read")
    used_roles = set()

    # Response generator always runs for non-canned intents
    if intent not in ("chitchat", "clarify"):
        used_roles.add(LLMRole.REASONING)
    # Retrieve ran: embedding + maybe SQL
    if state.get("retrieved_context"):
        used_roles.add(LLMRole.EMBEDDING)
        for ctx in state["retrieved_context"]:
            if ctx.get("kind") == "sql_plan" and (ctx.get("items") or []):
                used_roles.add(LLMRole.SQL)
    # Fast router only used the LLM when keyword routing wasn't confident
    if state.get("reformulation_confidence", 1.0) < 0.95 and intent != "chitchat":
        # Keyword router returns 0.9-1.0 for its decisions; lower = LLM was used
        if LLMRole.ROUTING in chosen:
            used_roles.add(LLMRole.ROUTING)
    # Mutation classifier always runs ROUTING when the planner fired
    if state.get("needs_approval") or state.get("needs_clarification"):
        used_roles.add(LLMRole.ROUTING)
    # Scores present → validator ran
    if state.get("scores"):
        used_roles.add(LLMRole.VALIDATION)

    out = []
    for role in used_roles:
        info = chosen.get(role)
        if info:
            out.append({
                "role": role,
                "name": info.get("name"),
                "model_id": info.get("model_id"),
                "provider": info.get("provider"),
            })
    # For embedding, chosen_llms doesn't include it (model_selector doesn't
    # pick embedding) — fetch directly so it shows in the UI.
    if LLMRole.EMBEDDING in used_roles and LLMRole.EMBEDDING not in {m["role"] for m in out}:
        try:
            from llm_models.models import LLMModel
            emb = LLMModel.objects.filter(role=LLMRole.EMBEDDING, is_active=True).order_by("priority").first()
            if emb:
                out.append({"role": LLMRole.EMBEDDING, "name": emb.name,
                            "model_id": emb.model_id, "provider": emb.provider})
        except Exception:
            pass
    return out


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


def _estimate_tokens(text: str) -> int:
    """Approximate token count. Uses tiktoken when available (accurate for
    OpenAI/Groq-style tokenizers), else a conservative char heuristic."""
    if not text:
        return 0
    try:
        import tiktoken
        return len(tiktoken.get_encoding("cl100k_base").encode(text))
    except Exception:
        # ~3.5 chars/token is conservative — overestimates slightly, which
        # is the safe direction (we'd rather trim a bit more than overflow).
        return int(len(text) / 3.5) + 1


def _budget_context(context_blob: str, model, system_prompt: str,
                    question: str, reserve_response: int = 1024) -> str:
    """Trim the retrieved context so the WHOLE prompt fits the model's
    context window.

    Local Ollama models can be given a huge num_ctx, so exhaustive
    retrieval fits. Cloud models (Groq, OpenAI) have fixed, often smaller
    windows — feeding them everything raises context_length_exceeded. We
    keep the MOST RELEVANT content (the context is already rerank-ordered,
    best first) and drop the tail that won't fit.

    `model.context_window` is the admin-configured window for this model.
    We subtract room for the system prompt, the question, the response,
    and a safety margin, then fit the context into whatever's left.
    """
    window = getattr(model, "context_window", None) or 8192
    overhead = (_estimate_tokens(system_prompt) + _estimate_tokens(question)
                + reserve_response + 256)  # 256 = framing + safety margin
    budget = max(window - overhead, window // 4)
    # Hosted models can also have a per-minute token limit far below their
    # window (e.g. 8,000 on some plans): cap the whole prompt to that.
    cap = int(getattr(settings, "AGENT_ANSWER_PROMPT_MAX_TOKENS", 5000))
    budget = max(min(budget, cap - (overhead - reserve_response)), 500)

    if _estimate_tokens(context_blob) <= budget:
        return context_blob

    # Over budget — trim. Start from a char estimate, then tighten until
    # the token count is under budget (tiktoken is exact; the char estimate
    # only gets us close).
    approx_chars = budget * 3
    trimmed = context_blob[:approx_chars]
    while _estimate_tokens(trimmed) > budget and len(trimmed) > 200:
        trimmed = trimmed[:int(len(trimmed) * 0.9)]
    print(f"[graph] context budgeted: {_estimate_tokens(context_blob)} → "
          f"~{_estimate_tokens(trimmed)} tokens (window={window})", flush=True)
    return trimmed + "\n\n[Note: context was trimmed to fit this model's window.]"


import re as _re_humanize
_HUMANIZE_IDENT_RE = _re_humanize.compile(
    r"^[a-z_][a-z0-9_]*(?:\.[a-z_][a-z0-9_]*)?$"
)


def _humanize_inline(inner: str) -> str:
    """Turn the content of a `backtick` span into plain words.

    snake_case identifiers (e.g. some_field, schema.another_field)
    become readable text (some field, another field). Anything else
    keeps its text but loses the backticks."""
    s = inner.strip()
    if _HUMANIZE_IDENT_RE.match(s):
        return s.replace("_", " ").split(".")[-1]
    return inner


def _resolve_humanize(buf: str, final: bool):
    """Process a text buffer: drop ```code fences```, de-backtick and
    humanize inline `spans`. Returns (emittable_text, leftover_buffer).
    Leftover holds an unresolved trailing backtick span so streaming can
    wait for it to close."""
    out = []
    i, n = 0, len(buf)
    while i < n:
        bt = buf.find("`", i)
        if bt == -1:
            out.append(buf[i:])
            break
        out.append(buf[i:bt])
        # A backtick near the very end might still be growing (a fence
        # delivered char-by-char). If not final, wait for more.
        if not final and bt >= n - 2 and not buf.startswith("```", bt):
            return "".join(out), buf[bt:]
        if buf.startswith("```", bt):
            close = buf.find("```", bt + 3)
            if close == -1:
                if final:
                    return "".join(out), ""   # drop unclosed fence
                return "".join(out), buf[bt:]  # wait for close
            i = close + 3                      # drop fenced content
        else:
            close = buf.find("`", bt + 1)
            if close == -1:
                if final:
                    out.append(_humanize_inline(buf[bt + 1:]))
                    return "".join(out), ""
                return "".join(out), buf[bt:]  # wait for close
            out.append(_humanize_inline(buf[bt + 1:close]))
            i = close + 1
    return "".join(out), ""


def _humanize_token_stream(raw_chunks):
    """Wrap an LLM token stream so the user never sees SQL code fences or
    backticked column/table names. Stays live — only buffers while inside
    an open backtick span."""
    pending = ""
    for chunk in raw_chunks:
        piece = chunk.content if hasattr(chunk, "content") else str(chunk)
        if not piece:
            continue
        pending += piece
        emit, pending = _resolve_humanize(pending, final=False)
        if emit:
            yield emit
    emit, _ = _resolve_humanize(pending, final=True)
    if emit:
        yield emit


def _conversation_block(state) -> str:
    """The recent conversation, so the answer can follow references to
    earlier turns and to questions the agent asked. Current conversation
    only (a new conversation starts fresh); clipped to stay small."""
    hist = list(state.get("history") or [])
    raw = state.get("raw_message", "")
    if hist and hist[-1].get("role") == "user" and hist[-1].get("content") in (raw, state.get("reformulated_message")):
        hist = hist[:-1]
    turns = int(getattr(settings, "AGENT_ANSWER_HISTORY_TURNS", 6))
    clip = int(getattr(settings, "AGENT_ANSWER_HISTORY_CHARS", 600))
    lines = []
    for h in hist[-turns:]:
        text = " ".join(str(h.get("content") or "").split())
        if not text:
            continue
        lines.append(f"{'User' if h.get('role') == 'user' else 'Assistant'}: "
                     + (text if len(text) <= clip else text[:clip] + "…"))
    if not lines:
        return ""
    return ("Conversation so far (most recent last; use it to understand references "
            "and follow-ups, but answer from the Context below):\n" + "\n".join(lines))


def _rows_for_llm(result: Dict[str, Any]) -> str:
    """Query rows as a compact table (header once, one line per row) and
    capped, so the answer model gets the data without tens of thousands
    of tokens of indented JSON. The true total is always stated."""
    rows = result.get("rows") or []
    cap = int(getattr(settings, "AGENT_MAX_ROWS_TO_LLM", 200))
    total = result.get("rowcount") or len(rows)
    shown = rows[:cap]
    cols = list(shown[0].keys()) if shown and isinstance(shown[0], dict) else []
    def cell(v):
        t = "" if v is None else str(v)
        return t.replace("|", "/").replace("\n", " ")[:200]
    # Columns whose values are all internal identifiers (long hex strings,
    # uuids) are labelled so the answer never shows them to the user.
    import re as _re
    _id_like = _re.compile(r"^(?:[0-9a-fA-F]{16,}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$")
    def _all_ids(c):
        vals = [str(r.get(c)) for r in shown if r.get(c) not in (None, "")]
        return bool(vals) and all(_id_like.match(v) for v in vals)
    headers = [f"{c} (internal id: never show)" if _all_ids(c) else c for c in cols]
    lines = [" | ".join(headers)] if cols else []
    for r in shown:
        lines.append(" | ".join(cell(r.get(c)) for c in cols) if cols else cell(r))
    note = f"[Query returned {total} rows"
    if result.get("truncated"):
        note += " (more exist beyond the safety limit)"
    if len(rows) > len(shown):
        note += (f"; showing the first {len(shown)}. Use the total for counts and say "
                 f"there are more than you list")
    return note + "]\n" + "\n".join(lines)


def _render_context(state: AgentState) -> str:
    import json
    parts = []

    # GraphRAG — pull semantically-matched (s, r, o) triples and show
    # them as structured facts alongside the free-text chunks. Helps the
    # LLM reason about relationships ("who owns what", "which maps to
    # which") without re-deriving them from prose.
    try:
        from agents.rag.advanced import graph_lookup
        triples = graph_lookup(
            state.get("reformulated_message") or state.get("raw_message", ""),
            user_id=state.get("user_id"),
            top_k=12,
        )
        if triples:
            lines = ["[KNOWLEDGE GRAPH facts]"]
            for t in triples:
                lines.append(f"  • {t['s']} —[{t['r']}]→ {t['o']}  (sim={t['similarity']})")
            parts.append("\n".join(lines))
    except Exception:
        pass

    # Clarification banner — the mutation planner needs the user to pick,
    # supply a value, or clarify intent. The system prompt's final rule
    # says to present candidates as a numbered list and ask the user.
    if state.get("needs_clarification"):
        raw = state.get("raw_message", "")
        reason = state.get("clarification_reason") or "I need more detail."
        action = state.get("clarification_action") or ""
        target_type = state.get("clarification_target_type") or ""
        cands = state.get("clarification_candidates") or []

        header = (f"[USER ACTION NEEDED — request: {raw!r}. "
                  f"Reason: {reason}")
        if action and target_type:
            header += f" (action={action}, target_type={target_type})"
        header += "]"
        parts.append(header)

        if cands:
            # Hand the LLM the candidate list so it can turn it into a
            # user-facing numbered list. Keep it compact — one line per
            # candidate with identifying fields only.
            lines = [f"CANDIDATES ({len(cands)}, newest first):"]
            for i, c in enumerate(cands, start=1):
                # Pull the best human-readable label
                label = (c.get("title") or c.get("name")
                         or c.get("id") or str(c))
                extras = []
                if c.get("type"):     extras.append(c["type"])
                if c.get("status"):   extras.append(c["status"])
                if c.get("messages") is not None: extras.append(f"{c['messages']} msgs")
                if c.get("chunks")   is not None: extras.append(f"{c['chunks']} chunks")
                extra = f"  ({', '.join(extras)})" if extras else ""
                lines.append(f"  {i}. {label}{extra}")
            parts.append("\n".join(lines))
        parts.append(
            "[Instructions: present the CANDIDATES above as a numbered "
            "markdown list (just the label — keep the parenthetical info "
            "that helps the user identify each one), then ask the user "
            "which one(s) they want to " + (action or "act on") + ". "
            "If there are no candidates, explain what's missing and ask "
            "them to rephrase. Do NOT invent items. Do NOT run the change "
            "yourself — the user must confirm first.]"
        )

    # Feed every retrieved chunk to the LLM. The retrieval layer has
    # already decided how many to pull — the response LLM is better
    # placed to decide which are relevant than any hardcoded cap here.
    # The real ceiling is the model's context window (OLLAMA_MAX_CTX).
    for ctx in state.get("retrieved_context") or []:
        if ctx["kind"] == "documents":
            for item in ctx["items"]:
                parts.append(
                    f"[Doc: {item['document_title']}, p.{item.get('page_number', '?')}]\n"
                    f"{item['content']}"
                )
        if ctx["kind"] == "sql_plan" and not any(
                (e.get("result") or {}).get("success") for e in state.get("executed_queries") or []):
            errs = [str(i.get("error")) for i in ctx.get("items") or []
                    if not i.get("success") and i.get("error") and not i.get("needs_clarification")]
            if errs:
                parts.append(
                    f"[The data could NOT be looked up this time: {errs[0][:300]} "
                    "Tell the user plainly that you couldn't look it up and why, in everyday "
                    "words, and that they can ask again. Do NOT say the data doesn't exist or "
                    "that you have no information about it — that is not known.]"
                )
        # NOTE: sql_plan entries are intentionally NOT fed to the LLM.
        # The LLM must never see the raw SQL — it should only ever reason
        # over the RESULTS (added below from executed_queries). Showing it
        # the query text makes it say unhelpful things like "the context
        # only contains the SQL query, not the results."

    _assumed = [((e.get("plan") or {}).get("assumptions") or "").strip()
                for e in (state.get("executed_queries") or [])]
    _assumed = [a for a in _assumed if a]
    if _assumed:
        parts.append("[How the question was interpreted: " + " ".join(_assumed[:2]) +
                     " — state this briefly and plainly at the start of the answer (one "
                     "sentence, no table or column names) so the user can correct it.]")
    _charts = [a for a in (state.get("attachments") or []) if a.get("kind") == "chart"]
    if _charts:
        c = _charts[0]
        parts.append("[A " + c["type"].replace("_", " ") + " chart" +
                     (f" titled '{c['title']}'" if c.get("title") else "") +
                     " and a data table are shown with this answer. Refer to the chart; give the "
                     "key takeaway in a few sentences instead of listing every value. "
                     + (f"Mention this: {c['note']} " if c.get("note") else "") + "]")
    if state.get("needs_approval"):
        summ = (state.get("mutation_plan") or {}).get("summary") or {}
        parts.append(
            "[A CHANGE IS READY BUT HAS NOT BEEN MADE. It needs the user's approval "
            "with the Approve / Reject buttons shown with this message.\n"
            f"Change: {summ.get('action')} — {summ.get('target_type')}\n"
            + (f"New/changed values: {json.dumps(summ.get('values'), default=str)}\n" if summ.get("values") else "")
            + (f"Records affected (estimate): {summ.get('count')}\n" if summ.get("count") is not None else "")
            + (f"Some of the affected records: {json.dumps(summ.get('preview'), default=str)[:1500]}\n" if summ.get("preview") else "")
            + (f"How the request was read: {summ.get('assumptions')}\n" if summ.get("assumptions") else "")
            + "Tell the user in plain words exactly what will change (no code, no table or column "
            "names), make clear NOTHING has changed yet, and ask them to approve or reject it.]"
        )
    _rc = state.get("resumed_clarification") or {}
    if _rc.get("values") or _rc.get("meaning"):
        meant = (", ".join(repr(v) for v in _rc["values"]) if _rc.get("values")
                 else _rc.get("meaning"))
        if _rc.get("term"):
            parts.append(f'[The user just told us "{_rc.get("term")}" means: {meant}. '
                         "Answer their original question using that.]")
        else:
            parts.append(f"[The user just answered your earlier question: {meant}. "
                         "Answer their original question using that.]")
    if (state.get("question_plan") or {}).get("reply_to_question") == "follow_up":
        parts.append("[The user replied to the question you asked them with a question of "
                     "their own. Answer it plainly, then remind them what you still need "
                     "from them to finish their earlier request.]")

    _labels = [((e.get("plan") or {}).get("part_label") or "")
               for e in state.get("executed_queries") or []]
    if sum(1 for l in _labels if l) > 1:
        parts.append("[The question asked for several different results, so the data was "
                     "looked up in parts. Answer every part, each under its own short "
                     "heading, in the order given.]")
    for e in state.get("executed_queries") or []:
        result = e.get("result", {})
        label = (e.get("plan") or {}).get("part_label") or ""
        for_part = f" for the part \"{label}\"" if label else ""
        if label:
            parts.append(f"[Part: {label}]")
        if result.get("rows"):
            # Feed EVERY row to the LLM, not a sample. If the executor had
            # to truncate (cap=10000), the row count reflects that;
            # otherwise the LLM sees the full result set.
            parts.append(_rows_for_llm(result))
        elif result.get("success"):
            # Query ran fine but matched nothing. Tell the LLM plainly so
            # it says "no records match" instead of talking about the query.
            parts.append(
                f"[The lookup{for_part} ran successfully and found no matching "
                "records. Tell the user there are none — do not mention "
                "any query or how the lookup was done.]"
            )
        elif result.get("error"):
            # Query failed. Give the LLM the plain-English error (our
            # executor phrases these in human terms) so it can explain
            # what went wrong WITHOUT exposing SQL.
            parts.append(
                f"[The lookup{for_part} could not be completed: {result.get('error')} "
                f"Explain this to the user in plain language; do not show "
                f"any query.]"
            )

    # Mutation result (after approval was granted and execute_mutation ran).
    # Present it so the LLM can write a short "done — N rows changed" confirmation.
    mut = state.get("mutation_result")
    if mut:
        if mut.get("success"):
            parts.append(
                f"[MUTATION EXECUTED — operation={mut.get('operation')} "
                f"rowcount={mut.get('rowcount')} — tell the user clearly "
                f"that the change was applied and summarise what changed.]"
            )
        else:
            parts.append(
                f"[MUTATION FAILED — error={mut.get('error')} — tell the "
                f"user the change was NOT applied and explain why in "
                f"plain terms.]"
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
    return Conversation.objects.create(user=user, title=NEW_CONVERSATION_TITLE)


NEW_CONVERSATION_TITLE = "New conversation"


def _title_from(message: str, limit: int = 60) -> str:
    """A sidebar title from the user's first message: the message itself,
    tidied and cut at a word boundary."""
    text = " ".join((message or "").split())
    if len(text) <= limit:
        return text or NEW_CONVERSATION_TITLE
    cut = text[:limit].rsplit(" ", 1)[0] or text[:limit]
    return cut.rstrip(" ,.;:-") + "…"


def run_agent_stream(user, conversation_id: Optional[str], message: str,
                     sources: Optional[Dict[str, Any]] = None) -> Iterator[Dict[str, Any]]:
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

    # Name the conversation after its first question, and move it to the
    # top of the list (saving bumps "last activity").
    # The first question is the title straight away; once the first answer
    # is written, a short summary title replaces it (in the background).
    title_pending = False
    if not conv.title or conv.title == NEW_CONVERSATION_TITLE:
        conv.title = _title_from(message)
        title_pending = bool(getattr(settings, "CONVERSATION_SMART_TITLES", True))
    conv.save(update_fields=["title", "updated_at"])

    yield {
        "type": "conversation",
        "conversation_id": str(conv.id),
        "message_id": str(user_msg.id),
        "title": conv.title,
        "title_pending": title_pending,
    }

    # Was the agent waiting for an answer to a clarification question?
    resumed = None
    try:
        from agents.clarification import resolve_pending
        resumed = resolve_pending(conv, message, user, exclude_message_id=user_msg.id)
    except Exception:
        logger.warning("Clarification resume failed", exc_info=True)
    run_message = message
    if resumed and resumed.get("question"):
        # Re-run the ORIGINAL question; the saved meaning now makes the
        # user's word map to the values they picked.
        from agents.clarification import question_with_answer
        run_message = question_with_answer(resumed)
        yield {"type": "step", "node": "clarification", "status": "complete",
               "summary": f"Using your answer for \"{resumed.get('term')}\"",
               "timestamp": time.time()}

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
        "raw_message": run_message,
        "events": [],
    }
    if resumed and resumed.get("question"):
        state["resumed_clarification"] = resumed
    elif resumed and resumed.get("undecided"):
        # The agent asked something and the reply wasn't a clear pick:
        # the understanding step decides whether it answers it.
        state["pending_clarification"] = resumed
    # Sources the user picked in the chat box (None = all they may use).
    sel = sources if isinstance(sources, dict) else {}
    if isinstance(sel.get("datasources"), list):
        state["datasource_ids"] = [str(x) for x in sel["datasources"]]
    if isinstance(sel.get("documents"), list):
        state["document_ids"] = [str(x) for x in sel["documents"]]
    if resumed and resumed.get("datasource_ids"):
        state["datasource_ids"] = resumed["datasource_ids"]

    from agents import trace as _trace
    _trace.start()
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

    # --------------------------------------------------------------
    # Semantic cache — short-circuit before running the whole graph.
    # --------------------------------------------------------------
    try:
        from agents.rag.advanced import cache_lookup
        # A message in an ongoing conversation can depend on earlier turns
        # ("and last week?"), so only a conversation's first question is
        # answered from (or saved to) the cache.
        _first_turn = not Message.objects.filter(conversation=conv) \
            .exclude(pk__in=[user_msg.pk, assistant_msg.pk]).exists()
        state["_first_turn"] = _first_turn
        hit = None if (not _first_turn or state.get("resumed_clarification")
                       or "datasource_ids" in state or "document_ids" in state) \
            else cache_lookup(message, user_id=user.id)
    except Exception:
        hit = None
    if hit:
        # Stream the cached answer word-by-word so it still feels live.
        yield {"type": "step", "node": "semantic_cache", "status": "complete",
               "summary": f"Cache hit ({hit['similarity']:.2f} similarity)",
               "timestamp": time.time()}
        if hit.get("sources"):
            yield {"type": "sources", "items": hit["sources"], "timestamp": time.time()}
        if hit.get("models_used"):
            yield {"type": "models_used", "items": hit["models_used"],
                   "timestamp": time.time()}
        yield _step("response_generator", "running", "Writing answer")
        for word in hit["answer"].split(" "):
            yield _token(word + " ")
        yield _step("response_generator", "complete", "Writing answer")
        # Persist as a normal assistant turn
        try:
            assistant_msg.content = hit["answer"]
            assistant_msg.sources = to_json_safe(hit.get("sources") or [])
            assistant_msg.models_used = hit.get("models_used") or []
            assistant_msg.scores = hit.get("scores") or {}
            assistant_msg.save(update_fields=["content", "sources", "models_used", "scores"])
        except Exception:
            logger.exception("Failed to persist cached assistant message")
        if title_pending:
            _queue_title(conv)
        yield {"type": "complete", "message_id": str(assistant_msg.id),
               "conversation_id": str(conv.id)}
        return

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
        models_used = _build_models_used(state)
        state["models_used"] = models_used
        yield {
            "type": "models_used",
            "items": models_used,
            "timestamp": time.time(),
        }

        # Charts / tables go to the screen before the words start.
        if state.get("attachments"):
            yield {"type": "attachments", "items": to_json_safe(state["attachments"]),
                   "timestamp": time.time()}

        started = timezone.now()
        yield _step("response_generator", "running", "Writing answer")

        full = ""
        _answer_t0 = time.monotonic()
        _first_token_logged = False

        if state.get("value_clarification"):
            from agents.clarification import clarification_text, make_attachment
            vc = state["value_clarification"]
            text = clarification_text(vc)
            full = text
            yield _token(text)
            yield {"type": "clarification", "term": vc.get("term"),
                   "options": vc.get("options") or [], "timestamp": time.time()}
            try:
                assistant_msg.attachments = list(assistant_msg.attachments or []) + [make_attachment(vc)]
                assistant_msg.save(update_fields=["attachments"])
            except Exception:
                logger.warning("Could not store pending clarification", exc_info=True)
        elif intent == "clarify":
            _q = ((state.get("question_plan") or {}).get("question_for_user") or "").strip()
            text = _q or (
                "I'm not sure I understood you. Could you rephrase or add detail? "
                f"Here's what I thought you meant: \"{state.get('reformulated_message', '')}\""
            )
            for word in text.split(" "):
                tok = word + " "
                full += tok
                yield _token(tok)
        elif intent == "chitchat":
            text = "I'm your data agent. Ask me about your data, request analytics, or make a change."
            for word in text.split(" "):
                tok = word + " "
                full += tok
                yield _token(tok)
        else:
            llm = None
            _reasoning_model = None
            try:
                from agents.llm_factory import get_llm_for_role
                from llm_models.models import LLMRole
                _reasoning_model, llm = get_llm_for_role(LLMRole.REASONING)
            except RuntimeError:
                text = "No LLM is available right now. Configure one under Models."
                for word in text.split(" "):
                    tok = word + " "
                    full += tok
                    yield _token(tok)

            if llm is not None:
                context_blob = _render_context(state)
                # Fit the context to the active model's window. Essential
                # for cloud models (Groq/OpenAI) whose windows are smaller
                # than a local Ollama num_ctx — otherwise we overflow with
                # context_length_exceeded.
                if _reasoning_model is not None:
                    context_blob = _budget_context(
                        context_blob, _reasoning_model, SYSTEM_PROMPT + _conversation_block(state), question)
                _hist = _conversation_block(state)
                prompt = (f"{SYSTEM_PROMPT}\n\n" + (f"{_hist}\n\n" if _hist else "")
                          + f"Context:\n{context_blob}\n\nQ: {question}\n\nA:")
                print(f"[graph] calling llm.stream — prompt_len={len(prompt)} chars", flush=True)
                try:
                    # Stream tokens the moment they arrive — through the
                    # humanize filter so SQL fences and backticked column
                    # names never reach the user.
                    _first_token = True
                    for tok in _humanize_token_stream(llm.stream(prompt)):
                        if _first_token:
                            print(f"[timing]   answer first word    "
                                  f"{int((time.monotonic()-_answer_t0)*1000):>6d} ms "
                                  f"(prompt ~{_estimate_tokens(prompt)} tokens)", flush=True)
                            _first_token = False
                        if tok:
                            full += tok
                            yield _token(tok)
                except Exception as e:
                    logger.exception("LLM streaming failed")
                    # Retrying a slow/timed-out model doubles the wait, and if
                    # part of the answer already arrived we keep it.
                    _timed_out = "timeout" in type(e).__name__.lower()
                    from agents import llm_call as _lc
                    if not full.strip() and _lc.is_rate_limited(e):
                        # Per-minute budget used up: wait and stream again.
                        _wait = _lc.retry_wait_seconds(e)
                        _trace_note(f"answer: provider rate limit, waited {_wait:.1f}s and retried")
                        time.sleep(_wait)
                        try:
                            for tok in _humanize_token_stream(llm.stream(prompt)):
                                if tok:
                                    full += tok
                                    yield _token(tok)
                        except Exception as e_retry:
                            e = e_retry
                    if full.strip():
                        pass  # keep the part of the answer that already arrived
                    elif _timed_out:
                        full = "The model took too long to answer. Please try again in a moment."
                        yield _token(full)
                    else:
                        try:
                            response = llm.invoke(prompt)
                            text = response.content if hasattr(response, "content") else str(response)
                            full += text
                            yield _token(text)
                        except Exception as e2:
                            err = f"⚠ Response generation failed: {e2}"
                            full += err
                            yield _token(err)

        state["response"] = full
        try:
            _notes = _trace.collect()
            print("[trace] " + " | ".join(_notes), flush=True)
            state.setdefault("scores", {})
            state["scores"] = {**(state.get("scores") or {}), "trace": _notes}
            assistant_msg.scores = to_json_safe(state["scores"])
            assistant_msg.save(update_fields=["scores"])
        except Exception:
            logger.debug("trace save failed", exc_info=True)
        print(f"[timing]   answer complete      {int((time.monotonic()-_answer_t0)*1000):>6d} ms", flush=True)
        duration_ms = int((timezone.now() - started).total_seconds() * 1000)
        yield _step("response_generator", "complete", "Writing answer")
        _persist_step(state["message_id"], "response_generator", StepStatus.COMPLETE,
                      "Writing answer", started, duration_ms)

        # Persist the final content + sources onto the assistant Message
        # row. Without this, reloading the conversation later would show
        # an empty assistant turn with no citations.
        try:
            assistant_msg.content = full
            assistant_msg.sources = to_json_safe(state.get("sources") or [])
            assistant_msg.models_used = state.get("models_used") or []
            if state.get("attachments"):
                kept = [a for a in (assistant_msg.attachments or [])
                        if isinstance(a, dict) and a.get("type") == "clarification"]
                assistant_msg.attachments = to_json_safe(list(state["attachments"]) + kept)
            if state.get("scores"):
                assistant_msg.scores = to_json_safe(state["scores"])
            assistant_msg.save(update_fields=[
                "content", "sources", "models_used", "attachments", "scores",
            ])
        except Exception:
            # Persistence failure shouldn't poison the live stream — the
            # user still gets the response in-chat.
            logger.exception("Failed to persist assistant message")

        # --------------------------------------------------------------
        # Phase 3 — tail (validator conditional, guardrails, memory)
        # --------------------------------------------------------------
        _validate_on = getattr(settings, "AGENT_VALIDATE_RESPONSES", False)
        if _validate_on and _should_validate(state):
            response_validator(state)
            for ev in _drain():
                yield ev

        output_guardrails(state)
        for ev in _drain():
            yield ev

        memory_update(state)
        for ev in _drain():
            yield ev

        # Agentic retry — if the validator flagged the answer as low-
        # confidence AND we haven't retried yet, run the LLM phase again
        # with context compression + stricter prompt. Settings threshold
        # drives the decision; no hardcoded cutoff.
        try:
            from agents.rag.advanced import should_retry, compress
            if (getattr(settings, "AGENT_AGENTIC_RETRY", False) and _validate_on
                    and not state.get("_retried") and should_retry(state.get("scores") or {})):
                state["_retried"] = True
                # Compress existing context to highlight relevant sentences,
                # then re-generate the answer. We don't re-retrieve — the
                # material was there, the LLM just didn't use it well.
                for ctx in state.get("retrieved_context") or []:
                    if ctx.get("kind") == "documents":
                        ctx["items"] = compress(message, ctx.get("items") or [])
                # Re-run the response generator inline. The streaming
                # feels "live" because the retry happens before the
                # final persisted content is updated.
                from agents.llm_factory import get_llm_for_role
                from llm_models.models import LLMRole
                try:
                    _model2, _llm2 = get_llm_for_role(LLMRole.REASONING)
                    _ctx = _render_context(state)
                    if _model2 is not None:
                        _ctx = _budget_context(_ctx, _model2, SYSTEM_PROMPT, message)
                    _prompt = f"{SYSTEM_PROMPT}\n\nContext:\n{_ctx}\n\nQ: {message}\n\nA:"
                    _retry = _llm2.invoke(_prompt)
                    _txt = _retry.content if hasattr(_retry, "content") else str(_retry)
                    if _txt and len(_txt) > 20:
                        state["response"] = _txt
                        assistant_msg.content = _txt
                        assistant_msg.save(update_fields=["content"])
                        response_validator(state)   # re-score
                        for ev in _drain(): yield ev
                except Exception:
                    logger.exception("Agentic retry failed; keeping original answer")
        except Exception:
            logger.debug("retry hook skipped", exc_info=True)

        # Cache high-confidence answers.
        try:
            tier = (state.get("scores") or {}).get("tier")
            # Without the checker, only cache when the answer is backed by
            # actual data: a query that returned rows, or found passages.
            _rows = any((q.get("result") or {}).get("success")
                        and ((q.get("result") or {}).get("rowcount") or 0) > 0
                        for q in (state.get("executed_queries") or []))
            _docs = any(c.get("kind") == "documents" and c.get("items")
                        for c in (state.get("retrieved_context") or []))
            _ok_unvalidated = ((not _validate_on) and not state.get("error")
                               and (_rows or _docs)
                               and len(state.get("response") or "") > 20)
            if ((tier == "pass" or _ok_unvalidated) and state.get("response")
                    and not state.get("value_clarification") and state.get("_first_turn")):
                from agents.rag.advanced import cache_save
                cache_save(
                    user_id=user.id,
                    question=message,
                    answer=state["response"],
                    sources=state.get("sources") or [],
                    models_used=state.get("models_used") or [],
                    scores=state.get("scores") or {},
                )
        except Exception:
            logger.debug("cache_save skipped", exc_info=True)

    except Exception as exc:
        logger.exception("Agent run failed")
        yield {"type": "error", "message": str(exc)[:500]}

    if title_pending:
        _queue_title(conv)
    yield {
        "type": "complete",
        "message_id": str(assistant_msg.id),
        "conversation_id": str(conv.id),
    }


def _queue_title(conv) -> None:
    """Start the summary title for a new conversation. Started after the
    answer so it never slows the answer down; if it can't start, the first
    question simply stays the title."""
    try:
        from conversations.tasks import generate_conversation_title
        generate_conversation_title.delay(str(conv.id), conv.title)
    except Exception:
        logger.warning("Could not start the title for conversation %s", conv.id, exc_info=True)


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
