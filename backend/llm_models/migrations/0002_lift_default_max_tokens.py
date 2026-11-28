"""Data + schema migration:
- Change max_tokens default: 4096 → 0 (meaning "no cap")
- Change context_window default: 8192 → 32768
- Bump any existing rows still at the OLD defaults up to the NEW ones,
  so users who never customised max_tokens get the unlimited behaviour
  the new default implies.
"""
from django.db import migrations, models


def lift_old_defaults(apps, schema_editor):
    LLMModel = apps.get_model("llm_models", "LLMModel")
    # Anything still at the old default is assumed un-customised.
    # If an admin actually wants 4096, they can set it back explicitly.
    LLMModel.objects.filter(max_tokens=4096).update(max_tokens=0)
    LLMModel.objects.filter(context_window=8192).update(context_window=32768)


def restore_old_defaults(apps, schema_editor):
    LLMModel = apps.get_model("llm_models", "LLMModel")
    LLMModel.objects.filter(max_tokens=0).update(max_tokens=4096)
    LLMModel.objects.filter(context_window=32768).update(context_window=8192)


class Migration(migrations.Migration):

    dependencies = [
        ("llm_models", "0001_initial"),
    ]

    operations = [
        migrations.AlterField(
            model_name="llmmodel",
            name="max_tokens",
            field=models.IntegerField(
                default=0,
                help_text=(
                    "Maximum tokens the model may generate in one response. "
                    "Set to 0 for no cap — the model keeps generating until "
                    "it emits a stop token or fills the context window. Set "
                    "a positive number only when you need a hard ceiling."
                ),
            ),
        ),
        migrations.AlterField(
            model_name="llmmodel",
            name="context_window",
            field=models.IntegerField(
                default=32768,
                help_text=(
                    "Model's total context window (input + output), in tokens. "
                    "The factory passes this to Ollama as num_ctx. A larger "
                    "window lets long documents fit without truncation but "
                    "uses more memory per request."
                ),
            ),
        ),
        migrations.RunPython(lift_old_defaults, reverse_code=restore_old_defaults),
    ]
