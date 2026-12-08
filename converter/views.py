from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.db import connection
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_GET, require_POST

from .models import ConversionRecord, JsonSource
from .services.dataset_converter import (
    SUPPORTED_FORMATS,
    DatasetTable,
    apply_null_replacement,
    compute_analytics,
    df_to_clean_records,
    export_dataframe,
    extract_datasets,
    filter_dataframe,
    get_schema_profile,
)
from .services.supabase_sync import is_supabase_api_ready, upload_pair_to_supabase_storage

# In-memory cache keyed by (source_id, size_bytes, uploaded_ts, important_only)
_SOURCE_CACHE: dict[tuple[int, int, float, bool], tuple[Any, str, dict[str, DatasetTable], dict[str, Any]]] = {}


def _is_important_only(request: HttpRequest) -> bool:
    return request.GET.get("important_only", "").strip().lower() in ("1", "true", "yes")


def _parse_bool_param(value: str | None, *, default: bool) -> bool:
    """Parse boolean query parameter with a fallback default."""
    if value is None or value.strip() == "":
        return default
    normalized = value.strip().lower()
    if normalized in ("1", "true", "yes", "on"):
        return True
    if normalized in ("0", "false", "no", "off"):
        return False
    return default


def _get_source_bytes(source: JsonSource) -> bytes:
    if source.raw_content is not None:
        return bytes(source.raw_content)
    if source.file_path:
        path = Path(source.file_path)
        if path.exists():
            raw_bytes = path.read_bytes()
            source.raw_content = raw_bytes
            source.file_size_bytes = len(raw_bytes)
            source.save(update_fields=["raw_content", "file_size_bytes"])
            return raw_bytes
    raise Http404(f"Stored JSON content not found for '{source.name}'.")


def _ensure_sample_source() -> JsonSource | None:
    sample_path = Path(settings.SAMPLE_DATA_DIR) / "scan-1.json"
    if not sample_path.exists():
        return None
    existing = JsonSource.objects.filter(is_sample=True).first()
    if existing and (existing.raw_content is not None or Path(existing.file_path).exists()):
        if existing.raw_content is None and Path(existing.file_path).exists():
            raw_bytes = Path(existing.file_path).read_bytes()
            existing.raw_content = raw_bytes
            existing.file_size_bytes = len(raw_bytes)
            existing.save(update_fields=["raw_content", "file_size_bytes"])
        return existing

    raw_bytes = sample_path.read_bytes()
    raw_data = json.loads(raw_bytes.decode("utf-8"))
    schema_type, tables = extract_datasets(raw_data)
    analytics = compute_analytics(raw_data, schema_type, tables)
    kpis = analytics["kpis"]
    if existing:
        existing.file_path = str(sample_path)
        existing.raw_content = raw_bytes
        existing.schema_type = schema_type
        existing.target_domain = str(kpis.get("target_domain", ""))
        existing.total_hosts = int(kpis.get("total_hosts", 0))
        existing.total_endpoints = int(kpis.get("total_endpoints", 0))
        existing.file_size_bytes = len(raw_bytes)
        existing.save()
        return existing

    return JsonSource.objects.create(
        name="scan-1.json (Sample AOVES Scan)",
        file_path=str(sample_path),
        raw_content=raw_bytes,
        schema_type=schema_type,
        target_domain=str(kpis.get("target_domain", "")),
        total_hosts=int(kpis.get("total_hosts", 0)),
        total_endpoints=int(kpis.get("total_endpoints", 0)),
        file_size_bytes=len(raw_bytes),
        is_sample=True,
    )


def _load_source_bundle(
    source: JsonSource,
    important_only: bool = False,
) -> tuple[Any, str, dict[str, DatasetTable], dict[str, Any]]:
    cache_key = (source.id, int(source.file_size_bytes), source.uploaded_at.timestamp(), important_only)
    if cache_key in _SOURCE_CACHE:
        return _SOURCE_CACHE[cache_key]

    raw_bytes = _get_source_bytes(source)
    raw_data = json.loads(raw_bytes.decode("utf-8"))
    schema_type, tables = extract_datasets(raw_data, important_only=important_only)
    analytics = compute_analytics(raw_data, schema_type, tables)
    if len(_SOURCE_CACHE) > 12:
        _SOURCE_CACHE.clear()
    _SOURCE_CACHE[cache_key] = (raw_data, schema_type, tables, analytics)
    return _SOURCE_CACHE[cache_key]


