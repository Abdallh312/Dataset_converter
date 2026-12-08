from __future__ import annotations

import io
import json
import math
import os
import sqlite3
import tempfile
from collections import Counter
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import pandas as pd
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

SUPPORTED_FORMATS = {
    "csv": {
        "label": "CSV (.csv)",
        "ext": "csv",
        "mime": "text/csv; charset=utf-8",
        "description": "Comma-separated values for spreadsheets and ML pipelines",
    },
    "tsv": {
        "label": "TSV (.tsv)",
        "ext": "tsv",
        "mime": "text/tab-separated-values; charset=utf-8",
        "description": "Tab-separated values for data tooling and Unix scripts",
    },
    "jsonl": {
        "label": "JSONL / NDJSON (.jsonl)",
        "ext": "jsonl",
        "mime": "application/x-ndjson; charset=utf-8",
        "description": "Newline-delimited JSON records for streaming, Spark, and LLMs",
    },
    "json": {
        "label": "Tabular JSON (.json)",
        "ext": "json",
        "mime": "application/json; charset=utf-8",
        "description": "Flattened array of uniform JSON record objects",
    },
    "xlsx": {
        "label": "Excel (.xlsx)",
        "ext": "xlsx",
        "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "description": "Formatted Excel workbook with auto-sized columns",
    },
    "parquet": {
        "label": "Apache Parquet (.parquet)",
        "ext": "parquet",
        "mime": "application/octet-stream",
        "description": "Columnar binary dataset format for Pandas, DuckDB, and Spark",
    },
    "sqlite": {
        "label": "SQLite Database (.sqlite)",
        "ext": "sqlite",
        "mime": "application/x-sqlite3",
        "description": "Portable relational SQLite database ready for SQL queries",
    },
}


@dataclass
class DatasetTable:
    key: str
    label: str
    description: str
    df: pd.DataFrame


def _join_list(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, list):
        return ", ".join(str(x) for x in val if x is not None)
    return str(val)


def _flatten_dict(d: dict[str, Any], parent_key: str = "", sep: str = ".") -> dict[str, Any]:
    items: dict[str, Any] = {}
    for k, v in d.items():
        new_key = f"{parent_key}{sep}{k}" if parent_key else str(k)
        if isinstance(v, dict):
            items.update(_flatten_dict(v, new_key, sep=sep))
        elif isinstance(v, list):
            if all(not isinstance(el, (dict, list)) for el in v):
                items[new_key] = ", ".join(str(el) for el in v)
            else:
                items[new_key] = json.dumps(v, ensure_ascii=False)
        else:
            items[new_key] = v
    return items


STATIC_ASSET_EXTENSIONS = (
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".ico",
    ".woff", ".woff2", ".ttf", ".otf", ".eot", ".css", ".map",
)
STATIC_CONTENT_TYPE_PREFIXES = (
    "image/", "font/", "text/css", "application/vnd.ms-fontobject",
)
NOISE_STATUS_CODES = {404, 429}


def _is_important_endpoint(ep: dict[str, Any]) -> bool:
    """Return True for non-static endpoints with a valid, non-noise HTTP status."""
    sc = ep.get("status_code")
    if sc is None or sc in NOISE_STATUS_CODES:
        return False
    ct = (ep.get("content_type") or "").lower().split(";")[0].strip()
    if any(ct.startswith(prefix) for prefix in STATIC_CONTENT_TYPE_PREFIXES):
        return False
    url = ep.get("url") or ""
    path = urlparse(url).path.lower() if isinstance(url, str) else ""
    if any(path.endswith(ext) for ext in STATIC_ASSET_EXTENSIONS):
        return False
    return True


