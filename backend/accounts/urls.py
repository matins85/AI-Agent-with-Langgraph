from django.urls import path
from .views import MeView, health_check

urlpatterns = [
    path("me", MeView.as_view(), name="me"),
    path("health", health_check, name="accounts-health"),
]
