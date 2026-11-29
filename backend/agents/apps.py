import os
import threading
from django.apps import AppConfig


class AgentsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "agents"
    verbose_name = "LangGraph Agents"

    def ready(self):
        """Pre-warm Ollama models in a background thread so the first
        user request doesn't pay the cold-load cost.

        Guards:
            - Skip in management commands (migrate, shell, etc.) — don't
              block `python manage.py migrate` by loading an LLM.
            - Skip in the reloader's PARENT process — uvicorn's --reload
              forks a worker, and we only want the worker to warm up.
            - Opt-out via DISABLE_LLM_PREWARM=1 for devs who don't want
              the extra startup noise.
        """
        if os.environ.get("DISABLE_LLM_PREWARM") == "1":
            return

        # Common no-op contexts
        import sys
        if any(cmd in sys.argv for cmd in ("migrate", "makemigrations", "shell",
                                           "collectstatic", "createsuperuser",
                                           "test", "dbshell")):
            return

        def _warm():
            # Small delay so Django finishes booting and DB is reachable
            import time as _time
            _time.sleep(2)
            try:
                from .llm_factory import prewarm_models
                prewarm_models()
            except Exception:
                # Never let warmup failures break startup
                pass

        threading.Thread(target=_warm, name="llm-prewarm", daemon=True).start()
