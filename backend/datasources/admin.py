from django.contrib import admin
from .models import DataSource, SchemaTable, SchemaColumn, DataSourceGotcha, ValueAlias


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


@admin.register(ValueAlias)
class ValueAliasAdmin(admin.ModelAdmin):
    """Words people use for real values, saved when a user answers the
    agent's clarification question (or added here by an admin)."""
    list_display = ("alias", "values", "source", "column", "created_by", "created_at")
    list_filter = ("source",)
    search_fields = ("alias", "column__name", "column__table__table_name")
    raw_id_fields = ("column", "created_by")
