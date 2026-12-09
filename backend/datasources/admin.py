from django.contrib import admin, messages
from .models import DataSource, SchemaTable, SchemaColumn, DataSourceGotcha, ValueAlias, MapLayer


class HasFingerprintFilter(admin.SimpleListFilter):
    """Filter rows by whether their meaning fingerprint (embedding) exists."""
    title = "fingerprinted"
    parameter_name = "fingerprinted"

    def lookups(self, request, model_admin):
        return (("yes", "Yes"), ("no", "No"))

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.filter(embedding__isnull=False)
        if self.value() == "no":
            return queryset.filter(embedding__isnull=True)
        return queryset


@admin.display(boolean=True, description="Fingerprinted")
def fingerprinted(obj):
    """The fingerprint itself is 768 numbers; showing whether it exists is
    what's useful (and the field is never editable here)."""
    return obj.embedding is not None


class SchemaColumnInline(admin.TabularInline):
    model = SchemaColumn
    extra = 0
    fields = ("name", "data_type", "is_nullable", "is_primary_key", "description", fingerprinted)
    readonly_fields = ("name", "data_type", fingerprinted)


@admin.register(DataSource)
class DataSourceAdmin(admin.ModelAdmin):
    list_display = ("name", "type", "access_level", "is_active", "last_connection_status", "last_schema_sync")
    list_filter = ("type", "access_level", "is_active")
    search_fields = ("name", "description")


@admin.register(SchemaTable)
class SchemaTableAdmin(admin.ModelAdmin):
    list_display = ("datasource", "schema_name", "table_name", "row_count", fingerprinted,
                    "columns_fingerprinted", "last_synced")
    list_filter = ("datasource", HasFingerprintFilter)
    search_fields = ("table_name", "description")
    exclude = ("embedding",)
    inlines = [SchemaColumnInline]
    actions = ["rebuild_fingerprints"]

    @admin.display(description="Columns fingerprinted")
    def columns_fingerprinted(self, obj):
        total = obj.columns.count()
        done = obj.columns.filter(embedding__isnull=False).count()
        return f"{done}/{total}"

    @admin.action(description="Rebuild meaning fingerprints (table + columns)")
    def rebuild_fingerprints(self, request, queryset):
        from .column_index import embed_table, index_columns
        n_tables = n_cols = 0
        for t in queryset:
            try:
                embed_table(t)
                n_cols += index_columns([t], force=True)
                n_tables += 1
            except Exception as exc:
                self.message_user(request, f"{t.table_name}: {exc}", level=messages.ERROR)
        self.message_user(request, f"Rebuilt {n_tables} tables, {n_cols} columns.")


@admin.register(SchemaColumn)
class SchemaColumnAdmin(admin.ModelAdmin):
    list_display = ("name", "table", "data_type", "description", fingerprinted)
    list_filter = (HasFingerprintFilter, "table__datasource")
    search_fields = ("name", "description", "table__table_name")
    exclude = ("embedding",)
    raw_id_fields = ("table",)
    actions = ["rebuild_fingerprints"]

    @admin.action(description="Rebuild meaning fingerprints")
    def rebuild_fingerprints(self, request, queryset):
        from collections import defaultdict
        from .column_index import index_columns
        by_table = defaultdict(list)
        for c in queryset.select_related("table"):
            by_table[c.table].append(c.pk)
        n = 0
        for t, ids in by_table.items():
            t.columns.filter(pk__in=ids).update(embedding=None)
            n += index_columns([t])
        self.message_user(request, f"Rebuilt {n} column fingerprints.")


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



from django import forms


class MapLayerForm(forms.ModelForm):
    """Upload a GeoJSON file instead of pasting JSON."""
    upload = forms.FileField(required=False, help_text="A .geojson / .json file of area boundaries.")

    class Meta:
        model = MapLayer
        fields = ("name", "source", "is_active")

    def clean(self):
        data = super().clean()
        f = data.get("upload")
        if f:
            import json
            from .geo import to_feature_collection, text_properties
            try:
                fc = to_feature_collection(json.load(f))
            except Exception as exc:
                raise forms.ValidationError(f"Not a valid GeoJSON file: {exc}")
            self.instance.geojson = fc
            self.instance.name_properties = text_properties(fc)
            self.instance.feature_count = len(fc["features"])
            if not data.get("source"):
                self.instance.source = f.name
        elif not self.instance.pk:
            raise forms.ValidationError("Upload a GeoJSON file.")
        return data


@admin.register(MapLayer)
class MapLayerAdmin(admin.ModelAdmin):
    """Area boundaries used to shade regions on maps."""
    form = MapLayerForm
    list_display = ("name", "feature_count", "name_properties", "is_active", "created_at")
    list_filter = ("is_active",)
    search_fields = ("name", "source")
