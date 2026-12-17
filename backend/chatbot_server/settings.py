"""
Django settings for the AI Agent Chatbot platform.

Follows the patterns established in MpredictionServer for consistency.
"""
import os
import logging
from pathlib import Path
from datetime import timedelta

BASE_DIR = Path(__file__).resolve().parent.parent

# Load environment variables from .env file
try:
    from dotenv import load_dotenv
    env_path = BASE_DIR / '.env'
    if env_path.exists():
        load_dotenv(env_path)
except ImportError:
    pass

logger = logging.getLogger(__name__)

# ==============================================================================
# Helpers
# ==============================================================================

def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return int(default)


def _env_bool(name, default=False):
    raw_value = os.environ.get(name)
    if raw_value is None:
        return default
    return str(raw_value).strip().lower() in {"1", "true", "yes", "on"}


def _env_list(name, default=None):
    raw = os.environ.get(name, "")
    if not raw:
        return default or []
    return [item.strip() for item in raw.split(",") if item.strip()]


# ==============================================================================
# Environment
# ==============================================================================
ENVIRONMENT = os.environ.get("ENVIRONMENT", "development")
DEBUG = ENVIRONMENT in {"development", "test"}

SECRET_KEY = os.environ.get("SECRET_KEY", "dev-insecure-change-me")

# --- Third-party deprecation warnings ---------------------------------------
# LangGraph's own `langgraph.checkpoint.base.__init__` imports a serializer
# that warns about a default-argument change we have no way to pass
# through (we don't instantiate JsonPlusSerializer ourselves — LangGraph
# does it internally when `from langgraph.graph import StateGraph` runs).
# Silence that single warning class so it doesn't spam every SSE response.
# When we upgrade past langgraph 0.3, this filter can go.
import warnings as _warnings
try:
    from langchain_core._api import LangChainPendingDeprecationWarning as _LCPDW
    _warnings.filterwarnings(
        "ignore",
        category=_LCPDW,
        message=".*allowed_objects.*",
    )
except Exception:
    _warnings.filterwarnings("ignore", message=".*allowed_objects.*")
FIELD_ENCRYPTION_KEY = os.environ.get("FIELD_ENCRYPTION_KEY", "").encode("utf-8") or None

ALLOWED_HOSTS = ["web", "localhost", "127.0.0.1", "0.0.0.0"]
ALLOWED_HOSTS.extend(_env_list("ALLOWED_HOSTS"))

FRONT_END_URL = os.environ.get("FRONT_END_URL", "http://localhost:5173").strip()


# ==============================================================================
# Applications
# ==============================================================================
INSTALLED_APPS = [
    # Django core
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.humanize",
    "django.contrib.sites",

    # Third party
    "rest_framework",
    "rest_framework.authtoken",
    "rest_framework_simplejwt.token_blacklist",
    "corsheaders",
    "django_filters",
    "drf_spectacular",
    "django_celery_beat",
    "django_celery_results",
    "allauth",
    "allauth.account",
    "allauth.socialaccount",
    "dj_rest_auth",
    "dj_rest_auth.registration",
    "django_cleanup.apps.CleanupConfig",

    # Local apps
    "accounts",
    "authentication",
    "agents",
    "datasources",
    "conversations",
    "documents",
    "llm_models",
    "audit",
]

MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "allauth.account.middleware.AccountMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "audit.middleware.AuditLogMiddleware",
]

if DEBUG:
    INSTALLED_APPS.append("debug_toolbar")
    MIDDLEWARE.insert(0, "debug_toolbar.middleware.DebugToolbarMiddleware")
    INTERNAL_IPS = ["127.0.0.1"]
    # Debug Toolbar consumes the entire response body to inject its panel,
    # which breaks SSE / StreamingHttpResponse by buffering tokens until
    # the generator closes. Skip the toolbar for any streaming endpoint
    # so tokens flush to the browser in real time.
    def _show_toolbar(request):
        if request.META.get("REMOTE_ADDR") not in INTERNAL_IPS:
            return False
        if request.path.startswith("/agents/chat/stream"):
            return False
        accept = request.META.get("HTTP_ACCEPT", "")
        if "text/event-stream" in accept:
            return False
        return True
    DEBUG_TOOLBAR_CONFIG = {"SHOW_TOOLBAR_CALLBACK": _show_toolbar}

