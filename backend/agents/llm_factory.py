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
        max_ctx = int(os.environ.get("OLLAMA_MAX_CTX", "8192"))
        num_ctx = min(model.context_window or 8192, max_ctx)

        return ChatOllama(
            base_url=model.base_url or settings.OLLAMA_BASE_URL,
            model=model.model_id,
            temperature=model.temperature,
            num_predict=cap if cap is not None else -1,
            # Keep the model warm in Ollama's VRAM for 60 minutes between
            # requests. First call still pays the model-load cost; this
            # extends the "no cold-start" window so a user coming back
            # after lunch doesn't wait 30s again.
            keep_alive="60m",
            num_ctx=num_ctx,
            # Use half the cores — leaves headroom for Postgres/Celery/
            # Django to keep responding during inference instead of
            # fighting Ollama for CPU.
            num_thread=int(os.environ.get("OLLAMA_NUM_THREAD", "0")) or None,
        )
    if model.provider == LLMProvider.OPENAI:
        from langchain_openai import ChatOpenAI
        kwargs = dict(
            model=model.model_id,
            temperature=model.temperature,
            api_key=model.api_key or settings.OPENAI_API_KEY,
            base_url=model.base_url or None,
        )
        # Omitting max_tokens lets the model use its full available budget.
        if cap is not None:
            kwargs["max_tokens"] = cap
        return ChatOpenAI(**kwargs)
    if model.provider == LLMProvider.ANTHROPIC:
        from langchain_anthropic import ChatAnthropic
        # Anthropic REQUIRES max_tokens — there's no "unlimited" value. We
        # use the configured context window as a sane ceiling when the
        # admin asked for no cap. The model will still stop early when
        # it's done; max_tokens is just the upper bound.
        return ChatAnthropic(
            model=model.model_id,
            temperature=model.temperature,
            max_tokens=cap if cap is not None else (model.context_window or 8192),
            api_key=model.api_key or settings.ANTHROPIC_API_KEY,
        )
    if model.provider == LLMProvider.GOOGLE:
        from langchain_google_genai import ChatGoogleGenerativeAI
        kwargs = dict(
            model=model.model_id,
            temperature=model.temperature,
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
    for candidate in candidates:
        if candidate.last_health_status in {"healthy", "unknown"}:
            return candidate, get_llm_instance(candidate)
    raise RuntimeError(f"No healthy LLM available for role '{role}'")


def get_embedding_model():
    """Return a LangChain Embeddings instance for the configured embedding model."""
    try:
        model, _ = get_llm_for_role(LLMRole.EMBEDDING)
    except RuntimeError:
        # Fallback to local Ollama embedding
        from langchain_ollama import OllamaEmbeddings
        return OllamaEmbeddings(
            base_url=settings.OLLAMA_BASE_URL,
            model=settings.OLLAMA_EMBEDDING_MODEL,
        )

    if model.provider == LLMProvider.OLLAMA:
        from langchain_ollama import OllamaEmbeddings
        return OllamaEmbeddings(
            base_url=model.base_url or settings.OLLAMA_BASE_URL,
            model=model.model_id,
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

    for m in models:
        try:
            llm = get_llm_instance(m)
            log.info("prewarm: loading %s", m.name)
            # Smallest possible generation; just forces model load + KV init
            llm.invoke("hi")
            log.info("prewarm: %s ready", m.name)
        except Exception as e:
            log.warning("prewarm: %s failed (%s) — user's first request "
                        "may pay the cold-start cost", m.name, e)
