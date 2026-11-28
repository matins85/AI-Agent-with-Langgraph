from rest_framework import serializers
from .models import DataSource, SchemaTable, SchemaColumn


class SchemaColumnSerializer(serializers.ModelSerializer):
    class Meta:
        model = SchemaColumn
        fields = ["id", "name", "data_type", "is_nullable", "is_primary_key",
                  "is_foreign_key", "foreign_key_ref", "description",
                  "statistics", "gotchas"]


class SchemaTableSerializer(serializers.ModelSerializer):
    columns = SchemaColumnSerializer(many=True, read_only=True)

    class Meta:
        model = SchemaTable
        fields = ["id", "datasource", "schema_name", "table_name", "description",
                  "row_count", "size_bytes", "intelligence", "columns",
                  "last_synced", "created_at", "updated_at"]
        read_only_fields = ["id", "datasource", "last_synced", "created_at", "updated_at"]


class DataSourceSerializer(serializers.ModelSerializer):
    table_count = serializers.SerializerMethodField()

    class Meta:
        model = DataSource
        fields = ["id", "name", "description", "type", "access_level",
                  "host", "port", "database_name",
                  "username", "password", "connection_string", "extra_options",
                  "is_active", "last_connection_status", "last_connection_test",
                  "last_schema_sync", "table_count",
                  "created_at", "updated_at"]
        read_only_fields = ["id", "last_connection_test", "last_connection_status",
                            "last_schema_sync", "created_at", "updated_at"]
        extra_kwargs = {
            "password": {"write_only": True, "required": False},
            "connection_string": {"write_only": True, "required": False},
        }

    def get_table_count(self, obj):
        return obj.tables.count()
