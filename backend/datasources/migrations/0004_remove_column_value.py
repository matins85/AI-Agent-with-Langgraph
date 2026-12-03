from django.db import migrations


class Migration(migrations.Migration):
    """Remove the value index table (enriched schema statistics are used
    instead). Remembered meanings (ValueAlias) are kept."""

    dependencies = [("datasources", "0003_value_index")]

    operations = [
        migrations.RunSQL(
            "DROP INDEX IF EXISTS ds_colval_norm_trgm;",
            reverse_sql=migrations.RunSQL.noop,
        ),
        migrations.DeleteModel(name="ColumnValue"),
    ]
