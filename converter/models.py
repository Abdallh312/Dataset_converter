from django.db import models


class JsonSource(models.Model):
    name = models.CharField(max_length=255)
    file_path = models.CharField(max_length=500, blank=True, default="")
    raw_content = models.BinaryField(null=True, blank=True)
    schema_type = models.CharField(max_length=64, default="generic_json")
    target_domain = models.CharField(max_length=255, blank=True, default="")
    total_hosts = models.IntegerField(default=0)
    total_endpoints = models.IntegerField(default=0)
    file_size_bytes = models.BigIntegerField(default=0)
    is_sample = models.BooleanField(default=False)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-uploaded_at"]

    def __str__(self) -> str:
        return f"{self.name} ({self.schema_type})"


class ConversionRecord(models.Model):
    source = models.ForeignKey(JsonSource, on_delete=models.CASCADE, related_name="conversions")
    table_key = models.CharField(max_length=128)
    output_format = models.CharField(max_length=32)
    output_filename = models.CharField(max_length=255, blank=True, default="")
    output_mime = models.CharField(max_length=128, blank=True, default="application/octet-stream")
    output_content = models.BinaryField(null=True, blank=True)
    output_size_bytes = models.BigIntegerField(default=0)
    row_count = models.IntegerField(default=0)
    column_count = models.IntegerField(default=0)
    null_mode = models.CharField(max_length=16, default="keep")
    null_value = models.CharField(max_length=255, blank=True, default="")
    filters_json = models.TextField(blank=True, default="{}")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.source.name} [{self.table_key}] -> {self.output_filename or self.output_format}"
