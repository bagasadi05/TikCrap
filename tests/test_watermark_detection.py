import sys
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import snaptik_downloader as downloader


def _build_pattern_image(label, invert=False):
    from PIL import Image, ImageDraw

    background = "black" if invert else "white"
    foreground = "white" if invert else "black"
    accent = "orange" if invert else "navy"

    image = Image.new("RGB", (160, 160), background)
    draw = ImageDraw.Draw(image)
    draw.rectangle((12, 12, 148, 148), outline=foreground, width=5)
    draw.line((24, 132, 136, 32), fill=foreground, width=7)
    draw.ellipse((52, 52, 108, 108), outline=accent, width=6)
    draw.text((22, 18), label, fill=foreground)

    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return image, buffer.getvalue()


def _write_test_video(video_path, frames):
    import cv2
    import numpy as np

    frame_size = frames[0].size
    writer = cv2.VideoWriter(
        str(video_path),
        cv2.VideoWriter_fourcc(*"MJPG"),
        4.0,
        frame_size,
    )
    if not writer.isOpened():
        raise RuntimeError("VideoWriter could not open the output file.")

    try:
        for image in frames:
            frame = cv2.cvtColor(np.array(image.convert("RGB")), cv2.COLOR_RGB2BGR)
            for _ in range(3):
                writer.write(frame)
    finally:
        writer.release()


