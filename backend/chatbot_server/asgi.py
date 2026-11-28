import os
import django

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    from dotenv import load_dotenv
    env_path = os.path.join(BASE_DIR, ".env")
    if os.path.exists(env_path):
        load_dotenv(env_path)
except ImportError:
    pass

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "chatbot_server.settings")
django.setup()

from django.core.asgi import get_asgi_application  # noqa: E402

application = get_asgi_application()
