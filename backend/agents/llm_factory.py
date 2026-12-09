"""
Pick and instantiate LLM clients based on the LLMModel registry.

The Model Selector node in the graph calls get_llm_for_role() with a role
('reasoning', 'sql', 'routing', 'validation', 'embedding') and gets back
the highest-priority healthy model for that role, with the cloud fallback
baked in.
"""
from typing import Optional
from django.conf import settings
from llm_models.models import LLMModel, LLMProvider, LLMRole


def get_llm_instance(model: LLMModel):
    """Instantiate a LangChain chat model for the given LLMModel row.

    max_tokens semantics:
        model.max_tokens <= 0  → no cap. The model keeps generating until
                                 it emits a stop token or runs out of
                                 context. Use this for chat responses
                                 that should be as long as they need.
        model.max_tokens  > 0  → hard ceiling, same number of tokens for
                                 every provider. Use this for routing /
                                 structured-output calls where a long
                                 response is a bug.

    Translating "no cap" differs per provider — see each branch below.
    """
    # Treat anything <= 0 as "no cap".
    cap = model.max_tokens if model.max_tokens and model.max_tokens > 0 else None

    if model.provider == LLMProvider.OLLAMA:
        from langchain_ollama import ChatOllama
        # Ollama's num_ctx allocates KV-cache memory upfront AND makes
        # per-token inference slower as it grows. On CPU a 32k context
        # with a 7B model can push first-token latency past 30 seconds.
        # Cap at 8192 by default — enough for the system prompt +
        # 4 doc chunks + a long answer. Admins who truly need more can
        # override via the env var below.
        import os
        # Precedence: OLLAMA_MAX_CTX env var (if set) overrides everything,
        # otherwise use the admin-configured context_window on the LLMModel
        # row, otherwise 8192. Larger = fits more context but uses more RAM.
        env_ctx = os.environ.get("OLLAMA_MAX_CTX")
        if env_ctx:
            num_ctx = int(env_ctx)
        else:
            num_ctx = model.context_window or 8192

        # Per-request timeout. Without this an Ollama call that hangs
        # (model loading, OOM, swap thrashing, a dead TCP connection)
        # blocks the request forever — the user sees "loading…" with no
        # error. A 3-minute ceiling is enough even for long generations
        # on CPU and still fails cleanly when something is wrong.
        _timeout_s = int(os.environ.get("OLLAMA_TIMEOUT_S", "180"))

        return ChatOllama(
            base_url=model.base_url or settings.OLLAMA_BASE_URL,
            model=model.model_id,
            temperature=_temperature_for(model),
            num_predict=cap if cap is not None else -1,
            # Keep the model warm in Ollama's VRAM for 60 minutes between
            # requests. First call still pays the model-load cost; this
            # extends the "no cold-start" window so a user coming back
            # after lunch doesn't wait 30s again.
            keep_alive="60m",
            num_ctx=num_ctx,
            timeout=_timeout_s,          # httpx request timeout, seconds
            # Use half the cores — leaves headroom for Postgres/Celery/
            # Django to keep responding during inference instead of
            # fighting Ollama for CPU.
            num_thread=int(os.environ.get("OLLAMA_NUM_THREAD", "0")) or None,
        )
    if model.provider == LLMProvider.OPENAI:
        from langchain_openai import ChatOpenAI
        kwargs = dict(
            model=model.model_id,
            temperature=_temperature_for(model),
            api_key=model.api_key or settings.OPENAI_API_KEY,
            base_url=model.base_url or None,
        )
        # Omitting max_tokens lets the model use its full available budget.
        if cap is not None:
            kwargs["max_tokens"] = cap
        # Fail fast instead of silently waiting through long retry backoffs.
        kwargs["timeout"] = float(getattr(settings, "AGENT_LLM_TIMEOUT_S", 45))
        kwargs["max_retries"] = int(getattr(settings, "AGENT_LLM_MAX_RETRIES", 1))
        # Optional reasoning effort per role for reasoning models, e.g.
        # AGENT_REASONING_EFFORT="reasoning:low,sql:medium". Empty = off.
        effort = _reasoning_effort_for(model.role)
        if effort:
            kwargs["reasoning_effort"] = effort
        return ChatOpenAI(**kwargs)
    if model.provider == LLMProvider.ANTHROPIC:
        from langchain_anthropic import ChatAnthropic
        # Anthropic REQUIRES max_tokens — there's no "unlimited" value. We
        # use the configured context window as a sane ceiling when the
        # admin asked for no cap. The model will still stop early when
        # it's done; max_tokens is just the upper bound.
        return ChatAnthropic(
            model=model.model_id,
            temperature=_temperature_for(model),
            max_tokens=cap if cap is not None else (model.context_window or 8192),
            api_key=model.api_key or settings.ANTHROPIC_API_KEY,
        )
    if model.provider == LLMProvider.GOOGLE:
        from langchain_google_genai import ChatGoogleGenerativeAI
        kwargs = dict(
            model=model.model_id,
            temperature=_temperature_for(model),
            google_api_key=model.api_key or settings.GOOGLE_API_KEY,
        )
        if cap is not None:
            kwargs["max_output_tokens"] = cap
        return ChatGoogleGenerativeAI(**kwargs)
    raise ValueError(f"Unsupported provider: {model.provider}")


