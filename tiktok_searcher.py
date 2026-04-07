import logging
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import quote_plus

import undetected_chromedriver as uc
from selenium.webdriver.common.by import By

from tiktok_url_utils import is_tiktok_video_url, normalize_tiktok_video_url

try:
    import requests as _requests
except ImportError:  # pragma: no cover
    _requests = None

try:
    import winreg
except ImportError:  # pragma: no cover - Windows-only import
    winreg = None


@dataclass
class SearchResult:
    urls: list
    error: str = ""
    screenshot_path: str = ""
    fatal: bool = False


@dataclass
class ChromeRuntimeInfo:
    executable_path: str = ""
    version: str = ""
    major_version: int | None = None


VIDEO_LINK_SELECTOR = 'a[href*="/video/"]'
NO_RESULT_MARKERS = (
    "no results found",
    "no results",
    "no videos found",
    "couldn't find any results",
    "try searching for something else",
    "tidak ada hasil",
    "hasil tidak ditemukan",
)
SEARCH_ERROR_MARKERS = (
    "something went wrong",
    "please refresh the page",
)
CHROME_VERSION_MISMATCH_PATTERN = re.compile(
    r"only supports Chrome version\s+(\d+).*?Current browser version is\s+([\d.]+)",
    re.IGNORECASE | re.DOTALL,
)


class ChromeStartupError(RuntimeError):
    pass


def _create_chrome_options():
    options = uc.ChromeOptions()
    options.add_argument("--disable-gpu")
    options.add_argument("--lang=en-US")
    return options


def _finalize(result, return_info):
    if return_info:
        return result
    return result.urls


def _read_registry_value(root, subkey, value_name=None):
    if winreg is None:
        return ""
    try:
        with winreg.OpenKey(root, subkey) as key:
            if value_name:
                value, _ = winreg.QueryValueEx(key, value_name)
            else:
                value = winreg.QueryValue(key, None)
            return str(value or "").strip()
    except OSError:
        return ""


def _extract_major_version(version_text):
    match = re.search(r"(\d+)", str(version_text or ""))
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def _read_windows_file_version(executable_path):
    if os.name != "nt" or not executable_path or not os.path.exists(executable_path):
        return ""
    escaped_path = executable_path.replace("'", "''")
    command = [
        "powershell",
        "-NoProfile",
        "-Command",
        f"(Get-Item -LiteralPath '{escaped_path}').VersionInfo.ProductVersion",
    ]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
    except Exception:
        return ""
    return (completed.stdout or "").strip()


@lru_cache(maxsize=1)
def _detect_local_chrome_info():
    executable_candidates = []
    for command_name in ("chrome.exe", "chrome"):
        resolved = shutil.which(command_name)
        if resolved:
            executable_candidates.append(resolved)
    if os.name == "nt":
        for root in (getattr(winreg, "HKEY_CURRENT_USER", None), getattr(winreg, "HKEY_LOCAL_MACHINE", None)):
            if root is None:
                continue
            app_path = _read_registry_value(
                root,
                r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe",
            )
            if app_path:
                executable_candidates.append(app_path)
        executable_candidates.extend([
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        ])

    executable_path = ""
    seen_paths = set()
    for candidate in executable_candidates:
        normalized = os.path.normcase(str(candidate or "").strip())
        if not normalized or normalized in seen_paths:
            continue
        seen_paths.add(normalized)
        if os.path.exists(candidate):
            executable_path = candidate
            break

    version = ""
    if os.name == "nt":
        for root in (getattr(winreg, "HKEY_CURRENT_USER", None), getattr(winreg, "HKEY_LOCAL_MACHINE", None)):
            if root is None:
                continue
            for subkey in (
                r"SOFTWARE\Google\Chrome\BLBeacon",
                r"SOFTWARE\WOW6432Node\Google\Chrome\BLBeacon",
            ):
                version = _read_registry_value(root, subkey, "version")
                if version:
                    break
            if version:
                break

    if not version and executable_path:
        version = _read_windows_file_version(executable_path)

    return ChromeRuntimeInfo(
        executable_path=executable_path,
        version=version,
        major_version=_extract_major_version(version),
    )


