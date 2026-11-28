from django.urls import path
from .views import (
    DataSourceListCreateView, DataSourceDetailView,
    DataSourceTestConnectionView, DataSourceSyncSchemaView,
    SchemaTableListView, SchemaTableDetailView,
)

urlpatterns = [
    path("", DataSourceListCreateView.as_view(), name="datasource-list"),
    path("<uuid:pk>", DataSourceDetailView.as_view(), name="datasource-detail"),
    path("<uuid:pk>/test-connection", DataSourceTestConnectionView.as_view(), name="datasource-test"),
    path("<uuid:pk>/sync-schema", DataSourceSyncSchemaView.as_view(), name="datasource-sync"),
    path("<uuid:pk>/tables", SchemaTableListView.as_view(), name="datasource-tables"),
    path("tables/<int:pk>", SchemaTableDetailView.as_view(), name="table-detail"),
]
