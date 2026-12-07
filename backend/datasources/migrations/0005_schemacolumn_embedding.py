import pgvector.django
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [("datasources", "0004_remove_column_value")]

    operations = [
        migrations.AddField(
            model_name="schemacolumn",
            name="embedding",
            field=pgvector.django.VectorField(
                blank=True, dimensions=768, null=True,
                help_text="Meaning fingerprint of this column (name, meaning and real "
                          "example values) used to map ideas in a question to columns.",
            ),
        ),
    ]
