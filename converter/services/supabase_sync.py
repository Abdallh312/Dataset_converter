from __future__ import annotations

import logging
from typing import Any

from django.conf import settings

logger = logging.getLogger(__name__)


def is_supabase_api_ready() -> bool:
    url = getattr(settings, "SUPABASE_URL", "")
    secret = getattr(settings, "SUPABASE_SECRET_KEY", "")
    return bool(url and secret and "•" not in secret)


def get_supabase_client() -> Any | None:
    if not is_supabase_api_ready():
        return None
    try:
        from supabase import create_client

        return create_client(settings.SUPABASE_URL, settings.SUPABASE_SECRET_KEY)
    except Exception as exc:
        logger.warning("Failed to initialize Supabase client: %s", exc)
        return None


def upload_pair_to_supabase_storage(
    source_id: int,
    source_name: str,
    source_bytes: bytes,
    output_filename: str,
    output_bytes: bytes,
    output_mime: str,
) -> dict[str, str]:
    """Optionally mirror both input JSON and converted output dataset to Supabase Storage."""
    client = get_supabase_client()
    if client is None:
        return {}

    bucket = getattr(settings, "SUPABASE_BUCKET", "datasets") or "datasets"
    try:
        buckets = [b.name for b in client.storage.list_buckets()]
        if bucket not in buckets:
            client.storage.create_bucket(bucket, options={"public": False})

        src_key = f"sources/{source_id}_{source_name}"
        out_key = f"outputs/{source_id}/{output_filename}"

        client.storage.from_(bucket).upload(
            path=src_key,
            file=source_bytes,
            file_options={"content-type": "application/json", "upsert": "true"},
        )
        client.storage.from_(bucket).upload(
            path=out_key,
            file=output_bytes,
            file_options={"content-type": output_mime, "upsert": "true"},
        )
        return {"source_path": src_key, "output_path": out_key}
    except Exception as exc:
        logger.warning("Supabase Storage sync skipped: %s", exc)
        return {}