def _clean_important_dataframe(df: pd.DataFrame, *, drop_constant: bool = False) -> pd.DataFrame:
    """Drop empty rows, all-null columns, optional constant columns, and duplicate rows."""
    if df.empty:
        return df
    cleaned = df.replace(r"^\s*$", pd.NA, regex=True).dropna(axis=1, how="all")
    if cleaned.empty:
        return cleaned
    if drop_constant and len(cleaned) > 1 and len(cleaned.columns) > 1:
        keep_cols = [c for c in cleaned.columns if cleaned[c].dropna().nunique() > 1]
        if keep_cols:
            cleaned = cleaned[keep_cols]
    cleaned = cleaned.dropna(how="all")
    if cleaned.empty:
        return cleaned
    return cleaned.drop_duplicates().reset_index(drop=True)


def is_aoves_scan(data: Any) -> bool:
    return (
        isinstance(data, dict)
        and isinstance(data.get("hosts"), list)
        and ("scan" in data or "summary" in data)
    )


def _build_aoves_datasets(data: dict[str, Any], important_only: bool = False) -> dict[str, DatasetTable]:
    scan = data.get("scan") or {}
    summary = data.get("summary") or {}
    hosts = data.get("hosts") or []
    scan_id = scan.get("id")
    target_domain = scan.get("target_domain")

    host_rows: list[dict[str, Any]] = []
    endpoint_rows: list[dict[str, Any]] = []
    combined_rows: list[dict[str, Any]] = []
    asset_rows: list[dict[str, Any]] = []

    for h in hosts:
        if not isinstance(h, dict):
            continue
        tech = h.get("tech") if isinstance(h.get("tech"), dict) else {}
        technologies = tech.get("technologies") if isinstance(tech.get("technologies"), list) else []
        cnames = tech.get("cnames") if isinstance(tech.get("cnames"), list) else []
        endpoints = h.get("endpoints") if isinstance(h.get("endpoints"), list) else []
        tech_str = _join_list(technologies) if technologies else None
        is_alive = bool(h.get("is_alive"))

        if important_only:
            important_eps = [ep for ep in endpoints if isinstance(ep, dict) and _is_important_endpoint(ep)]
            if is_alive:
                host_rows.append({
                    "hostname": h.get("hostname"),
                    "ip": h.get("ip"),
                    "url": h.get("url"),
                    "status_code": h.get("status_code"),
                    "title": h.get("title"),
                    "webserver": tech.get("webserver"),
                    "cdn": tech.get("cdn"),
                    "technologies": tech_str,
                    "endpoints_count": len(important_eps),
                })
                asset_rows.append({
                    "asset_type": "host",
                    "hostname": h.get("hostname"),
                    "ip": h.get("ip"),
                    "url": h.get("url") or h.get("hostname"),
                    "status_code": h.get("status_code"),
                    "title": h.get("title"),
                    "content_type": tech.get("content_type"),
                    "webserver": tech.get("webserver"),
                    "cdn": tech.get("cdn"),
                    "technologies": tech_str,
                })
            for ep in important_eps:
                ep_url = ep.get("url")
                ep_path = urlparse(ep_url).path if isinstance(ep_url, str) and ep_url else None
                endpoint_rows.append({
                    "hostname": h.get("hostname"),
                    "ip": h.get("ip"),
                    "endpoint_url": ep_url,
                    "endpoint_path": ep_path,
                    "endpoint_status_code": ep.get("status_code"),
                    "endpoint_content_type": ep.get("content_type"),
                    "webserver": tech.get("webserver"),
                    "cdn": tech.get("cdn"),
                })
                asset_rows.append({
                    "asset_type": "endpoint",
                    "hostname": h.get("hostname"),
                    "ip": h.get("ip"),
                    "url": ep_url,
                    "status_code": ep.get("status_code"),
                    "title": None,
                    "content_type": ep.get("content_type"),
                    "webserver": tech.get("webserver"),
                    "cdn": tech.get("cdn"),
                    "technologies": tech_str,
                })
            continue

        base_host = {
            "hostname": h.get("hostname"),
            "ip": h.get("ip"),
            "is_alive": h.get("is_alive"),
            "url": h.get("url"),
            "status_code": h.get("status_code"),
            "title": h.get("title"),
            "source": h.get("source"),
            "webserver": tech.get("webserver"),
            "content_type": tech.get("content_type"),
            "content_length": tech.get("content_length"),
            "cdn": tech.get("cdn"),
            "scheme": tech.get("scheme"),
            "port": tech.get("port"),
            "final_url": tech.get("final_url"),
            "cnames": _join_list(cnames) if cnames else None,
            "technologies": tech_str,
            "technologies_count": len(technologies),
            "endpoints_count": len(endpoints),
            "scan_id": scan_id,
            "target_domain": target_domain,
        }
        host_rows.append(base_host)

        if endpoints:
            for ep in endpoints:
                if not isinstance(ep, dict):
                    continue
                ep_url = ep.get("url")
                ep_path = urlparse(ep_url).path if isinstance(ep_url, str) and ep_url else None
                ep_row = {
                    "hostname": h.get("hostname"),
                    "ip": h.get("ip"),
                    "is_alive": h.get("is_alive"),
                    "host_status_code": h.get("status_code"),
                    "host_source": h.get("source"),
                    "webserver": tech.get("webserver"),
                    "cdn": tech.get("cdn"),
                    "endpoint_url": ep_url,
                    "endpoint_path": ep_path,
                    "endpoint_status_code": ep.get("status_code"),
                    "endpoint_content_type": ep.get("content_type"),
                    "response_size": ep.get("response_size"),
                    "depth": ep.get("depth"),
                }
                endpoint_rows.append(ep_row)
                combined_rows.append({**base_host, **{
                    "endpoint_url": ep_url,
                    "endpoint_path": ep_path,
                    "endpoint_status_code": ep.get("status_code"),
                    "endpoint_content_type": ep.get("content_type"),
                    "response_size": ep.get("response_size"),
                    "depth": ep.get("depth"),
                }})
        else:
            combined_rows.append({**base_host, **{
                "endpoint_url": None,
                "endpoint_path": None,
                "endpoint_status_code": None,
                "endpoint_content_type": None,
                "response_size": None,
                "depth": None,
            }})

    if important_only:
        return {
            "important_assets": DatasetTable(
                key="important_assets",
                label="Important Assets (Cleaned)",
                description="Live hosts and valid non-static endpoints with unnecessary noise removed",
                df=_clean_important_dataframe(pd.DataFrame(asset_rows)),
            ),
            "hosts": DatasetTable(
                key="hosts",
                label="Important Hosts (Live)",
                description="Live/reachable hosts with core asset columns only",
                df=_clean_important_dataframe(pd.DataFrame(host_rows)),
            ),
            "endpoints": DatasetTable(
                key="endpoints",
                label="Important Endpoints",
                description="Valid non-static endpoints (excludes null-status, 404/429, images/fonts/CSS)",
                df=_clean_important_dataframe(pd.DataFrame(endpoint_rows)),
            ),
        }

    # Build summary / crawl metrics table
    metric_rows: list[dict[str, Any]] = []
    flat_meta = _flatten_dict({
        "tool": data.get("tool"),
        "export_version": data.get("export_version"),
        "exported_at": data.get("exported_at"),
        "scan": {k: v for k, v in scan.items() if k != "stats"},
        "stats": (scan.get("stats") or {}),
        "summary": summary,
    })
    for k, v in flat_meta.items():
        metric_rows.append({"metric": k, "value": None if v is None else str(v)})

    tables = {
        "hosts": DatasetTable(
            key="hosts",
            label="Hosts",
            description="One row per discovered host/subdomain with flattened tech stack",
            df=pd.DataFrame(host_rows),
        ),
        "endpoints": DatasetTable(
            key="endpoints",
            label="Endpoints",
            description="One row per crawled endpoint enriched with parent host attributes",
            df=pd.DataFrame(endpoint_rows),
        ),
        "combined": DatasetTable(
            key="combined",
            label="Combined (Hosts + Endpoints)",
            description="Denormalized dataset joining all hosts with their discovered endpoints",
            df=pd.DataFrame(combined_rows),
        ),
        "summary": DatasetTable(
            key="summary",
            label="Scan Summary & Crawl Metrics",
            description="Key-value dataset of scan metadata, crawl counts, and summary stats",
            df=pd.DataFrame(metric_rows),
        ),
    }
    return tables


