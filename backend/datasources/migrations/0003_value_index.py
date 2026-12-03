from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("datasources", "0002_schema_intelligence"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        # Fuzzy text matching (similarity / % operator) for value lookup.
        migrations.RunSQL(
            "CREATE EXTENSION IF NOT EXISTS pg_trgm;",
            reverse_sql=migrations.RunSQL.noop,
        ),
        migrations.CreateModel(
            name="ColumnValue",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("value", models.TextField(help_text="The value exactly as stored in the source.")),
                ("norm", models.TextField(help_text="Lower-cased, trimmed form used for matching.")),
                ("row_count", models.BigIntegerField(default=0)),
                ("group_label", models.TextField(blank=True, help_text="Values with the same label mean the same thing.")),
                ("group_source", models.CharField(blank=True, max_length=16, help_text="Who set the group: 'llm', 'user' or 'admin'.")),
                ("column", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="stored_values", to="datasources.schemacolumn")),
            ],
            options={"db_table": "datasources_column_value"},
        ),
        migrations.AddIndex(
            model_name="columnvalue",
            index=models.Index(fields=["column", "norm"], name="ds_colval_col_norm_idx"),
        ),
        migrations.RunSQL(
            "CREATE INDEX IF NOT EXISTS ds_colval_norm_trgm ON datasources_column_value "
            "USING gin (norm gin_trgm_ops);",
            reverse_sql="DROP INDEX IF EXISTS ds_colval_norm_trgm;",
        ),
        migrations.CreateModel(
            name="ValueAlias",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("alias", models.TextField(help_text="The word as users say it (lower-cased).")),
                ("values", models.JSONField(default=list, help_text="Real stored values it means.")),
                ("source", models.CharField(default="user", max_length=16)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("column", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="aliases", to="datasources.schemacolumn")),
                ("created_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to=settings.AUTH_USER_MODEL)),
            ],
            options={"db_table": "datasources_value_alias", "unique_together": {("column", "alias")}},
        ),
    ]
