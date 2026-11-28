from django.urls import path
from .views import LLMModelListCreateView, LLMModelDetailView, LLMModelHealthView

urlpatterns = [
    path("", LLMModelListCreateView.as_view(), name="llm-model-list"),
    path("<int:pk>", LLMModelDetailView.as_view(), name="llm-model-detail"),
    path("<int:pk>/health", LLMModelHealthView.as_view(), name="llm-model-health"),
]