ROOT_URLCONF = "chatbot_server.urls"
WSGI_APPLICATION = "chatbot_server.wsgi.application"
ASGI_APPLICATION = "chatbot_server.asgi.application"

SITE_ID = 1

# ==============================================================================
# CORS
# ==============================================================================
CORS_ALLOW_CREDENTIALS = True
CORS_ALLOWED_ORIGINS = _env_list("UI_SERVER", ["http://localhost:5173", "http://127.0.0.1:5173"])
CORS_EXPOSE_HEADERS = ["Content-Type", "X-Request-Id"]

from corsheaders.defaults import default_headers  # noqa: E402
CORS_ALLOW_HEADERS = list(default_headers) + ["x-device-id", "x-session-id", "x-chunk-sha256"]  # x-chunk-sha256: dump upload pieces

CSRF_TRUSTED_ORIGINS = _env_list("CSRF_TRUSTED_ORIGINS", [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
])


# ==============================================================================
# Templates
# ==============================================================================
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]


# ==============================================================================
# Database — PostgreSQL + pgvector
# ==============================================================================
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.environ.get("DB_NAME", "chatbot"),
        "USER": os.environ.get("DB_USER", "chatbot"),
        "PASSWORD": os.environ.get("DB_PASSWORD", "chatbot"),
        "HOST": os.environ.get("DB_HOST", "db"),
        "PORT": os.environ.get("DB_PORT", "5432"),
        "CONN_MAX_AGE": 600,
        # Check a kept-open connection before reusing it, so a database restart
        # costs a reconnect instead of a "terminating connection" error.
        "CONN_HEALTH_CHECKS": True,
        "OPTIONS": {"connect_timeout": 10},
    }
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"


# ==============================================================================
# Redis + Cache + Sessions
# ==============================================================================
REDIS_URL = os.environ.get("REDIS_URL", "redis://redis:6379/0")

CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": REDIS_URL,
        "OPTIONS": {
            "CLIENT_CLASS": "django_redis.client.DefaultClient",
        },
    }
}

SESSION_ENGINE = "django.contrib.sessions.backends.cache"
SESSION_CACHE_ALIAS = "default"


# ==============================================================================
# Celery
# ==============================================================================
CELERY_BROKER_URL = REDIS_URL
CELERY_RESULT_BACKEND = "django-db"
CELERY_CACHE_BACKEND = "default"
CELERY_BEAT_SCHEDULER = "django_celery_beat.schedulers:DatabaseScheduler"
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TIMEZONE = "Africa/Lagos"
CELERY_TASK_TRACK_STARTED = True
CELERY_TASK_TIME_LIMIT = 30 * 60
CELERY_TASK_SOFT_TIME_LIMIT = 25 * 60


# ==============================================================================
# Authentication
# ==============================================================================
AUTH_USER_MODEL = "accounts.User"

AUTHENTICATION_BACKENDS = (
    "django.contrib.auth.backends.ModelBackend",
    "allauth.account.auth_backends.AuthenticationBackend",
)

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

ACCOUNT_LOGIN_METHODS = {"email"}
ACCOUNT_SIGNUP_FIELDS = ["email*", "password1*", "password2*"]
ACCOUNT_EMAIL_REQUIRED = True
ACCOUNT_UNIQUE_EMAIL = True
ACCOUNT_USER_MODEL_USERNAME_FIELD = "username"
ACCOUNT_EMAIL_VERIFICATION = "none"


# ==============================================================================
# REST Framework + JWT
# ==============================================================================
DEFAULT_RENDERER_CLASSES = ("rest_framework.renderers.JSONRenderer",)

DEFAULT_AUTHENTICATION_CLASSES = (
    "rest_framework_simplejwt.authentication.JWTAuthentication",
    "rest_framework.authentication.SessionAuthentication",
)

