"""
LLM Model Registry.

Every LLM the agent can call lives here: local Ollama models,
cloud models from OpenAI/Anthropic/Google, and anything added later.
Each model has a role (reasoning, routing, sql, embedding) and a
priority — the Model Selector node picks the lowest-priority healthy
model that supports the requested role.
"""
from django.db import models
from common.fields import EncryptedCharField


class LLMProvider(models.TextChoices):
    OLLAMA = "ollama", "Ollama (local)"
    OPENAI = "openai", "OpenAI"
    ANTHROPIC = "anthropic", "Anthropic"
    GOOGLE = "google", "Google"
    CUSTOM = "custom", "Custom"


class LLMRole(models.TextChoices):
    REASONING = "reasoning", "General reasoning"
    ROUTING = "routing", "Fast routing / classification"
    SQL = "sql", "SQL generation"
    EMBEDDING = "embedding", "Text embedding"
    VALIDATION = "validation", "Response validation"
    VISION = "vision", "Multi-modal / vision"


class LLMModel(models.Model):
    name = models.CharField(
        max_length=128,
        help_text="Friendly display name shown in the admin and model picker, "
                  "e.g. 'Llama 3.1 8B (local)' or 'GPT-4o Mini'.",
    )
    provider = models.CharField(
        max_length=32,
        choices=LLMProvider.choices,
        help_text="Which LLM provider SDK to use when calling this model.",
    )
    model_id = models.CharField(
        max_length=128,
        help_text="Provider's exact model identifier, e.g. 'llama3.1:8b', "
                  "'gpt-4o', 'claude-opus-4-5'. Must match what the provider expects.",
    )
    role = models.CharField(
        max_length=32,
        choices=LLMRole.choices,
        help_text="What this model is used for. The Model Selector node picks "
                  "the lowest-priority healthy model matching the requested role.",
    )

    # Routing priority: lower = tried first
    priority = models.IntegerField(
        default=10,
        help_text="Routing priority — LOWER values are tried first. Use 1-10 for "
                  "preferred (local/cheap) models and 20+ for cloud fallbacks.",
    )

    # Provider connection
    base_url = models.CharField(
        max_length=256,
        blank=True,
        help_text="Override the default provider endpoint. Leave blank to use "
                  "the global default (e.g. OLLAMA_BASE_URL from settings).",
    )
    api_key = EncryptedCharField(
        max_length=256,
        blank=True,
        help_text="Encrypted at rest. Leave blank to fall back to the environment "
                  "variable for this provider (OPENAI_API_KEY, etc.).",
    )

    # Generation parameters
    temperature = models.FloatField(
        default=0.3,
        help_text="Sampling temperature. 0.0 = deterministic, 1.0 = creative. "
                  "Keep low (0.0-0.3) for SQL/routing, higher for creative tasks.",
    )
    max_tokens = models.IntegerField(
        default=0,
        help_text="Maximum tokens the model may generate in one response. "
                  "Set to 0 for no cap — the model keeps generating until it "
                  "emits a stop token or fills the context window. Set a "
                  "positive number only when you need a hard ceiling.",
    )
    context_window = models.IntegerField(
        default=32768,
        help_text="Model's total context window (input + output), in tokens. "
                  "The factory passes this to Ollama as num_ctx. A larger "
                  "window lets long documents fit without truncation but "
                  "uses more memory per request.",
    )
    system_prompt = models.TextField(
        blank=True,
        help_text="Optional system prompt prepended to every call with this model. "
                  "Leave blank to let each graph node supply its own.",
    )

    # Health
    is_active = models.BooleanField(
        default=True,
        help_text="If unchecked, the Model Selector will skip this model entirely.",
    )
    last_health_check = models.DateTimeField(
        null=True, blank=True,
        help_text="Timestamp of the last health ping (set by celery task).",
    )
    last_health_status = models.CharField(
        max_length=32,
        default="unknown",
        help_text="'healthy', 'unknown', or 'error: <class>'. Non-healthy models "
                  "are skipped by the router even if is_active=True.",
    )
    last_latency_ms = models.IntegerField(
        null=True, blank=True,
        help_text="Response time of the last health check in milliseconds.",
    )

    # Observability
    total_calls = models.BigIntegerField(
        default=0,
        help_text="Lifetime number of successful calls to this model.",
    )
    total_tokens_in = models.BigIntegerField(
        default=0,
        help_text="Lifetime prompt tokens sent to this model (for cost tracking).",
    )
    total_tokens_out = models.BigIntegerField(
        default=0,
        help_text="Lifetime completion tokens received from this model.",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "llm_models_model"
        ordering = ["role", "priority"]
        indexes = [
            models.Index(fields=["role", "priority", "is_active"]),
            models.Index(fields=["provider"]),
        ]
        unique_together = [("provider", "model_id", "role")]

    def __str__(self):
        return f"{self.name} ({self.provider}/{self.model_id})"


class LLMCallLog(models.Model):
    """One row per LLM call. Keep slim; archive to cold storage later."""
    model = models.ForeignKey(
        LLMModel, on_delete=models.CASCADE, related_name="calls",
        help_text="The model that handled this call.",
    )
    conversation_id = models.UUIDField(
        null=True, blank=True,
        help_text="Conversation this call belongs to (null for background tasks like health checks).",
    )
    node_name = models.CharField(
        max_length=64,
        help_text="Which LangGraph node issued this call, e.g. 'router', 'sql_generator', 'response_validator'.",
    )
    tokens_in = models.IntegerField(
        default=0,
        help_text="Prompt tokens sent for this single call.",
    )
    tokens_out = models.IntegerField(
        default=0,
        help_text="Completion tokens received from this single call.",
    )
    latency_ms = models.IntegerField(
        null=True, blank=True,
        help_text="End-to-end time from request to final token, in ms.",
    )
    success = models.BooleanField(
        default=True,
        help_text="False if the call failed. Error details go in the 'error' field.",
    )
    error = models.TextField(
        blank=True,
        help_text="Error message if the call failed. Empty on success.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "llm_models_call_log"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["conversation_id"]),
            models.Index(fields=["model", "created_at"]),
        ]
