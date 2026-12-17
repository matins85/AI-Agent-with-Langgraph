"""
Data Source Registry.

Every database, API, document store, or cloud bucket the agent can
access lives here. Credentials are encrypted at rest. Schema metadata
(table structure, statistics, gotchas) is attached and refreshed by
the schema_intelligence pipeline.
"""
import uuid
from django.conf import settings
from django.db import models
from pgvector.django import VectorField
from common.fields import EncryptedCharField, EncryptedTextField


class DataSourceType(models.TextChoices):
    POSTGRES = "postgres", "PostgreSQL"
    MYSQL = "mysql", "MySQL"
    MSSQL = "mssql", "Microsoft SQL Server"
    SQLITE = "sqlite", "SQLite"
    MONGODB = "mongodb", "MongoDB"
    ELASTICSEARCH = "elasticsearch", "Elasticsearch"
    REDIS = "redis", "Redis"
    REST_API = "rest_api", "REST API"
    GRAPHQL_API = "graphql_api", "GraphQL API"
    S3 = "s3", "AWS S3"
    FILESYSTEM = "filesystem", "Local filesystem"


class AccessLevel(models.TextChoices):
    READ_ONLY = "read_only", "Read only"
    READ_WRITE = "read_write", "Read + write"
    FULL = "full", "Full (write + schema changes)"


