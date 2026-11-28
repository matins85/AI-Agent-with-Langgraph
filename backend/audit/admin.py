from django.contrib import admin
from .models import AuditEvent


@admin.register(AuditEvent)
class AuditEventAdmin(admin.ModelAdmin):
    list_display = ("event_type", "user", "resource_type", "resource_id", "created_at")
    list_filter = ("event_type", "resource_type")
    search_fields = ("summary", "resource_id")
    readonly_fields = ("created_at",)
