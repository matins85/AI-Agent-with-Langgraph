"""Response generator — streams tokens as fast as possible.

Key rule: the user-facing answer NEVER contains SQL, datasource names,
or other retrieval machinery. That stuff belongs in the Sources panel.
We enforce this in three layers of defence:

  1. We do NOT put the SQL text into the context we hand the LLM.
     The LLM gets RESULTS only (rows), so it has nothing to echo back.
  2. The system prompt tells it explicitly not to emit SQL or tool chatter.
  3. A streaming post-processor strips any SQL code fence the LLM still
     manages to write, so the user never sees it in the bubble.
"""
from __future__ import annotations
import json
import re
from typing import Dict, Any, Generator

from ._emit import run_node, emit_token


SHORT_SYSTEM = """You are a helpful data agent. Answer concisely, grounded in the provided context.

HARD RULES about your output:
- NEVER write SQL in your answer, not even quoted or in a code fence.
  The user already sees the SQL in a separate Sources panel; echoing
  it in the answer is noise and a bug.
- NEVER mention the datasource name, table name, column name mechanics,
  or how the data was retrieved. Just give the ANSWER.
- If the context has rows, read them and summarise them in plain English.
- If the context is empty or inconclusive, say you don't have the data;
  do not guess, do not invent, do not describe what query you would run.
- Prefer tight paragraphs or bullet lists; no preamble like "Based on the data".
"""

# A SQL code fence or bare SELECT/UPDATE/DELETE/INSERT block the model
# might leak into the answer. We strip everything between ```sql ... ```
# fences and also any bare SQL-looking line sequence that starts with
# a mutation or query verb. The user can always see the real SQL in the
# Sources panel; the answer bubble is for prose only.
_SQL_FENCE_RE = re.compile(
    r"```(?:sql|postgresql|mysql|psql|tsql)?\s*.*?```",
    re.IGNORECASE | re.DOTALL,
)
_BARE_SQL_BLOCK_RE = re.compile(
    r"(?:^|\n)\s*(?:SELECT|WITH|UPDATE|INSERT|DELETE|CREATE|ALTER|DROP|TRUNCATE)\b"
    r".*?(?=\n\s*\n|$)",
    re.IGNORECASE | re.DOTALL,
)


def _strip_sql(text: str) -> str:
    """Remove any SQL block the LLM leaked into the user-facing answer."""
    if not text:
        return text
    cleaned = _SQL_FENCE_RE.sub("", text)
    cleaned = _BARE_SQL_BLOCK_RE.sub("", cleaned)
    # Collapse the whitespace a removed block left behind.
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned or text  # if cleaning ate everything, fall back to raw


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

        # Stream through a SQL-stripping filter so the user never sees a
        # SQL fence in the bubble, even if the LLM produces one mid-stream.
        full_raw = ""
        try:
            for clean_piece in _sql_stripping_stream(llm.stream(prompt)):
                full_raw += clean_piece
                if clean_piece:
                    emit_token(s, clean_piece)
        except Exception:
            # Non-streaming fallback. Clean the full text once, then
            # emit in small bursts so the UI still feels alive.
            response = llm.invoke(prompt)
            raw = response.content if hasattr(response, "content") else str(response)
            full_raw = _strip_sql(raw)
            for word in full_raw.split(" "):
                emit_token(s, word + " ")

        # Last-resort safety: the LLM wrote ONLY SQL (both stream and
        # strip produced empty). Rather than show a blank bubble, give
        # a short factual summary from whatever context we have.
        if not full_raw.strip():
            full_raw = _fallback_summary(s)
            for word in full_raw.split(" "):
                emit_token(s, word + " ")

        return {"response": full_raw}

    return run_node("response_generator", "Writing answer", _work, state)