REST_FRAMEWORK = {
    "DEFAULT_RENDERER_CLASSES": DEFAULT_RENDERER_CLASSES,
    "DEFAULT_AUTHENTICATION_CLASSES": DEFAULT_AUTHENTICATION_CLASSES,
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 20,
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "DEFAULT_PERMISSION_CLASSES": ("rest_framework.permissions.IsAuthenticated",),
    "DEFAULT_FILTER_BACKENDS": [
        "django_filters.rest_framework.DjangoFilterBackend",
        "rest_framework.filters.SearchFilter",
        "rest_framework.filters.OrderingFilter",
    ],
    "DEFAULT_THROTTLE_CLASSES": [
        "rest_framework.throttling.AnonRateThrottle",
        "rest_framework.throttling.UserRateThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "anon": "1000/hour",
        "user": "5000/hour",
        "chat": "300/hour",       # chat message send
        "ingest": "60/hour",      # document upload
    },
}

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(days=7),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=30),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
    "AUTH_HEADER_TYPES": ("Bearer",),
}

REST_AUTH = {
    "USE_JWT": True,
    "JWT_AUTH_COOKIE": "auth-token",
    "JWT_AUTH_REFRESH_COOKIE": "refresh-token",
    "JWT_AUTH_SECURE": not DEBUG,
    "JWT_AUTH_HTTPONLY": True,
    "JWT_AUTH_SAMESITE": "Lax",
}

SPECTACULAR_SETTINGS = {
    "TITLE": "AI Agent Chatbot API",
    "DESCRIPTION": "LangGraph + LangChain powered agent chatbot with multi-datasource access",
    "VERSION": "v1",
    "SERVE_INCLUDE_SCHEMA": False,
}


# ==============================================================================
# Static & Media
# ==============================================================================
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"] if (BASE_DIR / "static").exists() else []

MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedStaticFilesStorage"},
}


# ==============================================================================
# Security
# ==============================================================================
SECURE_BROWSER_XSS_FILTER = True
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "SAMEORIGIN"
CSRF_COOKIE_SECURE = not DEBUG
SESSION_COOKIE_SECURE = not DEBUG


# ==============================================================================
# Internationalization
# ==============================================================================
LANGUAGE_CODE = "en-us"
TIME_ZONE = "Africa/Lagos"
USE_I18N = True
USE_TZ = True


# ==============================================================================
# LLM / AGENT CONFIGURATION
# ==============================================================================
# Ollama (local models) — preferred for cost reasons
OLLAMA_BASE_URL = os.environ.get("OLLAMA_BASE_URL", "http://host.docker.internal:11434")
OLLAMA_DEFAULT_MODEL = os.environ.get("OLLAMA_DEFAULT_MODEL", "llama3.1:8b")
OLLAMA_REASONING_MODEL = os.environ.get("OLLAMA_REASONING_MODEL", "llama3.1:70b")
OLLAMA_SQL_MODEL = os.environ.get("OLLAMA_SQL_MODEL", "codellama:13b")
OLLAMA_EMBEDDING_MODEL = os.environ.get("OLLAMA_EMBEDDING_MODEL", "nomic-embed-text")

# Cloud providers (fallback)
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
GOOGLE_API_KEY = os.environ.get("GOOGLE_API_KEY", "")

# LangSmith observability (optional)
LANGCHAIN_TRACING_V2 = _env_bool("LANGCHAIN_TRACING_V2", False)
LANGCHAIN_API_KEY = os.environ.get("LANGCHAIN_API_KEY", "")
LANGCHAIN_PROJECT = os.environ.get("LANGCHAIN_PROJECT", "chatbot-agent")

if LANGCHAIN_TRACING_V2:
    os.environ["LANGCHAIN_TRACING_V2"] = "true"
    os.environ["LANGCHAIN_API_KEY"] = LANGCHAIN_API_KEY
    os.environ["LANGCHAIN_PROJECT"] = LANGCHAIN_PROJECT

# pgvector collection names
VECTOR_COLLECTION_DOCUMENTS = "documents"
VECTOR_COLLECTION_QUERY_MEMORY = "query_memory"
VECTOR_COLLECTION_CONVERSATION_SUMMARIES = "conversation_summaries"
VECTOR_COLLECTION_SEMANTIC_CACHE = "semantic_cache"

