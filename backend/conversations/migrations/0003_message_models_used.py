from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("conversations", "0002_message_sources")]
    operations = [
        migrations.AddField(
            model_name="message",
            name="models_used",
            field=models.JSONField(
                blank=True, default=list,
                help_text="LLM models that were invoked while producing this reply.",
            ),
        ),
    ]