def _extract_filter_params(request: HttpRequest) -> tuple[str, dict[str, str], list[str], str, str]:
    search = request.GET.get("search", "").strip()
    columns_raw = request.GET.get("columns", "").strip()
    selected_columns = [c.strip() for c in columns_raw.split(",") if c.strip()] if columns_raw else []
    column_filters: dict[str, str] = {}
    for k, v in request.GET.items():
        if k.startswith("filter_") and v != "":
            column_filters[k[len("filter_"):]] = v
    null_mode = request.GET.get("null_mode", "keep").strip().lower()
    if null_mode not in ("keep", "replace"):
        null_mode = "keep"
    null_value = request.GET.get("null_value", "")
    return search, column_filters, selected_columns, null_mode, null_value


def dashboard(request: HttpRequest) -> HttpResponse:
    sample = _ensure_sample_source()
    sources = JsonSource.objects.defer("raw_content").all()
    active_source_id = request.GET.get("source_id")
    if active_source_id and sources.filter(id=active_source_id).exists():
        active_id = int(active_source_id)
    elif sources.exists():
        active_id = sources.first().id
    elif sample:
        active_id = sample.id
    else:
        active_id = None

    is_supabase = "postgresql" in settings.DATABASES["default"]["ENGINE"]

    return render(
        request,
        "converter/dashboard.html",
        {
            "sources": sources,
            "active_source_id": active_id,
            "supported_formats": SUPPORTED_FORMATS,
            "db_label": getattr(settings, "ACTIVE_DB_LABEL", "Local SQLite"),
            "is_supabase": is_supabase,
        },
    )


@require_GET
def healthz(request: HttpRequest) -> JsonResponse:
    """Lightweight readiness probe verifying database connectivity."""
    try:
        connection.ensure_connection()
    except Exception as exc:
        return JsonResponse({"status": "error", "detail": str(exc)}, status=503)
    return JsonResponse({"status": "ok", "database": connection.vendor})


@require_GET
def api_db_status(request: HttpRequest) -> JsonResponse:
    is_supabase = "postgresql" in settings.DATABASES["default"]["ENGINE"]
    return JsonResponse({
        "is_supabase": is_supabase,
        "supabase_api_ready": is_supabase_api_ready(),
        "supabase_url": getattr(settings, "SUPABASE_URL", ""),
        "label": getattr(settings, "ACTIVE_DB_LABEL", "Local SQLite"),
        "saved_sources": JsonSource.objects.count(),
        "saved_conversions": ConversionRecord.objects.count(),
    })


@require_POST
def upload_json(request: HttpRequest) -> JsonResponse:
    uploaded = request.FILES.get("file")
    if not uploaded:
        return JsonResponse({"error": "No JSON file provided."}, status=400)

    if not uploaded.name.lower().endswith(".json"):
        return JsonResponse({"error": "Please upload a .json file."}, status=400)

    try:
        raw_bytes = uploaded.read()
        raw_data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return JsonResponse({"error": f"Invalid JSON file: {exc}"}, status=400)

    upload_dir = Path(settings.MEDIA_ROOT) / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    fs = FileSystemStorage(location=str(upload_dir))
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", uploaded.name)
    saved_name = fs.save(safe_name, uploaded)
    saved_path = upload_dir / saved_name
    saved_path.write_bytes(raw_bytes)

    schema_type, tables = extract_datasets(raw_data)
    analytics = compute_analytics(raw_data, schema_type, tables)
    kpis = analytics["kpis"]

    source = JsonSource.objects.create(
        name=uploaded.name,
        file_path=str(saved_path),
        raw_content=raw_bytes,
        schema_type=schema_type,
        target_domain=str(kpis.get("target_domain", "")),
        total_hosts=int(kpis.get("total_hosts", 0)),
        total_endpoints=int(kpis.get("total_endpoints", 0)),
        file_size_bytes=len(raw_bytes),
        is_sample=False,
    )

    return JsonResponse({
        "id": source.id,
        "name": source.name,
        "schema_type": source.schema_type,
        "target_domain": source.target_domain,
        "file_size_bytes": source.file_size_bytes,
    })


@require_GET
def api_sources(request: HttpRequest) -> JsonResponse:
    _ensure_sample_source()
    items = [
        {
            "id": s.id,
            "name": s.name,
            "schema_type": s.schema_type,
            "target_domain": s.target_domain,
            "total_hosts": s.total_hosts,
            "total_endpoints": s.total_endpoints,
            "file_size_bytes": s.file_size_bytes,
            "is_sample": s.is_sample,
            "uploaded_at": s.uploaded_at.isoformat(),
            "download_url": f"/api/sources/{s.id}/download-json/",
        }
        for s in JsonSource.objects.defer("raw_content").all()
    ]
    return JsonResponse({"sources": items})


