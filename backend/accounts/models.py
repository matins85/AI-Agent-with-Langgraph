from django.contrib.auth.models import AbstractUser
from django.db import models


class User(AbstractUser):
    """Platform user. Extends Django's AbstractUser to give us room
    to add preferences, API keys, and workspace membership later."""

    email = models.EmailField(
        unique=True,
        help_text="Primary identifier for login. Must be unique across the platform.",
    )

    # UX preferences
    preferred_llm_model = models.ForeignKey(
        "llm_models.LLMModel",
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name="preferring_users",
        help_text="Override the default model router and force the agent to use "
                  "this specific model for this user's requests. Leave blank to "
                  "let the Model Selector pick by role + priority.",
    )
    show_agent_thinking = models.BooleanField(
        default=True,
        help_text="Whether to show the step-by-step agent reasoning panel in the "
                  "chat UI. Power users leave this on; casual users may prefer "
                  "just the final answer.",
    )

    created_at = models.DateTimeField(
        auto_now_add=True,
        help_text="When this user account was created.",
    )
    updated_at = models.DateTimeField(
        auto_now=True,
        help_text="Last modification time of any field on this user.",
    )

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = ["username"]

    class Meta:
        db_table = "accounts_user"
        ordering = ["-created_at"]

    def __str__(self):
        return self.email or self.username
