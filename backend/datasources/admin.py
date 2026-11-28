from django.contrib import admin
from .models import DataSource, SchemaTable, SchemaColumn, DataSourceGotcha


class SchemaColumnInline(admin.TabularInline):
    model = SchemaColumn
    extra = 0
    fields = ("name", "data_type", "is_nullable", "is_primary_key", "description")
    readonly_fields = ("name", "data_type")


@admin.register(DataSource)
class DataSourceAdmin(admin.ModelAdmin):
    list_display = ("name", "type", "access_level", "is_active", "last_connection_status", "last_schema_sync")
    list_filter = ("type", "access_level", "is_active")
    search_fields = ("name", "description")


@admin.register(SchemaTable)
class SchemaTableAdmin(admin.ModelAdmin):
    list_display = ("datasource", "schema_name", "table_name", "row_count", "last_synced")
    list_filter = ("datasource",)
    search_fields = ("table_name", "description")
    inlines = [SchemaColumnInline]


@admin.register(DataSourceGotcha)
class DataSourceGotchaAdmin(admin.ModelAdmin):
    list_display = ("datasource", "rule", "source", "confidence", "created_at")
    list_filter = ("datasource",)
    search_fields = ("rule", "source")
