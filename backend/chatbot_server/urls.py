from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import path, include
from django.http import JsonResponse

from drf_spectacular.views import (
    SpectacularAPIView,
    SpectacularSwaggerView,
    SpectacularRedocView,
)


def health(_request):
    return JsonResponse({"status": "ok", "service": "chatbot-backend"})


admin_url = "admin/" if settings.DEBUG else "cb-admin-portal/"

urlpatterns = [
    path("", health, name="health"),
    path(admin_url, admin.site.urls),
    path("api-auth/", include("rest_framework.urls")),

    # Accounts & auth
    path("accounts/", include("accounts.urls")),
    path("authentication/", include("authentication.urls")),

    # Core chatbot features
    path("agents/", include("agents.urls")),
    path("datasources/", include("datasources.urls")),
    path("conversations/", include("conversations.urls")),
    path("documents/", include("documents.urls")),
    path("llm-models/", include("llm_models.urls")),
    path("audit/", include("audit.urls")),
]

if settings.DEBUG:
    urlpatterns += [
        path("schema/", SpectacularAPIView.as_view(), name="schema"),
        path("swagger/", SpectacularSwaggerView.as_view(url_name="schema"), name="swagger-ui"),
        path("redoc/", SpectacularRedocView.as_view(url_name="schema"), name="redoc"),
    ]
    try:
        import debug_toolbar  # noqa: F401
        urlpatterns += [path("__debug__/", include("debug_toolbar.urls"))]
    except ImportError:
        pass

urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