# Agent behavior
AGENT_MAX_RETRIES = _env_int("AGENT_MAX_RETRIES", 2)
AGENT_RESPONSE_SCORE_PASS = 0.85
AGENT_RESPONSE_SCORE_WARN = 0.65
AGENT_RESPONSE_SCORE_RETRY = 0.40
AGENT_REFORMULATION_CONFIDENCE_THRESHOLD = 0.60
AGENT_SEMANTIC_CACHE_SIMILARITY = 0.95  # how close before we reuse a cached answer

# Which LLM role writes the table/column descriptions during schema
# enrichment. Enrichment runs as a background Celery task (nobody is
# waiting) and only once per table, so a cheaper role is reasonable here.
#   - "reasoning"  → richest descriptions (best quality, uses the smart model)
#   - "routing"    → faster/cheaper, descriptions are shallower
# Change it with AGENT_ENRICHMENT_ROLE in .env; no code change needed.
AGENT_ENRICHMENT_ROLE = os.environ.get("AGENT_ENRICHMENT_ROLE", "vision")

# Hard timeout (seconds) for the routing LLM call. Routing runs on every
# question; if the ROUTING model is briefly busy (e.g. a background
# enrichment job on the same local model), we don't want the question to
# hang. On timeout the agent falls back to treating it as a data question.
AGENT_ROUTING_TIMEOUT_S = _env_int("AGENT_ROUTING_TIMEOUT_S", 60)

# Mutation safety
AGENT_REQUIRE_APPROVAL_FOR_MUTATIONS = _env_bool("AGENT_REQUIRE_APPROVAL_FOR_MUTATIONS", True)
AGENT_MAX_ROWS_WITHOUT_EXPLICIT_CONFIRM = _env_int("AGENT_MAX_ROWS_WITHOUT_EXPLICIT_CONFIRM", 100)



# Extra LLM passes after the answer streams. Off = faster replies.
AGENT_VALIDATE_RESPONSES = os.environ.get("AGENT_VALIDATE_RESPONSES", "0") == "1"
AGENT_AGENTIC_RETRY = os.environ.get("AGENT_AGENTIC_RETRY", "0") == "1"
AGENT_ENRICHMENT_TIMEOUT_S = int(os.environ.get("AGENT_ENRICHMENT_TIMEOUT_S", "180"))
AGENT_ENRICHMENT_COL_BATCH = int(os.environ.get("AGENT_ENRICHMENT_COL_BATCH", "40"))
AGENT_ENRICHMENT_PAUSE_S = float(os.environ.get("AGENT_ENRICHMENT_PAUSE_S", "1"))