@require_GET
def api_source_overview(request: HttpRequest, source_id: int) -> JsonResponse:
    source = get_object_or_404(JsonSource, id=source_id)
    important_only = _is_important_only(request)
    _, schema_type, tables, analytics = _load_source_bundle(source, important_only=important_only)

    tables_meta = []
    for key, tbl in tables.items():
        tables_meta.append({
            "key": key,
            "label": tbl.label,
            "description": tbl.description,
            "row_count": len(tbl.df),
            "col_count": len(tbl.df.columns),
            "columns": [str(c) for c in tbl.df.columns],
            "schema_profile": get_schema_profile(tbl.df),
        })

    return JsonResponse({
        "source": {
            "id": source.id,
            "name": source.name,
            "schema_type": schema_type,
            "file_size_bytes": source.file_size_bytes,
            "is_sample": source.is_sample,
            "download_url": f"/api/sources/{source.id}/download-json/",
        },
        "analytics": analytics,
        "tables": tables_meta,
        "formats": SUPPORTED_FORMATS,
    })


@require_GET
def api_table_preview(request: HttpRequest, source_id: int) -> JsonResponse:
    source = get_object_or_404(JsonSource, id=source_id)
    important_only = _is_important_only(request)
    _, _, tables, _ = _load_source_bundle(source, important_only=important_only)

    table_key = request.GET.get("table") or next(iter(tables.keys()))
    if table_key not in tables:
        return JsonResponse({"error": f"Unknown table '{table_key}'"}, status=404)

    base_df = tables[table_key].df
    search, column_filters, selected_columns, null_mode, null_value = _extract_filter_params(request)
    filtered_df = filter_dataframe(
        base_df,
        search=search,
        column_filters=column_filters,
        selected_columns=selected_columns or None,
    )

    try:
        page = max(int(request.GET.get("page", 1)), 1)
    except ValueError:
        page = 1
    try:
        page_size = min(max(int(request.GET.get("page_size", 25)), 5), 100)
    except ValueError:
        page_size = 25

    total_filtered = len(filtered_df)
    total_pages = max((total_filtered + page_size - 1) // page_size, 1)
    page = min(page, total_pages)
    start = (page - 1) * page_size
    end = start + page_size

    page_df = apply_null_replacement(filtered_df.iloc[start:end], null_mode=null_mode, null_value=null_value)

    filter_facets: dict[str, list[str]] = {}
    candidate_cols = [
        "asset_type", "is_alive", "status_code", "source", "webserver", "cdn",
        "endpoint_status_code", "endpoint_content_type", "depth", "host_source",
    ]
    for col in candidate_cols:
        if col in base_df.columns:
            vals = sorted({str(v) for v in base_df[col].dropna().unique().tolist()})
            if 1 <= len(vals) <= 30:
                filter_facets[col] = vals

    return JsonResponse({
        "table": table_key,
        "all_columns": [str(c) for c in base_df.columns],
        "active_columns": [str(c) for c in filtered_df.columns],
        "total_unfiltered": len(base_df),
        "total_filtered": total_filtered,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "rows": df_to_clean_records(page_df),
        "filter_facets": filter_facets,
    })


@require_GET
def export_dataset(request: HttpRequest, source_id: int) -> HttpResponse:
    source = get_object_or_404(JsonSource, id=source_id)
    # Ensure input JSON bytes are saved in the database alongside the output
    source_bytes = _get_source_bytes(source)
    important_only = _is_important_only(request)
    _, _, tables, _ = _load_source_bundle(source, important_only=important_only)

    table_key = request.GET.get("table") or next(iter(tables.keys()))
    if table_key not in tables:
        return JsonResponse({"error": f"Unknown table '{table_key}'"}, status=404)

    fmt = request.GET.get("format", "csv").lower()
    if fmt not in SUPPORTED_FORMATS:
        return JsonResponse({"error": f"Unsupported format '{fmt}'"}, status=400)

    base_df = tables[table_key].df
    search, column_filters, selected_columns, null_mode, null_value = _extract_filter_params(request)
    if "null_mode" not in request.GET:
        null_mode = "replace"
        null_value = request.GET.get("null_value", "null")

    shuffle = _parse_bool_param(request.GET.get("shuffle"), default=True)
    seed_raw = request.GET.get("seed", "").strip()
    shuffle_seed: int | None = None
    if seed_raw:
        try:
            shuffle_seed = int(seed_raw)
        except ValueError:
            return JsonResponse({"error": "Invalid integer 'seed' parameter."}, status=400)

    export_df = filter_dataframe(
        base_df,
        search=search,
        column_filters=column_filters,
        selected_columns=selected_columns or None,
    )

    include_all_tables = request.GET.get("all_tables") == "1"
    extra_sheets = None
    if include_all_tables and fmt in ("xlsx", "sqlite"):
        extra_sheets = {k: t.df for k, t in tables.items() if k != table_key}

    data_bytes, ext, mime = export_dataframe(
        export_df,
        fmt=fmt,
        extra_sheets=extra_sheets,
        table_name=table_key,
        null_mode=null_mode,
        null_value=null_value,
        shuffle=shuffle,
        seed=shuffle_seed,
    )

    stem = Path(source.name).stem.split(" ")[0]
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem) or "dataset"
    suffix = "full_workbook" if (include_all_tables and fmt in ("xlsx", "sqlite")) else table_key
    if important_only and not suffix.startswith("important"):
        suffix = f"important_{suffix}"
    download_name = f"{stem}_{suffix}.{ext}"

    record = ConversionRecord.objects.create(
        source=source,
        table_key="all_tables" if include_all_tables and fmt in ("xlsx", "sqlite") else table_key,
        output_format=fmt,
        output_filename=download_name,
        output_mime=mime,
        output_content=data_bytes,
        output_size_bytes=len(data_bytes),
        row_count=len(export_df),
        column_count=len(export_df.columns),
        null_mode=null_mode,
        null_value=null_value if null_mode == "replace" else "",
        filters_json=json.dumps({
            "important_only": important_only,
            "search": search,
            "filters": column_filters,
            "columns": selected_columns,
            "null_mode": null_mode,
            "null_value": null_value if null_mode == "replace" else None,
            "shuffled": shuffle,
            "shuffle_seed": shuffle_seed,
        }),
    )

    upload_pair_to_supabase_storage(
        source_id=source.id,
        source_name=source.name,
        source_bytes=source_bytes,
        output_filename=download_name,
        output_bytes=data_bytes,
        output_mime=mime,
    )

    response = HttpResponse(data_bytes, content_type=mime)
    response["Content-Disposition"] = f'attachment; filename="{download_name}"'
    response["Content-Length"] = str(len(data_bytes))
    response["X-Conversion-Record-Id"] = str(record.id)
    return response


