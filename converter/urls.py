from django.urls import path

from . import views

app_name = "converter"

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("healthz/", views.healthz, name="healthz"),
    path("upload/", views.upload_json, name="upload_json"),
    path("api/db-status/", views.api_db_status, name="api_db_status"),
    path("api/sources/", views.api_sources, name="api_sources"),
    path("api/sources/<int:source_id>/overview/", views.api_source_overview, name="api_source_overview"),
    path("api/sources/<int:source_id>/preview/", views.api_table_preview, name="api_table_preview"),
    path("api/sources/<int:source_id>/export/", views.export_dataset, name="export_dataset"),
    path("api/sources/<int:source_id>/download-json/", views.download_source_json, name="download_source_json"),
    path("api/conversions/<int:record_id>/download/", views.download_converted_file, name="download_converted_file"),
    path("api/history/", views.api_history, name="api_history"),
]
