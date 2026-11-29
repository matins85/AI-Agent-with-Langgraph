"""Response generator — streams tokens as fast as possible."""
from __future__ import annotations
import json
from typing import Dict, Any

from ._emit import run_node, emit_token


SHORT_SYSTEM = """You are a helpful data agent. Answer concisely, grounded in the provided context.
- Cite specific numbers from query results when relevant.
- If the context is empty, say you don't have the data; do not guess.
- Keep answers short; prefer tight paragraphs or bullet lists.
"""


def response_generator(state: Dict[str, Any]) -> Dict[str, Any]:
    """Call the reasoning LLM with assembled context and stream tokens."""
    def _work(s):
        question = s.get("reformulated_message") or s.get("raw_message", "")
        intent = s.get("intent", "read")

        # ----- Fast path: no LLM for canned responses -----
        if intent == "clarify":
            text = ("I'm not sure I understood you. Could you rephrase or add detail? "
                    f"Here's what I thought you meant: \"{s.get('reformulated_message', '')}\"")
            _stream_canned(s, text)
            return {"response": text}

        if intent == "chitchat":
            text = "I'm your data agent. Ask me anything about your data, request analytics, or make a change."
            _stream_canned(s, text)
            return {"response": text}

        # ----- LLM path -----
        try:
            from agents.llm_factory import get_llm_for_role
            from llm_models.models import LLMRole
            _, llm = get_llm_for_role(LLMRole.REASONING)
        except RuntimeError:
            msg = "No LLM is available right now. Configure one under Models."
            _stream_canned(s, msg)
            return {"response": msg}

        context_blob = _render_context(s)
        prompt = f"{SHORT_SYSTEM}\n\nContext:\n{context_blob}\n\nQ: {question}\n\nA:"

        full = ""
        try:
            for chunk in llm.stream(prompt):
                token = chunk.content if hasattr(chunk, "content") else str(chunk)
                if token:
                    full += token
                    emit_token(s, token)
        except Exception:
            response = llm.invoke(prompt)
            full = response.content if hasattr(response, "content") else str(response)
            # No real streaming — emit in small bursts so the UI feels alive
            for word in full.split(" "):
                emit_token(s, word + " ")

        return {"response": full}

    return run_node("response_generator", "Writing answer", _work, state)


def _stream_canned(state: Dict[str, Any], text: str) -> None:
    """Emit a pre-written answer word-by-word for a consistent streaming feel."""
    for word in text.split(" "):
        emit_token(state, word + " ")


def _render_context(state: Dict[str, Any]) -> str:
    parts = []

    for ctx in state.get("retrieved_context") or []:
        if ctx["kind"] == "documents":
            for item in ctx["items"]:
                parts.append(
                    f"[Doc: {item['document_title']}, p.{item.get('page_number', '?')}]\n"
                    f"{item['content']}"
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
            parts.append(
                f"[Query returned {result.get('rowcount')} rows"
                f"{' (truncated)' if result.get('truncated') else ''}]\n"
                f"{json.dumps(result['rows'], indent=2, default=str)}"
            )

    return "\n\n".join(parts) if parts else "(no retrieved context)"