# Speed: how much data reaches the answer model, and hosted-model limits.
AGENT_MAX_ROWS_TO_LLM = int(os.environ.get("AGENT_MAX_ROWS_TO_LLM", "200"))
RAG_TOP_K = int(os.environ.get("RAG_TOP_K", "12"))
RAG_CANDIDATES_PER_QUERY = int(os.environ.get("RAG_CANDIDATES_PER_QUERY", "40"))
AGENT_LLM_TIMEOUT_S = float(os.environ.get("AGENT_LLM_TIMEOUT_S", "60"))
AGENT_LLM_MAX_RETRIES = int(os.environ.get("AGENT_LLM_MAX_RETRIES", "1"))
AGENT_REASONING_EFFORT = os.environ.get("AGENT_REASONING_EFFORT", "")
# Choosing the data source: closeness at which both top sources are tried,
# and score bonuses for a source named in the question / used last.
AGENT_SOURCE_MARGIN = float(os.environ.get("AGENT_SOURCE_MARGIN", "0.04"))
AGENT_SOURCE_NAME_BONUS = float(os.environ.get("AGENT_SOURCE_NAME_BONUS", "0.3"))
AGENT_SOURCE_FOLLOWUP_BONUS = float(os.environ.get("AGENT_SOURCE_FOLLOWUP_BONUS", "0.05"))
# Prompt size caps (tokens). Keep under your provider's per-minute limit
# (Groq on_demand gpt-oss-120b: 8,000 TPM). Raise these on a bigger plan.
AGENT_SQL_PROMPT_MAX_TOKENS = int(os.environ.get("AGENT_SQL_PROMPT_MAX_TOKENS", "20000")) # 5000
AGENT_ANSWER_PROMPT_MAX_TOKENS = int(os.environ.get("AGENT_ANSWER_PROMPT_MAX_TOKENS", "20000")) # 5000
# When two data sources are equally likely, query both and keep the one with
# data. Doubles query-writing tokens for those questions; turn off on small plans.
AGENT_SOURCE_COMPARE = os.environ.get("AGENT_SOURCE_COMPARE", "1") == "1"
# Question understanding: how many earlier messages it reads, and its reply cap
# (generous, because "thinking" models reason before writing the JSON).
AGENT_HISTORY_TURNS = int(os.environ.get("AGENT_HISTORY_TURNS", "6"))
AGENT_ROUTING_MAX_TOKENS = int(os.environ.get("AGENT_ROUTING_MAX_TOKENS", "700"))
# Consistency: fixed temperature for roles that must give the same output for
# the same input; rate-limit waits; past-query reuse (off: unverified examples).
AGENT_TEMPERATURE_BY_ROLE = os.environ.get("AGENT_TEMPERATURE_BY_ROLE", "sql:0,routing:0,validation:0")
AGENT_RATE_LIMIT_RETRIES = int(os.environ.get("AGENT_RATE_LIMIT_RETRIES", "2"))
AGENT_RATE_LIMIT_MAX_WAIT_S = float(os.environ.get("AGENT_RATE_LIMIT_MAX_WAIT_S", "15"))
AGENT_USE_LEARNED_QUERIES = os.environ.get("AGENT_USE_LEARNED_QUERIES", "0") == "1"
AGENT_LEARNED_MIN_SIMILARITY = float(os.environ.get("AGENT_LEARNED_MIN_SIMILARITY", "0.85"))
# Answer cache: exact question per user (similar-but-different questions such
# as another month or name must not share answers), expiring as data changes.
AGENT_SEMANTIC_CACHE_MODE = os.environ.get("AGENT_SEMANTIC_CACHE_MODE", "exact")
AGENT_SEMANTIC_CACHE_TTL_HOURS = float(os.environ.get("AGENT_SEMANTIC_CACHE_TTL_HOURS", "6"))
# Answer cache: OFF until answers are confirmed reliable. Every question is
# answered fresh. Set to 1 to turn it on.
AGENT_SEMANTIC_CACHE_ENABLED = os.environ.get("AGENT_SEMANTIC_CACHE_ENABLED", "0") == "1"
# Conversation memory within one conversation (a new conversation starts fresh).
AGENT_ANSWER_HISTORY_TURNS = int(os.environ.get("AGENT_ANSWER_HISTORY_TURNS", "6"))
AGENT_ANSWER_HISTORY_CHARS = int(os.environ.get("AGENT_ANSWER_HISTORY_CHARS", "600"))
AGENT_PLAN_HISTORY_TURNS = int(os.environ.get("AGENT_PLAN_HISTORY_TURNS", "4"))
# Saving what users said a word means (answers to the agent's questions) so
# OTHER conversations use it too. Off: each conversation starts fresh.
AGENT_REMEMBER_MEANINGS = os.environ.get("AGENT_REMEMBER_MEANINGS", "0") == "1"
# Longest the answer waits for the chart-design model before using the
# simple chart (a chart is an extra; the answer must not wait for it).
AGENT_CHART_TIMEOUT_S = float(os.environ.get("AGENT_CHART_TIMEOUT_S", "30"))
# A question that asks for several different results may be answered with
# up to this many separate queries (written in ONE request to the model).
AGENT_MAX_QUERY_PARTS = int(os.environ.get("AGENT_MAX_QUERY_PARTS", "10"))
# Longest a single data query may run before the database stops it
# (a badly written query can't hang the answer).
AGENT_QUERY_TIMEOUT_S = float(os.environ.get("AGENT_QUERY_TIMEOUT_S", "60"))

