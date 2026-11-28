from django.contrib import admin
from .models import LLMModel, LLMCallLog


@admin.register(LLMModel)
class LLMModelAdmin(admin.ModelAdmin):
    list_display = ("name", "provider", "model_id", "role", "priority", "is_active", "last_health_status")
    list_filter = ("provider", "role", "is_active")
    search_fields = ("name", "model_id")
    ordering = ("role", "priority")


@admin.register(LLMCallLog)
class LLMCallLogAdmin(admin.ModelAdmin):
    list_display = ("model", "node_name", "tokens_in", "tokens_out", "latency_ms", "success", "created_at")
    list_filter = ("success", "model", "node_name")
    readonly_fields = ("created_at",)
