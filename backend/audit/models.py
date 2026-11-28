"""Audit log: every mutation on every data source + every agent action."""
from django.db import models
from django.conf import settings


class AuditEventType(models.TextChoices):
    AGENT_QUERY = "agent_query", "Agent query"
    AGENT_MUTATION = "agent_mutation", "Agent mutation"
    USER_LOGIN = "user_login", "User login"
    USER_LOGOUT = "user_logout", "User logout"
    DATASOURCE_CREATE = "datasource_create", "Data source created"
    DATASOURCE_UPDATE = "datasource_update", "Data source updated"
    DATASOURCE_DELETE = "datasource_delete", "Data source deleted"
    APPROVAL_GRANTED = "approval_granted", "Approval granted"
    APPROVAL_REJECTED = "approval_rejected", "Approval rejected"


class AuditEvent(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="audit_events",
        help_text="Who performed this action. Null for system-initiated events "
                  "(scheduled tasks, agent background work).",
    )
    event_type = models.CharField(
        max_length=32, choices=AuditEventType.choices,
        help_text="Category of action — determines retention policy and filtering in reports.",
    )

    resource_type = models.CharField(
        max_length=64, blank=True,
        help_text="What kind of resource was acted on, e.g. 'datasource', 'conversation', 'llm_model'.",
    )
    resource_id = models.CharField(
        max_length=64, blank=True,
        help_text="Primary key of the affected resource as a string. "
                  "String (not FK) because resource types vary and some use UUIDs vs ints.",
    )

    summary = models.CharField(
        max_length=512,
        help_text="One-line human-readable description of what happened — shown in the audit log UI.",
    )
    details = models.JSONField(
        default=dict, blank=True,
        help_text="Structured context: SQL that ran, rows affected, before/after diffs, etc.",
    )

    ip_address = models.GenericIPAddressField(
        null=True, blank=True,
        help_text="Client IP at the time of the action. Null for background tasks.",
    )
    user_agent = models.TextField(
        blank=True,
        help_text="Client User-Agent header. Useful for distinguishing web/mobile/API clients.",
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "audit_event"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "-created_at"]),
            models.Index(fields=["event_type", "-created_at"]),
            models.Index(fields=["resource_type", "resource_id"]),
        ]