def get_llm_for_role(role: str, exclude_ids: Optional[list] = None):
    """Return the highest-priority healthy LLM for a given role.

    Falls back through the priority chain until something answers.
    """
    exclude_ids = exclude_ids or []
    candidates = (
        LLMModel.objects
        .filter(role=role, is_active=True)
        .exclude(id__in=exclude_ids)
        .order_by("priority")
    )
    from agents.trace import note
    skipped = []
    for candidate in candidates:
        if candidate.last_health_status in {"healthy", "unknown"}:
            if skipped:
                # A different model than usual: answers can change because of this.
                note(f"model {role}: using {candidate.name} because "
                     + ", ".join(f"{n} is {st}" for n, st in skipped))
            else:
                note(f"model {role}: {candidate.name}")
            return candidate, get_llm_instance(candidate)
        skipped.append((candidate.name, candidate.last_health_status))
    note(f"model {role}: NONE healthy ({', '.join(f'{n}={st}' for n, st in skipped)})")
    raise RuntimeError(f"No healthy LLM available for role '{role}'")


def get_embedding_model():
    """Return a LangChain Embeddings instance for the configured embedding model."""
    try:
        model, _ = get_llm_for_role(LLMRole.EMBEDDING)
    except RuntimeError:
        # Fallback to local Ollama embedding
        from langchain_ollama import OllamaEmbeddings
        import os as _os
        return OllamaEmbeddings(
            base_url=settings.OLLAMA_BASE_URL,
            model=settings.OLLAMA_EMBEDDING_MODEL,
            client_kwargs={"timeout": int(_os.environ.get("OLLAMA_EMBED_TIMEOUT_S", "60"))},
        )

    if model.provider == LLMProvider.OLLAMA:
        from langchain_ollama import OllamaEmbeddings
        import os as _os
        _timeout_s = int(_os.environ.get("OLLAMA_EMBED_TIMEOUT_S", "60"))
        # OllamaEmbeddings doesn't accept keep_alive (ChatOllama does);
        # the keep-alive is set per-request via the HTTP call body, so
        # we just configure the timeout here.
        return OllamaEmbeddings(
            base_url=model.base_url or settings.OLLAMA_BASE_URL,
            model=model.model_id,
            client_kwargs={"timeout": _timeout_s},
        )
    if model.provider == LLMProvider.OPENAI:
        from langchain_openai import OpenAIEmbeddings
        return OpenAIEmbeddings(
            model=model.model_id,
            api_key=model.api_key or settings.OPENAI_API_KEY,
        )
    raise ValueError(f"No embedding support for provider: {model.provider}")


def prewarm_models() -> None:
    """Fire a tiny request at each active Ollama model so it's loaded
    into memory BEFORE the user's first question hits.

    Without this, the first request after a container restart waits
    ~15-45 seconds for Ollama to read the model off disk, load it into
    memory, and warm the KV cache. The user experiences this as "the
    chatbot is broken". Running a 1-token warmup on startup shifts
    that cost off the user's critical path.

    Safe to call multiple times — Ollama no-ops a model that's already
    loaded.
    """
    import logging
    log = logging.getLogger(__name__)

    try:
        models = list(LLMModel.objects.filter(
            is_active=True,
            provider=LLMProvider.OLLAMA,
        ))
    except Exception as e:
        log.warning("prewarm_models: couldn't list LLMModel rows: %s", e)
        return

    from llm_models.models import LLMRole
    from django.conf import settings
    for m in models:
        try:
            log.info("prewarm: loading %s", m.name)
            if m.role == LLMRole.EMBEDDING:
                # Embedding models don't support chat — hit the embed API
                from langchain_ollama import OllamaEmbeddings
                emb = OllamaEmbeddings(
                    base_url=m.base_url or settings.OLLAMA_BASE_URL,
                    model=m.model_id,
                )
                emb.embed_query("hi")
            else:
                # Chat probe — cap tokens hard so unlimited-tokens config
                # doesn't make the prewarm take 30s.
                llm = get_llm_instance(m)
                for attr in ("num_predict", "max_tokens", "max_output_tokens"):
                    if hasattr(llm, attr):
                        try: setattr(llm, attr, 4)
                        except Exception: pass
                llm.invoke("hi")
            log.info("prewarm: %s ready", m.name)
        except Exception as e:
            log.warning("prewarm: %s failed (%s) — user's first request "
                        "may pay the cold-start cost", m.name, e)


def _reasoning_effort_for(role: str) -> str:
    raw = str(getattr(settings, "AGENT_REASONING_EFFORT", "") or "")
    for part in raw.split(","):
        if ":" in part:
            r, e = (x.strip() for x in part.split(":", 1))
            if r == str(role) and e:
                return e
    return ""


def _temperature_for(model) -> float:
    """Roles that must give the SAME output for the same input (query
    writing, routing, checking) run at a fixed temperature (default 0),
    whatever the model row says. Others use the admin's setting.
    AGENT_TEMPERATURE_BY_ROLE="sql:0,routing:0,validation:0" """
    raw = str(getattr(settings, "AGENT_TEMPERATURE_BY_ROLE", "sql:0,routing:0,validation:0") or "")
    for part in raw.split(","):
        if ":" in part:
            r, t = (x.strip() for x in part.split(":", 1))
            if r == str(model.role):
                try:
                    return float(t)
                except ValueError:
                    pass
    return model.temperature
