from django.db import migrations
import pgvector.django


class Migration(migrations.Migration):
    dependencies = [("datasources", "0001_initial")]

    operations = [
        migrations.AddField(
            model_name="schematable",
            name="embedding",
            field=pgvector.django.VectorField(blank=True, dimensions=768, null=True),
        ),
    ]
