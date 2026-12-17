from django.urls import path
from .dump_views import (
    ImportListCreateView, ImportDetailView, ImportChunkView,
    ImportCompleteView, ImportCancelView, ImportRetryView,
)
from .views import (
    DataSourceListCreateView, DataSourceDetailView,
    DataSourceTestConnectionView, DataSourceSyncSchemaView,
    SchemaTableListView, SchemaTableDetailView,
)

urlpatterns = [
    # Database dump uploads (resumable) and restores
    path("imports/", ImportListCreateView.as_view(), name="dump-import-list"),
    path("imports/<uuid:pk>", ImportDetailView.as_view(), name="dump-import-detail"),
    path("imports/<uuid:pk>/chunk", ImportChunkView.as_view(), name="dump-import-chunk"),
    path("imports/<uuid:pk>/complete", ImportCompleteView.as_view(), name="dump-import-complete"),
    path("imports/<uuid:pk>/cancel", ImportCancelView.as_view(), name="dump-import-cancel"),
    path("imports/<uuid:pk>/retry", ImportRetryView.as_view(), name="dump-import-retry"),
    path("", DataSourceListCreateView.as_view(), name="datasource-list"),
    path("<uuid:pk>", DataSourceDetailView.as_view(), name="datasource-detail"),
    path("<uuid:pk>/test-connection", DataSourceTestConnectionView.as_view(), name="datasource-test"),
    path("<uuid:pk>/sync-schema", DataSourceSyncSchemaView.as_view(), name="datasource-sync"),
    path("<uuid:pk>/tables", SchemaTableListView.as_view(), name="datasource-tables"),
    path("tables/<int:pk>", SchemaTableDetailView.as_view(), name="table-detail"),
]
