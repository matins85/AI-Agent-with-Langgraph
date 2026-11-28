"""
Celery configuration for the chatbot server.

Queues:
    - priority:       user-facing fast tasks (small LLM calls, cache refresh)
    - ingest:         document chunking + embedding (heavy)
    - analytics:      scheduled reports, data profiling
    - maintenance:    schema sync, memory cleanup, cache eviction
    - default:        everything else
"""
import os
from celery import Celery
from celery.schedules import crontab

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "chatbot_server.settings")

app = Celery("chatbot_server")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()


# ==============================================================================
# Scheduled tasks
# ==============================================================================
app.conf.beat_schedule = {
    # Refresh schema introspection every 6 hours per registered data source
    "sync-datasource-schemas": {
        "task": "datasources.tasks.sync_all_schemas",
        # "schedule": crontab(hour="*/6", minute=0),
        'schedule': 10.0,  # Every 10 seconds
    },

    # Update statistical profiles nightly
    "profile-datasource-stats": {
        "task": "datasources.tasks.profile_all_datasources",
        # "schedule": crontab(hour=2, minute=30),
        'schedule': 10.0,  # Every 10 seconds
    },

    # Purge stale semantic cache entries daily
    "cleanup-semantic-cache": {
        "task": "agents.tasks.cleanup_semantic_cache",
        "schedule": crontab(hour=3, minute=0),
    },

    # Summarise and archive old conversations weekly
    "archive-old-conversations": {
        "task": "conversations.tasks.archive_old_conversations",
        "schedule": crontab(day_of_week=0, hour=4, minute=0),
    },

    # Health check on Ollama + cloud LLMs every 5 minutes
    "llm-health-check": {
        "task": "llm_models.tasks.check_llm_health",
        "schedule": 300.0,
    },
}


@app.task(bind=True)
def debug_task(self):
    print(f"Request: {self.request!r}")
