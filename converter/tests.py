import io
import json
import sqlite3
import tempfile
from pathlib import Path

import pandas as pd
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client, TestCase

from converter.models import ConversionRecord, JsonSource
from converter.services.dataset_converter import (
    SUPPORTED_FORMATS,
    apply_null_replacement,
    compute_analytics,
    export_dataframe,
    extract_datasets,
    filter_dataframe,
    shuffle_dataframe,
)


class DatasetConverterTests(TestCase):
    def setUp(self):
        self.sample_path = Path(settings.SAMPLE_DATA_DIR) / "scan-1.json"
        self.raw_data = json.loads(self.sample_path.read_text(encoding="utf-8"))

    def test_aoves_extraction_counts(self):
        schema_type, tables = extract_datasets(self.raw_data)
        self.assertEqual(schema_type, "aoves_scan")
        self.assertEqual(set(tables.keys()), {"hosts", "endpoints", "combined", "summary"})
        self.assertEqual(len(tables["hosts"].df), 228)
        self.assertEqual(len(tables["endpoints"].df), 2000)
        self.assertGreaterEqual(len(tables["combined"].df), 2000)

        analytics = compute_analytics(self.raw_data, schema_type, tables)
        self.assertEqual(analytics["kpis"]["target_domain"], "vinted.com")
        self.assertEqual(analytics["kpis"]["live_hosts"], 73)

    def test_generic_json_extraction(self):
        generic = {
            "meta": {"version": 2},
            "items": [
                {"id": 1, "user": {"name": "Alice"}, "tags": ["a", "b"]},
                {"id": 2, "user": {"name": "Bob"}, "tags": ["c"]},
            ],
        }
        schema_type, tables = extract_datasets(generic)
        self.assertEqual(schema_type, "generic_json")
        self.assertIn("items", tables)
        df = tables["items"].df
        self.assertEqual(len(df), 2)
        self.assertIn("user.name", df.columns)
        self.assertEqual(df.iloc[0]["tags"], "a, b")

    def test_all_export_formats_roundtrip(self):
        _, tables = extract_datasets(self.raw_data)
        df = tables["endpoints"].df.head(50)

        for fmt in SUPPORTED_FORMATS:
            extra = {"hosts": tables["hosts"].df.head(20)} if fmt in ("xlsx", "sqlite") else None
            data_bytes, ext, _ = export_dataframe(df, fmt=fmt, extra_sheets=extra, table_name="endpoints")
            self.assertGreater(len(data_bytes), 0, f"Empty output for {fmt}")

            if fmt == "csv":
                parsed = pd.read_csv(io.BytesIO(data_bytes))
                self.assertEqual(len(parsed), 50)
            elif fmt == "tsv":
                parsed = pd.read_csv(io.BytesIO(data_bytes), sep="\t")
                self.assertEqual(len(parsed), 50)
            elif fmt == "jsonl":
                lines = [json.loads(line) for line in data_bytes.decode("utf-8").splitlines() if line.strip()]
                self.assertEqual(len(lines), 50)
            elif fmt == "json":
                arr = json.loads(data_bytes.decode("utf-8"))
                self.assertEqual(len(arr), 50)
            elif fmt == "parquet":
                parsed = pd.read_parquet(io.BytesIO(data_bytes))
                self.assertEqual(len(parsed), 50)
            elif fmt == "xlsx":
                xl = pd.ExcelFile(io.BytesIO(data_bytes))
                self.assertIn("endpoints", xl.sheet_names)
                self.assertIn("hosts", xl.sheet_names)
            elif fmt == "sqlite":
                with tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False) as tf:
                    tf.write(data_bytes)
                    tmp_name = tf.name
                try:
                    conn = sqlite3.connect(tmp_name)
                    cur = conn.execute("SELECT COUNT(*) FROM endpoints")
                    self.assertEqual(cur.fetchone()[0], 50)
                    cur2 = conn.execute("SELECT COUNT(*) FROM hosts")
                    self.assertEqual(cur2.fetchone()[0], 20)
                    conn.close()
                finally:
                    Path(tmp_name).unlink(missing_ok=True)

    def test_filter_dataframe(self):
        _, tables = extract_datasets(self.raw_data)
        df = tables["hosts"].df
        filtered = filter_dataframe(
            df,
            search="careers",
            column_filters={"is_alive": "true"},
            selected_columns=["hostname", "status_code", "is_alive"],
        )
        self.assertGreater(len(filtered), 0)
        self.assertEqual(list(filtered.columns), ["hostname", "status_code", "is_alive"])
        self.assertTrue(all(filtered["is_alive"].astype(bool)))

    def test_important_only_aoves_and_generic_extraction(self):
        original_text = self.sample_path.read_text(encoding="utf-8")
        schema_type, tables = extract_datasets(self.raw_data, important_only=True)
        self.assertEqual(schema_type, "aoves_scan")
        self.assertEqual(set(tables.keys()), {"important_assets", "hosts", "endpoints"})

        hosts_df = tables["hosts"].df
        endpoints_df = tables["endpoints"].df
        assets_df = tables["important_assets"].df

        # Only live hosts and valid non-static endpoints remain
        self.assertEqual(len(hosts_df), 73)
        self.assertEqual(len(endpoints_df), 820)
        self.assertGreaterEqual(len(assets_df), 820)
        self.assertNotIn("scan_id", hosts_df.columns)
        self.assertNotIn("depth", endpoints_df.columns)
        self.assertFalse(endpoints_df["endpoint_status_code"].isin([404, 429]).any())
        self.assertFalse(endpoints_df["endpoint_content_type"].fillna("").str.startswith(("image/", "font/", "text/css")).any())

        # Generic JSON cleanup drops empty rows, constant columns, all-null columns, and duplicates
        generic = {
            "items": [
                {"env": "prod", "id": 1, "name": "api", "unused": None},
                {"env": "prod", "id": 1, "name": "api", "unused": None},
                {"env": "prod", "id": None, "name": None, "unused": None},
                {"env": "prod", "id": 2, "name": "web", "unused": None},
            ]
        }
        _, g_tables = extract_datasets(generic, important_only=True)
        gdf = g_tables["items"].df
        self.assertEqual(len(gdf), 2)
        self.assertEqual(list(gdf.columns), ["id", "name"])

        # Source JSON file remains completely untouched
        self.assertEqual(self.sample_path.read_text(encoding="utf-8"), original_text)


