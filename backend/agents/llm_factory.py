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
    """Instantiate a LangChain chat model for the given LLMModel row."""
    if model.provider == LLMProvider.OLLAMA:
        from langchain_ollama import ChatOllama
        return ChatOllama(
            base_url=model.base_url or settings.OLLAMA_BASE_URL,
            model=model.model_id,
            temperature=model.temperature,
            num_predict=model.max_tokens,
            # Keep the model warm in Ollama's VRAM for 15 min between requests.
            # First call still pays the model-load cost; subsequent calls skip it.
            keep_alive="15m",
            # Context window — used to be the default (2048) which truncates long prompts
            # and is slower per-token than a larger buffer.
            num_ctx=min(model.context_window, 8192),
        )
    if model.provider == LLMProvider.OPENAI:
        from langchain_openai import ChatOpenAI
        return ChatOpenAI(
            model=model.model_id,
            temperature=model.temperature,
            max_tokens=model.max_tokens,
            api_key=model.api_key or settings.OPENAI_API_KEY,
            base_url=model.base_url or None,
        )
    if model.provider == LLMProvider.ANTHROPIC:
        from langchain_anthropic import ChatAnthropic
        return ChatAnthropic(
            model=model.model_id,
            temperature=model.temperature,
            max_tokens=model.max_tokens,
            api_key=model.api_key or settings.ANTHROPIC_API_KEY,
        )
    if model.provider == LLMProvider.GOOGLE:
        from langchain_google_genai import ChatGoogleGenerativeAI
        return ChatGoogleGenerativeAI(
            model=model.model_id,
            temperature=model.temperature,
            max_output_tokens=model.max_tokens,
            google_api_key=model.api_key or settings.GOOGLE_API_KEY,
        )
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