def _build_chrome_launch_attempts(options, headless):
    browser_info = _detect_local_chrome_info()
    base_kwargs = {
        "options": options,
        "headless": headless,
        "use_subprocess": True,
    }
    attempts = []
    seen = set()

    def add_attempt(label, **extra_kwargs):
        kwargs = dict(base_kwargs)
        kwargs.update({key: value for key, value in extra_kwargs.items() if value not in ("", None)})
        fingerprint = tuple(sorted((key, str(value)) for key, value in kwargs.items() if key != "options"))
        if fingerprint in seen:
            return
        seen.add(fingerprint)
        attempts.append({"label": label, "kwargs": kwargs})

    # Try webdriver_manager first (highly reliable for matching local Chrome version)
    try:
        from webdriver_manager.chrome import ChromeDriverManager
        import logging
        logging.info("Using webdriver-manager to fetch correct ChromeDriver...")
        wdm_path = ChromeDriverManager().install()
        if wdm_path:
            add_attempt("webdriver-manager", driver_executable_path=wdm_path)
    except Exception as e:
        import logging
        logging.warning(f"webdriver-manager unavailable or failed: {e}")

    if browser_info.executable_path or browser_info.major_version:
        add_attempt(
            "detected-chrome",
            browser_executable_path=browser_info.executable_path,
            version_main=browser_info.major_version,
        )
    if browser_info.major_version:
        add_attempt("detected-version", version_main=browser_info.major_version)
    if browser_info.executable_path:
        add_attempt("detected-path", browser_executable_path=browser_info.executable_path)
    add_attempt("default")
    return attempts, browser_info


def _clone_chrome_options(options):
    cloned = uc.ChromeOptions()
    for argument in list(getattr(options, "arguments", []) or []):
        cloned.add_argument(argument)

    experimental_options = dict(getattr(options, "experimental_options", {}) or {})
    if experimental_options and hasattr(cloned, "add_experimental_option"):
        for key, value in experimental_options.items():
            cloned.add_experimental_option(key, value)

    capabilities = dict(getattr(options, "_caps", {}) or {})
    if capabilities and hasattr(cloned, "set_capability"):
        for key, value in capabilities.items():
            cloned.set_capability(key, value)

    binary_location = getattr(options, "binary_location", "")
    if binary_location and hasattr(cloned, "binary_location"):
        cloned.binary_location = binary_location

    debugger_address = getattr(options, "debugger_address", "")
    if debugger_address and hasattr(cloned, "debugger_address"):
        cloned.debugger_address = debugger_address

    return cloned


def _get_uc_data_dir():
    patcher_cls = getattr(uc, "Patcher", None)
    data_path = getattr(patcher_cls, "data_path", "")
    if not data_path:
        return ""
    return os.path.abspath(os.path.expanduser(data_path))


def _get_cached_driver_path():
    data_dir = _get_uc_data_dir()
    if not data_dir:
        return ""
    if os.name == "nt":
        candidate = os.path.join(data_dir, "undetected_chromedriver.exe")
    else:
        candidate = os.path.join(data_dir, "undetected_chromedriver")
    return candidate if os.path.isfile(candidate) else ""


def _get_cached_driver_version():
    driver_path = _get_cached_driver_path()
    if not driver_path:
        return None
    try:
        completed = subprocess.run(
            [driver_path, "--version"],
            capture_output=True, text=True, timeout=8, check=False,
        )
        output = (completed.stdout or "").strip()
        match = re.search(r"(\d+)", output)
        return int(match.group(1)) if match else None
    except Exception:
        return None