# ------------------------------------------------------------------
# Database dump uploads (restored into isolated databases)
# ------------------------------------------------------------------
# Where uploaded dumps (and restored SQLite files) are kept. Must be on a
# volume shared by the web container and the restore worker.
DUMP_STORAGE_DIR = os.environ.get("DUMP_STORAGE_DIR", str(MEDIA_ROOT / "dumps"))
DUMP_MAX_BYTES = int(float(os.environ.get("DUMP_MAX_GB", "500")) * 1024 ** 3)
DUMP_CHUNK_BYTES = int(os.environ.get("DUMP_CHUNK_MB", "8")) * 1024 ** 2
DUMP_MIN_FREE_BYTES = int(float(os.environ.get("DUMP_MIN_FREE_GB", "2")) * 1024 ** 3)
DUMP_KEEP_FILE_AFTER_RESTORE = os.environ.get("DUMP_KEEP_FILE_AFTER_RESTORE", "0") == "1"
DUMP_RESTORE_JOBS = int(os.environ.get("DUMP_RESTORE_JOBS", "4"))   # parallel pg_restore workers
DUMP_STALE_UPLOAD_DAYS = int(os.environ.get("DUMP_STALE_UPLOAD_DAYS", "3"))
# PostgreSQL dumps go into the app's own Postgres server by default, each
# into its own database owned by its own restricted role. The admin login
# (to create those) defaults to the app's database login.
DUMP_PG_HOST = os.environ.get("DUMP_PG_HOST", DATABASES["default"]["HOST"])
DUMP_PG_PORT = int(os.environ.get("DUMP_PG_PORT", DATABASES["default"]["PORT"] or 5432))
DUMP_PG_ADMIN_USER = os.environ.get("DUMP_PG_ADMIN_USER", DATABASES["default"]["USER"])
DUMP_PG_ADMIN_PASSWORD = os.environ.get("DUMP_PG_ADMIN_PASSWORD", DATABASES["default"]["PASSWORD"])
DUMP_PG_ADMIN_DB = os.environ.get("DUMP_PG_ADMIN_DB", DATABASES["default"]["NAME"])
# MySQL / MariaDB dumps go into the MariaDB service.
DUMP_MYSQL_HOST = os.environ.get("DUMP_MYSQL_HOST", "dumpmysql")
DUMP_MYSQL_PORT = int(os.environ.get("DUMP_MYSQL_PORT", "3306"))
DUMP_MYSQL_ROOT_PASSWORD = os.environ.get("DUMP_MYSQL_ROOT_PASSWORD", "dumproot")
# MongoDB dumps go into the MongoDB service.
DUMP_MONGO_HOST = os.environ.get("DUMP_MONGO_HOST", "dumpmongo")
DUMP_MONGO_PORT = int(os.environ.get("DUMP_MONGO_PORT", "27017"))
DUMP_MONGO_ROOT_USER = os.environ.get("DUMP_MONGO_ROOT_USER", "root")
DUMP_MONGO_ROOT_PASSWORD = os.environ.get("DUMP_MONGO_ROOT_PASSWORD", "dumproot")
# Tables with more rows than this get their per-column value statistics
# (distinct values, common values, examples) from a sample of this many
# rows during schema sync, instead of reading the whole table.
AGENT_STATS_SAMPLE_ROWS = int(os.environ.get("AGENT_STATS_SAMPLE_ROWS", "200000"))


# ----------------------------------------------------------------------
# Conversation titles
# ----------------------------------------------------------------------
# After the first answer, the fast (routing) model sums the conversation up
# in a short title. Until then, and if that fails, the first question is
# the title. A name the user types is never replaced.
CONVERSATION_SMART_TITLES = os.environ.get("CONVERSATION_SMART_TITLES", "true").lower() == "true"
CONVERSATION_TITLE_MAX_CHARS = int(os.environ.get("CONVERSATION_TITLE_MAX_CHARS", "60"))
CONVERSATION_TITLE_MIN_WORDS = int(os.environ.get("CONVERSATION_TITLE_MIN_WORDS", "2"))
CONVERSATION_TITLE_MAX_WORDS = int(os.environ.get("CONVERSATION_TITLE_MAX_WORDS", "6"))
# Reply-length cap: generous because "thinking" models reason before the JSON.
CONVERSATION_TITLE_MAX_TOKENS = int(os.environ.get("CONVERSATION_TITLE_MAX_TOKENS", "400"))
CONVERSATION_TITLE_QUESTION_CHARS = int(os.environ.get("CONVERSATION_TITLE_QUESTION_CHARS", "1200"))
CONVERSATION_TITLE_ANSWER_CHARS = int(os.environ.get("CONVERSATION_TITLE_ANSWER_CHARS", "600"))

