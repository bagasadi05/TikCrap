import json
import os
import sys
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import gui


class DummyThread:
    started = False
    target = None
    args = ()
    daemon = False

    def __init__(self, target=None, args=(), daemon=False, **kwargs):
        DummyThread.target = target
        DummyThread.args = args
        DummyThread.daemon = daemon

    def start(self):
        DummyThread.started = True


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.old_cwd = os.getcwd()
        self.old_gemini_api_key = os.environ.get("GEMINI_API_KEY")
        self.old_gemini_model = os.environ.get("GEMINI_MODEL")
        os.environ.pop("GEMINI_API_KEY", None)
        os.environ.pop("GEMINI_MODEL", None)
        os.chdir(self.tempdir.name)
        gui.notifications.clear()
        gui.set_processing_state(False)
        gui.set_dependency_install_state(False)
        gui.cancel_batch_event.clear()
        DummyThread.started = False
        DummyThread.args = ()
        self.client = gui.app.test_client()

    def tearDown(self):
        gui.set_processing_state(False)
        gui.set_dependency_install_state(False)
        gui.cancel_batch_event.clear()
        os.chdir(self.old_cwd)
        if self.old_gemini_api_key is None:
            os.environ.pop("GEMINI_API_KEY", None)
        else:
            os.environ["GEMINI_API_KEY"] = self.old_gemini_api_key
        if self.old_gemini_model is None:
            os.environ.pop("GEMINI_MODEL", None)
        else:
            os.environ["GEMINI_MODEL"] = self.old_gemini_model
        self.tempdir.cleanup()

    def test_api_start_rejects_invalid_count(self):
        response = self.client.post("/api/start", json={"keyword": "cargo", "count": "abc"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("Count", response.get_json()["error"])

    def test_api_start_rejects_parallel_session(self):
        gui.set_processing_state(True)
        response = self.client.post("/api/start", json={"keyword": "cargo", "count": 2})
        self.assertEqual(response.status_code, 409)
        self.assertIn("already running", response.get_json()["error"])

    def test_api_start_accepts_settings_payload(self):
        with patch.object(gui.threading, "Thread", DummyThread):
            response = self.client.post(
                "/api/start",
                json={
                    "keyword": "cargo",
                    "count": 3,
                    "headless_mode": False,
                    "quality": "hd",
                    "allow_watermarked_fallback": False,
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(DummyThread.started)
        self.assertEqual(DummyThread.args, ("cargo", 3, False, "hd", False, False, True))
        gui.set_processing_state(False)

    def test_api_history_returns_normalized_items(self):
        downloads = Path("downloads")
        downloads.mkdir(parents=True, exist_ok=True)
        (downloads / "demo.mp4").write_bytes(b"video-data")
        Path("history.json").write_text(json.dumps([{
            "title": "demo.mp4",
            "filename": "demo.mp4",
            "download_dir": str(downloads.resolve()),
            "size": "1.2",
            "cover": "",
            "timestamp": 1000,
        }]), encoding="utf-8")

        response = self.client.get("/api/history")
        data = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["filename"], "demo.mp4")
        self.assertEqual(data[0]["display_title"], "demo")
        self.assertIn("id", data[0])
        self.assertEqual(data[0]["status"], "archived")
        self.assertEqual(data[0]["watermark_status"], "unknown")
        self.assertEqual(data[0]["archive_pass"], "clean")
        self.assertIsNone(data[0]["selection_score"])

    def test_api_history_prunes_missing_files_and_thumbnails(self):
        downloads = Path("downloads")
        thumbs = downloads / ".thumbs"
        thumbs.mkdir(parents=True, exist_ok=True)
        thumb = thumbs / "stale.jpg"
        thumb.write_bytes(b"thumb")
        Path("history.json").write_text(json.dumps([{
            "id": "stale-id",
            "title": "stale.mp4",
            "filename": "stale.mp4",
            "download_dir": str(downloads.resolve()),
            "thumbnail_file": "stale.jpg",
            "size": "1.2",
            "cover": "",
            "timestamp": 1000,
        }]), encoding="utf-8")

        response = self.client.get("/api/history")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), [])
        self.assertFalse(thumb.exists())
        self.assertEqual(json.loads(Path("history.json").read_text(encoding="utf-8")), [])

    def test_load_history_migrates_legacy_numeric_suffix_filename(self):
        downloads = Path("downloads")
        downloads.mkdir(parents=True, exist_ok=True)
        legacy_name = "Cat's Fashion - 757771087807794454.mp4"
        migrated_name = "Cat's Fashion.mp4"
        legacy_path = downloads / legacy_name
        legacy_path.write_bytes(b"video-data")
        Path("history.json").write_text(json.dumps([{
            "title": legacy_name,
            "filename": legacy_name,
            "download_dir": str(downloads.resolve()),
            "size": "11.2",
            "cover": "",
            "timestamp": 1000,
        }]), encoding="utf-8")

        history = gui.load_history()

        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["filename"], migrated_name)
        self.assertEqual(history[0]["title"], "Cat's Fashion")
        self.assertEqual(history[0]["display_title"], "Cat's Fashion")
        self.assertFalse(legacy_path.exists())
        self.assertTrue((downloads / migrated_name).exists())

        persisted = json.loads(Path("history.json").read_text(encoding="utf-8"))
        self.assertEqual(persisted[0]["filename"], migrated_name)
        self.assertEqual(persisted[0]["display_title"], "Cat's Fashion")

    def test_api_init_includes_batch_stats(self):
        data = self.client.get("/api/init").get_json()
        self.assertIn("batch_stats", data)
        self.assertIn("gemini_settings", data)
        self.assertEqual(data["batch_stats"]["target"], 0)
        self.assertEqual(data["batch_stats"]["total_candidates"], 0)

    def test_api_dependencies_returns_status(self):
        response = self.client.get("/api/dependencies")
        data = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertIn("install_supported", data)
        self.assertIn("summary", data)
        self.assertIn("runtime_mode", data)

    def test_set_download_directory_persists_and_reflects_in_init(self):
        target_dir = Path(self.tempdir.name) / "custom-downloads"
        response = self.client.post("/api/set-download-directory", json={"download_dir": str(target_dir)})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(target_dir.exists())
        self.assertEqual(gui.get_downloads_dir(), str(target_dir))

        init_data = self.client.get("/api/init").get_json()
        self.assertEqual(init_data["download_dir"], str(target_dir))

    def test_reset_download_directory_restores_default(self):
        target_dir = Path(self.tempdir.name) / "custom-downloads"
        self.client.post("/api/set-download-directory", json={"download_dir": str(target_dir)})
        response = self.client.post("/api/reset-download-directory")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(gui.get_downloads_dir(), str(Path(self.tempdir.name) / "downloads"))

    def test_workflow_settings_persist(self):
        response = self.client.post("/api/workflow-settings", json={
            "allow_watermarked_fallback": False,
            "strict_clean_mode": True,
            "create_session_subfolder": True,
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(gui.get_allow_watermarked_fallback())
        self.assertTrue(gui.get_strict_clean_mode())
        self.assertTrue(gui.get_create_session_subfolder())

        init_data = self.client.get("/api/init").get_json()
        self.assertFalse(init_data["workflow_settings"]["allow_watermarked_fallback"])
        self.assertTrue(init_data["workflow_settings"]["strict_clean_mode"])
        self.assertTrue(init_data["workflow_settings"]["create_session_subfolder"])

    def test_default_workflow_is_strict_by_default(self):
        init_data = self.client.get("/api/init").get_json()
        self.assertFalse(init_data["workflow_settings"]["allow_watermarked_fallback"])
        self.assertTrue(init_data["workflow_settings"]["strict_clean_mode"])

    def test_collect_candidate_urls_normalizes_direct_video_url_before_dedup(self):
        urls, error = gui._collect_candidate_urls(
            "https://m.tiktok.com/@demo/video/1234567890123456789?is_copy_url=1&lang=en",
            1,
            True,
            existing_urls={"https://www.tiktok.com/@demo/video/1234567890123456789"},
        )

        self.assertEqual(urls, [])
        self.assertEqual(error, "")

    def test_collect_candidate_urls_dedupes_search_results_by_canonical_url(self):
        search_result = SimpleNamespace(
            urls=[
                "https://www.tiktok.com/@demo/video/1234567890123456789?is_copy_url=1&lang=en",
                "https://m.tiktok.com/@demo/video/1234567890123456789?refer=embed",
                "https://www.tiktok.com/@demo/video/9999999999999999999",
            ],
            error="",
        )

        with patch.object(gui, "_build_search_rounds", return_value=[{"label": "PRIMARY", "query": "demo", "limit": 3}]), \
             patch.object(gui, "search_tiktok", return_value=search_result):
            urls, error = gui._collect_candidate_urls("demo", 1, True)

        self.assertEqual(error, "")
        self.assertEqual(urls, [
            "https://www.tiktok.com/@demo/video/1234567890123456789",
            "https://www.tiktok.com/@demo/video/9999999999999999999",
        ])

    def test_collect_candidate_urls_stops_remaining_rounds_after_fatal_search_error(self):
        fatal_result = SimpleNamespace(
            urls=[],
            error="Chrome startup failed: incompatible versions.",
            fatal=True,
        )
        search_rounds = [
            {"label": "PRIMARY", "query": "demo", "limit": 3},
            {"label": "DEEP", "query": "demo viral", "limit": 5},
        ]

        with patch.object(gui, "_build_search_rounds", return_value=search_rounds), \
             patch.object(gui, "search_tiktok", return_value=fatal_result) as mock_search:
            urls, error = gui._collect_candidate_urls("demo", 1, True)

        self.assertEqual(urls, [])
        self.assertEqual(error, "Chrome startup failed: incompatible versions.")
        mock_search.assert_called_once()

    def test_process_records_search_empty_reason_in_batch_stats(self):
        detail = "No search results matched this keyword on TikTok."

        with patch.object(gui, "_collect_candidate_urls", return_value=([], detail)):
            gui._process("produk-langka", 2, True, "h264", False, False, False)

        self.assertEqual(gui.current_batch_stats["total_candidates"], 0)
        self.assertEqual(gui.current_batch_stats["rejected_reasons"], [{"reason": detail, "count": 1}])
        self.assertEqual(gui.current_batch_stats["recent_rejects"][0]["reason"], detail)
        self.assertEqual(gui.current_batch_stats["recent_rejects"][0]["stage"], "search")
        self.assertEqual(gui.notifications[0]["title"], "Download failed")

    def test_process_candidate_batches_rejects_download_when_reference_image_mismatches(self):
        gui.reset_batch_stats(target=1)
        candidate = SimpleNamespace(
            url="https://www.tiktok.com/@demo/video/1234567890123456789",
            score=188,
            video_data={},
            author_name="demo_author",
            cover_url="https://example.com/mismatch-cover.jpg",
        )
        result = SimpleNamespace(
            success=True,
            filename="mismatch.mp4",
            message="Downloaded mismatch.mp4",
            source_url=candidate.url,
            watermark_status="clean",
            watermark_detail="",
            watermark_confidence=0.0,
            stream_type="clean",
            cover_url="",
            quality="h264",
            reused_existing_file=False,
        )

        with patch.object(gui, "download_tiktok_video", return_value=result), \
             patch.object(gui, "compare_reference_image_to_video", return_value={
                  "checked": True,
                  "matched": False,
                  "reason": "Best frame match distance 18 exceeds allowed threshold 10.",
              }) as mock_compare, \
             patch.object(gui, "_quarantine_result", return_value=(True, "mismatch__vision-match.mp4")), \
             patch.object(gui, "_archive_result") as mock_archive, \
             patch.object(gui.time, "sleep", return_value=None):
            downloaded, skipped, clean_scanned, fallback_attempts, _, cancelled = gui._process_candidate_batches(
                [candidate],
                [],
                1,
                0,
                0,
                0,
                0,
                self.tempdir.name,
                "h264",
                True,
                False,
                reference_image_payload={"bytes": b"fake-image"},
            )

        self.assertEqual(downloaded, 0)
        self.assertEqual(skipped, 1)
        self.assertEqual(clean_scanned, 1)
        self.assertEqual(fallback_attempts, 0)
        self.assertFalse(cancelled)
        mock_compare.assert_called_once_with(
            {"bytes": b"fake-image"},
            "mismatch.mp4",
            cover_url="https://example.com/mismatch-cover.jpg",
        )
        mock_archive.assert_not_called()

    def test_process_candidate_batches_archives_download_when_reference_image_matches(self):
        gui.reset_batch_stats(target=1)
        candidate = SimpleNamespace(
            url="https://www.tiktok.com/@demo/video/1234567890123456789",
            score=188,
            video_data={},
            author_name="demo_author",
            cover_url="https://example.com/match-cover.jpg",
        )
        result = SimpleNamespace(
            success=True,
            filename="match.mp4",
            message="Downloaded match.mp4",
            source_url=candidate.url,
            watermark_status="clean",
            watermark_detail="",
            watermark_confidence=0.0,
            stream_type="clean",
            cover_url="",
            quality="h264",
            reused_existing_file=False,
        )

        with patch.object(gui, "download_tiktok_video", return_value=result), \
             patch.object(gui, "compare_reference_image_to_video", return_value={
                  "checked": True,
                  "matched": True,
                  "reason": "Best frame match distance 6 at 52% of the video.",
                  "best_distance": 6,
                  "best_frame_point": 0.52,
              }) as mock_compare, \
             patch.object(gui, "_archive_result", return_value=(True, "match.mp4", "")) as mock_archive, \
             patch.object(gui.time, "sleep", return_value=None):
            downloaded, skipped, clean_scanned, fallback_attempts, _, cancelled = gui._process_candidate_batches(
                [candidate],
                [],
                1,
                0,
                0,
                0,
                0,
                self.tempdir.name,
                "h264",
                True,
                False,
                reference_image_payload={"bytes": b"fake-image"},
            )

        self.assertEqual(downloaded, 1)
        self.assertEqual(skipped, 0)
        self.assertEqual(clean_scanned, 1)
        self.assertEqual(fallback_attempts, 0)
        self.assertFalse(cancelled)
        mock_compare.assert_called_once_with(
            {"bytes": b"fake-image"},
            "match.mp4",
            cover_url="https://example.com/match-cover.jpg",
        )
        mock_archive.assert_called_once()

    def test_save_app_settings_is_atomic_when_plain_write_fails(self):
        settings_path = Path("app_settings.json")
        settings_path.write_text(json.dumps({"download_dir": "keep-me"}), encoding="utf-8")
        original = settings_path.read_text(encoding="utf-8")

        real_write = gui._write_json_atomic_unlocked

        def fake_write(path, payload, indent=4):
            if Path(path).name == "app_settings.json":
                raise RuntimeError("plain settings write failed")
            return real_write(path, payload, indent=indent)

        with patch.object(gui, "_write_json_atomic_unlocked", side_effect=fake_write):
            with self.assertRaises(RuntimeError):
                gui.save_app_settings({"download_dir": "new-value", "gemini_api_key": "secret-key"})

        self.assertEqual(settings_path.read_text(encoding="utf-8"), original)
        self.assertFalse(Path("app_secrets.json").exists())
        self.assertFalse(Path("app_settings.txn.json").exists())
        self.assertFalse(any(Path(".").glob(".app_settings.json.*.tmp")))
        self.assertFalse(Path("app_settings.json.lock").exists())

    def test_save_history_is_atomic_when_write_fails(self):
        history_path = Path("history.json")
        history_path.write_text(json.dumps([{"id": "keep", "filename": "keep.mp4"}]), encoding="utf-8")
        original = history_path.read_text(encoding="utf-8")

        real_write = gui._write_json_atomic_unlocked

        def fake_write(path, payload, indent=4):
            if Path(path).name == "history.json":
                raise RuntimeError("history write failed")
            return real_write(path, payload, indent=indent)

        with patch.object(gui, "_write_json_atomic_unlocked", side_effect=fake_write):
            with self.assertRaises(RuntimeError):
                gui.save_history([{"id": "new", "filename": "new.mp4"}])

        self.assertEqual(history_path.read_text(encoding="utf-8"), original)
        self.assertFalse(any(Path(".").glob(".history.json.*.tmp")))
        self.assertFalse(Path("history.json.lock").exists())

    def test_load_app_settings_recovers_incomplete_settings_transaction(self):
        Path("app_settings.json").write_text(json.dumps({"download_dir": "old-dir"}), encoding="utf-8")
        txn_payload = {
            "version": gui.SETTINGS_TRANSACTION_VERSION,
            "created_at": 12345,
            "plain": {
                "payload": {
                    "download_dir": "new-dir",
                    "strict_clean_mode": True,
                }
            },
            "secure": {
                "payload": gui._build_secure_settings_payload({"gemini_api_key": "secret-key"})
            },
        }
        Path("app_settings.txn.json").write_text(json.dumps(txn_payload), encoding="utf-8")

        settings = gui.load_app_settings()

        self.assertEqual(settings["download_dir"], "new-dir")
        self.assertEqual(settings["gemini_api_key"], "secret-key")
        self.assertFalse(Path("app_settings.txn.json").exists())
        self.assertTrue(Path("app_secrets.json").exists())
        plain = json.loads(Path("app_settings.json").read_text(encoding="utf-8"))
        self.assertEqual(plain["download_dir"], "new-dir")
        self.assertNotIn("gemini_api_key", plain)

    def test_gemini_settings_persist(self):
        response = self.client.post("/api/gemini-settings", json={
            "api_keys_text": "project-a|AIza-one\nproject-b|AIza-two",
            "model": "gemini-2.5-flash",
        })
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["gemini_settings"]
        self.assertTrue(data["has_api_key"])
        self.assertEqual(data["model"], "gemini-2.5-flash")
        self.assertEqual(data["key_source"], "app")
        self.assertEqual(data["key_count"], 2)
        self.assertTrue(data["pool_enabled"])

        init_data = self.client.get("/api/init").get_json()
        self.assertTrue(init_data["gemini_settings"]["has_api_key"])
        self.assertEqual(init_data["gemini_settings"]["model"], "gemini-2.5-flash")
        self.assertEqual(init_data["gemini_settings"]["key_count"], 2)

    def test_gemini_keys_are_stored_outside_plain_app_settings(self):
        gui.set_gemini_settings(api_keys_text="project-a|AIza-one\nproject-b|AIza-two", model="gemini-2.5-flash")

        app_settings = json.loads(Path("app_settings.json").read_text(encoding="utf-8"))
        self.assertNotIn("gemini_api_key", app_settings)
        self.assertNotIn("gemini_api_keys", app_settings)
        self.assertNotIn("gemini_api_keys_text", app_settings)
        self.assertTrue(Path("app_secrets.json").exists())

        keys, source = gui.get_gemini_api_keys()
        self.assertEqual(source, "app")
        self.assertEqual(len(keys), 2)
        self.assertEqual(keys[0]["api_key"], "AIza-one")

    def test_api_start_accepts_image_upload_when_gemini_configured(self):
        gui.set_gemini_settings(api_key="sk-test-123", model="gemini-2.5-flash")
        with patch.object(gui.threading, "Thread", DummyThread):
            response = self.client.post(
                "/api/start",
                data={
                    "count": "2",
                    "headless_mode": "false",
                    "quality": "h264",
                    "allow_watermarked_fallback": "true",
                    "image": (BytesIO(b"fake-image"), "reference.jpg"),
                },
                content_type="multipart/form-data",
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(DummyThread.started)
        self.assertEqual(DummyThread.args[:7], ("", 2, False, "h264", True, False, True))
        self.assertEqual(DummyThread.args[7]["filename"], "reference.jpg")
        self.assertEqual(DummyThread.args[7]["content_type"], "image/jpeg")
        self.assertEqual(DummyThread.args[7]["bytes"], b"fake-image")

    def test_extract_gemini_completion_text_handles_content_list(self):
        payload = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"text": "{\"primary_query\":\"cardigan crop top\"}"}
                        ]
                    }
                }
            ]
        }
        self.assertEqual(
            gui._extract_gemini_completion_text(payload),
            "{\"primary_query\":\"cardigan crop top\"}",
        )

    def test_extract_gemini_completion_text_handles_empty_payload(self):
        payload = {"candidates": [{"content": {"parts": []}}]}
        self.assertEqual(gui._extract_gemini_completion_text(payload), "")

    def test_gemini_retryable_status_codes_include_provider_limits(self):
        self.assertIn(429, gui.GEMINI_RETRYABLE_STATUS_CODES)
        self.assertIn(503, gui.GEMINI_RETRYABLE_STATUS_CODES)

    def test_parse_gemini_key_lines_supports_labels(self):
        parsed = gui._parse_gemini_key_lines("store-a|AIza-1111\nAIza-2222\nstore-a|AIza-1111")
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["label"], "store-a")
        self.assertEqual(parsed[1]["label"], "Key 2")

    def test_analyze_image_with_gemini_rotates_key_after_quota_error(self):
        gui.set_gemini_settings(api_keys_text="store-a|AIza-1111\nstore-b|AIza-2222", model="gemini-2.5-flash")

        class FakeResponse:
            def __init__(self, status_code, payload):
                self.status_code = status_code
                self._payload = payload
                self.ok = status_code < 400
                self.text = json.dumps(payload)

            def json(self):
                return self._payload

        call_headers = []

        def fake_post(url, headers, json, timeout):
            call_headers.append(headers["x-goog-api-key"])
            if headers["x-goog-api-key"] == "AIza-1111":
                return FakeResponse(429, {"error": {"message": "RESOURCE_EXHAUSTED"}})
            return FakeResponse(200, {
                "candidates": [{
                    "content": {
                        "parts": [{"text": "{\"primary_query\":\"cardigan crop top\",\"confidence\":0.8}"}]
                    }
                }]
            })

        with patch.object(gui.requests, "post", side_effect=fake_post):
            result = gui.analyze_image_with_gemini(
                {"filename": "ref.jpg", "content_type": "image/jpeg", "bytes": b"abc"},
                keyword_hint="cardigan",
            )

        self.assertEqual(result["primary_query"], "cardigan crop top")
        self.assertEqual(result["key_label"], "store-b")
        self.assertEqual(call_headers[0], "AIza-1111")
        self.assertIn("AIza-2222", call_headers)

    def test_disable_gemini_key_persists_cooldown(self):
        gui.set_gemini_settings(api_keys_text="store-a|AIza-1111", model="gemini-2.5-flash")
        gui._disable_gemini_api_key("AIza-1111", "RESOURCE_EXHAUSTED", retry_after=4102444800, key_label="store-a")
        settings = gui.load_app_settings()
        self.assertIn("gemini_disabled_keys", settings)
        self.assertEqual(settings["gemini_disabled_keys"]["AIza-1111"]["reason"], "RESOURCE_EXHAUSTED")
        payload = gui.get_gemini_settings_payload()
        self.assertEqual(payload["disabled_key_count"], 1)
        self.assertEqual(payload["disabled_keys"][0]["label"], "store-a")

    def test_cancel_endpoint_sets_flag(self):
        gui.set_processing_state(True)
        gui.cancel_batch_event.clear()
        response = self.client.post("/api/cancel")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(gui.cancel_batch_event.is_set())

    def test_install_dependencies_rejects_during_download(self):
        gui.set_processing_state(True)
        response = self.client.post("/api/install-dependencies")
        self.assertEqual(response.status_code, 409)
        self.assertIn("Stop the current download session", response.get_json()["error"])

    def test_install_dependencies_starts_background_thread(self):
        Path("requirements.txt").write_text("requests\n", encoding="utf-8")
        with patch.object(gui.threading, "Thread", DummyThread):
            response = self.client.post("/api/install-dependencies")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(DummyThread.started)

    def test_delete_file_removes_disk_history_and_thumbnail(self):
        downloads = Path("downloads")
        thumbs = downloads / ".thumbs"
        thumbs.mkdir(parents=True, exist_ok=True)
        target = downloads / "demo.mp4"
        target.write_bytes(b"video")
        thumb = thumbs / "abc.jpg"
        thumb.write_bytes(b"thumb")
        Path("history.json").write_text(json.dumps([{
            "id": "abc",
            "title": "demo.mp4",
            "filename": "demo.mp4",
            "size": "0.1",
            "cover": "",
            "thumbnail": "/api/thumbs/abc.jpg",
            "thumbnail_file": "abc.jpg",
            "timestamp": 1000,
            "created_at": 1000,
            "status": "archived",
            "quality": "h264",
            "source_url": "",
            "watermark_status": "clean",
            "watermark_detail": "No repeated overlay watermark was detected.",
        }]), encoding="utf-8")

        response = self.client.post("/api/delete-file", json={"filename": "demo.mp4", "id": "abc"})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(target.exists())
        self.assertFalse(thumb.exists())
        self.assertEqual(self.client.get("/api/history").get_json(), [])

    def test_clear_history_removes_history_and_thumbnail_cache(self):
        downloads = Path("downloads")
        thumbs = downloads / ".thumbs"
        thumbs.mkdir(parents=True, exist_ok=True)
        (thumbs / "demo.jpg").write_bytes(b"thumb")
        Path("history.json").write_text("[]", encoding="utf-8")

        response = self.client.post("/api/clear-history")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Path("history.json").exists())
        self.assertEqual(list(thumbs.glob("*")), [])

    def test_api_downloads_includes_watermark_metadata(self):
        downloads = Path("downloads")
        session_dir = downloads / "session-a"
        session_dir.mkdir(parents=True, exist_ok=True)
        target = session_dir / "demo.mp4"
        target.write_bytes(b"video-data")
        Path("history.json").write_text(json.dumps([{
            "id": "abc",
            "title": "demo.mp4",
            "filename": "demo.mp4",
            "download_dir": str(session_dir.resolve()),
            "size": "0.1",
            "cover": "",
            "thumbnail": "",
            "thumbnail_file": "",
            "timestamp": 1000,
            "created_at": 1000,
            "status": "archived",
            "quality": "hd",
            "source_url": "",
            "watermark_status": "suspected",
            "watermark_detail": "Repeated overlay text across 3 frames: @shopdemo",
            "watermark_confidence": 0.91,
            "archive_pass": "fallback",
            "selection_score": 88,
        }]), encoding="utf-8")

        response = self.client.get("/api/downloads")
        data = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(data[0]["id"], "abc")
        self.assertEqual(data[0]["folder"], "session-a")
        self.assertEqual(data[0]["watermark_status"], "suspected")
        self.assertIn("@shopdemo", data[0]["watermark_detail"])
        self.assertAlmostEqual(data[0]["watermark_confidence"], 0.91)
        self.assertEqual(data[0]["archive_pass"], "fallback")
        self.assertEqual(data[0]["selection_score"], 88)

    def test_api_downloads_includes_quarantine_metadata(self):
        quarantine_dir = Path("downloads") / "_quarantine" / "2026-03-25"
        quarantine_dir.mkdir(parents=True, exist_ok=True)
        target = quarantine_dir / "demo__duplicate.mp4"
        target.write_bytes(b"video-data")
        Path("quarantine.json").write_text(json.dumps([{
            "id": "q1",
            "title": target.name,
            "filename": target.name,
            "original_filename": "demo.mp4",
            "download_dir": str(quarantine_dir.resolve()),
            "size": "0.1",
            "cover": "",
            "quality": "h264",
            "watermark_status": "unknown",
            "watermark_detail": "",
            "watermark_confidence": 0.58,
            "stream_type": "clean",
            "archive_pass": "duplicate",
            "selection_score": 81,
            "status": "quarantined",
            "status_detail": "Visual duplicate of demo.mp4 (avg pHash distance 4.0, frame matches 4/3).",
            "duplicate_detail": "Visual duplicate of demo.mp4 (avg pHash distance 4.0, frame matches 4/3).",
            "source_url": "https://www.tiktok.com/@demo/video/123",
            "quarantine_stage": "duplicate",
            "timestamp": 1000,
        }]), encoding="utf-8")

        response = self.client.get("/api/downloads")
        data = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(data[0]["status"], "quarantined")
        self.assertIn("duplicate", data[0]["status_detail"].lower())
        self.assertAlmostEqual(data[0]["watermark_confidence"], 0.58)

    def test_process_rejects_suspected_watermark_from_clean_history(self):
        downloads = Path("downloads")
        downloads.mkdir(parents=True, exist_ok=True)
        target = downloads / "demo.mp4"
        target.write_bytes(b"video-data-for-history")

        candidate = SimpleNamespace(
            url="https://www.tiktok.com/@demo/video/123",
            score=123,
            video_data={"id": "demo"},
        )
        download_result = SimpleNamespace(
            success=True,
            filename=str(target.resolve()),
            cover_url="",
            message="Downloaded demo.mp4",
            source_url="https://www.tiktok.com/@demo/video/123",
            quality="h264",
            watermark_status="suspected",
            watermark_detail="Repeated overlay text across 2 frames: @shopdemo",
        )

        with patch.object(gui, "_collect_candidate_urls", return_value=([candidate.url], "")), \
             patch.object(gui, "_rank_candidates", return_value=([candidate], [], {
                 "total_candidates": 1,
                 "metadata_ok": 1,
                 "metadata_failed": 0,
                 "clean_ready": 1,
                 "fallback_ready": 0,
                 "rejected": 0,
                 "top_score": 123,
                 "rejected_reasons": [],
              })), \
             patch.object(gui, "download_tiktok_video", return_value=download_result), \
             patch.object(gui.time, "sleep", return_value=None):
            gui._process("demo", 1, True, "h264", True, False, False)

        history = gui.load_history()
        quarantine = gui.load_quarantine_manifest()
        self.assertEqual(len(history), 0)
        self.assertFalse(target.exists())
        self.assertEqual(len(quarantine), 1)
        self.assertEqual(quarantine[0]["status"], "quarantined")
        self.assertIn("@shopdemo", quarantine[0]["watermark_detail"])

    def test_process_uses_fallback_pass_when_clean_stream_missing(self):
        downloads = Path("downloads")
        downloads.mkdir(parents=True, exist_ok=True)
        target = downloads / "fallback.mp4"
        target.write_bytes(b"video-data-for-fallback")

        candidate = SimpleNamespace(
            url="https://www.tiktok.com/@demo/video/123",
            score=77,
            video_data={"id": "demo"},
        )

        def fake_download(
            url,
            output_dir,
            prefer_hd,
            return_info,
            allow_watermarked_fallback,
            prefetched_video_data=None,
            reuse_existing_file=True,
        ):
            if not allow_watermarked_fallback:
                return SimpleNamespace(
                    success=False,
                    filename="",
                    cover_url="",
                    message="Provider only returned a watermarked stream.",
                    source_url=url,
                    quality="wm",
                    watermark_status="suspected",
                    watermark_detail="Downloader provider only exposed a watermarked stream.",
                    failure_code="provider_only_watermarked_stream",
                    stream_type="provider_watermarked",
                )
            return SimpleNamespace(
                success=True,
                filename=str(target.resolve()),
                cover_url="",
                message="Downloaded fallback.mp4 (WM fallback)",
                source_url=url,
                quality="wm",
                watermark_status="suspected",
                watermark_detail="Downloaded via provider watermarked fallback stream.",
                failure_code="",
                stream_type="provider_watermarked",
            )

        with patch.object(gui, "_collect_candidate_urls", return_value=([candidate.url], "")), \
             patch.object(gui, "_rank_candidates", return_value=([], [candidate], {
                 "total_candidates": 1,
                 "metadata_ok": 1,
                 "metadata_failed": 0,
                 "clean_ready": 0,
                 "fallback_ready": 1,
                 "rejected": 0,
                 "top_score": 77,
                 "rejected_reasons": [],
              })), \
             patch.object(gui, "download_tiktok_video", side_effect=fake_download), \
             patch.object(gui.time, "sleep", return_value=None):
            gui._process("demo", 1, True, "h264", True, False, False)

        history = gui.load_history()
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["status"], "fallback-archived")
        self.assertEqual(history[0]["stream_type"], "provider_watermarked")
        self.assertEqual(history[0]["archive_pass"], "fallback")
        self.assertEqual(history[0]["selection_score"], 77)

    def test_rank_candidates_rejects_prefilter_watermark_suspects(self):
        clean_candidate = SimpleNamespace(
            success=True,
            eligible=True,
            clean_available=True,
            fallback_available=False,
            score=200,
            reason="OK",
            stats="clean",
            watermark_status="unknown",
            watermark_detail="",
        )
        wm_candidate = SimpleNamespace(
            success=True,
            eligible=False,
            clean_available=True,
            fallback_available=False,
            score=-250,
            reason="Commercial overlay signal: @shopdemo",
            stats="wm",
            watermark_status="suspected",
            watermark_detail="Commercial overlay signal: @shopdemo",
        )

        with patch.object(gui, "inspect_tiktok_candidate", side_effect=[clean_candidate, wm_candidate]):
            clean, fallback, stats = gui._rank_candidates(["u1", "u2"], prefer_hd=False)

        self.assertEqual(len(clean), 1)
        self.assertEqual(len(fallback), 0)
        self.assertEqual(stats["clean_ready"], 1)
        self.assertEqual(stats["rejected"], 1)
        self.assertIn("Commercial overlay signal", stats["rejected_reasons"][0]["reason"])

    def test_rank_candidates_limits_duplicate_authors(self):
        top_candidate = SimpleNamespace(
            success=True,
            eligible=True,
            clean_available=True,
            fallback_available=False,
            score=220,
            reason="OK",
            stats="clean",
            watermark_status="unknown",
            watermark_detail="",
            author_key="seller-a",
            author_name="seller-a",
            url="u1",
        )
        duplicate_candidate = SimpleNamespace(
            success=True,
            eligible=True,
            clean_available=True,
            fallback_available=False,
            score=210,
            reason="OK",
            stats="clean",
            watermark_status="unknown",
            watermark_detail="",
            author_key="seller-a",
            author_name="seller-a",
            url="u2",
        )

        with patch.object(gui, "inspect_tiktok_candidate", side_effect=[top_candidate, duplicate_candidate]):
            clean, fallback, stats = gui._rank_candidates(["u1", "u2"], prefer_hd=False)

        self.assertEqual(len(clean), 1)
        self.assertEqual(clean[0].url, "u1")
        self.assertEqual(len(fallback), 0)
        self.assertEqual(stats["rejected"], 1)
        self.assertIn("One Creator Rule", stats["rejected_reasons"][0]["reason"])

    def test_rank_candidates_strict_mode_rejects_fallback_only_candidates(self):
        fallback_candidate = SimpleNamespace(
            success=True,
            eligible=True,
            clean_available=False,
            fallback_available=True,
            score=80,
            reason="Provider only offers a watermarked fallback stream.",
            stats="fallback",
            watermark_status="unknown",
            watermark_detail="",
            url="https://www.tiktok.com/@demo/video/333",
        )

        with patch.object(gui, "inspect_tiktok_candidate", return_value=fallback_candidate):
            clean, fallback, stats = gui._rank_candidates(["u1"], prefer_hd=False, strict_clean_mode=True)

        self.assertEqual(len(clean), 0)
        self.assertEqual(len(fallback), 0)
        self.assertEqual(stats["fallback_ready"], 0)
        self.assertEqual(stats["rejected"], 1)
        self.assertIn("Strict clean mode blocks provider-watermarked fallback streams.", stats["rejected_reasons"][0]["reason"])

    def test_process_discards_suspected_watermark_from_clean_pass(self):
        downloads = Path("downloads")
        downloads.mkdir(parents=True, exist_ok=True)
        bad_target = downloads / "bad.mp4"
        bad_target.write_bytes(b"video-data-bad")
        clean_target = downloads / "clean.mp4"
        clean_target.write_bytes(b"video-data-clean")

        bad_candidate = SimpleNamespace(
            url="https://www.tiktok.com/@demo/video/111",
            score=120,
            video_data={"id": "bad"},
        )
        good_candidate = SimpleNamespace(
            url="https://www.tiktok.com/@demo/video/222",
            score=115,
            video_data={"id": "good"},
        )

        download_results = [
            SimpleNamespace(
                success=True,
                filename=str(bad_target.resolve()),
                cover_url="",
                message="Downloaded bad.mp4",
                source_url=bad_candidate.url,
                quality="h264",
                watermark_status="suspected",
                watermark_detail="Commercial overlay signal: @shopdemo",
                reused_existing_file=False,
            ),
            SimpleNamespace(
                success=True,
                filename=str(clean_target.resolve()),
                cover_url="",
                message="Downloaded clean.mp4",
                source_url=good_candidate.url,
                quality="h264",
                watermark_status="clean",
                watermark_detail="No repeated overlay watermark was detected.",
                reused_existing_file=False,
            ),
        ]

        with patch.object(gui, "_collect_candidate_urls", return_value=([bad_candidate.url, good_candidate.url], "")), \
             patch.object(gui, "_rank_candidates", return_value=([bad_candidate, good_candidate], [], {
                 "total_candidates": 2,
                 "metadata_ok": 2,
                 "metadata_failed": 0,
                 "clean_ready": 2,
                 "fallback_ready": 0,
                 "rejected": 0,
                 "top_score": 120,
                 "rejected_reasons": [],
              })), \
             patch.object(gui, "download_tiktok_video", side_effect=download_results), \
             patch.object(gui.time, "sleep", return_value=None):
            gui._process("demo", 1, True, "h264", True, False, False)

        history = gui.load_history()
        quarantine = gui.load_quarantine_manifest()
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["filename"], "clean.mp4")
        self.assertFalse(bad_target.exists())
        self.assertEqual(len(quarantine), 1)
        self.assertIn("@shopdemo", quarantine[0]["watermark_detail"])

    def test_process_strict_clean_rejects_unknown_watermark(self):
        downloads = Path("downloads")
        downloads.mkdir(parents=True, exist_ok=True)
        unknown_target = downloads / "unknown.mp4"
        unknown_target.write_bytes(b"video-data-unknown")

        candidate = SimpleNamespace(
            url="https://www.tiktok.com/@demo/video/999",
            score=140,
            video_data={"id": "unknown"},
        )
        download_result = SimpleNamespace(
            success=True,
            filename=str(unknown_target.resolve()),
            cover_url="",
            message="Downloaded unknown.mp4",
            source_url=candidate.url,
            quality="h264",
            watermark_status="unknown",
            watermark_detail="RapidOCR is not installed.",
            reused_existing_file=False,
        )

        with patch.object(gui, "_collect_candidate_urls", return_value=([candidate.url], "")), \
             patch.object(gui, "_rank_candidates", return_value=([candidate], [], {
                 "total_candidates": 1,
                 "metadata_ok": 1,
                 "metadata_failed": 0,
                 "clean_ready": 1,
                 "fallback_ready": 0,
                 "rejected": 0,
                 "top_score": 140,
                 "rejected_reasons": [],
             })), \
             patch.object(gui, "download_tiktok_video", return_value=download_result), \
             patch.object(gui.time, "sleep", return_value=None):
            gui._process("demo", 1, True, "h264", True, False, True)

        history = gui.load_history()
        quarantine = gui.load_quarantine_manifest()
        self.assertEqual(len(history), 0)
        self.assertFalse(unknown_target.exists())
        self.assertEqual(len(quarantine), 1)
        self.assertEqual(quarantine[0]["status"], "quarantined")

    def test_process_runs_additional_search_wave_until_target_met(self):
        downloads = Path("downloads")
        downloads.mkdir(parents=True, exist_ok=True)
        good_target = downloads / "wave2.mp4"
        good_target.write_bytes(b"video-data-wave2")

        bad_candidate = SimpleNamespace(
            url="https://www.tiktok.com/@demo/video/111",
            score=120,
            video_data={"id": "bad"},
            author_name="seller-a",
        )
        good_candidate = SimpleNamespace(
            url="https://www.tiktok.com/@demo/video/222",
            score=130,
            video_data={"id": "good"},
            author_name="seller-b",
        )

        collect_calls = []

        def fake_collect(keyword, count, headless_mode, extra_queries=None, existing_urls=None, wave_index=0):
            collect_calls.append(wave_index)
            if wave_index == 0:
                return ([bad_candidate.url], "")
            if wave_index == 1:
                return ([good_candidate.url], "")
            return ([], "")

        def fake_rank(urls, prefer_hd, strict_clean_mode=False):
            if urls == [bad_candidate.url]:
                return ([bad_candidate], [], {
                    "total_candidates": 1,
                    "metadata_ok": 1,
                    "metadata_failed": 0,
                    "clean_ready": 1,
                    "fallback_ready": 0,
                    "rejected": 0,
                    "top_score": 120,
                    "rejected_reasons": [],
                    "recent_rejects": [],
                })
            return ([good_candidate], [], {
                "total_candidates": 1,
                "metadata_ok": 1,
                "metadata_failed": 0,
                "clean_ready": 1,
                "fallback_ready": 0,
                "rejected": 0,
                "top_score": 130,
                "rejected_reasons": [],
                "recent_rejects": [],
            })

        download_results = [
            SimpleNamespace(
                success=False,
                filename="",
                cover_url="",
                message="Filtered on wave 1",
                source_url=bad_candidate.url,
                quality="h264",
                failure_code="",
            ),
            SimpleNamespace(
                success=True,
                filename=str(good_target.resolve()),
                cover_url="",
                message="Downloaded wave2.mp4",
                source_url=good_candidate.url,
                quality="h264",
                watermark_status="clean",
                watermark_detail="No repeated overlay watermark was detected.",
                reused_existing_file=False,
            ),
        ]

        with patch.object(gui, "_collect_candidate_urls", side_effect=fake_collect), \
             patch.object(gui, "_rank_candidates", side_effect=fake_rank), \
             patch.object(gui, "download_tiktok_video", side_effect=download_results), \
             patch.object(gui.time, "sleep", return_value=None):
            gui._process("demo", 1, True, "h264", True, False, False)

        history = gui.load_history()
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["filename"], "wave2.mp4")
        self.assertGreaterEqual(len(collect_calls), 2)
        self.assertEqual(collect_calls[:2], [0, 1])

    def test_archive_result_quarantines_visual_duplicates(self):
        downloads = Path("downloads")
        downloads.mkdir(parents=True, exist_ok=True)
        existing = downloads / "existing.mp4"
        candidate = downloads / "candidate.mp4"
        existing.write_bytes(b"existing-video")
        candidate.write_bytes(b"candidate-video")
        Path("history.json").write_text(json.dumps([{
            "id": "h1",
            "title": "existing.mp4",
            "filename": "existing.mp4",
            "download_dir": str(downloads.resolve()),
            "size": "0.1",
            "cover": "",
            "thumbnail": "",
            "thumbnail_file": "",
            "timestamp": 1000,
            "created_at": 1000,
            "status": "archived",
            "quality": "h264",
            "source_url": "",
            "watermark_status": "clean",
            "watermark_detail": "",
            "video_phashes": ["aaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbb", "cccccccccccccccc"],
        }]), encoding="utf-8")

        result = SimpleNamespace(
            filename=str(candidate.resolve()),
            cover_url="",
            source_url="https://www.tiktok.com/@demo/video/999",
            quality="h264",
            watermark_status="clean",
            watermark_detail="",
            watermark_confidence=0.0,
            stream_type="clean",
            reused_existing_file=False,
            video_phashes=["aaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbc", "cccccccccccccccd"],
            duplicate_status="unknown",
            duplicate_detail="",
            quarantine_path="",
        )

        stored, base_name, detail = gui._archive_result(result, result.source_url, candidate_score=91, archive_pass="clean")

        self.assertFalse(stored)
        self.assertIn("Visual duplicate", detail)
        self.assertFalse(candidate.exists())
        self.assertTrue(result.quarantine_path)
        self.assertEqual(len(gui.load_history()), 1)
        quarantine = gui.load_quarantine_manifest()
        self.assertEqual(len(quarantine), 1)
        self.assertEqual(quarantine[0]["status"], "quarantined")
        self.assertIn("Visual duplicate", quarantine[0]["status_detail"])

    def test_archive_result_normalizes_source_url(self):
        downloads = Path("downloads")
        downloads.mkdir(parents=True, exist_ok=True)
        candidate = downloads / "candidate.mp4"
        candidate.write_bytes(b"candidate-video")

        result = SimpleNamespace(
            filename=str(candidate.resolve()),
            cover_url="",
            source_url="https://m.tiktok.com/@demo/video/1234567890123456789?lang=en&is_copy_url=1",
            quality="h264",
            watermark_status="clean",
            watermark_detail="",
            watermark_confidence=0.0,
            stream_type="clean",
            reused_existing_file=False,
            video_phashes=[],
            duplicate_status="unknown",
            duplicate_detail="",
            quarantine_path="",
        )

        with patch.object(gui, "_find_duplicate_history_match", return_value=None), \
             patch.object(gui, "cache_thumbnail", return_value=("", "")):
            stored, base_name, detail = gui._archive_result(result, result.source_url, candidate_score=55, archive_pass="clean")

        self.assertTrue(stored)
        self.assertEqual(base_name, "candidate.mp4")
        self.assertEqual(detail, "")
        history = gui.load_history()
        self.assertEqual(history[0]["source_url"], "https://www.tiktok.com/@demo/video/1234567890123456789")


if __name__ == "__main__":
    unittest.main()