def _query_chromedriver_available_version(target_major):
    """Query the Chrome for Testing API for the latest chromedriver matching target_major."""
    if _requests is None:
        return None
    endpoints = [
        f"https://googlechromelabs.github.io/chrome-for-testing/LATEST_RELEASE_{target_major}",
        "https://googlechromelabs.github.io/chrome-for-testing/last-known-good-versions.json",
    ]
    # Try the simple LATEST_RELEASE endpoint first
    try:
        resp = _requests.get(endpoints[0], timeout=10)
        if resp.status_code == 200:
            version_text = resp.text.strip()
            major = _extract_major_version(version_text)
            if major:
                return major
    except Exception:
        pass
    # Fallback to the JSON endpoint
    try:
        resp = _requests.get(endpoints[1], timeout=10)
        if resp.status_code == 200:
            data = resp.json()
            for channel in ("Stable", "Beta", "Dev", "Canary"):
                channel_info = data.get("channels", {}).get(channel, {})
                channel_version = channel_info.get("version", "")
                channel_major = _extract_major_version(channel_version)
                if channel_major == target_major:
                    return channel_major
            # Return the Stable channel major regardless
            stable_version = data.get("channels", {}).get("Stable", {}).get("version", "")
            return _extract_major_version(stable_version)
    except Exception:
        pass
    return None


def _proactive_cache_validation(browser_info):
    """Check if cached chromedriver matches local Chrome. Delete cache if mismatched."""
    if not browser_info.major_version:
        return
    cached_version = _get_cached_driver_version()
    if cached_version is None:
        return  # No cached driver or can't determine version
    if cached_version != browser_info.major_version:
        logging.info(
            "Proactive cache validation: cached chromedriver v%s != local Chrome v%s. Clearing cache.",
            cached_version, browser_info.major_version,
        )
        _reset_uc_driver_cache()


def _reset_uc_driver_cache():
    data_dir = _get_uc_data_dir()
    if not data_dir or not os.path.isdir(data_dir):
        return 0

    removed = 0
    for name in ("undetected", "undetected_chromedriver.exe", "undetected_chromedriver"):
        target = os.path.join(data_dir, name)
        try:
            if os.path.isdir(target):
                shutil.rmtree(target, ignore_errors=False)
                removed += 1
            elif os.path.exists(target):
                os.remove(target)
                removed += 1
        except OSError as exc:
            logging.warning("Failed to clean undetected-chromedriver cache at %s: %s", target, exc)
    return removed


def _should_reset_uc_cache(exc, attempt, browser_info):
    raw_message = f"{type(exc).__name__}: {exc}"
    lowered = raw_message.lower()
    if isinstance(exc, FileExistsError):
        return True
    if "cannot create a file when that file already exists" in lowered:
        return True
    if "unexpectedly exited. status code was: 3221225477" in lowered:
        return True

    mismatch = CHROME_VERSION_MISMATCH_PATTERN.search(raw_message)
    attempt_version = attempt["kwargs"].get("version_main")
    if mismatch:
        driver_major, actual_browser_version = mismatch.groups()
        driver_major = int(driver_major)
        actual_major = _extract_major_version(actual_browser_version)

        # If the attempt requested a specific version but the driver gives us a different one, cache is stale
        if attempt_version and driver_major != int(attempt_version):
            return True
            
        # If the driver doesn't match the local browser major version, delete cache
        if browser_info.major_version and driver_major != int(browser_info.major_version):
            return True
            
        # If the driver doesn't match what the error says the browser is, delete cache
        if actual_major and driver_major != actual_major:
            return True

    return False


def _format_chrome_launch_exception(exc, browser_info):
    raw_message = f"{type(exc).__name__}: {exc}"
    mismatch = CHROME_VERSION_MISMATCH_PATTERN.search(raw_message)
    if mismatch:
        driver_major, browser_version = mismatch.groups()
        driver_major_int = int(driver_major)
        browser_major = _extract_major_version(browser_version) or browser_info.major_version or browser_version
        if browser_major and int(browser_major) < driver_major_int:
            return (
                f"Chrome startup failed: ChromeDriver {driver_major} requires Chrome {driver_major}, "
                f"but you have Chrome {browser_major}. Please update Google Chrome to the latest "
                f"version (Settings > About Chrome) and try again."
            )
        return (
            f"Chrome startup failed: ChromeDriver {driver_major} is incompatible with installed Chrome "
            f"{browser_major}. Close Chrome and rerun the search; if it persists, update Chrome or "
            f"undetected-chromedriver."
        )
    lowered = raw_message.lower()
    if "cannot find chrome binary" in lowered:
        return "Chrome startup failed: Google Chrome was not found on this PC."
    if "cannot connect to chrome" in lowered or "chrome not reachable" in lowered:
        version_note = ""
        if browser_info.major_version:
            version_note = f" Detected local Chrome major version: {browser_info.major_version}."
        return (
            "Chrome startup failed: TikCrap could not connect to the Chrome browser process."
            f"{version_note} Close leftover Chrome windows and try again."
        )
    return raw_message