def _discover_generic_arrays(data: Any, prefix: str = "", depth: int = 0) -> list[tuple[str, list[dict[str, Any]]]]:
    found: list[tuple[str, list[dict[str, Any]]]] = []
    if isinstance(data, list):
        dict_items = [x for x in data if isinstance(x, dict)]
        if dict_items:
            found.append((prefix or "records", dict_items))
        elif data:
            found.append((prefix or "values", [{"value": x} for x in data]))
    elif isinstance(data, dict) and depth < 3:
        for k, v in data.items():
            key_path = f"{prefix}.{k}" if prefix else str(k)
            if isinstance(v, list) and v:
                found.extend(_discover_generic_arrays(v, key_path, depth + 1))
            elif isinstance(v, dict):
                found.extend(_discover_generic_arrays(v, key_path, depth + 1))
    return found


def extract_datasets(raw_data: Any, important_only: bool = False) -> tuple[str, dict[str, DatasetTable]]:
    """Return (schema_type, ordered dict of DatasetTable)."""
    if is_aoves_scan(raw_data):
        return "aoves_scan", _build_aoves_datasets(raw_data, important_only=important_only)

    arrays = _discover_generic_arrays(raw_data)
    tables: dict[str, DatasetTable] = {}

    if arrays:
        for idx, (path, items) in enumerate(arrays):
            safe_key = path.replace(".", "_").lower()
            if safe_key in tables:
                safe_key = f"{safe_key}_{idx}"
            flat_rows = [_flatten_dict(item) for item in items]
            df = pd.DataFrame(flat_rows)
            if important_only:
                df = _clean_important_dataframe(df, drop_constant=True)
            tables[safe_key] = DatasetTable(
                key=safe_key,
                label=path,
                description=f"Extracted {len(df)} records from '{path}'",
                df=df,
            )
    elif isinstance(raw_data, dict):
        flat = _flatten_dict(raw_data)
        df_wide = pd.DataFrame([flat])
        df_kv = pd.DataFrame([{"key": k, "value": None if v is None else str(v)} for k, v in flat.items()])
        if important_only:
            df_wide = _clean_important_dataframe(df_wide)
            df_kv = _clean_important_dataframe(df_kv)
        tables["flattened"] = DatasetTable(
            key="flattened",
            label="Flattened Object (Wide)",
            description="Single-row flattened representation of the JSON object",
            df=df_wide,
        )
        tables["key_value"] = DatasetTable(
            key="key_value",
            label="Key-Value Pairs",
            description="Normalized key-value table of all flattened JSON paths",
            df=df_kv,
        )
    else:
        tables["records"] = DatasetTable(
            key="records",
            label="Records",
            description="Tabular representation of JSON value",
            df=pd.DataFrame([{"value": raw_data}]),
        )

    return "generic_json", tables


