from django.contrib import admin
from .models import SemanticCacheEntry, LearnedQuery


@admin.register(SemanticCacheEntry)
class SemanticCacheEntryAdmin(admin.ModelAdmin):
    list_display = ("question", "hit_count", "last_used_at", "created_at")
    search_fields = ("question", "answer")


@admin.register(LearnedQuery)
class LearnedQueryAdmin(admin.ModelAdmin):
    list_display = ("question", "datasource", "times_reused", "confidence", "created_at")
    list_filter = ("datasource", "query_language")
    search_fields = ("question", "query_text")