def _launch_chrome_driver(options, headless):
    attempts, browser_info = _build_chrome_launch_attempts(options, headless)

    # Proactively clear stale cached driver before any attempt
    _proactive_cache_validation(browser_info)

    errors = []
    version_mismatch_seen = set()  # Track driver versions that already failed

    for attempt in attempts:
        allow_cache_reset = True
        while True:
            attempt_kwargs = dict(attempt["kwargs"])
            attempt_kwargs["options"] = _clone_chrome_options(options)
            try:
                logging.info(
                    "Launching Chrome via uc (%s, version_main=%s, browser_path=%s)",
                    attempt["label"],
                    attempt_kwargs.get("version_main"),
                    bool(attempt_kwargs.get("browser_executable_path")),
                )
                return uc.Chrome(**attempt_kwargs)
            except Exception as exc:
                raw_message = f"{type(exc).__name__}: {exc}"
                mismatch = CHROME_VERSION_MISMATCH_PATTERN.search(raw_message)

                if allow_cache_reset and _should_reset_uc_cache(exc, attempt, browser_info):
                    removed_items = _reset_uc_driver_cache()
                    allow_cache_reset = False

                    # Track the driver version that caused the mismatch
                    if mismatch:
                        version_mismatch_seen.add(int(mismatch.group(1)))

                    logging.warning(
                        "Chrome launch attempt '%s' hit a stale uc cache issue; cleaned %s cache item(s) and retrying.",
                        attempt["label"],
                        removed_items,
                    )
                    continue

                # If we have a version mismatch, handle it
                if mismatch:
                    driver_major_str, actual_browser_version = mismatch.groups()
                    driver_major = int(driver_major_str)
                    actual_major = _extract_major_version(actual_browser_version)

                    # If the same driver version keeps getting downloaded after cache clear,
                    # it means the ChromeDriver API doesn't have our Chrome version available.
                    # This typically means Chrome needs to be updated.
                    if driver_major in version_mismatch_seen:
                        logging.error(
                            "ChromeDriver v%s keeps being downloaded after cache clear. "
                            "The ChromeDriver API likely doesn't serve v%s. Chrome update required.",
                            driver_major, actual_major or browser_info.major_version,
                        )
                    else:
                        version_mismatch_seen.add(driver_major)

                    # Add a dynamic attempt with the actual browser version if it differs
                    if actual_major and actual_major != attempt_kwargs.get("version_main"):
                        new_kwargs = dict(attempt["kwargs"])
                        new_kwargs["version_main"] = actual_major
                        if not any(a["kwargs"].get("version_main") == actual_major for a in attempts):
                            _reset_uc_driver_cache()
                            attempts.append({"label": f"dynamic-version-{actual_major}", "kwargs": new_kwargs})
                            logging.info("Scheduling new Chrome launch attempt with corrected version_main=%s", actual_major)

                    # Also try without version_main to let UC auto-detect
                    if attempt_kwargs.get("version_main") is not None:
                        auto_kwargs = dict(attempt["kwargs"])
                        auto_kwargs.pop("version_main", None)
                        auto_label = f"auto-detect-from-{attempt['label']}"
                        if not any(a["label"] == auto_label for a in attempts):
                            attempts.append({"label": auto_label, "kwargs": auto_kwargs})
                            logging.info("Scheduling auto-detect attempt (no version_main) as fallback")

                formatted_error = _format_chrome_launch_exception(exc, browser_info)
                errors.append(formatted_error)
                logging.warning("Chrome launch attempt '%s' failed: %s", attempt["label"], formatted_error)
                break

    unique_errors = []
    for message in errors:
        if message not in unique_errors:
            unique_errors.append(message)
    raise ChromeStartupError(" | ".join(unique_errors[:2]) or "Chrome startup failed.")


def _normalize_page_text(page_source):
    return " ".join(str(page_source or "").lower().split())