class DataSource(models.Model):
    """A database, API, or other store the agent can query."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(
        max_length=128, unique=True,
        help_text="Unique friendly name, e.g. 'production_db', 'analytics_warehouse'. "
                  "The agent uses this name when referring to the source in responses.",
    )
    description = models.TextField(
        help_text="Short description of what this data source holds. "
                  "The agent reads this to decide WHEN to use it — be specific "
                  "about what kind of data lives here and what it's useful for.",
    )
    type = models.CharField(
        max_length=32, choices=DataSourceType.choices,
        help_text="Determines which connector/driver the agent uses to talk to this source.",
    )
    access_level = models.CharField(
        max_length=16,
        choices=AccessLevel.choices,
        default=AccessLevel.READ_ONLY,
        help_text="What the agent is allowed to do here. Start with read_only; "
                  "read_write enables mutation planning (with human approval).",
    )

    # Connection (encrypted)
    host = models.CharField(
        max_length=256, blank=True,
        help_text="Server hostname or IP. Leave blank if using connection_string.",
    )
    port = models.IntegerField(
        null=True, blank=True,
        help_text="Server port. Leave blank for the provider's default (e.g. 5432 for Postgres).",
    )
    database_name = models.CharField(
        max_length=128, blank=True,
        help_text="Database or schema name on the server.",
    )
    username = EncryptedCharField(
        max_length=128, blank=True,
        help_text="Database username (encrypted at rest).",
    )
    password = EncryptedCharField(
        max_length=256, blank=True,
        help_text="Database password (encrypted at rest).",
    )
    connection_string = EncryptedTextField(
        blank=True,
        help_text="Full DSN/URI, encrypted at rest. If set, this overrides host/port/user/password. "
                  "Example: 'postgresql://user:pass@host:5432/db?sslmode=require'.",
    )
    extra_options = models.JSONField(
        default=dict, blank=True,
        help_text="Provider-specific extras (SSL options, auth source for MongoDB, etc.) "
                  "passed to the underlying driver.",
    )

    # State
    is_active = models.BooleanField(
        default=True,
        help_text="If unchecked, the agent will not query this source and the schema sync will skip it.",
    )
    last_connection_test = models.DateTimeField(
        null=True, blank=True,
        help_text="When the connection was last tested (via the Test Connection endpoint).",
    )
    last_connection_status = models.CharField(
        max_length=32, default="unknown",
        help_text="Result of the last connection test: 'ok', 'failed', 'timeout', etc.",
    )
    last_schema_sync = models.DateTimeField(
        null=True, blank=True,
        help_text="When the schema introspection job last ran for this source.",
    )

    # Access control
    allowed_users = models.ManyToManyField(
        "accounts.User",
        blank=True,
        related_name="accessible_datasources",
        help_text="Users permitted to query this source. Leave empty to grant access to every user.",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "datasources_datasource"
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.type})"


class SchemaTable(models.Model):
    """One row per table/collection in a data source.

    This is the Schema Intelligence record for a single table —
    rich metadata the agent uses to write correct queries.
    """
    datasource = models.ForeignKey(
        DataSource,
        on_delete=models.CASCADE,
        related_name="tables",
        help_text="The data source this table belongs to.",
    )
    schema_name = models.CharField(
        max_length=128, blank=True,
        help_text="Schema/namespace prefix, e.g. 'public' in Postgres or 'dbo' in MSSQL. "
                  "Leave blank for sources that don't use schemas (SQLite, MongoDB).",
    )
    table_name = models.CharField(
        max_length=128,
        help_text="Table or collection name as it appears in the source.",
    )

    description = models.TextField(
        blank=True,
        help_text="Human-written description of what this table holds and when the agent should use it. "
                  "This is PRIME real estate — the agent reads this to decide which table answers a query.",
    )
    row_count = models.BigIntegerField(
        null=True, blank=True,
        help_text="Approximate row count from the last schema sync. "
                  "Used to warn against running unbounded queries.",
    )
    size_bytes = models.BigIntegerField(
        null=True, blank=True,
        help_text="On-disk size in bytes from the last sync.",
    )

    # The full Schema Intelligence payload — columns, stats, gotchas, sample_queries
    # Schema:
    #   {
    #     "columns": {...},
    #     "relationships": {...},
    #     "common_joins": [...],
    #     "gotchas": [...],
    #     "sample_queries": [...],
    #     "business_context": {...}
    #   }
    intelligence = models.JSONField(default=dict, blank=True)

    # Vector embedding of "table_name + description + column_names".
    # Populated during schema sync. Lets find_relevant_tables do
    # semantic similarity lookup via pgvector instead of keyword icontains.
    embedding = VectorField(dimensions=768, null=True, blank=True)

    last_synced = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "datasources_schema_table"
        unique_together = [("datasource", "schema_name", "table_name")]
        indexes = [
            models.Index(fields=["datasource"]),
            models.Index(fields=["table_name"]),
        ]

    def __str__(self):
        prefix = f"{self.schema_name}." if self.schema_name else ""
        return f"{self.datasource.name}:{prefix}{self.table_name}"


class SchemaColumn(models.Model):
    """One row per column. Denormalised for fast querying from the agent."""
    table = models.ForeignKey(
        SchemaTable, on_delete=models.CASCADE, related_name="columns",
        help_text="The table this column belongs to.",
    )
    name = models.CharField(
        max_length=128,
        help_text="Column name exactly as it appears in the source.",
    )
    data_type = models.CharField(
        max_length=64,
        help_text="Source-native data type, e.g. 'varchar(255)', 'timestamp with time zone', 'jsonb'.",
    )
    is_nullable = models.BooleanField(
        default=True,
        help_text="Whether NULL is allowed by the schema.",
    )
    is_primary_key = models.BooleanField(
        default=False,
        help_text="True if this column is part of the primary key.",
    )
    is_foreign_key = models.BooleanField(
        default=False,
        help_text="True if this column references another table.",
    )
    foreign_key_ref = models.CharField(
        max_length=256, blank=True,
        help_text="Referenced column in 'schema.table.column' form, e.g. 'public.users.id'.",
    )

    description = models.TextField(
        blank=True,
        help_text="Human explanation of what this column holds. The agent uses this to pick "
                  "the right column when a user's question is ambiguous.",
    )
    statistics = models.JSONField(
        default=dict, blank=True,
        help_text="Profile data: min/max/mean/median/distinct_count/null_percentage. "
                  "Refreshed nightly by the profiling job.",
    )
    embedding = VectorField(
        dimensions=768, null=True, blank=True,
        help_text="Meaning fingerprint of this column (name, meaning and real "
                  "example values) used to map ideas in a question to columns.",
    )
    gotchas = models.JSONField(
        default=list, blank=True,
        help_text="Column-level notes the agent should always apply. "
                  "Example: ['NULL means tax-exempt, not zero — always COALESCE in aggregations'].",
    )

    class Meta:
        db_table = "datasources_schema_column"
        unique_together = [("table", "name")]
        ordering = ["table", "name"]

    def __str__(self):
        return f"{self.table}.{self.name}"


class DataSourceGotcha(models.Model):
    """Business-rule-level corrections learned from user feedback.

    When the user says 'exclude trial users from churn' this is where
    that rule gets saved so every future query applies it.
    """
    datasource = models.ForeignKey(
        DataSource, on_delete=models.CASCADE, related_name="learned_rules",
        help_text="The data source this rule applies to.",
    )
    rule = models.TextField(
        help_text="The business rule in plain English, e.g. "
                  "'When calculating churn, exclude users where subscription_type = trial'.",
    )
    applies_to = models.JSONField(
        default=list,
        help_text="List of tables/columns this rule applies to, e.g. "
                  "['users', 'subscriptions']. Used to retrieve the rule only when "
                  "relevant tables are in play.",
    )
    source = models.CharField(
        max_length=256,
        help_text="Where this rule came from — e.g. 'user correction on 2026-11-27', "
                  "'imported from data_dictionary.md', 'business analyst'.",
    )
    confidence = models.FloatField(
        default=1.0,
        help_text="0.0 to 1.0. Rules learned from direct user corrections start at 1.0; "
                  "inferred rules may be lower.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "datasources_gotcha"
        ordering = ["-created_at"]



class ValueAlias(models.Model):
    """A word users use for one or more real values in a column, confirmed
    by a user answering a clarification question or set by an admin.
    Example: alias 'p' -> values ['Pending'] on a status column."""
    column = models.ForeignKey(
        SchemaColumn, on_delete=models.CASCADE, related_name="aliases",
    )
    alias = models.TextField(help_text="The word as users say it (lower-cased).")
    values = models.JSONField(default=list, help_text="Real stored values it means.")
    source = models.CharField(max_length=16, default="user")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "datasources_value_alias"
        unique_together = [("column", "alias")]

    def __str__(self):
        return f"{self.alias} -> {self.values}"


class MapLayer(models.Model):
    """Area boundaries (GeoJSON) used to shade regions on maps.

    Loaded once by an admin (upload a GeoJSON file, or import open
    boundaries with `manage.py import_boundaries`). When a result has a
    column of region names, the agent finds the layer and the property
    whose names actually match those values (compared, not guessed)."""
    name = models.CharField(max_length=200)
    source = models.CharField(max_length=300, blank=True,
                              help_text="Where the boundaries came from (file name or URL).")
    geojson = models.JSONField(help_text="A GeoJSON FeatureCollection.")
    name_properties = models.JSONField(
        default=list, blank=True,
        help_text="Feature properties that hold text names (filled automatically).")
    feature_count = models.IntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "datasources_map_layer"

    def __str__(self):
        return f"{self.name} ({self.feature_count} areas)"


class ImportStatus(models.TextChoices):
    UPLOADING = "uploading", "Uploading"
    QUEUED = "queued", "Waiting to restore"
    DETECTING = "detecting", "Checking the file"
    PREPARING = "preparing", "Unpacking"
    RESTORING = "restoring", "Restoring"
    FINISHING = "finishing", "Setting up the data source"
    READY = "ready", "Ready"
    FAILED = "failed", "Failed"
    CANCELLED = "cancelled", "Cancelled"


class DatabaseImport(models.Model):
    """A database dump uploaded by a user and restored into its own,
    isolated database, which then becomes a data source.

    The file arrives in pieces (resumable upload), then a background job
    works out what kind of dump it is, restores it with the right tool as
    a restricted database user, and registers the result as a DataSource.
    """
    ACTIVE = (ImportStatus.QUEUED, ImportStatus.DETECTING, ImportStatus.PREPARING,
              ImportStatus.RESTORING, ImportStatus.FINISHING)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="database_imports",
        help_text="Who uploaded the dump.",
    )
    name = models.CharField(max_length=128, blank=True,
                            help_text="Name for the new data source (made from the file name if empty).")
    description = models.TextField(blank=True,
                                   help_text="What the data is about; helps the agent choose this source.")

    original_filename = models.CharField(max_length=512)
    size_bytes = models.BigIntegerField(help_text="Full size of the uploaded file.")
    received_bytes = models.BigIntegerField(default=0, help_text="How much has arrived so far.")
    fingerprint = models.CharField(
        max_length=600, blank=True, db_index=True,
        help_text="Name, size and date of the user's file, to resume an interrupted upload.",
    )
    file_path = models.CharField(max_length=1024, blank=True)

    status = models.CharField(max_length=16, choices=ImportStatus.choices,
                              default=ImportStatus.UPLOADING, db_index=True)
    stage = models.CharField(max_length=300, blank=True, help_text="What is happening now, in plain words.")
    progress = models.FloatField(default=0.0, help_text="0 to 1 for the current stage.")

    detected_format = models.CharField(max_length=64, blank=True)
    engine = models.CharField(max_length=16, blank=True,
                              help_text="postgres / mysql / sqlite / mongodb")
    target_database = models.CharField(max_length=128, blank=True,
                                       help_text="The isolated database (or file) it was restored into.")
    warnings = models.JSONField(default=list, blank=True,
                                help_text="Problems the restore skipped over (first few, in plain words).")
    warning_count = models.IntegerField(default=0)
    error = models.TextField(blank=True)

    datasource = models.ForeignKey(DataSource, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="imports")
    cancel_requested = models.BooleanField(default=False)
    task_id = models.CharField(max_length=64, blank=True)

    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "datasources_database_import"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.original_filename} ({self.status})"