def compute_analytics(raw_data: Any, schema_type: str, tables: dict[str, DatasetTable]) -> dict[str, Any]:
    if schema_type == "aoves_scan":
        scan = raw_data.get("scan") or {}
        stats = scan.get("stats") or {}
        crawl = stats.get("crawl") or {}
        hosts_df = tables["hosts"].df
        endpoints_df = tables["endpoints"].df

        # Top technologies across hosts
        tech_counter: Counter[str] = Counter()
        for h in raw_data.get("hosts") or []:
            tech = (h.get("tech") or {}) if isinstance(h, dict) else {}
            for t in tech.get("technologies") or []:
                tech_counter[str(t)] += 1

        # Webservers & CDNs
        webserver_counts = (
            hosts_df["webserver"].dropna().astype(str).value_counts().head(10).to_dict()
            if "webserver" in hosts_df.columns and not hosts_df.empty
            else {}
        )
        cdn_counts = (
            hosts_df["cdn"].dropna().astype(str).value_counts().head(10).to_dict()
            if "cdn" in hosts_df.columns and not hosts_df.empty
            else {}
        )
        source_counts = (
            hosts_df["source"].dropna().astype(str).value_counts().to_dict()
            if "source" in hosts_df.columns and not hosts_df.empty
            else {}
        )

        # Endpoint status codes from actual endpoints if crawl stats missing
        status_codes = crawl.get("status_codes") or {}
        if not status_codes and "endpoint_status_code" in endpoints_df.columns:
            vc = endpoints_df["endpoint_status_code"].dropna().astype(int).astype(str).value_counts()
            status_codes = vc.to_dict()

        content_types = crawl.get("content_types") or {}
        if not content_types and "endpoint_content_type" in endpoints_df.columns:
            content_types = endpoints_df["endpoint_content_type"].dropna().astype(str).value_counts().head(12).to_dict()

        live_hosts = (
            int(hosts_df["is_alive"].fillna(False).astype(bool).sum())
            if "is_alive" in hosts_df.columns
            else len(hosts_df)
        )
        total_hosts = len(hosts_df)

        return {
            "schema_type": "aoves_scan",
            "kpis": {
                "target_domain": scan.get("target_domain") or "Unknown",
                "tool": raw_data.get("tool") or "AOVES",
                "status": scan.get("status") or "unknown",
                "elapsed_seconds": round(float(stats.get("elapsed_seconds") or 0), 1),
                "total_hosts": total_hosts,
                "live_hosts": live_hosts,
                "dead_hosts": max(total_hosts - live_hosts, 0),
                "total_endpoints": len(endpoints_df),
                "unique_technologies": len(tech_counter),
            },
            "charts": {
                "status_codes": dict(list(status_codes.items())[:12]),
                "content_types": dict(list(content_types.items())[:10]),
                "top_technologies": dict(tech_counter.most_common(12)),
                "webservers": webserver_counts,
                "cdns": cdn_counts,
                "sources": source_counts,
            },
        }

    # Generic JSON analytics
    primary_table = next(iter(tables.values()))
    df = primary_table.df
    total_rows = sum(len(t.df) for t in tables.values())
    return {
        "schema_type": "generic_json",
        "kpis": {
            "target_domain": primary_table.label,
            "tool": "Generic JSON",
            "status": "parsed",
            "elapsed_seconds": 0,
            "total_hosts": len(df),
            "live_hosts": len(tables),
            "dead_hosts": 0,
            "total_endpoints": total_rows,
            "unique_technologies": len(df.columns),
        },
        "charts": {
            "table_sizes": {t.label: len(t.df) for t in tables.values()},
            "null_counts": {str(col): int(df[col].isna().sum()) for col in list(df.columns)[:12]},
        },
    }