class WatermarkDetectionTests(unittest.TestCase):
    def tearDown(self):
        downloader._cover_watermark_cache.clear()

    def test_evaluate_watermark_texts_flags_combined_medium_signals(self):
        suspected, detail, confidence = downloader._evaluate_watermark_texts([
            "official shop",
            "0812 3456 7890",
        ])

        self.assertTrue(suspected)
        self.assertTrue(detail)
        self.assertGreater(confidence, 0.3)
        self.assertIn("overlay", detail.lower())

    def test_download_rejects_cover_watermark_before_fetching_video_stream(self):
        video_data = {
            "title": "demo clip",
            "cover": "https://example.com/cover.jpg",
            "play": "https://example.com/clean.mp4",
            "hdplay": "",
            "wmplay": "",
            "play_count": 100,
            "digg_count": 10,
            "author": {"unique_id": "demo_author", "followers": 100},
        }

        with tempfile.TemporaryDirectory() as tempdir, \
             patch.object(downloader, "fetch_tiktok_metadata", return_value=video_data), \
             patch.object(downloader, "detect_creator_watermark_details", return_value={
                 "status": "suspected",
                 "detail": "Commercial overlay signal: @shopdemo",
                 "confidence": 0.91,
             }), \
             patch.object(downloader.requests, "get") as mock_get:
            result = downloader.download_tiktok_video(
                "https://www.tiktok.com/@demo/video/1234567890",
                output_dir=tempdir,
                return_info=True,
            )

        self.assertFalse(result.success)
        self.assertEqual(result.failure_code, "cover_watermark_suspected")
        self.assertEqual(result.watermark_status, "suspected")
        self.assertIn("@shopdemo", result.watermark_detail)
        mock_get.assert_not_called()

    def test_compare_video_phash_sets_accepts_center_crop_against_full_frame_hashes(self):
        candidate_hashes = [
            "center:0000000000000000",
            "center:ffffffffffffffff",
            "center:aaaaaaaaaaaaaaaa",
        ]
        reference_hashes = [
            "full:0000000000000000",
            "full:ffffffffffffffff",
            "full:aaaaaaaaaaaaaaaa",
        ]

        is_duplicate, stats = downloader.compare_video_phash_sets(
            candidate_hashes,
            reference_hashes,
            max_distance=2,
            min_matches=3,
        )

        self.assertTrue(is_duplicate)
        self.assertEqual(stats["matched_frames"], 3)
        self.assertEqual(stats["required_matches"], 3)
        self.assertEqual(stats["best_candidate_variant"], "center")
        self.assertEqual(stats["best_reference_variant"], "full")

    def test_compare_video_phash_sets_still_supports_plain_hex_hashes(self):
        candidate_hashes = [
            "0000000000000000",
            "ffffffffffffffff",
            "aaaaaaaaaaaaaaaa",
        ]
        reference_hashes = [
            "0000000000000000",
            "ffffffffffffffff",
            "aaaaaaaaaaaaaaaa",
        ]

        is_duplicate, stats = downloader.compare_video_phash_sets(
            candidate_hashes,
            reference_hashes,
            max_distance=0,
            min_matches=3,
        )

        self.assertTrue(is_duplicate)
        self.assertEqual(stats["matched_frames"], 3)
        self.assertEqual(stats["best_candidate_variant"], "full")
        self.assertEqual(stats["best_reference_variant"], "full")

    def test_compare_reference_image_to_video_accepts_matching_cover_when_frames_do_not_match(self):
        try:
            import cv2  # noqa: F401
            import numpy as np  # noqa: F401
            from PIL import Image  # noqa: F401
        except ImportError:
            self.skipTest("OpenCV, NumPy, and Pillow are required for reference-image matching tests.")

        _, reference_bytes = _build_pattern_image("REF")
        mismatch_image, _ = _build_pattern_image("ALT", invert=True)

        with tempfile.TemporaryDirectory() as tempdir:
            video_path = Path(tempdir) / "candidate.avi"
            _write_test_video(video_path, [mismatch_image, mismatch_image, mismatch_image, mismatch_image])

            class FakeResponse:
                status_code = 200
                content = reference_bytes

            with patch.object(downloader.requests, "get", return_value=FakeResponse()):
                result = downloader.compare_reference_image_to_video(
                    {"bytes": reference_bytes},
                    str(video_path),
                    cover_url="https://example.com/cover.png",
                    max_distance=8,
                )

        self.assertTrue(result["checked"])
        self.assertTrue(result["matched"])
        self.assertEqual(result["best_source"], "cover")
        self.assertIsNone(result["best_frame_point"])
        self.assertGreater(result["sampled_frames"], 0)
        self.assertLessEqual(result["best_distance"], result["match_threshold"])

    def test_detect_creator_watermark_details_caches_cover_assessment(self):
        _, cover_bytes = _build_pattern_image("SHOP")

        class FakeResponse:
            status_code = 200
            content = cover_bytes

        downloader._cover_watermark_cache.clear()
        with patch.object(downloader, "_get_ocr", return_value=object()), \
             patch.object(downloader.requests, "get", return_value=FakeResponse()) as mock_get, \
             patch.object(downloader, "_extract_texts_from_image_regions", return_value=["official shop"]) as mock_extract:
            first = downloader.detect_creator_watermark_details("https://example.com/cover-cache.jpg")
            second = downloader.detect_creator_watermark_details("https://example.com/cover-cache.jpg")

        self.assertEqual(first["status"], "suspected")
        self.assertEqual(second, first)
        mock_get.assert_called_once()
        mock_extract.assert_called_once()

    def test_download_normalizes_source_url_and_clean_title_filename(self):
        video_data = {
            "title": "demo clip",
            "cover": "https://example.com/cover.jpg",
            "play": "https://example.com/clean.mp4",
            "hdplay": "",
            "wmplay": "",
            "play_count": 100,
            "digg_count": 10,
            "author": {"unique_id": "demo_author", "followers": 100},
        }

        class FakeVideoResponse:
            def raise_for_status(self):
                return None

            def iter_content(self, chunk_size=65536):
                yield b"x" * 16384

        with tempfile.TemporaryDirectory() as tempdir, \
             patch.object(downloader, "fetch_tiktok_metadata", return_value=video_data), \
             patch.object(downloader, "detect_creator_watermark_details", return_value={
                 "status": "clean",
                 "detail": "",
                 "confidence": 0.0,
             }), \
             patch.object(downloader, "analyze_video_watermark_details", return_value={
                 "status": "clean",
                 "detail": "No repeated overlay watermark was detected.",
                 "confidence": 0.0,
             }), \
             patch.object(downloader, "compute_video_phashes", return_value=["full:aaaaaaaaaaaaaaaa"]), \
             patch.object(downloader.requests, "get", return_value=FakeVideoResponse()):
            result = downloader.download_tiktok_video(
                "https://m.tiktok.com/@demo/video/1234567890123456789?is_copy_url=1&lang=en",
                output_dir=tempdir,
                return_info=True,
            )

        self.assertTrue(result.success)
        self.assertEqual(result.source_url, "https://www.tiktok.com/@demo/video/1234567890123456789")
        self.assertEqual(Path(result.filename).name, "demo clip.mp4")
        self.assertNotIn("?", Path(result.filename).name)
        self.assertNotIn("1234567890123456789", Path(result.filename).name)


if __name__ == "__main__":
    unittest.main()
