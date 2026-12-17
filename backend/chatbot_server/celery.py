"""
Celery configuration for the chatbot server.

Queues:
    - priority:       user-facing fast tasks (small LLM calls, cache refresh)
    - default:        the fallback queue — any task without an explicit
                      routing rule lands here
    - analytics:      scheduled reports, data profiling
    - ingest:         document chunking + embedding (heavy)
    - maintenance:    schema sync, memory cleanup, cache eviction, health

    Worker assignments (see docker-compose.dev.yml):
        celery_worker  → priority, default, analytics
        celery_ingest  → ingest, maintenance
"""
import os
from celery import Celery
from celery.schedules import crontab

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "chatbot_server.settings")

app = Celery("chatbot_server")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()


# ==============================================================================
# Queue routing
#
# Without this, every .delay() call goes to Celery's unnamed default queue
# ("celery"), which NO worker in this project listens to — so tasks pile
# up in Redis and never execute. Route every known task to the queue a
# worker actually consumes.
#
# The default fallback is the "default" queue, which celery_worker picks
# up, so any newly-added task without an explicit route still runs.
# ==============================================================================
app.conf.task_default_queue = "default"

app.conf.task_routes = {
    # Document ingestion — heavy, goes to the ingest worker
    "documents.tasks.*": {"queue": "ingest"},

    # Schema introspection + data profiling — slow, periodic, on maintenance
    "datasources.tasks.sync_schema": {"queue": "maintenance"},
    "datasources.tasks.sync_all_schemas": {"queue": "maintenance"},
    "datasources.tasks.profile_all_datasources": {"queue": "maintenance"},

    # Housekeeping — low priority, runs on maintenance
    "agents.tasks.cleanup_semantic_cache": {"queue": "maintenance"},
    "conversations.tasks.archive_old_conversations": {"queue": "maintenance"},
    # A new conversation's title: quick, and the user is looking at the list.
    "conversations.tasks.generate_conversation_title": {"queue": "priority"},

    # Database dump restores — can run for hours, so they get their own
    # queue and worker (celery_restore) and never hold up other work.
    "datasources.tasks.restore_database_dump": {"queue": "restore"},
    # Removing a restored database is quick: never wait behind a restore.
    "datasources.tasks.drop_restored_database": {"queue": "priority"},
    "datasources.tasks.cleanup_stale_dump_uploads": {"queue": "maintenance"},

    # Health checks — short, frequent; go on priority so they don't wait
    # behind a long ingest
    "llm_models.tasks.check_llm_health": {"queue": "priority"},
}


# ==============================================================================
# Scheduled tasks
# ==============================================================================
app.conf.beat_schedule = {
    # Remove dump uploads that stopped part-way and were never resumed.
    "cleanup-stale-dump-uploads": {
        "task": "datasources.tasks.cleanup_stale_dump_uploads",
        "schedule": crontab(hour=3, minute=17),
    },
    # Refresh schema introspection every 6 hours per registered data source.
    # The user also gets a sync on create and can trigger one from the UI;
    # this is just the safety-net periodic refresh.
    "sync-datasource-schemas": {
        "task": "datasources.tasks.sync_all_schemas",
        "schedule": crontab(hour="*/6", minute=0),
        # 'schedule': 20.0,  # Every 10 seconds
    },

    # Deeper statistical profiling nightly — expensive, so off-hours.
    "profile-datasource-stats": {
        "task": "datasources.tasks.profile_all_datasources",
        "schedule": crontab(hour=2, minute=30),
        # 'schedule': 20.0,  # Every 10 seconds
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
        # 'schedule': 20.0,  # Every 10 seconds
    },
}


@app.task(bind=True)
def debug_task(self):
    print(f"Request: {self.request!r}")
