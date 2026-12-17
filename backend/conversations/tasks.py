"""Celery tasks for conversation maintenance."""
import logging
from datetime import timedelta
from celery import shared_task
from django.utils import timezone
from .models import Conversation

logger = logging.getLogger(__name__)


@shared_task
def archive_old_conversations():
    """Archive conversations older than 90 days with no recent activity."""
    cutoff = timezone.now() - timedelta(days=90)
    count = Conversation.objects.filter(
        updated_at__lt=cutoff, is_archived=False, is_pinned=False
    ).update(is_archived=True)
    logger.info("Archived %d old conversations", count)


# ----------------------------------------------------------------------
# Conversation titles
# ----------------------------------------------------------------------
TITLE_PROMPT = """Write the title for a conversation in a chat app's sidebar.

The user's first message:
\"\"\"{question}\"\"\"

The start of the assistant's reply:
\"\"\"{answer}\"\"\"

The title names what the conversation is about: the subject and the main
thing the user wants to know or do, so they can recognise it later in a list.
- {min_words} to {max_words} words, sentence case, in the same language as the user's message.
- Summarise the intent in your own words; do not copy the message word for word.
- Keep names of real people, places and things the user mentioned.
- No table or column names, codes, ids, quotes, emoji or ending punctuation.

Respond with JSON only: {{"title": "<the title>"}}"""


def _clean_title(raw: str, limit: int) -> str:
    """One tidy line: no surrounding quotes or ending punctuation, cut at
    a word boundary."""
    text = " ".join(str(raw or "").split())
    text = text.strip(" \"'`“”‘’«»").rstrip(" .,;:!?-–—").strip()
    if len(text) > limit:
        text = (text[:limit].rsplit(" ", 1)[0] or text[:limit]).rstrip(" ,.;:-–—")
    return text


@shared_task(soft_time_limit=120, time_limit=150)
def generate_conversation_title(conversation_id: str, placeholder: str) -> str:
    """Give a new conversation a short title that sums up its intent.

    Runs after the first answer has been written, so it never competes
    with the answer for the model. The title is saved only if the
    conversation still has the placeholder it was created with: a name the
    user typed in the meantime is never overwritten. Saving does not move
    the conversation in the list (updated_at is not touched)."""
    from django.conf import settings
    from conversations.models import Message, MessageRole

    conv = Conversation.objects.filter(pk=conversation_id).only("id", "title").first()
    if conv is None or conv.title != placeholder:
        return ""
    msgs = list(Message.objects.filter(conversation_id=conversation_id)
                .order_by("created_at").values("role", "content")[:6])
    question = next((m["content"] for m in msgs if m["role"] == MessageRole.USER), "")
    answer = next((m["content"] for m in msgs if m["role"] == MessageRole.ASSISTANT and m["content"]), "")
    if not question.strip():
        return ""

    limit = int(getattr(settings, "CONVERSATION_TITLE_MAX_CHARS", 60))
    try:
        from agents import llm_call
        from agents.llm_factory import get_llm_for_role
        from agents.nodes.fast_router import _clip, _parse_json, _with_output_cap
        from llm_models.models import LLMRole
        # The fast model: background work never uses the reasoning or SQL models.
        _, llm = get_llm_for_role(LLMRole.ROUTING)
        llm = _with_output_cap(llm, int(getattr(settings, "CONVERSATION_TITLE_MAX_TOKENS", 400)))
        prompt = TITLE_PROMPT.format(
            question=_clip(question, int(getattr(settings, "CONVERSATION_TITLE_QUESTION_CHARS", 1200))),
            answer=_clip(answer, int(getattr(settings, "CONVERSATION_TITLE_ANSWER_CHARS", 600))) or "(none)",
            min_words=int(getattr(settings, "CONVERSATION_TITLE_MIN_WORDS", 2)),
            max_words=int(getattr(settings, "CONVERSATION_TITLE_MAX_WORDS", 6)))
        reply = llm_call.invoke(llm, prompt, "conversation title")
        raw = reply.content if hasattr(reply, "content") else str(reply)
        parsed = _parse_json(raw).get("title")
        if parsed is None:
            # Some models answer with just the title. Accept that only when
            # the whole reply is one short line, never a line of reasoning.
            lines = [ln for ln in (raw or "").strip().splitlines() if ln.strip()]
            max_words = int(getattr(settings, "CONVERSATION_TITLE_MAX_WORDS", 6))
            if len(lines) == 1 and len(lines[0].split()) <= max_words * 2 and "{" not in lines[0]:
                parsed = lines[0]
        title = _clean_title(parsed or "", limit)
    except Exception:
        logger.warning("Could not generate a title for conversation %s; keeping the first question",
                       conversation_id, exc_info=True)
        return ""
    if not title or title == placeholder:
        return ""
    # Only if still the placeholder (the user may have renamed it meanwhile).
    changed = Conversation.objects.filter(pk=conversation_id, title=placeholder).update(title=title)
    return title if changed else ""
