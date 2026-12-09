"""Time the "understanding" (routing) step with the real model, and show why
it is slow.

    python manage.py time_routing "how many orders are pending"

Shows which model the routing role uses, how big the request is, and times:
  1. a tiny request (is the model itself slow / reachable?)
  2. the real routing request (is it the size of the request?)
Built-in retries are switched off here, so a provider rate limit (429) is
reported as such instead of being waited out silently.
"""
import time

from django.conf import settings
from django.core.management.base import BaseCommand


def _status(exc):
    return getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)


class Command(BaseCommand):
    help = "Time the routing (understanding) model call and report why it is slow."

    def add_arguments(self, parser):
        parser.add_argument("message", nargs="?", default="hello")

    def handle(self, *args, **o):
        from agents.llm_factory import get_llm_for_role
        from llm_models.models import LLMRole
        from agents.nodes.fast_router import PROMPT, _with_output_cap

        out = self.stdout.write
        try:
            model, llm = get_llm_for_role(LLMRole.ROUTING)
        except RuntimeError as exc:
            out(f"No routing model available: {exc}")
            return

        out("\nRouting model")
        for attr in ("name", "provider", "model_id", "base_url", "role"):
            if hasattr(model, attr):
                out(f"  {attr}: {getattr(model, attr)}")
        cap = int(getattr(settings, "AGENT_ROUTING_MAX_TOKENS", 700))
        timeout = getattr(settings, "AGENT_ROUTING_TIMEOUT_S", 8)
        out(f"  reply cap: {cap} tokens   time limit in the agent: {timeout}s")
        out(f"  reasoning effort setting: {getattr(settings, 'AGENT_REASONING_EFFORT', '') or '(model default)'}")

        try:
            llm = llm.model_copy(update={"max_retries": 0})   # show 429s, don't wait them out
        except Exception:
            pass

        def timed(label, prompt, lm):
            t0 = time.monotonic()
            try:
                r = lm.invoke(prompt)
                dt = time.monotonic() - t0
                text = r.content if hasattr(r, "content") else str(r)
                usage = getattr(r, "usage_metadata", None) or \
                    (getattr(r, "response_metadata", {}) or {}).get("token_usage")
                out(f"\n{label}: {dt:.1f}s")
                if usage:
                    out(f"  tokens: {usage}")
                out(f"  reply starts: {text[:160]!r}")
                if not text.strip():
                    out("  -> EMPTY reply: the model spent its whole reply cap thinking. "
                        "Raise AGENT_ROUTING_MAX_TOKENS or lower its reasoning effort.")
            except Exception as exc:
                dt = time.monotonic() - t0
                code = _status(exc)
                out(f"\n{label}: FAILED after {dt:.1f}s  (status {code}) {str(exc)[:300]}")
                if code == 429:
                    out("  -> RATE LIMIT: the provider's per-minute budget is used up. "
                        "This is what makes routing wait until it times out.")

        timed("1) tiny request", "Reply with the single word: ok", llm)

        prompt = PROMPT.format(history="  (empty)", previous="", waiting="", message=o["message"])
        out(f"\nReal routing request: ~{len(prompt) // 4} tokens of instructions")
        timed("2) real routing request", prompt, _with_output_cap(llm, cap))
        out("")
