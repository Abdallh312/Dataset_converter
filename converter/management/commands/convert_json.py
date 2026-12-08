import argparse
import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from converter.services.dataset_converter import (
    SUPPORTED_FORMATS,
    export_dataframe,
    extract_datasets,
)


class Command(BaseCommand):
    help = "Convert a JSON file into structured dataset file types (csv, tsv, jsonl, json, xlsx, parquet, sqlite)."

    def add_arguments(self, parser):
        parser.add_argument("input_json", type=str, help="Path to input JSON file")
        parser.add_argument("--output-dir", type=str, default="exports", help="Directory for output dataset files")
        parser.add_argument(
            "--formats",
            nargs="+",
            default=["csv", "jsonl", "xlsx", "parquet", "sqlite"],
            help="Dataset output formats to generate",
        )
        parser.add_argument(
            "--tables",
            nargs="+",
            default=None,
            help="Specific extracted tables to export (defaults to all tables)",
        )
        parser.add_argument(
            "--null-value",
            type=str,
            default="null",
            help="Replace null/blank values with this string in the output dataset (default: 'null')",
        )
        parser.add_argument(
            "--keep-null",
            action="store_true",
            help="Keep null/blank values as-is instead of replacing them",
        )
        parser.add_argument(
            "--shuffle",
            action=argparse.BooleanOptionalAction,
            default=True,
            help="Shuffle rows when converting (enabled by default; pass --no-shuffle to disable)",
        )
        parser.add_argument(
            "--seed",
            type=int,
            default=None,
            help="Optional random seed for reproducible row shuffling",
        )
        parser.add_argument(
            "--important-only",
            action="store_true",
            help="Keep only important asset rows/columns (removes dead hosts, static assets, and noise)",
        )

    def handle(self, *args, **options):
        input_path = Path(options["input_json"])
        if not input_path.exists():
            raise CommandError(f"Input file not found: {input_path}")

        important_only = bool(options["important_only"])
        raw_data = json.loads(input_path.read_text(encoding="utf-8"))
        schema_type, tables = extract_datasets(raw_data, important_only=important_only)
        self.stdout.write(f"Detected schema: {schema_type} ({len(tables)} tables, important_only={important_only})")

        out_dir = Path(options["output_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        stem = input_path.stem
        prefix = f"{stem}_important" if important_only else stem

        null_mode = "keep" if options["keep_null"] else "replace"
        null_value = "" if options["keep_null"] else options["null_value"]
        shuffle = bool(options["shuffle"])
        seed = options["seed"]

        target_tables = options["tables"] or list(tables.keys())
        for fmt in options["formats"]:
            if fmt not in SUPPORTED_FORMATS:
                raise CommandError(f"Unsupported format: {fmt}")

            if fmt in ("xlsx", "sqlite"):
                first_key = target_tables[0]
                extra = {k: tables[k].df for k in target_tables[1:] if k in tables}
                data_bytes, ext, _ = export_dataframe(
                    tables[first_key].df,
                    fmt=fmt,
                    extra_sheets=extra,
                    table_name=first_key,
                    null_mode=null_mode,
                    null_value=null_value,
                    shuffle=shuffle,
                    seed=seed,
                )
                out_file = out_dir / f"{prefix}_dataset.{ext}"
                out_file.write_bytes(data_bytes)
                self.stdout.write(self.style.SUCCESS(f"Wrote {out_file} ({len(data_bytes):,} bytes)"))
            else:
                for tkey in target_tables:
                    if tkey not in tables:
                        continue
                    data_bytes, ext, _ = export_dataframe(
                        tables[tkey].df,
                        fmt=fmt,
                        table_name=tkey,
                        null_mode=null_mode,
                        null_value=null_value,
                        shuffle=shuffle,
                        seed=seed,
                    )
                    suffix = tkey if not (important_only and tkey == "important_assets") else "assets"
                    out_file = out_dir / f"{prefix}_{suffix}.{ext}"
                    out_file.write_bytes(data_bytes)
                    self.stdout.write(self.style.SUCCESS(f"Wrote {out_file} ({len(tables[tkey].df)} rows, {len(data_bytes):,} bytes)"))
