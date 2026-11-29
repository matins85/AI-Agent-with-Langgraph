"""Add Message.sources to persist citation evidence per assistant reply."""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("conversations", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="message",
            name="sources",
            field=models.JSONField(
                blank=True,
                default=list,
                help_text=(
                    "Evidence used to ground this reply — document chunks "
                    "that were retrieved and/or SQL queries that were "
                    "executed."
                ),
            ),
        ),
    ]