def get_schema_profile(df: pd.DataFrame) -> list[dict[str, Any]]:
    profile: list[dict[str, Any]] = []
    total = len(df)
    for col in df.columns:
        series = df[col]
        non_null = int(series.notna().sum())
        null_count = total - non_null
        unique_count = int(series.dropna().nunique())
        dtype_str = str(series.dtype)
        sample_vals = [str(v)[:60] for v in series.dropna().head(3).tolist()]
        profile.append({
            "name": str(col),
            "dtype": dtype_str,
            "non_null": non_null,
            "null_count": null_count,
            "unique_count": unique_count,
            "samples": sample_vals,
        })
    return profile


def filter_dataframe(
    df: pd.DataFrame,
    search: str = "",
    column_filters: dict[str, str] | None = None,
    selected_columns: list[str] | None = None,
) -> pd.DataFrame:
    result = df.copy()

    if column_filters:
        for col, val in column_filters.items():
            if col in result.columns and val != "":
                val_lower = str(val).strip().lower()
                if val_lower == "__null__":
                    result = result[result[col].isna()]
                elif val_lower == "__notnull__":
                    result = result[result[col].notna()]
                else:
                    result = result[
                        result[col].fillna("").astype(str).str.lower().str.contains(val_lower, regex=False)
                    ]

    if search:
        q = search.strip().lower()
        if q and not result.empty:
            mask = pd.Series(False, index=result.index)
            for col in result.columns:
                mask = mask | result[col].fillna("").astype(str).str.lower().str.contains(q, regex=False)
            result = result[mask]

    if selected_columns:
        valid_cols = [c for c in selected_columns if c in result.columns]
        if valid_cols:
            result = result[valid_cols]

    return result


