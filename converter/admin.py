from django.contrib import admin

from .models import ConversionRecord, JsonSource


@admin.register(JsonSource)
class JsonSourceAdmin(admin.ModelAdmin):
    list_display = ("name", "schema_type", "target_domain", "total_hosts", "total_endpoints", "file_size_bytes", "is_sample", "uploaded_at")
    search_fields = ("name", "target_domain")
    exclude = ("raw_content",)


@admin.register(ConversionRecord)
class ConversionRecordAdmin(admin.ModelAdmin):
    list_display = ("source", "table_key", "output_format", "output_filename", "output_size_bytes", "row_count", "column_count", "created_at")
    list_filter = ("output_format", "table_key", "null_mode")
    exclude = ("output_content",)
