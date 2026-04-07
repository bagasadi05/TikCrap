import sys
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import tiktok_searcher as searcher


class FakeOptions:
    def __init__(self):
        self.arguments = []
        self.experimental_options = {}
        self._caps = {}
        self.binary_location = ""
        self.debugger_address = ""

    def add_argument(self, value):
        self.arguments.append(value)

    def add_experimental_option(self, key, value):
        self.experimental_options[key] = value

    def set_capability(self, key, value):
        self._caps[key] = value


class FakeDriver:
    def __init__(self, page_source="", elements=None):
        self.page_source = page_source
        self.elements = list(elements or [])
        self.visited_urls = []
        self.quit_called = False

    def get(self, url):
        self.visited_urls.append(url)

    def refresh(self):
        return None

    def find_element(self, *args, **kwargs):
        raise RuntimeError("Unexpected single-element lookup in test driver.")

    def find_elements(self, by, selector):
        return list(self.elements)

    def quit(self):
        self.quit_called = True


class TikTokSearcherTests(unittest.TestCase):
    def test_classify_search_page_state_detects_empty_results(self):
        state, message = searcher._classify_search_page_state(
            "<div>No results found. Try searching for something else.</div>"
        )

        self.assertEqual(state, "empty")
        self.assertEqual(message, "No search results matched this keyword on TikTok.")

    def test_search_tiktok_returns_friendly_message_for_empty_results(self):
        fake_driver = FakeDriver(page_source="<main><p>No results found</p></main>")

        with patch.object(searcher.uc, "ChromeOptions", return_value=FakeOptions()), \
             patch.object(searcher.uc, "Chrome", return_value=fake_driver), \
             patch.object(searcher.time, "sleep", return_value=None):
            result = searcher.search_tiktok(
                "produk yang tidak ada",
                count=1,
                headless=True,
                return_info=True,
            )

        self.assertEqual(result.urls, [])
        self.assertEqual(result.error, "No search results matched this keyword on TikTok.")
        self.assertTrue(fake_driver.quit_called)
        self.assertTrue(fake_driver.visited_urls)
        self.assertIn("/search/video?q=", fake_driver.visited_urls[0])

    def test_format_chrome_launch_exception_simplifies_version_mismatch(self):
        error = RuntimeError(
            "session not created: This version of ChromeDriver only supports Chrome version 147 "
            "Current browser version is 146.0.7680.178"
        )

        message = searcher._format_chrome_launch_exception(
            error,
            searcher.ChromeRuntimeInfo(
                executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                version="146.0.7680.178",
                major_version=146,
            ),
        )

        self.assertIn("ChromeDriver 147 requires Chrome 147", message)
        self.assertIn("you have Chrome 146", message)
        self.assertIn("update Google Chrome", message)
        self.assertNotIn("Stacktrace", message)

    def test_search_tiktok_returns_fatal_result_when_chrome_startup_fails(self):
        with patch.object(searcher.uc, "ChromeOptions", return_value=FakeOptions()), \
             patch.object(
                 searcher,
                 "_launch_chrome_driver",
                 side_effect=searcher.ChromeStartupError("Chrome startup failed: incompatible versions."),
             ):
            result = searcher.search_tiktok(
                "celana kulot",
                count=1,
                headless=True,
                return_info=True,
            )

        self.assertEqual(result.urls, [])
        self.assertEqual(result.error, "Chrome startup failed: incompatible versions.")
        self.assertTrue(result.fatal)

    def test_launch_chrome_driver_resets_uc_cache_and_retries_with_fresh_options(self):
        def make_options():
            return FakeOptions()

        fake_driver = FakeDriver()
        chrome_calls = []

        def fake_chrome(**kwargs):
            chrome_calls.append(kwargs)
            if len(chrome_calls) == 1:
                raise FileExistsError("Cannot create a file when that file already exists")
            return fake_driver

        attempts = [
            {
                "label": "detected-chrome",
                "kwargs": {
                    "options": FakeOptions(),
                    "headless": True,
                    "use_subprocess": True,
                    "version_main": 146,
                },
            }
        ]

        with patch.object(searcher.uc, "ChromeOptions", side_effect=make_options), \
             patch.object(searcher, "_build_chrome_launch_attempts", return_value=(attempts, searcher.ChromeRuntimeInfo(major_version=146))), \
             patch.object(searcher, "_proactive_cache_validation"), \
             patch.object(searcher, "_reset_uc_driver_cache", return_value=2) as reset_cache, \
             patch.object(searcher.uc, "Chrome", side_effect=fake_chrome):
            driver = searcher._launch_chrome_driver(options=FakeOptions(), headless=True)

        self.assertIs(driver, fake_driver)
        self.assertEqual(len(chrome_calls), 2)
        self.assertIsNot(chrome_calls[0]["options"], chrome_calls[1]["options"])
        self.assertIsNot(chrome_calls[0]["options"], attempts[0]["kwargs"]["options"])
        reset_cache.assert_called_once()

    def test_launch_chrome_driver_uses_fresh_options_for_next_attempt(self):
        def make_options():
            return FakeOptions()

        fake_driver = FakeDriver()
        chrome_calls = []

        def fake_chrome(**kwargs):
            chrome_calls.append(kwargs)
            if kwargs.get("version_main") == 146:
                raise RuntimeError("first attempt failed")
            return fake_driver

        attempts = [
            {
                "label": "detected-version",
                "kwargs": {
                    "options": FakeOptions(),
                    "headless": True,
                    "use_subprocess": True,
                    "version_main": 146,
                },
            },
            {
                "label": "default",
                "kwargs": {
                    "options": FakeOptions(),
                    "headless": True,
                    "use_subprocess": True,
                },
            },
        ]

        with patch.object(searcher.uc, "ChromeOptions", side_effect=make_options), \
             patch.object(searcher, "_build_chrome_launch_attempts", return_value=(attempts, searcher.ChromeRuntimeInfo(major_version=146))), \
             patch.object(searcher, "_proactive_cache_validation"), \
             patch.object(searcher.uc, "Chrome", side_effect=fake_chrome):
            driver = searcher._launch_chrome_driver(options=FakeOptions(), headless=True)

        self.assertIs(driver, fake_driver)
        self.assertEqual(len(chrome_calls), 2)
        self.assertIsNot(chrome_calls[0]["options"], chrome_calls[1]["options"])


if __name__ == "__main__":
    unittest.main()