def shuffle_dataframe(
    df: pd.DataFrame,
    shuffle: bool = False,
    seed: int | None = None,
) -> pd.DataFrame:
    """Randomly reorder DataFrame rows when shuffle is True."""
    if not shuffle or len(df) <= 1:
        return df
    return df.sample(frac=1, random_state=seed).reset_index(drop=True)


def apply_null_replacement(
    df: pd.DataFrame,
    null_mode: str = "keep",
    null_value: str = "",
) -> pd.DataFrame:
    """Replace missing/null and blank/whitespace values across all columns when null_mode == 'replace'."""
    if null_mode != "replace":
        return df

    result = df.copy()
    for col in result.columns:
        s = result[col]
        is_na = s.isna()
        is_blank_str = pd.Series(False, index=s.index)
        if pd.api.types.is_object_dtype(s) or pd.api.types.is_string_dtype(s):
            is_blank_str = s.map(lambda v: isinstance(v, str) and v.strip() == "")
        mask = is_na | is_blank_str
        if not mask.any():
            continue
        # Preserve clean integer formatting for float columns that only hold whole numbers + NaN
        if pd.api.types.is_float_dtype(s):
            non_null = s.dropna()
            if not non_null.empty and (non_null % 1 == 0).all():
                obj = s.astype("Int64").astype(object)
            else:
                obj = s.astype(object)
        else:
            obj = s.astype(object)
        result[col] = obj.where(~mask, null_value)
    return result


def df_to_clean_records(df: pd.DataFrame) -> list[dict[str, Any]]:
    """Convert DataFrame to JSON-safe Python records (replacing NaN/pd.NA with None)."""
    obj_df = df.astype(object)
    raw_records = obj_df.where(pd.notna(obj_df), None).to_dict(orient="records")
    clean_records: list[dict[str, Any]] = []
    for row in raw_records:
        clean_row: dict[str, Any] = {}
        for k, v in row.items():
            if hasattr(v, "item"):
                v = v.item()
            if isinstance(v, float) and math.isnan(v):
                v = None
            clean_row[str(k)] = v
        clean_records.append(clean_row)
    return clean_records


def _prepare_arrow_friendly_df(df: pd.DataFrame) -> pd.DataFrame:
    """Ensure columns have clean Parquet/SQLite compatible dtypes without mixed-object crashes."""
    clean = df.copy()
    for col in clean.columns:
        s = clean[col]
        if pd.api.types.is_bool_dtype(s) or pd.api.types.is_numeric_dtype(s):
            continue
        # Check if object column actually holds booleans + None
        non_null = s.dropna()
        if not non_null.empty and all(isinstance(v, bool) for v in non_null):
            clean[col] = s.astype("boolean")
        elif not non_null.empty and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in non_null):
            clean[col] = pd.to_numeric(s, errors="coerce")
        else:
            clean[col] = s.where(s.notna(), None).map(lambda x: None if x is None else str(x))
    return clean