class DashboardViewsTests(TestCase):
    def setUp(self):
        self.client = Client()

    def test_dashboard_and_apis(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "JSON Dataset Studio")
        self.assertContains(resp, "Saved Vault")

        source = JsonSource.objects.first()
        self.assertIsNotNone(source)

        ov = self.client.get(f"/api/sources/{source.id}/overview/")
        self.assertEqual(ov.status_code, 200)
        ov_data = ov.json()
        self.assertEqual(ov_data["analytics"]["kpis"]["target_domain"], "vinted.com")

        prev = self.client.get(f"/api/sources/{source.id}/preview/?table=hosts&filter_is_alive=true&page_size=10")
        self.assertEqual(prev.status_code, 200)
        prev_data = prev.json()
        self.assertEqual(prev_data["total_filtered"], 73)
        self.assertEqual(len(prev_data["rows"]), 10)

        exp = self.client.get(f"/api/sources/{source.id}/export/?table=endpoints&format=parquet")
        self.assertEqual(exp.status_code, 200)
        self.assertIn("attachment; filename=", exp["Content-Disposition"])
        self.assertEqual(ConversionRecord.objects.count(), 1)

    def test_upload_custom_json(self):
        payload = json.dumps({"records": [{"name": "item1", "score": 9.5}, {"name": "item2", "score": 7.2}]}).encode("utf-8")
        uploaded = SimpleUploadedFile("custom_test.json", payload, content_type="application/json")
        resp = self.client.post("/upload/", {"file": uploaded})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["schema_type"], "generic_json")

        exp = self.client.get(f"/api/sources/{data['id']}/export/?table=records&format=csv")
        self.assertEqual(exp.status_code, 200)
        self.assertIn("item1", exp.content.decode("utf-8"))

    def test_null_replacement_across_formats_and_apis(self):
        raw_data = json.loads((Path(settings.SAMPLE_DATA_DIR) / "scan-1.json").read_text(encoding="utf-8"))
        _, tables = extract_datasets(raw_data)
        df = tables["hosts"].df.head(15)

        for fmt in SUPPORTED_FORMATS:
            data_bytes, _, _ = export_dataframe(
                df,
                fmt=fmt,
                table_name="hosts",
                null_mode="replace",
                null_value="N/A",
            )
            self.assertGreater(len(data_bytes), 0)
            if fmt == "csv":
                text = data_bytes.decode("utf-8-sig")
                self.assertIn("N/A", text)
                self.assertNotIn("200.0", text)
            elif fmt == "jsonl":
                rows = [json.loads(line) for line in data_bytes.decode("utf-8").splitlines() if line.strip()]
                self.assertTrue(any("N/A" in r.values() for r in rows))
            elif fmt == "parquet":
                parsed = pd.read_parquet(io.BytesIO(data_bytes))
                self.assertEqual(len(parsed), 15)
                self.assertTrue((parsed["ip"] == "N/A").any())

        self.client.get("/")
        source = JsonSource.objects.first()
        prev = self.client.get(
            f"/api/sources/{source.id}/preview/?table=hosts&null_mode=replace&null_value=MISSING&page_size=10"
        )
        self.assertEqual(prev.status_code, 200)
        rows = prev.json()["rows"]
        self.assertTrue(any("MISSING" in r.values() for r in rows))

        exp = self.client.get(
            f"/api/sources/{source.id}/export/?table=hosts&format=csv&null_mode=replace&null_value=UNKNOWN"
        )
        self.assertEqual(exp.status_code, 200)
        self.assertIn("UNKNOWN", exp.content.decode("utf-8-sig"))

    def test_both_files_saved_and_retrievable_from_db(self):
        # Upload first JSON and convert it to CSV
        payload1 = json.dumps({"items": [{"id": 1, "note": None}, {"id": 2, "note": "ok"}]}).encode("utf-8")
        up1 = SimpleUploadedFile("first.json", payload1, content_type="application/json")
        r1 = self.client.post("/upload/", {"file": up1})
        self.assertEqual(r1.status_code, 200)
        src1_id = r1.json()["id"]

        exp1 = self.client.get(f"/api/sources/{src1_id}/export/?table=items&format=csv&null_mode=replace&null_value=N/A")
        self.assertEqual(exp1.status_code, 200)

        # Upload second JSON and convert it to JSONL
        payload2 = json.dumps({"users": [{"name": "Ali"}]}).encode("utf-8")
        up2 = SimpleUploadedFile("second.json", payload2, content_type="application/json")
        r2 = self.client.post("/upload/", {"file": up2})
        self.assertEqual(r2.status_code, 200)
        src2_id = r2.json()["id"]
        self.client.get(f"/api/sources/{src2_id}/export/?table=users&format=jsonl")

        # Verify both files from the first conversion are still stored in DB and downloadable
        hist = self.client.get("/api/history/").json()["history"]
        first_rec = next(h for h in hist if h["source_id"] == src1_id)

        dl_json = self.client.get(first_rec["source_download_url"])
        self.assertEqual(dl_json.status_code, 200)
        self.assertEqual(dl_json.content, payload1)

        dl_out = self.client.get(first_rec["output_download_url"])
        self.assertEqual(dl_out.status_code, 200)
        self.assertIn("N/A", dl_out.content.decode("utf-8-sig"))

        db_status = self.client.get("/api/db-status/").json()
        self.assertGreaterEqual(db_status["saved_sources"], 2)
        self.assertGreaterEqual(db_status["saved_conversions"], 2)

        health = self.client.get("/healthz/")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.json()["status"], "ok")

    def test_important_only_api_flow(self):
        self.client.get("/")
        source = JsonSource.objects.first()
        ov = self.client.get(f"/api/sources/{source.id}/overview/?important_only=1")
        self.assertEqual(ov.status_code, 200)
        table_keys = [t["key"] for t in ov.json()["tables"]]
        self.assertEqual(table_keys, ["important_assets", "hosts", "endpoints"])

        prev = self.client.get(f"/api/sources/{source.id}/preview/?important_only=1&table=hosts&page_size=10")
        self.assertEqual(prev.status_code, 200)
        self.assertEqual(prev.json()["total_unfiltered"], 73)

        exp = self.client.get(f"/api/sources/{source.id}/export/?important_only=1&table=important_assets&format=csv")
        self.assertEqual(exp.status_code, 200)
        self.assertIn("important_assets", exp["Content-Disposition"])

    def test_shuffle_and_blank_field_replacement_service_and_exports(self):
        df = pd.DataFrame([
            {"id": 1, "name": "alpha", "note": "", "score": 10.0},
            {"id": 2, "name": "beta", "note": "   ", "score": None},
            {"id": 3, "name": "gamma", "note": None, "score": 30.0},
            {"id": 4, "name": "delta", "note": "ok", "score": 40.0},
            {"id": 5, "name": "epsilon", "note": "", "score": 50.0},
            {"id": 6, "name": "zeta", "note": "valid", "score": 60.0},
        ])

        replaced = apply_null_replacement(df, null_mode="replace", null_value="null")
        self.assertEqual(replaced["note"].tolist(), ["null", "null", "null", "ok", "null", "valid"])
        self.assertEqual(replaced["score"].tolist(), [10, "null", 30, 40, 50, 60])

        unshuffled = shuffle_dataframe(df, shuffle=False)
        self.assertEqual(unshuffled["id"].tolist(), [1, 2, 3, 4, 5, 6])

        shuffled_a = shuffle_dataframe(df, shuffle=True, seed=42)
        shuffled_b = shuffle_dataframe(df, shuffle=True, seed=42)
        self.assertEqual(shuffled_a["id"].tolist(), shuffled_b["id"].tolist())
        self.assertEqual(sorted(shuffled_a["id"].tolist()), [1, 2, 3, 4, 5, 6])
        self.assertNotEqual(shuffled_a["id"].tolist(), [1, 2, 3, 4, 5, 6])

        csv_bytes, _, _ = export_dataframe(
            df,
            fmt="csv",
            null_mode="replace",
            null_value="null",
            shuffle=True,
            seed=42,
        )
        parsed = pd.read_csv(io.BytesIO(csv_bytes), keep_default_na=False)
        self.assertEqual(parsed["id"].tolist(), shuffled_a["id"].tolist())
        self.assertNotIn("", parsed["note"].tolist())
        self.assertIn("null", parsed["note"].tolist())
        self.assertIn("null", parsed["score"].tolist())

    def test_export_defaults_and_shuffle_toggle_api_and_cli(self):
        payload = json.dumps({
            "items": [
                {"id": i, "label": "" if i % 2 == 0 else f"item-{i}", "extra": None if i % 3 == 0 else "v"}
                for i in range(1, 21)
            ]
        }).encode("utf-8")
        uploaded = SimpleUploadedFile("blanks_test.json", payload, content_type="application/json")
        up_resp = self.client.post("/upload/", {"file": uploaded})
        self.assertEqual(up_resp.status_code, 200)
        src_id = up_resp.json()["id"]

        # Dashboard renders shuffle checked and null active by default
        dash = self.client.get("/")
        self.assertContains(dash, 'id="shuffleRowsCheck" type="checkbox" checked')
        self.assertContains(dash, 'data-mode="replace" data-val="null"')

        # Default export shuffles rows and replaces blanks/nulls with "null"
        exp_default = self.client.get(f"/api/sources/{src_id}/export/?table=items&format=csv&seed=7")
        self.assertEqual(exp_default.status_code, 200)
        df_default = pd.read_csv(io.BytesIO(exp_default.content), keep_default_na=False)
        self.assertEqual(len(df_default), 20)
        self.assertNotEqual(df_default["id"].tolist(), list(range(1, 21)))
        self.assertNotIn("", df_default["label"].tolist())
        self.assertIn("null", df_default["label"].tolist())
        self.assertIn("null", df_default["extra"].tolist())

        # Explicit shuffle=0 & null_mode=keep preserves order and keeps blanks/nulls
        exp_orig = self.client.get(f"/api/sources/{src_id}/export/?table=items&format=csv&shuffle=0&null_mode=keep")
        self.assertEqual(exp_orig.status_code, 200)
        df_orig = pd.read_csv(io.BytesIO(exp_orig.content), keep_default_na=False)
        self.assertEqual(df_orig["id"].tolist(), list(range(1, 21)))
        self.assertIn("", df_orig["label"].tolist())

        # History tracks shuffled flag
        hist = self.client.get("/api/history/").json()["history"]
        by_src = [h for h in hist if h["source_id"] == src_id]
        self.assertTrue(any(h["shuffled"] is True for h in by_src))
        self.assertTrue(any(h["shuffled"] is False for h in by_src))

        # CLI convert_json defaults to shuffle + null replacement and supports --no-shuffle / --keep-null
        with tempfile.TemporaryDirectory() as tmpdir:
            json_path = Path(tmpdir) / "cli_test.json"
            json_path.write_bytes(payload)
            out_default = Path(tmpdir) / "out_default"
            call_command("convert_json", str(json_path), "--output-dir", str(out_default), "--formats", "csv", "--seed", "7")
            cli_df = pd.read_csv(out_default / "cli_test_items.csv", keep_default_na=False)
            self.assertNotEqual(cli_df["id"].tolist(), list(range(1, 21)))
            self.assertIn("null", cli_df["label"].tolist())

            out_plain = Path(tmpdir) / "out_plain"
            call_command("convert_json", str(json_path), "--output-dir", str(out_plain), "--formats", "csv", "--no-shuffle", "--keep-null")
            cli_plain = pd.read_csv(out_plain / "cli_test_items.csv", keep_default_na=False)
            self.assertEqual(cli_plain["id"].tolist(), list(range(1, 21)))
            self.assertIn("", cli_plain["label"].tolist())