@require_GET
def download_source_json(request: HttpRequest, source_id: int) -> HttpResponse:
    source = get_object_or_404(JsonSource, id=source_id)
    raw_bytes = _get_source_bytes(source)
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", source.name.split(" ")[0]) or f"source_{source.id}.json"
    if not safe_name.lower().endswith(".json"):
        safe_name += ".json"

    response = HttpResponse(raw_bytes, content_type="application/json; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{safe_name}"'
    response["Content-Length"] = str(len(raw_bytes))
    return response


@require_GET
def download_converted_file(request: HttpRequest, record_id: int) -> HttpResponse:
    record = get_object_or_404(ConversionRecord, id=record_id)
    if record.output_content is None:
        raise Http404("Converted file bytes are not stored for this record.")
    data_bytes = bytes(record.output_content)
    filename = record.output_filename or f"dataset_{record.id}.{record.output_format}"
    mime = record.output_mime or "application/octet-stream"

    response = HttpResponse(data_bytes, content_type=mime)
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["Content-Length"] = str(len(data_bytes))
    return response


@require_GET
def api_history(request: HttpRequest) -> JsonResponse:
    records = (
        ConversionRecord.objects.select_related("source")
        .defer("output_content", "source__raw_content")
        .all()[:50]
    )
    return JsonResponse({
        "history": [
            {
                "id": r.id,
                "source_id": r.source_id,
                "source_name": r.source.name,
                "source_size_bytes": r.source.file_size_bytes,
                "source_download_url": f"/api/sources/{r.source_id}/download-json/",
                "table_key": r.table_key,
                "output_format": r.output_format,
                "output_filename": r.output_filename or f"{r.table_key}.{r.output_format}",
                "output_size_bytes": r.output_size_bytes,
                "output_download_url": f"/api/conversions/{r.id}/download/",
                "row_count": r.row_count,
                "column_count": r.column_count,
                "null_mode": r.null_mode,
                "null_value": r.null_value,
                "shuffled": bool(json.loads(r.filters_json or "{}").get("shuffled", False)),
                "created_at": r.created_at.strftime("%Y-%m-%d %H:%M UTC"),
            }
            for r in records
        ]
    })