def export_dataframe(
    df: pd.DataFrame,
    fmt: str,
    extra_sheets: dict[str, pd.DataFrame] | None = None,
    table_name: str = "dataset",
    null_mode: str = "keep",
    null_value: str = "",
    shuffle: bool = False,
    seed: int | None = None,
) -> tuple[bytes, str, str]:
    """Convert DataFrame to target dataset format and return (bytes, ext, mime)."""
    if fmt not in SUPPORTED_FORMATS:
        raise ValueError(f"Unsupported format: {fmt}")

    meta = SUPPORTED_FORMATS[fmt]
    df = shuffle_dataframe(df, shuffle=shuffle, seed=seed)
    df = apply_null_replacement(df, null_mode=null_mode, null_value=null_value)
    if extra_sheets:
        extra_sheets = {
            k: apply_null_replacement(
                shuffle_dataframe(v, shuffle=shuffle, seed=seed),
                null_mode=null_mode,
                null_value=null_value,
            )
            for k, v in extra_sheets.items()
        }

    if fmt == "csv":
        buf = io.StringIO()
        df.to_csv(buf, index=False)
        return buf.getvalue().encode("utf-8-sig"), meta["ext"], meta["mime"]

    if fmt == "tsv":
        buf = io.StringIO()
        df.to_csv(buf, index=False, sep="\t")
        return buf.getvalue().encode("utf-8"), meta["ext"], meta["mime"]

    if fmt == "jsonl":
        records = df_to_clean_records(df)
        lines = [json.dumps(r, ensure_ascii=False, default=str) for r in records]
        return ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8"), meta["ext"], meta["mime"]

    if fmt == "json":
        records = df_to_clean_records(df)
        return json.dumps(records, indent=2, ensure_ascii=False, default=str).encode("utf-8"), meta["ext"], meta["mime"]

    if fmt == "xlsx":
        buf = io.BytesIO()
        sheets_to_write = {table_name[:31] or "dataset": df}
        if extra_sheets:
            for sname, sdf in extra_sheets.items():
                safe_name = sname[:31]
                if safe_name not in sheets_to_write:
                    sheets_to_write[safe_name] = sdf

        with pd.ExcelWriter(buf, engine="openpyxl") as writer:
            header_fill = PatternFill(start_color="000000", end_color="000000", fill_type="solid")
            header_font = Font(color="FFFFFF", bold=True)
            for sname, sdf in sheets_to_write.items():
                export_sdf = _prepare_arrow_friendly_df(sdf)
                export_sdf.to_excel(writer, sheet_name=sname, index=False)
                ws = writer.sheets[sname]
                ws.freeze_panes = "A2"
                for col_idx, col_name in enumerate(export_sdf.columns, start=1):
                    cell = ws.cell(row=1, column=col_idx)
                    cell.fill = header_fill
                    cell.font = header_font
                    max_len = max(
                        len(str(col_name)),
                        int(export_sdf[col_name].dropna().astype(str).str.len().max() or 0)
                        if not export_sdf.empty
                        else 0,
                    )
                    ws.column_dimensions[get_column_letter(col_idx)].width = min(max(max_len + 4, 12), 55)
        return buf.getvalue(), meta["ext"], meta["mime"]

    if fmt == "parquet":
        buf = io.BytesIO()
        clean = _prepare_arrow_friendly_df(df)
        clean.to_parquet(buf, index=False, engine="pyarrow")
        return buf.getvalue(), meta["ext"], meta["mime"]

    if fmt == "sqlite":
        fd, tmp_path = tempfile.mkstemp(suffix=".sqlite")
        os.close(fd)
        try:
            conn = sqlite3.connect(tmp_path)
            try:
                tables_to_write = {table_name: df}
                if extra_sheets:
                    for sname, sdf in extra_sheets.items():
                        if sname not in tables_to_write:
                            tables_to_write[sname] = sdf
                for tname, tdf in tables_to_write.items():
                    safe_tname = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in tname) or "dataset"
                    _prepare_arrow_friendly_df(tdf).to_sql(safe_tname, conn, if_exists="replace", index=False)
            finally:
                conn.close()
            with open(tmp_path, "rb") as f:
                data_bytes = f.read()
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        return data_bytes, meta["ext"], meta["mime"]

    raise ValueError(f"Unsupported format: {fmt}")
