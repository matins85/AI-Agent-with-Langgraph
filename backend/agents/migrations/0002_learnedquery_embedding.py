"""Add vector/JSON columns to agents_learned_query and agents_semantic_cache.

This migration is intentionally IDEMPOTENT at the database layer: it uses
`ADD COLUMN IF NOT EXISTS` so it can recover cleanly from a partial prior
run. If a previous attempt added learned_query.embedding but crashed
before adding the semantic_cache columns, re-running this migration
picks up exactly where it left off instead of erroring with
`DuplicateColumn`.

We use SeparateDatabaseAndState so Django's ORM state is still updated
with AddField operations (the model fields) while the actual DDL uses
the idempotent raw SQL above.
"""
from django.db import migrations, models
import pgvector.django


FORWARD_SQL = """
ALTER TABLE agents_learned_query
    ADD COLUMN IF NOT EXISTS embedding vector(768);

ALTER TABLE agents_semantic_cache
    ADD COLUMN IF NOT EXISTS embedding vector(768);

ALTER TABLE agents_semantic_cache
    ADD COLUMN IF NOT EXISTS sources jsonb NOT NULL DEFAULT '[]'::jsonb;

ALTER TABLE agents_semantic_cache
    ADD COLUMN IF NOT EXISTS models_used jsonb NOT NULL DEFAULT '[]'::jsonb;
"""

REVERSE_SQL = """
ALTER TABLE agents_learned_query DROP COLUMN IF EXISTS embedding;
ALTER TABLE agents_semantic_cache DROP COLUMN IF EXISTS embedding;
ALTER TABLE agents_semantic_cache DROP COLUMN IF EXISTS sources;
ALTER TABLE agents_semantic_cache DROP COLUMN IF EXISTS models_used;
"""


class Migration(migrations.Migration):
    dependencies = [("agents", "0001_initial")]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql=FORWARD_SQL,
                    reverse_sql=REVERSE_SQL,
                ),
            ],
            state_operations=[
                migrations.AddField(
                    model_name="learnedquery",
                    name="embedding",
                    field=pgvector.django.VectorField(
                        blank=True, dimensions=768, null=True
                    ),
                ),
                migrations.AddField(
                    model_name="semanticcacheentry",
                    name="embedding",
                    field=pgvector.django.VectorField(
                        blank=True, dimensions=768, null=True
                    ),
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
            ],
        ),
    ]
