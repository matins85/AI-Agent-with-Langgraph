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
        # Ollama uses num_predict=-1 for unlimited (generate until EOS or
        # context fills). Passing 0 would stop immediately.
        return ChatOllama(
            base_url=model.base_url or settings.OLLAMA_BASE_URL,
            model=model.model_id,
            temperature=model.temperature,
            num_predict=cap if cap is not None else -1,
            # Keep the model warm in Ollama's VRAM for 15 min between requests.
            # First call still pays the model-load cost; subsequent calls skip it.
            keep_alive="15m",
            # Full configured context window — the admin sets this per model.
            # Larger = fits more document chunks but uses more memory.
            num_ctx=model.context_window or 8192,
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
