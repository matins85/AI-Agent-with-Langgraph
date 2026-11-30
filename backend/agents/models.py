"""Agent-related persistent state (semantic cache, learned queries)."""
from django.db import models
from django.conf import settings
from pgvector.django import VectorField


class SemanticCacheEntry(models.Model):
    """A question + answer we can reuse when a similar question comes in.

    Embeddings live in pgvector collection `semantic_cache` keyed by `id`.
    """
    question_hash = models.CharField(
        max_length=64, db_index=True,
        help_text="Fast-lookup hash of the normalised question (lowercased, whitespace-collapsed). "
                  "Catches exact repeats without having to compute embeddings.",
    )
    question = models.TextField(
        help_text="The user's original question that produced this cached answer.",
    )
    answer = models.TextField(
        help_text="The validated answer we gave. Reused verbatim on cache hits.",
    )
    scores = models.JSONField(
        default=dict, blank=True,
        help_text="Validator scores at the time the answer was cached — "
                  "only high-confidence answers should be cached in the first place.",
    )
    hit_count = models.IntegerField(
        default=0,
        help_text="How many times this cached entry has been reused.",
    )
    last_used_at = models.DateTimeField(
        null=True, blank=True,
        help_text="When this entry was last served. Entries not touched in 30 days "
                  "are evicted by the cleanup task.",
    )
    # Vector embedding of the question for semantic cache lookup.
    embedding = VectorField(dimensions=768, null=True, blank=True)
    # Sources + models_used snapshots at cache time so a cache hit can
    # repopulate the UI without re-running the pipeline.
    sources = models.JSONField(default=list, blank=True)
    models_used = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "agents_semantic_cache"
        ordering = ["-last_used_at"]


class LearnedQuery(models.Model):
    """A question + proven-correct query the agent can reuse.

    Populated when the user gives positive feedback on an answer.
    """
    datasource = models.ForeignKey(
        "datasources.DataSource", on_delete=models.CASCADE,
        related_name="learned_queries",
        help_text="Which data source this query was run against.",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL,
        help_text="User whose positive feedback promoted this query. Kept for audit; "
                  "the learned query itself is available to everyone with access to the source.",
    )
    question = models.TextField(
        help_text="The user's question that produced this query (as originally typed).",
    )
    reformulated_question = models.TextField(
        blank=True,
        help_text="The cleaned/reference-resolved version. Used for semantic matching against new questions.",
    )
    query_language = models.CharField(
        max_length=32, default="sql",
        help_text="What kind of query this is: 'sql', 'mongo', 'graphql', 'rest', etc. "
                  "Picks the right adapter when reused.",
    )
    query_text = models.TextField(
        help_text="The proven-correct query itself. Reused verbatim or lightly adapted when a similar question comes in.",
    )
    result_summary = models.TextField(
        blank=True,
        help_text="One-line summary of what this query returns, e.g. 'Churn rate: 4.2%'. "
                  "Shown to the user as context when the agent reuses the query.",
    )
    times_reused = models.IntegerField(
        default=0,
        help_text="How many times this query has been reused since being learned. "
                  "High reuse count = trusted pattern.",
    )
    confidence = models.FloatField(
        default=1.0,
        help_text="0.0 to 1.0. Starts at 1.0 from positive user feedback; may be lowered "
                  "if later corrections invalidate it.",
    )
    # Vector embedding of the question for semantic retrieval.
    embedding = VectorField(dimensions=768, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "agents_learned_query"
        ordering = ["-times_reused", "-created_at"]
        indexes = [
            models.Index(fields=["datasource", "-times_reused"]),
        ]