def _sql_stripping_stream(chunks) -> Generator[str, None, None]:
    """Wrap an LLM token stream so any ```sql``` fence is dropped before
    it reaches the UI.

    We buffer whenever we see a '`' that might be opening a fence, and
    only release once we either close the fence (dropping it) or confirm
    it wasn't a fence (releasing the buffer). Non-code tokens flow
    straight through, so streaming feels live.
    """
    buffer = ""
    in_fence = False
    for chunk in chunks:
        piece = chunk.content if hasattr(chunk, "content") else str(chunk)
        if not piece:
            continue
        buffer += piece

        # Fast path: we're mid-fence, swallow until we see the close.
        if in_fence:
            end = buffer.find("```")
            if end == -1:
                # still inside — eat it all
                buffer = ""
                continue
            # found the close, drop fence contents and continue past it
            buffer = buffer[end + 3:]
            in_fence = False

        # Look for an opening ``` in what we have now.
        while True:
            start = buffer.find("```")
            if start == -1:
                # No fence in sight. Keep a small tail in case '`' is
                # being delivered one char at a time, but flush the rest.
                if len(buffer) > 3:
                    yield buffer[:-3]
                    buffer = buffer[-3:]
                break
            # Yield everything before the fence; then try to find the close.
            if start > 0:
                yield buffer[:start]
                buffer = buffer[start:]
            end = buffer.find("```", 3)
            if end == -1:
                # Open fence, no close yet. Enter in_fence and keep eating.
                in_fence = True
                buffer = ""
                break
            # Entire fence received in one buffer — drop it and keep going.
            buffer = buffer[end + 3:]

    # Flush any remainder.
    if buffer:
        # Final safety: run the regex strip on the tail too, in case the
        # model produced a bare SQL block without a fence.
        yield _strip_sql(buffer)


def _stream_canned(state: Dict[str, Any], text: str) -> None:
    """Emit a pre-written answer word-by-word for a consistent streaming feel."""
    for word in text.split(" "):
        emit_token(state, word + " ")


def _fallback_summary(state: Dict[str, Any]) -> str:
    """When the LLM returns nothing usable (e.g. its entire reply was
    a SQL block we had to strip), synthesise a short factual summary
    from the executed queries so the user doesn't see a blank bubble."""
    totals = []
    for e in state.get("executed_queries") or []:
        result = e.get("result", {})
        if result.get("rows"):
            n = result.get("rowcount") or len(result["rows"])
            totals.append(n)
    if totals:
        total = sum(totals)
        return (f"I pulled {total} matching rows for you — take a look at "
                f"the table attachment below. Ask a follow-up if you want "
                f"a specific slice or summary.")
    return ("I couldn't produce a useful answer from the retrieved data. "
            "Try rephrasing the question or ask for a specific metric.")


def _render_context(state: Dict[str, Any]) -> str:
    """Assemble what the LLM needs to answer. SQL is deliberately excluded —
    the LLM only sees results, so it has nothing to echo back."""
    parts = []

    for ctx in state.get("retrieved_context") or []:
        if ctx["kind"] == "documents":
            for item in ctx["items"]:
                parts.append(
                    f"[Doc: {item['document_title']}, p.{item.get('page_number', '?')}]\n"
                    f"{item['content']}"
                )
        # sql_plan entries intentionally skipped here — their RESULTS
        # are added below from executed_queries. The LLM should never
        # see the SQL text itself.

    for e in state.get("executed_queries") or []:
        result = e.get("result", {})
        if result.get("rows"):
            parts.append(
                f"[Query returned {result.get('rowcount')} rows"
                f"{' (truncated)' if result.get('truncated') else ''}]\n"
                f"{json.dumps(result['rows'], indent=2, default=str)}"
            )
        elif not result.get("success") and result.get("error"):
            # Surface the error so the LLM can say it couldn't get the data,
            # rather than making something up. No SQL in the error message
            # text that we pass through — our executor's errors are already
            # phrased in plain English.
            parts.append(f"[Query failed] {result.get('error')}")

    return "\n\n".join(parts) if parts else "(no retrieved context)"
