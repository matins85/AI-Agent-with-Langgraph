from django.db import migrations, models
import pgvector.django


class Migration(migrations.Migration):
    dependencies = [("agents", "0001_initial")]

    operations = [
        migrations.AddField(
            model_name="learnedquery",
            name="embedding",
            field=pgvector.django.VectorField(blank=True, dimensions=768, null=True),
        ),
        migrations.AddField(
            model_name="semanticcacheentry",
            name="embedding",
            field=pgvector.django.VectorField(blank=True, dimensions=768, null=True),
        ),
        migrations.AddField(
            model_name="semanticcacheentry",
            name="sources",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name="semanticcacheentry",
            name="models_used",
            field=models.JSONField(blank=True, default=list),
        ),
    ]