def _classify_search_page_state(page_source):
    text = _normalize_page_text(page_source)
    if not text:
        return "", ""
    if any(marker in text for marker in SEARCH_ERROR_MARKERS):
        return "page_error", "TikTok search page failed to load correctly."
    if any(marker in text for marker in NO_RESULT_MARKERS):
        return "empty", "No search results matched this keyword on TikTok."
    return "", ""


def _collect_video_urls(elements, video_urls, fetch_count):
    for el in elements:
        href = el.get_attribute("href")
        if href and is_tiktok_video_url(href):
            video_urls.add(normalize_tiktok_video_url(href))
            if len(video_urls) >= fetch_count:
                break


def _wait_for_search_page_state(driver, timeout=15, poll_interval=0.5):
    deadline = time.time() + max(timeout, poll_interval)
    while time.time() < deadline:
        elements = driver.find_elements(By.CSS_SELECTOR, VIDEO_LINK_SELECTOR)
        if elements:
            return {"state": "results", "message": "", "elements": elements}

        page_state, page_message = _classify_search_page_state(driver.page_source)
        if page_state:
            return {"state": page_state, "message": page_message, "elements": []}
        time.sleep(poll_interval)

    page_state, page_message = _classify_search_page_state(driver.page_source)
    if page_state:
        return {"state": page_state, "message": page_message, "elements": []}
    return {
        "state": "timeout",
        "message": "TikTok search timed out before any results appeared.",
        "elements": [],
    }


def search_tiktok(keyword, count=5, headless=True, return_info=False, fetch_limit=None):
    options = _create_chrome_options()

    driver = None
    screenshot_path = ""
    error_message = ""
    video_urls = set()
    fetch_count = max(1, int(fetch_limit or (max(1, count) * 3)))

    try:
        driver = _launch_chrome_driver(options=options, headless=headless)

        encoded_query = quote_plus(keyword)
        search_url = f"https://www.tiktok.com/search/video?q={encoded_query}"
        driver.get(search_url)

        time.sleep(3)
        if "Something went wrong" in driver.page_source:
            logging.info("TikTok returned 'Something went wrong'. Refreshing...")
            driver.refresh()
            time.sleep(3)
            try:
                try_again_btn = driver.find_element(By.XPATH, "//*[contains(text(), 'Try again')]")
                try_again_btn.click()
                time.sleep(3)
            except Exception:
                pass

        search_state = _wait_for_search_page_state(driver, timeout=15, poll_interval=0.5)
        if search_state["state"] == "empty":
            return _finalize(SearchResult(urls=[], error=search_state["message"]), return_info)
        if search_state["state"] != "results":
            return _finalize(SearchResult(urls=[], error=search_state["message"]), return_info)

        last_height = driver.execute_script("return document.body.scrollHeight")
        while len(video_urls) < fetch_count:
            elements = driver.find_elements(By.CSS_SELECTOR, VIDEO_LINK_SELECTOR)
            _collect_video_urls(elements, video_urls, fetch_count)

            if len(video_urls) >= fetch_count:
                break

            driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
            time.sleep(2)

            new_height = driver.execute_script("return document.body.scrollHeight")
            if new_height == last_height:
                break
            last_height = new_height

        urls = list(video_urls)[:fetch_count]
        logging.info(f"Found {len(urls)} candidate URLs (will filter by stats)")
        if not urls:
            page_state, page_message = _classify_search_page_state(driver.page_source)
            error_message = page_message or "TikTok search loaded, but no video links were collected."
        return _finalize(SearchResult(urls=urls, error=error_message), return_info)
    except ChromeStartupError as e:
        error_message = str(e)
        logging.error(f"Error during search: {error_message}")
        return _finalize(SearchResult(urls=[], error=error_message, fatal=True), return_info)
    except Exception as e:
        error_message = f"{type(e).__name__}: {e}"
        logging.error(f"Error during search: {error_message}")
        if driver is not None:
            try:
                screenshot_path = "error_search.png"
                driver.save_screenshot(screenshot_path)
                logging.info(f"Saved error screenshot to {screenshot_path}")
            except Exception:
                screenshot_path = ""
        return _finalize(SearchResult(urls=[], error=error_message, screenshot_path=screenshot_path), return_info)
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass
