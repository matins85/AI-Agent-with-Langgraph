from django.contrib import admin, messages
from .models import (DataSource, SchemaTable, SchemaColumn, DataSourceGotcha, ValueAlias, MapLayer,
                     DatabaseImport, ImportStatus)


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


# ----------------------------------------------------------------------
# Database dump restores
# ----------------------------------------------------------------------
def _size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


@admin.register(DatabaseImport)
class DatabaseImportAdmin(admin.ModelAdmin):
    list_display = ("original_filename", "created_by", "status", "file_size", "progress_pct",
                    "engine", "detected_format", "datasource", "warning_count", "created_at")
    list_filter = ("status", "engine")
    search_fields = ("original_filename", "name", "description", "created_by__username")
    date_hierarchy = "created_at"
    list_select_related = ("created_by", "datasource")
    readonly_fields = ("id", "created_by", "original_filename", "file_size", "uploaded",
                       "status", "stage", "progress_pct", "detected_format", "engine",
                       "target_database", "datasource", "warning_count", "warnings", "error",
                       "cancel_requested", "task_id", "file_path", "fingerprint",
                       "started_at", "finished_at", "created_at", "updated_at")
    fieldsets = (
        (None, {"fields": ("id", "created_by", "original_filename", "name", "description")}),
        ("Progress", {"fields": ("status", "stage", "progress_pct", "file_size", "uploaded",
                                 "started_at", "finished_at")}),
        ("Result", {"fields": ("detected_format", "engine", "target_database", "datasource",
                               "warning_count", "warnings", "error")}),
        ("Technical", {"classes": ("collapse",),
                       "fields": ("file_path", "fingerprint", "task_id", "cancel_requested",
                                  "created_at", "updated_at")}),
    )
    actions = ("retry_restore", "cancel_restore")

    def has_add_permission(self, request):
        return False          # dumps are uploaded from the Data sources page

    @admin.display(description="Size", ordering="size_bytes")
    def file_size(self, obj):
        return _size(obj.size_bytes)

    @admin.display(description="Uploaded")
    def uploaded(self, obj):
        return f"{_size(obj.received_bytes)} of {_size(obj.size_bytes)}"

    @admin.display(description="Progress")
    def progress_pct(self, obj):
        if obj.status == ImportStatus.UPLOADING:
            return f"{obj.received_bytes / max(obj.size_bytes, 1):.0%} uploaded"
        return f"{obj.progress:.0%}"

    @admin.action(description="Retry the restore (failed or cancelled, file still on the server)")
    def retry_restore(self, request, queryset):
        import os
        from .tasks import restore_database_dump
        done = skipped = 0
        for imp in queryset:
            ok = (imp.status in (ImportStatus.FAILED, ImportStatus.CANCELLED) and imp.file_path
                  and os.path.exists(imp.file_path) and os.path.getsize(imp.file_path) == imp.size_bytes)
            if not ok:
                skipped += 1
                continue
            imp.status, imp.stage, imp.progress = ImportStatus.QUEUED, "Waiting for the restore worker", 0
            imp.error, imp.cancel_requested = "", False
            imp.save(update_fields=["status", "stage", "progress", "error", "cancel_requested", "updated_at"])
            restore_database_dump.delay(str(imp.pk))
            done += 1
        if done:
            self.message_user(request, f"{done} restore(s) queued again.", messages.SUCCESS)
        if skipped:
            self.message_user(request, f"{skipped} skipped: only failed or cancelled restores whose "
                                       "file is still on the server can be retried.", messages.WARNING)

    @admin.action(description="Cancel (uploading, waiting or restoring)")
    def cancel_restore(self, request, queryset):
        import os
        from django.utils import timezone
        n = 0
        for imp in queryset:
            if imp.status in (ImportStatus.UPLOADING, ImportStatus.QUEUED):
                if imp.file_path and os.path.exists(imp.file_path):
                    os.remove(imp.file_path)
                imp.status, imp.stage, imp.finished_at = ImportStatus.CANCELLED, "Cancelled", timezone.now()
                imp.save(update_fields=["status", "stage", "finished_at", "updated_at"])
                n += 1
            elif imp.status in DatabaseImport.ACTIVE:
                imp.cancel_requested, imp.stage = True, "Cancelling…"
                imp.save(update_fields=["cancel_requested", "stage", "updated_at"])
                n += 1
        self.message_user(request, f"{n} cancelled (a running restore stops within a few seconds).")

    def _cleanup(self, imp):
        """What deleting an import removes: its uploaded file, and a
        half-restored database that never became a data source."""
        import os
        if imp.file_path and os.path.exists(imp.file_path):
            os.remove(imp.file_path)
        if not imp.datasource_id and imp.engine:
            from .dumps.targets import name_for
            from .tasks import drop_restored_database
            drop_restored_database.delay(imp.engine, name_for(imp.pk))

    def delete_model(self, request, obj):
        if obj.status in DatabaseImport.ACTIVE:
            self.message_user(request, "Cancel the restore before deleting it.", messages.ERROR)
            return
        self._cleanup(obj)
        super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        active = queryset.filter(status__in=DatabaseImport.ACTIVE)
        if active.exists():
            self.message_user(request, f"{active.count()} running restore(s) were not deleted: "
                                       "cancel them first.", messages.WARNING)
        for imp in queryset.exclude(status__in=DatabaseImport.ACTIVE):
            self._cleanup(imp)
            imp.delete()

