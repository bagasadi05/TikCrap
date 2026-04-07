"""
TikCrap — TikTok Downloader GUI
Architecture: Flask local server + System browser
Real-time communication via Server-Sent Events (SSE)
"""
import base64
import contextlib
import ctypes
import json
import importlib.util
import logging
import mimetypes
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
import tempfile
import webbrowser
from datetime import datetime, timedelta, timezone
from io import BytesIO
from queue import Queue
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests
from flask import Flask, Response, jsonify, request, send_from_directory

from snaptik_downloader import (
    compare_reference_image_to_video,
    compare_video_phash_sets,
    compute_video_phashes,
    download_tiktok_video,
    inspect_tiktok_candidate,
    move_file_to_quarantine,
)
from tiktok_searcher import search_tiktok
from tiktok_url_utils import is_tiktok_video_url, normalize_tiktok_video_url

# ──────────────────────────────────────────────
# Flask App Setup
# ──────────────────────────────────────────────
app = Flask(__name__, static_folder=None)
app.logger.setLevel(logging.ERROR)
log = logging.getLogger("werkzeug")
log.setLevel(logging.ERROR)

event_queue = Queue()
notifications = []
processing_state_lock = threading.Lock()
is_processing = False
dependency_install_lock = threading.Lock()
is_installing_dependencies = False
current_batch_stats = {}
cancel_batch_event = threading.Event()

DEPENDENCY_MODULES = {
    "beautifulsoup4": "bs4",
    "opencv-python-headless": "cv2",
    "flask": "flask",
    "httpx": "httpx",
    "pillow": "PIL",
    "rapidocr-onnxruntime": "rapidocr_onnxruntime",
    "requests": "requests",
    "rich": "rich",
    "selenium": "selenium",
    "undetected-chromedriver": "undetected_chromedriver",
}

DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
GEMINI_API_URL_TEMPLATE = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
MAX_IMAGE_UPLOAD_BYTES = 8 * 1024 * 1024
GEMINI_SUPPORTED_IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp", "image/gif", "image/bmp"}
GEMINI_RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503}
GEMINI_VISION_FALLBACK_MODELS = [
    "gemini-2.5-flash-lite",
]
GEMINI_RESET_TZ = ZoneInfo("America/Los_Angeles")
SETTINGS_TRANSACTION_VERSION = 1
JSON_WRITE_LOCK_TIMEOUT_SECONDS = 12.0
JSON_WRITE_LOCK_POLL_SECONDS = 0.1
JSON_WRITE_LOCK_STALE_SECONDS = 120.0
SECRET_SETTING_KEYS = {
    "gemini_api_key",
    "gemini_api_keys",
    "gemini_api_keys_text",
    "openrouter_api_key",
}
LEGACY_FILENAME_ID_RE = re.compile(r"\s*-\s*\d{10,25}(?=\s*(?:\(\d+\))?$)")
gemini_key_rotation_state = {
    "next_index": 0,
    "disabled_keys": {},
    "last_success_label": "",
}


def hide_console_window():
    if os.name != "nt":
        return
    if os.environ.get("TIKCRAP_SHOW_CONSOLE") == "1":
        return

    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        user32 = ctypes.windll.user32
        hwnd = kernel32.GetConsoleWindow()
        if hwnd:
            user32.ShowWindow(hwnd, 0)
    except Exception:
        pass


def pick_available_port(preferred_port=5757):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", preferred_port))
            return preferred_port
        except OSError:
            pass

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for_local_server(port, timeout=15.0):
    deadline = time.time() + float(timeout)
    last_error = ""

    while time.time() < deadline:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(0.75)
        try:
            sock.connect(("127.0.0.1", port))
            return True, ""
        except Exception as exc:
            last_error = str(exc)
        finally:
            try:
                sock.close()
            except Exception:
                pass
        time.sleep(0.25)

    return False, last_error


def find_edge_executable():
    candidates = [
        shutil.which("msedge"),
        os.path.join(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Microsoft", "Edge", "Application", "msedge.exe"),
    ]
    for candidate in candidates:
        if candidate and os.path.exists(candidate):
            return candidate
    return ""


def launch_edge_app_window(url):
    if os.name != "nt":
        return None

    edge_path = find_edge_executable()
    if not edge_path:
        return None

    command = [
        edge_path,
        f"--app={url}",
        "--window-size=1280,800",
        "--disable-features=msEdgeSidebarV2",
    ]
    try:
        return subprocess.Popen(command)
    except Exception:
        return None


def push_event(event_type, data):
    event_queue.put({"type": event_type, "data": data})


def empty_batch_stats():
    return {
        "total_candidates": 0,
        "metadata_ok": 0,
        "metadata_failed": 0,
        "clean_ready": 0,
        "fallback_ready": 0,
        "rejected": 0,
        "top_score": None,
        "fallback_queue": 0,
        "clean_scanned": 0,
        "fallback_attempts": 0,
        "skipped": 0,
        "archived": 0,
        "target": 0,
        "rejected_reasons": [],
        "recent_rejects": [],
        "visual_rerank_applied": False,
        "visual_rerank_candidates": 0,
    }


def set_batch_stats(**updates):
    global current_batch_stats
    stats = empty_batch_stats()
    stats.update(current_batch_stats or {})
    stats.update({k: v for k, v in updates.items() if v is not None})
    current_batch_stats = stats
    push_event("batch_stats", json.dumps(current_batch_stats))


def reset_batch_stats(target=0):
    global current_batch_stats
    current_batch_stats = empty_batch_stats()
    current_batch_stats["target"] = target
    push_event("batch_stats", json.dumps(current_batch_stats))


def is_cancel_requested():
    return cancel_batch_event.is_set()


def request_cancel_batch():
    cancel_batch_event.set()


def _record_batch_reject(reason, stage="", url="", score=None, author=""):
    global current_batch_stats
    stats = empty_batch_stats()
    stats.update(current_batch_stats or {})
    recent = list(stats.get("recent_rejects") or [])
    recent.insert(0, {
        "reason": str(reason or "Unknown").strip() or "Unknown",
        "stage": str(stage or "").strip(),
        "url": str(url or "").strip(),
        "score": score,
        "author": str(author or "").strip(),
    })
    stats["recent_rejects"] = recent[:8]
    stats["rejected"] = int(stats.get("rejected", 0) or 0) + 1
    current_batch_stats = stats
    push_event("batch_stats", json.dumps(current_batch_stats))


def _process_candidate_batches(
    clean_candidates,
    fallback_candidates,
    count,
    downloaded,
    skipped,
    clean_scanned,
    fallback_attempts,
    output_dir,
    quality,
    strict_clean_mode,
    effective_fallback,
    reference_image_payload=None,
):
    for i, candidate in enumerate(clean_candidates):
        if is_cancel_requested():
            return downloaded, skipped, clean_scanned, fallback_attempts, fallback_candidates, True
        if downloaded >= count:
            push_event("log", json.dumps({"msg": f"Target reached ({count} videos). Stopping early.", "type": "success"}))
            return downloaded, skipped, clean_scanned, fallback_attempts, fallback_candidates, False

        push_event("log", json.dumps({
            "msg": f"Analyzing ranked clean candidate {i + 1}/{len(clean_candidates)} (archived: {downloaded}/{count}, score={candidate.score})...",
            "type": "normal",
        }))
        push_event("progress", json.dumps({"filename": f"Node {i + 1}"}))
        clean_scanned += 1
        set_batch_stats(
            clean_scanned=clean_scanned,
            fallback_queue=len(fallback_candidates),
            archived=downloaded,
            skipped=skipped,
        )

        result = download_tiktok_video(
            candidate.url,
            output_dir=output_dir,
            prefer_hd=(quality == "hd"),
            return_info=True,
            allow_watermarked_fallback=False,
            prefetched_video_data=candidate.video_data,
            reuse_existing_file=False,
        )
        push_event("remove_progress", "")

        if result.success and result.filename:
            if reference_image_payload:
                try:
                    reference_match = compare_reference_image_to_video(
                        reference_image_payload,
                        result.filename,
                        cover_url=getattr(candidate, "cover_url", "") or getattr(result, "cover_url", ""),
                    )
                except Exception as exc:
                    reference_match = {
                        "checked": False,
                        "matched": False,
                        "reason": f"Reference-image verification crashed: {exc}",
                    }

                if reference_match.get("checked"):
                    if not reference_match.get("matched"):
                        vision_reject_detail = (
                            f"Reference image mismatch: {reference_match.get('reason') or 'best frame did not match the uploaded image.'}"
                        )
                        removed, quarantine_name = _quarantine_result(
                            result,
                            vision_reject_detail,
                            stage="vision-match",
                            source_url=candidate.url,
                            candidate_score=getattr(candidate, "score", None),
                            author=getattr(candidate, "author_name", ""),
                        )
                        skipped += 1
                        _record_batch_reject(
                            vision_reject_detail,
                            stage="vision-match",
                            url=candidate.url,
                            score=getattr(candidate, "score", None),
                            author=getattr(candidate, "author_name", ""),
                        )
                        set_batch_stats(skipped=skipped, clean_scanned=clean_scanned, archived=downloaded, fallback_queue=len(fallback_candidates))
                        push_event("log", json.dumps({
                            "msg": (
                                f"[VISION REJECT] Candidate {i + 1} mismatched the reference image"
                                f"{f' and moved to quarantine as {quarantine_name}' if quarantine_name else (' and temporary file was quarantined' if removed else '')}: "
                                f"{reference_match.get('reason') or 'visual mismatch'}"
                            ),
                            "type": "error",
                        }))
                        time.sleep(1)
                        continue

                    push_event("log", json.dumps({
                        "msg": (
                            f"[VISION MATCH] Candidate {i + 1} matched reference image "
                            f"(distance={reference_match.get('best_distance')}, frame={int((reference_match.get('best_frame_point') or 0) * 100)}%)."
                        ),
                        "type": "success",
                    }))
                else:
                    push_event("log", json.dumps({
                        "msg": f"VISION VERIFY SKIPPED: {reference_match.get('reason') or 'comparison unavailable'}",
                        "type": "normal",
                    }))

            passes_clean_policy, clean_reject_detail = _result_meets_clean_policy(result, strict_clean_mode)
            if not passes_clean_policy:
                removed, quarantine_name = _discard_nonclean_download(
                    result,
                    clean_reject_detail,
                    stage="clean-pass",
                    source_url=candidate.url,
                    candidate_score=getattr(candidate, "score", None),
                    author=getattr(candidate, "author_name", ""),
                )
                skipped += 1
                _record_batch_reject(
                    clean_reject_detail,
                    stage="clean-pass",
                    url=candidate.url,
                    score=getattr(candidate, "score", None),
                    author=getattr(candidate, "author_name", ""),
                )
                set_batch_stats(skipped=skipped, clean_scanned=clean_scanned, archived=downloaded, fallback_queue=len(fallback_candidates))
                push_event("log", json.dumps({
                    "msg": (
                        f"[✗ {'STRICT CLEAN' if strict_clean_mode else 'WM REJECT'}] Clean candidate {i + 1} discarded"
                        f"{f' and moved to quarantine as {quarantine_name}' if quarantine_name else (' and temporary file was quarantined' if removed else '')}: "
                        f"{clean_reject_detail}"
                    ),
                    "type": "error",
                }))
                time.sleep(1)
                continue

            stored, base_name, archive_detail = _archive_result(
                result,
                candidate.url,
                candidate_score=getattr(candidate, "score", None),
                archive_pass="clean",
            )
            if not stored:
                push_event("log", json.dumps({
                    "msg": f"[SKIP] {archive_detail or f'Already archived: {base_name}'}",
                    "type": "error" if archive_detail else "normal",
                }))
                skipped += 1
                continue
            push_event("log", json.dumps({
                "msg": f"[✓ PASSED] {result.message or base_name}",
                "type": "success",
            }))
            downloaded += 1
            set_batch_stats(archived=downloaded, clean_scanned=clean_scanned, skipped=skipped)
            add_notification(f"Video archived ({downloaded}/{count})", base_name[:60])
        else:
            failure_code = getattr(result, "failure_code", "")
            if effective_fallback and failure_code == "provider_only_watermarked_stream":
                fallback_candidates.append(candidate)
                set_batch_stats(fallback_queue=len(fallback_candidates), clean_scanned=clean_scanned, archived=downloaded, skipped=skipped)
                push_event("log", json.dumps({
                    "msg": f"[QUEUE] Ranked clean candidate {i + 1} downgraded to fallback due to provider watermark-only stream.",
                    "type": "normal",
                }))
            else:
                skipped += 1
                _record_batch_reject(
                    result.message or "Filtered out during clean pass.",
                    stage="clean-pass",
                    url=candidate.url,
                    score=getattr(candidate, "score", None),
                    author=getattr(candidate, "author_name", ""),
                )
                set_batch_stats(skipped=skipped, clean_scanned=clean_scanned, archived=downloaded)
                push_event("log", json.dumps({
                    "msg": f"[✗ SKIP] Node {i + 1} — {result.message or 'filtered out'}",
                    "type": "error",
                }))

        time.sleep(1)

    if downloaded < count and effective_fallback and fallback_candidates:
        push_event("log", json.dumps({
            "msg": f"CLEAN PASS short by {count - downloaded}. Starting fallback pass with {len(fallback_candidates)} ranked watermarked candidates.",
            "type": "normal",
        }))
        for idx, candidate in enumerate(fallback_candidates, start=1):
            if is_cancel_requested():
                return downloaded, skipped, clean_scanned, fallback_attempts, fallback_candidates, True
            if downloaded >= count:
                return downloaded, skipped, clean_scanned, fallback_attempts, fallback_candidates, False

            push_event("log", json.dumps({
                "msg": f"Fallback candidate {idx}/{len(fallback_candidates)} (archived: {downloaded}/{count}, score={candidate.score})...",
                "type": "normal",
            }))
            push_event("progress", json.dumps({"filename": f"Fallback {idx}"}))
            set_batch_stats(
                fallback_queue=len(fallback_candidates),
                fallback_attempts=fallback_attempts,
                archived=downloaded,
                skipped=skipped,
                clean_scanned=clean_scanned,
            )

            result = download_tiktok_video(
                candidate.url,
                output_dir=output_dir,
                prefer_hd=(quality == "hd"),
                return_info=True,
                allow_watermarked_fallback=True,
                prefetched_video_data=candidate.video_data,
                reuse_existing_file=False,
            )
            push_event("remove_progress", "")
            fallback_attempts += 1
            set_batch_stats(fallback_attempts=fallback_attempts, archived=downloaded, skipped=skipped, clean_scanned=clean_scanned, fallback_queue=len(fallback_candidates))

            if result.success and result.filename:
                if reference_image_payload:
                    try:
                        reference_match = compare_reference_image_to_video(
                            reference_image_payload,
                            result.filename,
                            cover_url=getattr(candidate, "cover_url", "") or getattr(result, "cover_url", ""),
                        )
                    except Exception as exc:
                        reference_match = {
                            "checked": False,
                            "matched": False,
                            "reason": f"Reference-image verification crashed: {exc}",
                        }

                    if reference_match.get("checked"):
                        if not reference_match.get("matched"):
                            vision_reject_detail = (
                                f"Reference image mismatch: {reference_match.get('reason') or 'best frame did not match the uploaded image.'}"
                            )
                            removed, quarantine_name = _quarantine_result(
                                result,
                                vision_reject_detail,
                                stage="vision-match",
                                source_url=candidate.url,
                                candidate_score=getattr(candidate, "score", None),
                                author=getattr(candidate, "author_name", ""),
                            )
                            skipped += 1
                            _record_batch_reject(
                                vision_reject_detail,
                                stage="vision-match",
                                url=candidate.url,
                                score=getattr(candidate, "score", None),
                                author=getattr(candidate, "author_name", ""),
                            )
                            set_batch_stats(
                                skipped=skipped,
                                clean_scanned=clean_scanned,
                                archived=downloaded,
                                fallback_attempts=fallback_attempts,
                                fallback_queue=len(fallback_candidates),
                            )
                            push_event("log", json.dumps({
                                "msg": (
                                    f"[VISION REJECT] Fallback candidate {idx} mismatched the reference image"
                                    f"{f' and moved to quarantine as {quarantine_name}' if quarantine_name else (' and temporary file was quarantined' if removed else '')}: "
                                    f"{reference_match.get('reason') or 'visual mismatch'}"
                                ),
                                "type": "error",
                            }))
                            time.sleep(1)
                            continue

                        push_event("log", json.dumps({
                            "msg": (
                                f"[VISION MATCH] Fallback candidate {idx} matched reference image "
                                f"(distance={reference_match.get('best_distance')}, frame={int((reference_match.get('best_frame_point') or 0) * 100)}%)."
                            ),
                            "type": "success",
                        }))
                    else:
                        push_event("log", json.dumps({
                            "msg": f"VISION VERIFY SKIPPED: {reference_match.get('reason') or 'comparison unavailable'}",
                            "type": "normal",
                        }))

                stored, base_name, archive_detail = _archive_result(
                    result,
                    candidate.url,
                    candidate_score=getattr(candidate, "score", None),
                    archive_pass="fallback",
                )
                if not stored:
                    push_event("log", json.dumps({
                        "msg": f"[SKIP] {archive_detail or f'Already archived: {base_name}'}",
                        "type": "error" if archive_detail else "normal",
                    }))
                    skipped += 1
                    continue
                push_event("log", json.dumps({
                    "msg": f"[FALLBACK PASS] {result.message or base_name}",
                    "type": "success",
                }))
                downloaded += 1
                set_batch_stats(archived=downloaded, fallback_attempts=fallback_attempts, skipped=skipped, clean_scanned=clean_scanned, fallback_queue=len(fallback_candidates))
                add_notification(f"Fallback archived ({downloaded}/{count})", base_name[:60])
            else:
                skipped += 1
                _record_batch_reject(
                    result.message or "Fallback failed.",
                    stage="fallback-pass",
                    url=candidate.url,
                    score=getattr(candidate, "score", None),
                    author=getattr(candidate, "author_name", ""),
                )
                set_batch_stats(skipped=skipped, archived=downloaded, fallback_attempts=fallback_attempts, clean_scanned=clean_scanned, fallback_queue=len(fallback_candidates))
                push_event("log", json.dumps({
                    "msg": f"[✗ FALLBACK SKIP] Node {idx} — {result.message or 'fallback failed'}",
                    "type": "error",
                }))
            time.sleep(1)
    elif downloaded < count and effective_fallback and not fallback_candidates:
        push_event("log", json.dumps({
            "msg": "No provider-watermarked fallback candidates were available after clean pass.",
            "type": "error",
        }))

    return downloaded, skipped, clean_scanned, fallback_attempts, fallback_candidates, False


def _finish_cancelled_batch(downloaded, count, skipped, clean_scanned, fallback_attempts, fallback_candidates):
    push_event("remove_progress", "")
    push_event("log", json.dumps({
        "msg": f"CANCELLED. Archived: {downloaded}/{count} | Clean scanned: {clean_scanned} | Fallback attempts: {fallback_attempts} | Skipped: {skipped}",
        "type": "error",
    }))
    set_batch_stats(
        archived=downloaded,
        clean_scanned=clean_scanned,
        fallback_attempts=fallback_attempts,
        skipped=skipped,
        fallback_queue=len(fallback_candidates),
    )
    add_notification("Batch cancelled", f"{downloaded}/{count} archived before stop")


def add_notification(title, detail=""):
    ts = time.strftime("%H:%M:%S")
    notifications.insert(0, {"title": title, "detail": detail, "time": ts})
    if len(notifications) > 30:
        notifications.pop()
    push_event("notification", json.dumps({"count": len(notifications), "latest": title}))


def set_processing_state(value):
    global is_processing
    with processing_state_lock:
        is_processing = value


def set_dependency_install_state(value):
    global is_installing_dependencies
    with dependency_install_lock:
        is_installing_dependencies = value


def begin_dependency_install():
    global is_installing_dependencies
    with dependency_install_lock:
        if is_installing_dependencies:
            return False
        is_installing_dependencies = True
        return True


def begin_processing():
    global is_processing
    with processing_state_lock:
        if is_processing:
            return False
        is_processing = True
        cancel_batch_event.clear()
        return True


def get_base_dir():
    if getattr(sys, "_MEIPASS", None):
        return sys._MEIPASS
    return os.path.dirname(os.path.abspath(__file__))


def get_default_downloads_dir():
    return os.path.abspath("downloads")


def get_settings_path():
    return os.path.abspath("app_settings.json")


def get_secure_settings_path():
    return os.path.abspath("app_secrets.json")


def get_settings_transaction_path():
    return os.path.abspath("app_settings.txn.json")


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.c_uint32),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


def _dpapi_encrypt_bytes(raw_bytes):
    payload = bytes(raw_bytes or b"")
    if not payload or os.name != "nt":
        return payload

    import ctypes
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_buffer = ctypes.create_string_buffer(payload, len(payload))
    in_blob = _DataBlob(len(payload), ctypes.cast(in_buffer, ctypes.POINTER(ctypes.c_ubyte)))
    out_blob = _DataBlob()
    description = ctypes.c_wchar_p("TikCrap Secret Store")
    if not crypt32.CryptProtectData(ctypes.byref(in_blob), description, None, None, None, 0x01, ctypes.byref(out_blob)):
        # Fallback to plain bytes if DPAPI fails instead of crashing
        import logging
        logging.warning("DPAPI encryption failed, falling back to unencrypted storage.")
        return payload
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _dpapi_decrypt_bytes(raw_bytes):
    payload = bytes(raw_bytes or b"")
    if not payload or os.name != "nt":
        return payload

    import ctypes
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_buffer = ctypes.create_string_buffer(payload, len(payload))
    in_blob = _DataBlob(len(payload), ctypes.cast(in_buffer, ctypes.POINTER(ctypes.c_ubyte)))
    out_blob = _DataBlob()
    description = ctypes.c_wchar_p()
    if not crypt32.CryptUnprotectData(ctypes.byref(in_blob), ctypes.byref(description), None, None, None, 0x01, ctypes.byref(out_blob)):
        import logging
        logging.warning("DPAPI decryption failed, falling back to assuming plain bytes.")
        return payload
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _normalize_secret_settings(secret_settings):
    normalized = {}
    for key in SECRET_SETTING_KEYS:
        value = (secret_settings or {}).get(key)
        if value in (None, "", [], {}):
            continue
        normalized[key] = value
    return normalized


def _build_secure_settings_payload(secret_settings):
    normalized = _normalize_secret_settings(secret_settings)
    if not normalized:
        return None

    raw = json.dumps(normalized, ensure_ascii=False).encode("utf-8")
    encrypted = _dpapi_encrypt_bytes(raw)
    return {
        "version": 1,
        "encoding": "dpapi-base64" if os.name == "nt" else "base64",
        "payload": base64.b64encode(encrypted).decode("ascii"),
    }


def _load_json_file(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return default
    return data


def load_secure_settings():
    _recover_settings_transaction_if_needed()
    path = get_secure_settings_path()
    if not os.path.exists(path):
        return {}

    payload = _load_json_file(path, default={})
    if not isinstance(payload, dict):
        return {}

    encoded = str((payload or {}).get("payload") or "").strip()
    if not encoded:
        return {}

    try:
        encrypted_bytes = base64.b64decode(encoded)
        decrypted = _dpapi_decrypt_bytes(encrypted_bytes)
        data = json.loads(decrypted.decode("utf-8"))
    except Exception:
        return {}

    return _normalize_secret_settings(data if isinstance(data, dict) else {})


def save_secure_settings(secret_settings):
    path = get_secure_settings_path()
    payload = _build_secure_settings_payload(secret_settings)
    if payload is None:
        _remove_json_with_lock(path)
        return

    _write_json_atomic(path, payload, indent=2)


def _write_plain_app_settings(settings):
    _write_json_atomic(get_settings_path(), settings, indent=4)


@contextlib.contextmanager
def _json_file_lock(path, timeout=JSON_WRITE_LOCK_TIMEOUT_SECONDS):
    target_path = os.path.abspath(path)
    lock_path = f"{target_path}.lock"
    deadline = time.time() + max(float(timeout or 0.0), JSON_WRITE_LOCK_POLL_SECONDS)
    payload = f"{os.getpid()}|{threading.get_ident()}|{int(time.time())}\n"

    while True:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as lock_file:
                    lock_file.write(payload)
                    lock_file.flush()
                    os.fsync(lock_file.fileno())
            except Exception:
                try:
                    os.remove(lock_path)
                except Exception:
                    pass
                raise
            break
        except FileExistsError:
            try:
                lock_age = max(0.0, time.time() - os.path.getmtime(lock_path))
            except OSError:
                lock_age = 0.0
            if lock_age >= JSON_WRITE_LOCK_STALE_SECONDS:
                try:
                    os.remove(lock_path)
                    continue
                except OSError:
                    pass
            if time.time() >= deadline:
                raise TimeoutError(f"Timed out waiting for write lock: {os.path.basename(target_path)}")
            time.sleep(JSON_WRITE_LOCK_POLL_SECONDS)

    try:
        yield
    finally:
        try:
            os.remove(lock_path)
        except FileNotFoundError:
            pass
        except Exception:
            logging.debug("Failed to remove write lock for %s", target_path, exc_info=True)


def _remove_json_with_lock(path):
    target_path = os.path.abspath(path)
    if not os.path.exists(target_path):
        return
    with _json_file_lock(target_path):
        _remove_file_unlocked(target_path)


@contextlib.contextmanager
def _json_file_locks(paths, timeout=JSON_WRITE_LOCK_TIMEOUT_SECONDS):
    with contextlib.ExitStack() as stack:
        locked_paths = sorted({os.path.abspath(path) for path in (paths or []) if path})
        for path in locked_paths:
            stack.enter_context(_json_file_lock(path, timeout=timeout))
        yield


def _write_bytes_atomic_unlocked(path, raw_bytes):
    target_path = os.path.abspath(path)
    target_dir = os.path.dirname(target_path) or "."
    os.makedirs(target_dir, exist_ok=True)

    fd, temp_path = tempfile.mkstemp(
        prefix=f".{os.path.basename(target_path)}.",
        suffix=".tmp",
        dir=target_dir,
    )
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(bytes(raw_bytes or b""))
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, target_path)
    except Exception:
        try:
            os.close(fd)
        except Exception:
            pass
        try:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        except Exception:
            pass
        raise


def _write_json_atomic_unlocked(path, payload, indent=4):
    raw_bytes = json.dumps(payload, indent=indent, ensure_ascii=False).encode("utf-8")
    _write_bytes_atomic_unlocked(path, raw_bytes)


def _remove_file_unlocked(path):
    target_path = os.path.abspath(path)
    if os.path.exists(target_path):
        os.remove(target_path)


def _snapshot_file_bytes(path):
    target_path = os.path.abspath(path)
    if not os.path.exists(target_path):
        return None
    with open(target_path, "rb") as f:
        return f.read()


def _restore_file_snapshot_unlocked(path, snapshot):
    if snapshot is None:
        _remove_file_unlocked(path)
        return
    _write_bytes_atomic_unlocked(path, snapshot)


def _write_json_atomic(path, payload, indent=4):
    target_path = os.path.abspath(path)
    with _json_file_lock(target_path):
        _write_json_atomic_unlocked(target_path, payload, indent=indent)


def _recover_settings_transaction_if_needed():
    txn_path = get_settings_transaction_path()
    plain_path = get_settings_path()
    secure_path = get_secure_settings_path()

    with _json_file_locks([plain_path, secure_path, txn_path]):
        if not os.path.exists(txn_path):
            return False

        txn = _load_json_file(txn_path, default={})
        plain_payload = ((txn or {}).get("plain") or {}).get("payload")
        secure_payload = ((txn or {}).get("secure") or {}).get("payload", None)
        if not isinstance(txn, dict) or txn.get("version") != SETTINGS_TRANSACTION_VERSION or not isinstance(plain_payload, dict):
            logging.warning("Discarding invalid settings transaction journal.")
            _remove_file_unlocked(txn_path)
            return False

        _write_json_atomic_unlocked(plain_path, plain_payload, indent=4)
        if secure_payload is None:
            _remove_file_unlocked(secure_path)
        else:
            _write_json_atomic_unlocked(secure_path, secure_payload, indent=2)
        _remove_file_unlocked(txn_path)
        return True


def load_app_settings():
    _recover_settings_transaction_if_needed()
    settings_path = get_settings_path()
    if not os.path.exists(settings_path):
        return load_secure_settings()
    data = _load_json_file(settings_path, default={})
    data = data if isinstance(data, dict) else {}

    legacy_secrets = {}
    for key in SECRET_SETTING_KEYS:
        if key in data and data.get(key) not in (None, "", [], {}):
            legacy_secrets[key] = data.get(key)

    secure = load_secure_settings()
    if legacy_secrets:
        secure.update(legacy_secrets)
        for key in SECRET_SETTING_KEYS:
            data.pop(key, None)
        migrated = dict(data)
        migrated.update(secure)
        save_app_settings(migrated)

    merged = dict(data)
    merged.update(secure)
    return merged


def save_app_settings(settings):
    normalized = dict(settings or {})
    secrets = {}
    for key in SECRET_SETTING_KEYS:
        if key in normalized:
            secrets[key] = normalized.pop(key)

    plain_path = get_settings_path()
    secure_path = get_secure_settings_path()
    txn_path = get_settings_transaction_path()
    secure_payload = _build_secure_settings_payload(secrets)
    transaction_payload = {
        "version": SETTINGS_TRANSACTION_VERSION,
        "created_at": time.time(),
        "plain": {"payload": normalized},
        "secure": {"payload": secure_payload},
    }

    with _json_file_locks([plain_path, secure_path, txn_path]):
        plain_snapshot = _snapshot_file_bytes(plain_path)
        secure_snapshot = _snapshot_file_bytes(secure_path)
        _write_json_atomic_unlocked(txn_path, transaction_payload, indent=2)
        try:
            if secure_payload is None:
                _remove_file_unlocked(secure_path)
            else:
                _write_json_atomic_unlocked(secure_path, secure_payload, indent=2)
            _write_json_atomic_unlocked(plain_path, normalized, indent=4)
            _remove_file_unlocked(txn_path)
        except Exception:
            _restore_file_snapshot_unlocked(plain_path, plain_snapshot)
            _restore_file_snapshot_unlocked(secure_path, secure_snapshot)
            _remove_file_unlocked(txn_path)
            raise


def parse_bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def get_downloads_dir():
    settings = load_app_settings()
    configured = settings.get("download_dir") or get_default_downloads_dir()
    dl_dir = os.path.abspath(configured)
    os.makedirs(dl_dir, exist_ok=True)
    return dl_dir


def set_downloads_dir(path):
    if not isinstance(path, str):
        raise ValueError("Download directory must be a string path.")

    raw_path = path.strip()
    if not raw_path:
        raise ValueError("Download directory cannot be empty.")
    normalized = os.path.abspath(raw_path)

    os.makedirs(normalized, exist_ok=True)
    settings = load_app_settings()
    settings["download_dir"] = normalized
    save_app_settings(settings)
    return normalized


def reset_downloads_dir():
    default_dir = get_default_downloads_dir()
    settings = load_app_settings()
    settings["download_dir"] = default_dir
    save_app_settings(settings)
    os.makedirs(default_dir, exist_ok=True)
    return default_dir


def get_allow_watermarked_fallback():
    settings = load_app_settings()
    return parse_bool(settings.get("allow_watermarked_fallback"), default=False)


def set_allow_watermarked_fallback(value):
    settings = load_app_settings()
    settings["allow_watermarked_fallback"] = bool(value)
    save_app_settings(settings)
    return settings["allow_watermarked_fallback"]


def get_strict_clean_mode():
    settings = load_app_settings()
    return parse_bool(settings.get("strict_clean_mode"), default=True)


def set_strict_clean_mode(value):
    settings = load_app_settings()
    settings["strict_clean_mode"] = bool(value)
    save_app_settings(settings)
    return settings["strict_clean_mode"]


def get_create_session_subfolder():
    settings = load_app_settings()
    return parse_bool(settings.get("create_session_subfolder"), default=False)


def set_create_session_subfolder(value):
    settings = load_app_settings()
    settings["create_session_subfolder"] = bool(value)
    save_app_settings(settings)
    return settings["create_session_subfolder"]


def get_workflow_settings_payload():
    return {
        "allow_watermarked_fallback": get_allow_watermarked_fallback(),
        "strict_clean_mode": get_strict_clean_mode(),
        "create_session_subfolder": get_create_session_subfolder(),
    }


def _sanitize_folder_fragment(value, fallback="session"):
    cleaned = re.sub(r'[\\/*?:"<>|]+', " ", str(value or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    cleaned = cleaned[:60].strip()
    if not cleaned:
        return fallback
    return cleaned.replace(" ", "-")


def build_session_download_dir(keyword):
    base_dir = get_downloads_dir()
    timestamp = time.strftime("%Y-%m-%d_%H-%M-%S")
    folder_name = f"{timestamp}_{_sanitize_folder_fragment(keyword, fallback='download')}"
    session_dir = os.path.join(base_dir, folder_name)
    os.makedirs(session_dir, exist_ok=True)
    return session_dir


def reset_gemini_key_rotation_state():
    gemini_key_rotation_state["next_index"] = 0
    gemini_key_rotation_state["disabled_keys"] = _load_persisted_gemini_disabled_keys()
    gemini_key_rotation_state["last_success_label"] = ""


def _normalize_disabled_gemini_keys(value):
    now_ts = time.time()
    normalized = {}
    for api_key, meta in (value or {}).items():
        key_text = str(api_key or "").strip()
        if not key_text:
            continue
        if not isinstance(meta, dict):
            meta = {"reason": str(meta or "").strip()}
        retry_after = meta.get("retry_after")
        try:
            retry_after = float(retry_after) if retry_after is not None else None
        except (TypeError, ValueError):
            retry_after = None
        if retry_after and retry_after <= now_ts:
            continue
        normalized[key_text] = {
            "reason": str(meta.get("reason") or "").strip(),
            "disabled_at": float(meta.get("disabled_at") or now_ts),
            "retry_after": retry_after,
            "key_label": str(meta.get("key_label") or "").strip(),
        }
    return normalized


def _load_persisted_gemini_disabled_keys():
    settings = load_app_settings()
    disabled = _normalize_disabled_gemini_keys(settings.get("gemini_disabled_keys") or {})
    if disabled != (settings.get("gemini_disabled_keys") or {}):
        settings["gemini_disabled_keys"] = disabled
        save_app_settings(settings)
    return disabled


def _persist_gemini_disabled_keys():
    settings = load_app_settings()
    settings["gemini_disabled_keys"] = _normalize_disabled_gemini_keys(gemini_key_rotation_state.get("disabled_keys") or {})
    save_app_settings(settings)


def _sync_gemini_disabled_keys():
    current = gemini_key_rotation_state.get("disabled_keys") or {}
    if not current:
        current = _load_persisted_gemini_disabled_keys()
    normalized = _normalize_disabled_gemini_keys(current)
    if normalized != gemini_key_rotation_state.get("disabled_keys"):
        gemini_key_rotation_state["disabled_keys"] = normalized
        _persist_gemini_disabled_keys()
    return normalized


def _get_next_gemini_quota_reset_ts():
    now_local = datetime.now(GEMINI_RESET_TZ)
    next_reset_local = (now_local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return next_reset_local.astimezone(timezone.utc).timestamp()


def _format_timestamp_iso(ts):
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(float(ts), timezone.utc).astimezone().isoformat(timespec="minutes")
    except Exception:
        return ""


def _mask_api_key(value):
    text = str(value or "").strip()
    if len(text) <= 8:
        return text
    return f"{text[:4]}...{text[-4:]}"


def _parse_gemini_key_lines(raw_value):
    keys = []
    seen = set()
    for idx, line in enumerate(str(raw_value or "").splitlines(), start=1):
        item = line.strip()
        if not item:
            continue
        if "|" in item:
            label_part, key_part = item.split("|", 1)
            label = label_part.strip() or f"Key {idx}"
            api_key = key_part.strip()
        else:
            label = f"Key {idx}"
            api_key = item

        if not api_key:
            continue
        if api_key in seen:
            continue
        seen.add(api_key)
        keys.append({
            "label": label,
            "api_key": api_key,
            "masked": _mask_api_key(api_key),
        })
    return keys


def get_gemini_api_keys():
    settings = load_app_settings()
    stored_list = settings.get("gemini_api_keys")
    if isinstance(stored_list, list):
        parsed = _parse_gemini_key_lines("\n".join(str(item or "") for item in stored_list))
        if parsed:
            return parsed, "app"

    stored_text = str(settings.get("gemini_api_keys_text") or "").strip()
    if stored_text:
        parsed = _parse_gemini_key_lines(stored_text)
        if parsed:
            return parsed, "app"

    legacy_key = str(settings.get("gemini_api_key") or settings.get("openrouter_api_key") or "").strip()
    if legacy_key:
        return [{
            "label": "Key 1",
            "api_key": legacy_key,
            "masked": _mask_api_key(legacy_key),
        }], "app"

    env_value = str(os.environ.get("GEMINI_API_KEY") or os.environ.get("OPENROUTER_API_KEY") or "").strip()
    if env_value:
        parsed = _parse_gemini_key_lines(env_value)
        if parsed:
            return parsed, "env"

    return [], ""


def _get_enabled_gemini_api_keys():
    keys, source = get_gemini_api_keys()
    disabled = _sync_gemini_disabled_keys()
    enabled = [item for item in keys if item["api_key"] not in disabled]
    return enabled, source


def _get_ordered_gemini_api_keys():
    enabled, source = _get_enabled_gemini_api_keys()
    if not enabled:
        return [], source

    start_index = gemini_key_rotation_state["next_index"] % len(enabled)
    ordered = enabled[start_index:] + enabled[:start_index]
    return ordered, source


def _advance_gemini_key_cursor(used_api_key):
    enabled, _ = _get_enabled_gemini_api_keys()
    if not enabled:
        gemini_key_rotation_state["next_index"] = 0
        return

    for idx, item in enumerate(enabled):
        if item["api_key"] == used_api_key:
            gemini_key_rotation_state["next_index"] = (idx + 1) % len(enabled)
            return


def _disable_gemini_api_key(api_key, reason, retry_after=None, key_label=""):
    gemini_key_rotation_state["disabled_keys"][api_key] = {
        "reason": str(reason or "").strip(),
        "disabled_at": time.time(),
        "retry_after": retry_after,
        "key_label": str(key_label or "").strip(),
    }
    _persist_gemini_disabled_keys()
    payload = json.dumps(get_gemini_settings_payload())
    push_event("gemini_settings", payload)
    push_event("openrouter_settings", payload)


def _is_gemini_quota_error(status_code, message):
    text = str(message or "").lower()
    if status_code == 429:
        return True
    quota_markers = [
        "resource_exhausted",
        "quota",
        "rate limit",
        "too many requests",
        "daily limit",
    ]
    return any(marker in text for marker in quota_markers)


def get_gemini_model():
    settings = load_app_settings()
    configured = str(
        settings.get("gemini_model")
        or settings.get("openrouter_model")
        or os.environ.get("GEMINI_MODEL")
        or DEFAULT_GEMINI_MODEL
    )
    model = configured.strip()
    return model or DEFAULT_GEMINI_MODEL


def get_gemini_api_key():
    keys, _ = get_gemini_api_keys()
    if keys:
        return keys[0]["api_key"]
    return ""


def get_gemini_settings_payload():
    keys, key_source = get_gemini_api_keys()
    disabled = _sync_gemini_disabled_keys()
    available = [item for item in keys if item["api_key"] not in disabled]
    last_success = gemini_key_rotation_state.get("last_success_label", "")
    disabled_entries = []
    for item in keys:
        meta = disabled.get(item["api_key"])
        if not meta:
            continue
        disabled_entries.append({
            "label": meta.get("key_label") or item["label"],
            "reason": meta.get("reason", ""),
            "retry_at": _format_timestamp_iso(meta.get("retry_after")),
        })
    return {
        "model": get_gemini_model(),
        "has_api_key": bool(keys),
        "key_source": key_source,
        "storage_mode": "secure-store" if key_source == "app" else ("environment" if key_source == "env" else "none"),
        "key_count": len(keys),
        "available_key_count": len(available),
        "pool_enabled": len(keys) > 1,
        "last_success_label": last_success,
        "disabled_key_count": len(disabled),
        "disabled_keys": disabled_entries,
    }


def set_gemini_settings(api_key=None, model=None, api_keys_text=None):
    settings = load_app_settings()

    if api_keys_text is not None:
        raw_lines = str(api_keys_text or "").strip()
        parsed = _parse_gemini_key_lines(raw_lines)
        settings["gemini_api_keys_text"] = "\n".join(
            f"{item['label']}|{item['api_key']}" for item in parsed
        )
        settings["gemini_api_keys"] = [f"{item['label']}|{item['api_key']}" for item in parsed]
        settings["gemini_api_key"] = parsed[0]["api_key"] if parsed else ""
    elif api_key is not None:
        normalized_key = str(api_key or "").strip()
        settings["gemini_api_key"] = normalized_key
        settings["gemini_api_keys_text"] = normalized_key
        settings["gemini_api_keys"] = [normalized_key] if normalized_key else []

    if model is not None:
        normalized_model = str(model or "").strip() or DEFAULT_GEMINI_MODEL
        settings["gemini_model"] = normalized_model

    settings["gemini_disabled_keys"] = {}
    save_app_settings(settings)
    reset_gemini_key_rotation_state()
    return get_gemini_settings_payload()


# Compatibility aliases for existing call sites during migration.
get_openrouter_model = get_gemini_model
get_openrouter_api_key = get_gemini_api_key
get_openrouter_settings_payload = get_gemini_settings_payload
set_openrouter_settings = set_gemini_settings


def _guess_image_mime_type(filename, reported_mime=""):
    mime_type = str(reported_mime or "").strip().lower()
    if mime_type.startswith("image/"):
        return mime_type
    guessed, _ = mimetypes.guess_type(filename or "")
    if guessed and guessed.startswith("image/"):
        return guessed
    return "image/jpeg"


def _load_start_payload():
    image_payload = None

    if request.files or request.form:
        body = request.form
        keyword = (body.get("keyword", "") or "").strip()
        quality = str(body.get("quality", "h264")).lower()
        headless_mode = parse_bool(body.get("headless_mode"), default=True)
        allow_watermarked_fallback = parse_bool(
            body.get("allow_watermarked_fallback"),
            default=get_allow_watermarked_fallback(),
        )
        strict_clean_mode = parse_bool(
            body.get("strict_clean_mode"),
            default=get_strict_clean_mode(),
        )
        count_raw = body.get("count", 5)
        image_file = request.files.get("image")
        if image_file and image_file.filename:
            image_bytes = image_file.read()
            if not image_bytes:
                raise ValueError("Uploaded image is empty.")
            if len(image_bytes) > MAX_IMAGE_UPLOAD_BYTES:
                raise ValueError("Image is too large. Maximum size is 8 MB.")
            image_payload = {
                "filename": image_file.filename,
                "content_type": _guess_image_mime_type(image_file.filename, image_file.mimetype),
                "bytes": image_bytes,
            }
    else:
        body = request.get_json(silent=True) or {}
        keyword = (body.get("keyword", "") or "").strip()
        quality = str(body.get("quality", "h264")).lower()
        headless_mode = bool(body.get("headless_mode", True))
        allow_watermarked_fallback = parse_bool(
            body.get("allow_watermarked_fallback"),
            default=get_allow_watermarked_fallback(),
        )
        strict_clean_mode = parse_bool(
            body.get("strict_clean_mode"),
            default=get_strict_clean_mode(),
        )
        count_raw = body.get("count", 5)

    try:
        count = max(1, int(count_raw))
    except (TypeError, ValueError) as exc:
        raise ValueError("Count must be a positive integer") from exc

    return {
        "keyword": keyword,
        "quality": quality,
        "headless_mode": headless_mode,
        "allow_watermarked_fallback": allow_watermarked_fallback,
        "strict_clean_mode": strict_clean_mode,
        "count": count,
        "image_payload": image_payload,
    }


def _extract_json_object(text):
    payload = str(text or "").strip()
    if not payload:
        raise ValueError("Vision provider returned an empty response.")

    fenced_match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", payload, flags=re.DOTALL | re.IGNORECASE)
    if fenced_match:
        payload = fenced_match.group(1).strip()

    start = payload.find("{")
    end = payload.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("Vision provider response did not contain JSON.")
    return json.loads(payload[start:end + 1])


def _extract_text_from_content_block(content):
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""

    text_parts = []
    for item in content:
        if not isinstance(item, dict):
            continue
        item_type = str(item.get("type", "")).strip().lower()
        if item_type in {"text", "output_text"}:
            text_value = str(item.get("text") or item.get("content") or "").strip()
            if text_value:
                text_parts.append(text_value)
    return "\n".join(part for part in text_parts if part)


def _summarize_openrouter_payload(payload):
    try:
        raw = json.dumps(payload, ensure_ascii=False)
    except Exception:
        raw = str(payload)
    return raw[:500]


def _extract_openrouter_completion_text(payload):
    if not isinstance(payload, dict):
        return ""

    choices = payload.get("choices") or []
    if choices:
        first_choice = choices[0] if isinstance(choices[0], dict) else {}
        message = first_choice.get("message") or {}
        content = _extract_text_from_content_block(message.get("content", ""))
        if content:
            return content

        refusal = str(message.get("refusal") or "").strip()
        if refusal:
            return refusal

        delta = first_choice.get("delta") or {}
        delta_content = _extract_text_from_content_block(delta.get("content", ""))
        if delta_content:
            return delta_content

        choice_text = str(first_choice.get("text") or "").strip()
        if choice_text:
            return choice_text

    message = payload.get("message") or {}
    if isinstance(message, dict):
        direct_content = _extract_text_from_content_block(message.get("content", ""))
        if direct_content:
            return direct_content

    output = payload.get("output")
    output_text = _extract_text_from_content_block(output)
    if output_text:
        return output_text

    return ""


def _normalize_string_list(value, limit=6):
    if not isinstance(value, list):
        return []
    normalized = []
    for item in value:
        text = str(item or "").strip()
        if text and text not in normalized:
            normalized.append(text)
        if len(normalized) >= limit:
            break
    return normalized


def _prepare_image_for_gemini(image_payload):
    image_bytes = image_payload.get("bytes") or b""
    if not image_bytes:
        raise ValueError("Image payload is empty.")

    mime_type = _guess_image_mime_type(
        image_payload.get("filename", ""),
        image_payload.get("content_type", ""),
    )

    if mime_type in GEMINI_SUPPORTED_IMAGE_TYPES and len(image_bytes) <= MAX_IMAGE_UPLOAD_BYTES:
        return image_bytes, mime_type

    try:
        from PIL import Image, ImageSequence
    except Exception as exc:
        raise ValueError(
            "Format gambar tidak didukung langsung, dan Pillow tidak tersedia untuk konversi Gemini."
        ) from exc

    try:
        with Image.open(BytesIO(image_bytes)) as image:
            frame = next(ImageSequence.Iterator(image), image)
            has_alpha = "A" in frame.getbands()
            converted = frame.convert("RGBA" if has_alpha else "RGB")

            # Reduce payload size before base64-encoding to avoid provider-side request rejection.
            max_dimension = 1536
            if max(converted.size) > max_dimension:
                converted.thumbnail((max_dimension, max_dimension))

            buffer = BytesIO()
            if has_alpha:
                converted.save(buffer, format="PNG", optimize=True)
                normalized_mime = "image/png"
            else:
                converted.save(buffer, format="JPEG", quality=90, optimize=True)
                normalized_mime = "image/jpeg"
            normalized_bytes = buffer.getvalue()
    except Exception as exc:
        raise ValueError("Gagal memproses gambar untuk Gemini. Coba pakai PNG atau JPG.") from exc

    if len(normalized_bytes) > MAX_IMAGE_UPLOAD_BYTES:
        raise ValueError("Image is too large after conversion. Please use a smaller image.")

    return normalized_bytes, normalized_mime


def _extract_gemini_error(response):
    try:
        payload = response.json()
    except Exception:
        payload = None

    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            message = str(error.get("message") or error.get("metadata") or "").strip()
            if message:
                return message
        if error:
            return str(error)
        detail = payload.get("message") or payload.get("detail")
        if detail:
            return str(detail)

    text = response.text.strip()
    return text[:400] if text else f"HTTP {response.status_code}"


def _build_gemini_response_schema():
    return {
        "type": "object",
        "properties": {
            "primary_query": {"type": "string"},
            "alternate_queries": {"type": "array", "items": {"type": "string"}},
            "detected_text": {"type": "array", "items": {"type": "string"}},
            "visual_tags": {"type": "array", "items": {"type": "string"}},
            "confidence": {"type": "number"},
            "rationale": {"type": "string"},
        },
        "required": ["primary_query"],
    }


def _extract_gemini_completion_text(payload):
    if not isinstance(payload, dict):
        return ""

    candidates = payload.get("candidates") or []
    if not candidates:
        return ""

    first = candidates[0] if isinstance(candidates[0], dict) else {}
    content = first.get("content") or {}
    parts = content.get("parts") or []
    texts = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        text = str(part.get("text") or "").strip()
        if text:
            texts.append(text)

    if texts:
        return "\n".join(texts)

    return ""


def _call_gemini_multimodal_json(prompt, image_parts, schema, preferred_model=None, max_output_tokens=450):
    ordered_keys, _ = _get_ordered_gemini_api_keys()
    if not ordered_keys:
        raise ValueError("Gemini API key belum diisi atau semua key sedang cooldown. Simpan key di Settings dulu.")

    models_to_try = [preferred_model or get_gemini_model()]
    for fallback_model in GEMINI_VISION_FALLBACK_MODELS:
        if fallback_model not in models_to_try:
            models_to_try.append(fallback_model)

    payload = None
    last_error = ""
    selected_model = models_to_try[0]
    selected_key_label = ""
    part_blocks = [{"text": prompt}] + list(image_parts)

    for key_entry in ordered_keys:
        api_key = key_entry["api_key"]
        key_label = key_entry["label"]
        selected_key_label = key_label

        for model_name in models_to_try:
            selected_model = model_name
            request_variants = [
                {
                    "contents": [{"parts": part_blocks}],
                    "generationConfig": {
                        "temperature": 0.2,
                        "maxOutputTokens": max_output_tokens,
                        "responseMimeType": "application/json",
                        "responseJsonSchema": schema,
                    },
                },
                {
                    "contents": [{"parts": [{"text": f"{prompt} Return valid JSON only. No markdown."}] + list(image_parts)}],
                    "generationConfig": {
                        "temperature": 0.2,
                        "maxOutputTokens": max_output_tokens,
                        "responseMimeType": "application/json",
                    },
                },
            ]

            quota_exhausted = False
            for variant in request_variants:
                response = requests.post(
                    GEMINI_API_URL_TEMPLATE.format(model=model_name),
                    headers={
                        "x-goog-api-key": api_key,
                        "Content-Type": "application/json",
                    },
                    json=variant,
                    timeout=90,
                )
                if not response.ok:
                    last_error = _extract_gemini_error(response)
                    logging.warning("Gemini request failed for key %s model %s: %s", key_label, model_name, last_error)
                    if _is_gemini_quota_error(response.status_code, last_error):
                        _disable_gemini_api_key(
                            api_key,
                            last_error,
                            retry_after=_get_next_gemini_quota_reset_ts(),
                            key_label=key_label,
                        )
                        quota_exhausted = True
                        break
                    if response.status_code in {401, 403}:
                        _disable_gemini_api_key(api_key, last_error or "Unauthorized key", key_label=key_label)
                        quota_exhausted = True
                        break
                    if response.status_code not in GEMINI_RETRYABLE_STATUS_CODES:
                        raise ValueError(f"Gemini error ({response.status_code}) on {model_name}: {last_error}")
                    continue

                candidate_payload = response.json()
                candidate_text = _extract_gemini_completion_text(candidate_payload)
                if not candidate_text.strip():
                    last_error = (
                        f"{model_name} returned an empty completion on {key_label}. Payload: "
                        f"{_summarize_openrouter_payload(candidate_payload)}"
                    )
                    logging.warning(last_error)
                    continue

                try:
                    parsed = _extract_json_object(candidate_text)
                except Exception as exc:
                    last_error = (
                        f"{model_name} returned non-JSON output on {key_label}: {str(exc)}. "
                        f"Payload: {_summarize_openrouter_payload(candidate_payload)}"
                    )
                    logging.warning(last_error)
                    continue

                payload = parsed
                selected_key_label = key_label
                gemini_key_rotation_state["last_success_label"] = key_label
                _advance_gemini_key_cursor(api_key)
                break

            if payload is not None:
                break
            if quota_exhausted:
                break

        if payload is not None:
            break

    if payload is None:
        raise ValueError(f"Gemini rejected the image request: {last_error}")

    return payload, selected_model, selected_key_label


def _fetch_url_image_payload(url):
    response = requests.get(url, timeout=20)
    response.raise_for_status()
    content_type = str(response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    return {
        "filename": os.path.basename(url.split("?", 1)[0]) or "cover.jpg",
        "content_type": content_type or "image/jpeg",
        "bytes": response.content,
    }


def _build_inline_image_part(image_payload):
    image_bytes, mime_type = _prepare_image_for_gemini(image_payload)
    return {"inline_data": {"mime_type": mime_type, "data": base64.b64encode(image_bytes).decode("ascii")}}


def _build_visual_rerank_schema():
    return {
        "type": "object",
        "properties": {
            "ranked_candidates": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "similarity": {"type": "number"},
                        "reason": {"type": "string"},
                    },
                    "required": ["id", "similarity"],
                },
            },
        },
        "required": ["ranked_candidates"],
    }


def rerank_candidates_with_gemini(reference_image_payload, candidates, keyword_hint="", max_candidates=6):
    if not reference_image_payload or not candidates:
        return list(candidates), None

    usable = [item for item in list(candidates)[:max_candidates] if getattr(item, "cover_url", "")]
    if len(usable) < 2:
        return list(candidates), None

    image_parts = [_build_inline_image_part(reference_image_payload)]
    prompt_lines = [
        "You are reranking TikTok candidate covers against a reference image.",
        "Compare product/category, shape, color, composition, and visible text.",
        "Return strict JSON with ranked_candidates ordered best to worst.",
    ]
    if keyword_hint:
        prompt_lines.append(f"Original query hint: {keyword_hint!r}.")

    id_to_candidate = {}
    for idx, candidate in enumerate(usable, start=1):
        candidate_id = f"C{idx}"
        id_to_candidate[candidate_id] = candidate
        cover_payload = _fetch_url_image_payload(candidate.cover_url)
        image_parts.append(_build_inline_image_part(cover_payload))
        prompt_lines.append(
            f"{candidate_id}: author={getattr(candidate, 'author_name', '') or '-'} "
            f"score={getattr(candidate, 'score', 0)} url={candidate.url}"
        )

    parsed, model_name, key_label = _call_gemini_multimodal_json(
        "\n".join(prompt_lines),
        image_parts,
        _build_visual_rerank_schema(),
        max_output_tokens=320,
    )
    ranked_items = parsed.get("ranked_candidates") or []
    seen_ids = set()
    reranked = []
    for item in ranked_items:
        candidate_id = str((item or {}).get("id") or "").strip()
        if candidate_id in seen_ids or candidate_id not in id_to_candidate:
            continue
        candidate = id_to_candidate[candidate_id]
        try:
            similarity = float(item.get("similarity", 0))
        except (TypeError, ValueError):
            similarity = 0.0
        similarity = max(0.0, min(1.0, similarity))
        candidate.visual_similarity = similarity
        candidate.visual_reason = str(item.get("reason") or "").strip()
        reranked.append(candidate)
        seen_ids.add(candidate_id)

    for idx, candidate in enumerate(usable, start=1):
        candidate_id = f"C{idx}"
        if candidate_id not in seen_ids:
            reranked.append(candidate)

    remaining = [item for item in candidates if item not in usable]
    reranked.extend(remaining)
    rerank_meta = {
        "model": model_name,
        "key_label": key_label,
        "candidate_count": len(usable),
    }
    return reranked, rerank_meta


def analyze_image_with_gemini(image_payload, keyword_hint=""):
    image_part = _build_inline_image_part(image_payload)
    hint_text = str(keyword_hint or "").strip()

    prompt = (
        "You are helping generate the best TikTok search query from a reference image. "
        "Return strict JSON only with keys: primary_query, alternate_queries, detected_text, "
        "visual_tags, confidence, rationale. "
        "primary_query must be a short phrase someone would type into TikTok search. "
        "alternate_queries must contain up to 5 short alternatives. "
        "detected_text and visual_tags must each contain up to 6 short items. "
        "confidence must be a number from 0 to 1. "
        "Prefer Indonesian search phrasing when the image context suggests Indonesia."
    )
    if hint_text:
        prompt += f" User search hint: {hint_text!r}. Use it only if it improves the final query."

    parsed, model, selected_key_label = _call_gemini_multimodal_json(
        prompt,
        [image_part],
        _build_gemini_response_schema(),
        max_output_tokens=350,
    )
    primary_query = str(parsed.get("primary_query", "") or "").strip()
    if not primary_query:
        raise ValueError("Gemini did not return a usable primary_query.")

    try:
        confidence = float(parsed.get("confidence", 0))
    except (TypeError, ValueError):
        confidence = 0.0

    return {
        "primary_query": primary_query,
        "alternate_queries": _normalize_string_list(parsed.get("alternate_queries"), limit=5),
        "detected_text": _normalize_string_list(parsed.get("detected_text"), limit=6),
        "visual_tags": _normalize_string_list(parsed.get("visual_tags"), limit=6),
        "confidence": max(0.0, min(1.0, confidence)),
        "rationale": str(parsed.get("rationale", "") or "").strip(),
        "model": model,
        "key_label": selected_key_label,
    }


# Compatibility alias while call sites are migrated.
analyze_image_with_openrouter = analyze_image_with_gemini


def get_thumbs_dir():
    thumbs_dir = os.path.join(get_downloads_dir(), ".thumbs")
    os.makedirs(thumbs_dir, exist_ok=True)
    return thumbs_dir


def get_history_path():
    return os.path.abspath("history.json")


def get_quarantine_path():
    return os.path.abspath("quarantine.json")


def get_quarantine_dir():
    quarantine_dir = os.path.join(get_downloads_dir(), "_quarantine")
    os.makedirs(quarantine_dir, exist_ok=True)
    return quarantine_dir


def get_requirements_path():
    return os.path.join(get_base_dir(), "requirements.txt")


def is_frozen_app():
    return bool(getattr(sys, "frozen", False))


def get_dependency_status():
    installed = []
    missing = []
    for package_name, module_name in DEPENDENCY_MODULES.items():
        item = {"package": package_name, "module": module_name}
        if importlib.util.find_spec(module_name):
            installed.append(item)
        else:
            missing.append(item)

    if is_frozen_app():
        summary = "Bundled app mode detected. Python dependencies are already packaged."
    elif missing:
        summary = f"{len(missing)} dependency belum terpasang."
    else:
        summary = "Semua dependency Python sudah terpasang."

    return {
        "install_supported": not is_frozen_app(),
        "is_installing": is_installing_dependencies,
        "installed_count": len(installed),
        "missing_count": len(missing),
        "installed": installed,
        "missing": missing,
        "runtime_mode": "bundled" if is_frozen_app() else "python-source",
        "summary": summary,
    }


def refresh_storage_payload():
    dl_dir = get_downloads_dir()
    total, used, _ = shutil.disk_usage(dl_dir)
    total_bytes = 0
    for root, dirs, files in os.walk(dl_dir):
        dirs[:] = [d for d in dirs if d != ".thumbs"]
        for name in files:
            fp = os.path.join(root, name)
            try:
                total_bytes += os.path.getsize(fp)
            except OSError:
                pass
    return {
        "storage": f"STORAGE: {round(used / (2**30), 1)} GB USED / {round(total / (2**30), 1)} GB TOTAL",
        "dl_size_mb": round(total_bytes / (1024 * 1024), 1),
    }


def push_storage_event():
    try:
        push_event("storage", refresh_storage_payload()["storage"])
    except Exception:
        pass


def build_thumbnail_url(filename):
    if not filename:
        return ""
    return f"/api/thumbs/{quote(filename)}"


def strip_legacy_numeric_suffix(filename):
    raw_name = os.path.basename(str(filename or "").strip())
    if not raw_name:
        return ""

    stem, ext = os.path.splitext(raw_name)
    cleaned_stem = LEGACY_FILENAME_ID_RE.sub("", stem).strip()
    if not cleaned_stem:
        return raw_name
    return f"{cleaned_stem}{ext}"


def make_display_title(value):
    cleaned_name = strip_legacy_numeric_suffix(value)
    if not cleaned_name:
        return ""
    stem, _ = os.path.splitext(cleaned_name)
    return stem or cleaned_name


def migrate_legacy_filename(filename, base_dir):
    original_name = os.path.basename(str(filename or "").strip())
    if not original_name:
        return ""

    renamed_name = strip_legacy_numeric_suffix(original_name)
    if renamed_name == original_name:
        return original_name

    base_dir = os.path.abspath(base_dir or get_downloads_dir())
    old_path = os.path.abspath(os.path.join(base_dir, original_name))
    if not os.path.exists(old_path):
        return original_name

    target_name = renamed_name
    target_path = os.path.abspath(os.path.join(base_dir, target_name))
    if os.path.normcase(target_path) != os.path.normcase(old_path):
        stem, ext = os.path.splitext(renamed_name)
        counter = 2
        while os.path.exists(target_path):
            target_name = f"{stem} ({counter}){ext}"
            target_path = os.path.abspath(os.path.join(base_dir, target_name))
            counter += 1

    try:
        os.replace(old_path, target_path)
        return target_name
    except Exception as exc:
        logging.debug(f"Legacy filename migration skipped for {original_name}: {exc}")
        return original_name


def normalize_history_item(item):
    if not isinstance(item, dict):
        return None

    filename = item.get("filename") or item.get("title") or ""
    if not filename:
        return None

    item_id = item.get("id") or uuid.uuid4().hex
    created_at = item.get("created_at") or item.get("timestamp") or time.time()
    download_dir = os.path.abspath(item.get("download_dir") or get_downloads_dir())
    filename = migrate_legacy_filename(filename, download_dir)
    raw_title = item.get("title") or filename
    if item.get("title") == item.get("filename") or item.get("title") == filename or not item.get("title"):
        raw_title = make_display_title(filename)
    thumb_filename = item.get("thumbnail_file") or f"{item_id}.jpg"
    thumb_path = os.path.join(get_thumbs_dir(), thumb_filename)
    thumbnail = item.get("thumbnail") or (build_thumbnail_url(thumb_filename) if os.path.exists(thumb_path) else "")

    return {
        "id": item_id,
        "title": raw_title,
        "display_title": item.get("display_title") or make_display_title(raw_title or filename),
        "filename": filename,
        "download_dir": download_dir,
        "size": str(item.get("size", "0")),
        "cover": item.get("cover", ""),
        "thumbnail": thumbnail,
        "thumbnail_file": thumb_filename,
        "source_url": item.get("source_url", ""),
        "quality": item.get("quality", "h264"),
        "watermark_status": item.get("watermark_status", "unknown"),
        "watermark_detail": item.get("watermark_detail", ""),
        "watermark_confidence": float(item.get("watermark_confidence", 0.0) or 0.0),
        "stream_type": item.get("stream_type", "clean"),
        "archive_pass": item.get("archive_pass", "clean"),
        "selection_score": item.get("selection_score", None),
        "status": item.get("status", "archived"),
        "status_detail": item.get("status_detail", ""),
        "video_phashes": [str(value).strip().lower() for value in (item.get("video_phashes") or []) if str(value).strip()],
        "created_at": created_at,
        "timestamp": created_at,
    }


def load_history():
    hist_path = get_history_path()
    if not os.path.exists(hist_path):
        return []

    try:
        with open(hist_path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return []

    if not isinstance(raw, list):
        return []

    normalized = []
    stale_items = []
    changed = False
    for item in raw:
        normalized_item = normalize_history_item(item)
        if normalized_item is None:
            changed = True
            continue
        if normalized_item != item:
            changed = True
        filepath = resolve_download_path(
            normalized_item.get("filename", ""),
            base_dir=normalized_item.get("download_dir"),
        )
        if not filepath or not os.path.exists(filepath):
            stale_items.append(normalized_item)
            changed = True
            continue
        normalized.append(normalized_item)

    if stale_items:
        delete_thumbnail_files(stale_items)
    if changed:
        save_history(normalized)
    return normalized


def save_history(history):
    _write_json_atomic(get_history_path(), history, indent=4)


def history_has_filename(filename):
    return any(item["filename"] == filename for item in load_history())


def remove_history_entry(item_id=None, filename=None):
    history = load_history()
    removed_items = []
    filtered = []
    for item in history:
        matches = False
        if item_id and item.get("id") == item_id:
            matches = True
        if filename and item.get("filename") == filename:
            matches = True

        if matches:
            removed_items.append(item)
        else:
            filtered.append(item)

    changed = len(filtered) != len(history)
    if changed:
        save_history(filtered)
    return changed, removed_items, filtered


def find_history_entry(item_id=None, filename=None):
    for item in load_history():
        if item_id and item.get("id") == item_id:
            return item
        if filename and item.get("filename") == filename:
            return item
    return None


def resolve_download_path(filename, base_dir=None):
    if not isinstance(filename, str):
        return None

    safe_name = filename.strip()
    if not safe_name:
        return None

    dl_dir = os.path.abspath(base_dir or get_downloads_dir())
    os.makedirs(dl_dir, exist_ok=True)
    filepath = os.path.abspath(os.path.join(dl_dir, safe_name))
    try:
        if os.path.commonpath([dl_dir, filepath]) != dl_dir:
            return None
    except ValueError:
        return None
    return filepath


def cache_thumbnail(cover_url, item_id):
    if not cover_url:
        return "", ""

    try:
        from PIL import Image

        response = requests.get(cover_url, timeout=15)
        response.raise_for_status()
        image = Image.open(BytesIO(response.content)).convert("RGB")
        thumb_filename = f"{item_id}.jpg"
        thumb_path = os.path.join(get_thumbs_dir(), thumb_filename)
        image.save(thumb_path, format="JPEG", quality=85)
        return build_thumbnail_url(thumb_filename), thumb_filename
    except Exception as e:
        logging.debug(f"Thumbnail cache failed: {e}")
        return "", ""


def delete_thumbnail_files(items):
    for item in items:
        thumb_filename = item.get("thumbnail_file")
        if not thumb_filename:
            continue
        thumb_path = os.path.join(get_thumbs_dir(), thumb_filename)
        if os.path.exists(thumb_path):
            try:
                os.remove(thumb_path)
            except Exception:
                pass


def build_history_entry(
    filename,
    size,
    cover,
    thumbnail,
    thumbnail_file,
    source_url,
    quality,
    watermark_status="unknown",
    watermark_detail="",
    watermark_confidence=0.0,
    archive_pass="clean",
    selection_score=None,
    status_detail="",
    video_phashes=None,
):
    created_at = time.time()
    return {
        "id": uuid.uuid4().hex,
        "title": make_display_title(filename),
        "display_title": make_display_title(filename),
        "filename": filename,
        "download_dir": get_downloads_dir(),
        "size": str(size),
        "cover": cover,
        "thumbnail": thumbnail,
        "thumbnail_file": thumbnail_file,
        "source_url": source_url,
        "quality": quality,
        "watermark_status": watermark_status,
        "watermark_detail": watermark_detail,
        "watermark_confidence": float(watermark_confidence or 0.0),
        "stream_type": "clean",
        "archive_pass": archive_pass,
        "selection_score": selection_score,
        "status": "archived",
        "status_detail": status_detail,
        "video_phashes": [str(value).strip().lower() for value in (video_phashes or []) if str(value).strip()],
        "created_at": created_at,
        "timestamp": created_at,
    }


def save_history_entry(entry):
    history = load_history()
    history.insert(0, entry)
    save_history(history)
    push_event("history_updated", json.dumps(history[:100]))


def normalize_quarantine_item(item):
    if not isinstance(item, dict):
        return None

    filename = item.get("filename") or item.get("title") or ""
    if not filename:
        return None

    item_id = item.get("id") or uuid.uuid4().hex
    created_at = item.get("created_at") or item.get("timestamp") or time.time()
    download_dir = os.path.abspath(item.get("download_dir") or get_quarantine_dir())
    filename = migrate_legacy_filename(filename, download_dir)
    raw_title = item.get("title") or filename
    if item.get("title") == item.get("filename") or item.get("title") == filename or not item.get("title"):
        raw_title = make_display_title(filename)
    original_filename = item.get("original_filename", filename)
    if original_filename == item.get("filename") or not item.get("original_filename"):
        original_filename = filename
    return {
        "id": item_id,
        "title": raw_title,
        "display_title": item.get("display_title") or make_display_title(raw_title or filename),
        "filename": filename,
        "download_dir": download_dir,
        "size": str(item.get("size", "0")),
        "cover": item.get("cover", ""),
        "quality": item.get("quality", "unknown"),
        "watermark_status": item.get("watermark_status", "unknown"),
        "watermark_detail": item.get("watermark_detail", ""),
        "watermark_confidence": float(item.get("watermark_confidence", 0.0) or 0.0),
        "stream_type": item.get("stream_type", "clean"),
        "archive_pass": item.get("archive_pass", "clean"),
        "selection_score": item.get("selection_score", None),
        "status": item.get("status", "quarantined"),
        "status_detail": item.get("status_detail", ""),
        "duplicate_detail": item.get("duplicate_detail", ""),
        "source_url": item.get("source_url", ""),
        "quarantine_stage": item.get("quarantine_stage", ""),
        "original_filename": original_filename,
        "created_at": created_at,
        "timestamp": created_at,
    }


def load_quarantine_manifest():
    manifest_path = get_quarantine_path()
    if not os.path.exists(manifest_path):
        return []

    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return []

    if not isinstance(raw, list):
        return []

    normalized = []
    changed = False
    for item in raw:
        normalized_item = normalize_quarantine_item(item)
        if normalized_item is None:
            changed = True
            continue
        normalized.append(normalized_item)
        if normalized_item != item:
            changed = True

    if changed:
        save_quarantine_manifest(normalized)
    return normalized


def save_quarantine_manifest(entries):
    _write_json_atomic(get_quarantine_path(), entries, indent=4)


def save_quarantine_entry(entry):
    entries = load_quarantine_manifest()
    entries.insert(0, entry)
    save_quarantine_manifest(entries)
    push_event("quarantine_updated", json.dumps(entries[:100]))


# ──────────────────────────────────────────────
# Routes
# ──────────────────────────────────────────────
@app.route("/")
def index():
    return send_from_directory(get_base_dir(), "frontend.html")


@app.route("/healthz")
def healthz():
    return jsonify({"ok": True, "app": "tikcrap"})


@app.route("/assets/<path:filename>")
def asset_file(filename):
    return send_from_directory(get_base_dir(), filename)


@app.route("/api/thumbs/<path:filename>")
def api_thumbs(filename):
    return send_from_directory(get_thumbs_dir(), filename)


@app.route("/api/init", methods=["GET"])
def api_init():
    storage = refresh_storage_payload()
    history = load_history()
    return jsonify({
        "storage": storage["storage"],
        "dl_size_mb": storage["dl_size_mb"],
        "download_dir": get_downloads_dir(),
        "history": history[:20],
        "total_archived": len(history),
        "notifications": notifications[:10],
        "is_processing": is_processing,
        "dependency_status": get_dependency_status(),
        "workflow_settings": get_workflow_settings_payload(),
        "gemini_settings": get_gemini_settings_payload(),
        "batch_stats": current_batch_stats or empty_batch_stats(),
    })


@app.route("/api/start", methods=["POST"])
def api_start():
    try:
        payload = _load_start_payload()
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    keyword = payload["keyword"]
    quality = payload["quality"]
    headless_mode = payload["headless_mode"]
    allow_watermarked_fallback = payload["allow_watermarked_fallback"]
    strict_clean_mode = payload["strict_clean_mode"]
    create_session_subfolder = get_create_session_subfolder()
    count = payload["count"]
    image_payload = payload["image_payload"]

    if not keyword and not image_payload:
        return jsonify({"error": "Keyword or reference image required"}), 400
    if quality not in {"h264", "hd"}:
        return jsonify({"error": "Quality must be 'h264' or 'hd'"}), 400
    if image_payload and not get_gemini_api_key():
        return jsonify({"error": "Gemini API key required for image-assisted search"}), 400
    if is_installing_dependencies:
        return jsonify({"error": "Wait until dependency installation finishes."}), 409
    if not begin_processing():
        return jsonify({"error": "A download session is already running"}), 409

    thread_args = (
        keyword,
        count,
        headless_mode,
        quality,
        allow_watermarked_fallback,
        create_session_subfolder,
        strict_clean_mode,
    )
    if image_payload:
        thread_args += (image_payload,)

    worker = threading.Thread(
        target=_process_thread,
        args=thread_args,
        daemon=True,
    )
    worker.start()
    return jsonify({"status": "started"})


@app.route("/api/cancel", methods=["POST"])
def api_cancel():
    if not is_processing:
        return jsonify({"error": "No active download session to cancel."}), 409
    request_cancel_batch()
    push_event("log", json.dumps({
        "msg": "CANCEL REQUESTED: Current batch will stop after the active step finishes.",
        "type": "error",
    }))
    add_notification("Cancel requested", "Stopping current download batch")
    return jsonify({"status": "cancelling"})


@app.route("/api/gemini-settings", methods=["GET", "POST"])
@app.route("/api/openrouter-settings", methods=["GET", "POST"])
def api_gemini_settings():
    if request.method == "GET":
        return jsonify(get_gemini_settings_payload())

    if is_processing:
        return jsonify({"error": "Cannot change Gemini settings while download session is running."}), 409

    body = request.get_json(silent=True) or {}
    api_keys_text = body.get("api_keys_text") if "api_keys_text" in body else None
    saved = set_gemini_settings(
        api_key=body.get("api_key"),
        model=body.get("model"),
        api_keys_text=api_keys_text,
    )
    push_event("gemini_settings", json.dumps(saved))
    push_event("openrouter_settings", json.dumps(saved))
    return jsonify({"status": "ok", "gemini_settings": saved, "openrouter_settings": saved})


@app.route("/api/open-folder", methods=["POST"])
def api_open_folder():
    body = request.get_json(silent=True) or {}
    item = find_history_entry(item_id=body.get("id"), filename=body.get("filename", ""))
    if item:
        target_dir = os.path.abspath(item.get("download_dir") or get_downloads_dir())
    else:
        filename = body.get("filename", "")
        relative_path = resolve_download_path(filename, base_dir=get_downloads_dir()) if filename else None
        if relative_path and os.path.exists(relative_path):
            target_dir = os.path.dirname(relative_path)
        else:
            target_dir = get_downloads_dir()
    os.startfile(target_dir)
    return jsonify({"status": "ok"})


@app.route("/api/open-file", methods=["POST"])
def api_open_file():
    body = request.get_json(silent=True) or {}
    item = find_history_entry(item_id=body.get("id"), filename=body.get("filename", ""))
    base_dir = item.get("download_dir") if item else None
    filepath = resolve_download_path(body.get("filename", ""), base_dir=base_dir)
    if not filepath:
        return jsonify({"error": "Invalid filename"}), 400
    if os.path.exists(filepath):
        os.startfile(filepath)
        return jsonify({"status": "ok"})
    return jsonify({"error": "File not found"}), 404


@app.route("/api/select-download-directory", methods=["POST"])
def api_select_download_directory():
    if is_processing or is_installing_dependencies:
        return jsonify({"error": "Cannot change download directory while another task is running."}), 409
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        selected = filedialog.askdirectory(initialdir=get_downloads_dir(), title="Select TikCrap Download Directory")
        root.destroy()
    except Exception as e:
        return jsonify({"error": f"Folder picker unavailable: {e}"}), 500

    if not selected:
        return jsonify({"error": "No folder selected"}), 400

    path = set_downloads_dir(selected)
    push_storage_event()
    push_event("download_directory", path)
    return jsonify({"status": "ok", "download_dir": path})


@app.route("/api/set-download-directory", methods=["POST"])
def api_set_download_directory():
    if is_processing or is_installing_dependencies:
        return jsonify({"error": "Cannot change download directory while another task is running."}), 409

    body = request.get_json(silent=True) or {}
    path = body.get("download_dir", "")
    try:
        saved = set_downloads_dir(path)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    push_storage_event()
    push_event("download_directory", saved)
    return jsonify({"status": "ok", "download_dir": saved})


@app.route("/api/reset-download-directory", methods=["POST"])
def api_reset_download_directory():
    if is_processing or is_installing_dependencies:
        return jsonify({"error": "Cannot change download directory while another task is running."}), 409

    path = reset_downloads_dir()
    push_storage_event()
    push_event("download_directory", path)
    return jsonify({"status": "ok", "download_dir": path})


@app.route("/api/workflow-settings", methods=["POST"])
def api_workflow_settings():
    if is_processing:
        return jsonify({"error": "Cannot change workflow settings while download session is running."}), 409

    body = request.get_json(silent=True) or {}
    allow_watermarked_fallback = parse_bool(
        body.get("allow_watermarked_fallback"),
        default=get_allow_watermarked_fallback(),
    )
    strict_clean_mode = parse_bool(
        body.get("strict_clean_mode"),
        default=get_strict_clean_mode(),
    )
    create_session_subfolder = parse_bool(
        body.get("create_session_subfolder"),
        default=get_create_session_subfolder(),
    )
    saved = set_allow_watermarked_fallback(allow_watermarked_fallback)
    strict_saved = set_strict_clean_mode(strict_clean_mode)
    create_saved = set_create_session_subfolder(create_session_subfolder)
    payload = json.dumps({
        "allow_watermarked_fallback": saved,
        "strict_clean_mode": strict_saved,
        "create_session_subfolder": create_saved,
    })
    push_event("workflow_settings", payload)
    return jsonify({"status": "ok", "workflow_settings": get_workflow_settings_payload()})


@app.route("/api/dependencies", methods=["GET"])
def api_dependencies():
    return jsonify(get_dependency_status())


@app.route("/api/install-dependencies", methods=["POST"])
def api_install_dependencies():
    if is_frozen_app():
        return jsonify({"error": "Bundled TikCrap build already includes Python dependencies."}), 400
    if is_processing:
        return jsonify({"error": "Stop the current download session before installing dependencies."}), 409
    if not os.path.exists(get_requirements_path()):
        return jsonify({"error": "requirements.txt not found."}), 404
    if not begin_dependency_install():
        return jsonify({"error": "Dependency installation is already running."}), 409

    worker = threading.Thread(target=_install_dependencies_thread, daemon=True)
    worker.start()
    push_event("dependency_status", json.dumps(get_dependency_status()))
    return jsonify({"status": "started"})


@app.route("/api/history", methods=["GET"])
def api_history():
    return jsonify(load_history()[:100])


@app.route("/api/clear-history", methods=["POST"])
def api_clear_history():
    hist_path = get_history_path()
    if os.path.exists(hist_path):
        os.remove(hist_path)

    thumbs_dir = get_thumbs_dir()
    for name in os.listdir(thumbs_dir):
        thumb_path = os.path.join(thumbs_dir, name)
        if os.path.isfile(thumb_path):
            try:
                os.remove(thumb_path)
            except Exception:
                pass

    push_event("clear_videos", "")
    push_event("history_updated", "[]")
    push_event("log", json.dumps({"msg": "SYSTEM: Cache and history cleared.", "type": "success"}))
    add_notification("Cache cleared", "All download history purged")
    return jsonify({"status": "ok"})


@app.route("/api/notifications", methods=["GET"])
def api_notifications():
    return jsonify(notifications[:20])


@app.route("/api/clear-notifications", methods=["POST"])
def api_clear_notifications():
    notifications.clear()
    return jsonify({"status": "ok"})


@app.route("/api/downloads", methods=["GET"])
def api_downloads():
    dl_dir = get_downloads_dir()
    history_index = {}
    for item in load_history():
        item_dir = os.path.abspath(item.get("download_dir") or get_downloads_dir())
        try:
            if os.path.commonpath([dl_dir, item_dir]) == dl_dir:
                abs_fp = os.path.abspath(os.path.join(item_dir, item.get("filename", "")))
                history_index[abs_fp] = item
        except ValueError:
            continue
    quarantine_index = {}
    for item in load_quarantine_manifest():
        item_dir = os.path.abspath(item.get("download_dir") or get_quarantine_dir())
        try:
            if os.path.commonpath([dl_dir, item_dir]) == dl_dir:
                abs_fp = os.path.abspath(os.path.join(item_dir, item.get("filename", "")))
                quarantine_index[abs_fp] = item
        except ValueError:
            continue
    files = []
    discovered = []
    for root, dirs, filenames in os.walk(dl_dir):
        dirs[:] = [d for d in dirs if d != ".thumbs"]
        for filename in filenames:
            fp = os.path.abspath(os.path.join(root, filename))
            if not os.path.isfile(fp):
                continue
            try:
                mtime_value = os.path.getmtime(fp)
            except OSError:
                continue
            discovered.append((mtime_value, fp, filename))

    discovered.sort(key=lambda item: item[0], reverse=True)
    for mtime_value, fp, filename in discovered:
        size_mb = round(os.path.getsize(fp) / (1024 * 1024), 1)
        mtime = time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime_value))
        history_item = history_index.get(fp) or quarantine_index.get(fp) or {}
        folder = os.path.relpath(os.path.dirname(fp), dl_dir)
        files.append({
            "id": history_item.get("id", ""),
            "name": filename,
            "folder": "." if folder == "." else folder,
            "size": size_mb,
            "date": mtime,
            "quality": history_item.get("quality", "unknown"),
            "watermark_status": history_item.get("watermark_status", "unknown"),
            "watermark_detail": history_item.get("watermark_detail", ""),
            "watermark_confidence": float(history_item.get("watermark_confidence", 0.0) or 0.0),
            "stream_type": history_item.get("stream_type", "clean"),
            "archive_pass": history_item.get("archive_pass", "clean"),
            "selection_score": history_item.get("selection_score"),
            "status": history_item.get("status", "available"),
            "status_detail": history_item.get("status_detail", ""),
            "duplicate_detail": history_item.get("duplicate_detail", ""),
        })
    return jsonify(files)


@app.route("/api/delete-file", methods=["POST"])
def api_delete_file():
    body = request.get_json(silent=True) or {}
    item_id = body.get("id")
    filename = body.get("filename", "")
    item = find_history_entry(item_id=item_id, filename=filename)
    base_dir = item.get("download_dir") if item else None
    filepath = resolve_download_path(filename, base_dir=base_dir) if filename else None
    removed_file = False

    if filepath and os.path.exists(filepath):
        os.remove(filepath)
        removed_file = True
        filename = os.path.basename(filepath)

    removed_history, removed_items, history = remove_history_entry(item_id=item_id, filename=filename)
    if removed_file or removed_history:
        if removed_items:
            delete_thumbnail_files(removed_items)
        push_event("history_updated", json.dumps(history[:100]))
        push_storage_event()
        add_notification("File deleted", filename or item_id or "History item")
        return jsonify({"status": "ok"})

    return jsonify({"error": "File not found"}), 404


@app.route("/api/events")
def sse():
    def stream():
        while True:
            try:
                event = event_queue.get(timeout=30)
                yield f"event: {event['type']}\ndata: {event['data']}\n\n"
            except Exception:
                yield "event: ping\ndata: alive\n\n"

    return Response(
        stream(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ──────────────────────────────────────────────
# Download Processing
# ──────────────────────────────────────────────
def _process_thread(keyword, count, headless_mode, quality, allow_watermarked_fallback, create_session_subfolder, strict_clean_mode, image_payload=None):
    try:
        _process(
            keyword,
            count,
            headless_mode,
            quality,
            allow_watermarked_fallback,
            create_session_subfolder,
            strict_clean_mode,
            image_payload=image_payload,
        )
    except Exception as e:
        set_batch_stats(rejected_reasons=[{"reason": f"Batch crashed: {e}", "count": 1}])
        push_event("log", json.dumps({"msg": f"UNEXPECTED ERROR: {e}", "type": "error"}))
        add_notification("Batch crashed", str(e)[:120])
    finally:
        set_processing_state(False)
        push_event("reset_btn", "")
        push_event("session_status", "READY")
        push_storage_event()


def _install_dependencies_thread():
    try:
        requirements_path = get_requirements_path()
        command = [sys.executable, "-m", "pip", "install", "-r", requirements_path]
        push_event("log", json.dumps({
            "msg": f"DEPENDENCY INSTALL: Running {' '.join(command)}",
            "type": "normal",
        }))
        add_notification("Dependency install started", "Installing Python packages from requirements.txt")

        process = subprocess.Popen(
            command,
            cwd=get_base_dir(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

        if process.stdout:
            for line in process.stdout:
                line = line.strip()
                if not line:
                    continue
                push_event("log", json.dumps({
                    "msg": f"DEP: {line}",
                    "type": "error" if "error" in line.lower() else "normal",
                }))

        return_code = process.wait()
        if return_code == 0:
            add_notification("Dependency install complete", "All required packages installed")
            push_event("log", json.dumps({
                "msg": "DEPENDENCY INSTALL COMPLETE: requirements.txt installed successfully.",
                "type": "success",
            }))
        else:
            add_notification("Dependency install failed", f"pip exited with code {return_code}")
            push_event("log", json.dumps({
                "msg": f"DEPENDENCY INSTALL FAILED: pip exited with code {return_code}.",
                "type": "error",
            }))
    except Exception as e:
        add_notification("Dependency install crashed", str(e)[:120])
        push_event("log", json.dumps({
            "msg": f"DEPENDENCY INSTALL ERROR: {e}",
            "type": "error",
        }))
    finally:
        set_dependency_install_state(False)
        push_event("dependency_status", json.dumps(get_dependency_status()))


def _resolve_item_filepath(item):
    if not isinstance(item, dict):
        return None
    return resolve_download_path(item.get("filename", ""), base_dir=item.get("download_dir"))


def _ensure_history_video_signatures(history_items):
    changed = False
    for item in history_items:
        if str(item.get("status", "") or "").strip().lower() not in {"archived", "fallback-archived"}:
            continue
        if item.get("video_phashes"):
            continue
        filepath = _resolve_item_filepath(item)
        if not filepath or not os.path.exists(filepath):
            continue
        signatures = compute_video_phashes(filepath)
        if signatures:
            item["video_phashes"] = signatures
            changed = True
    if changed:
        save_history(history_items)
    return history_items


def _find_duplicate_history_match(result):
    candidate_hashes = [str(value).strip().lower() for value in (getattr(result, "video_phashes", None) or []) if str(value).strip()]
    if not candidate_hashes:
        candidate_hashes = compute_video_phashes(getattr(result, "filename", "") or "")
        result.video_phashes = candidate_hashes
    if not candidate_hashes:
        return None

    history_items = _ensure_history_video_signatures(load_history())
    best_match = None
    for item in history_items:
        reference_hashes = item.get("video_phashes") or []
        is_duplicate, stats = compare_video_phash_sets(candidate_hashes, reference_hashes)
        if not is_duplicate:
            continue
        candidate = {
            "item": item,
            "stats": stats,
        }
        if best_match is None:
            best_match = candidate
            continue
        current_key = (
            stats.get("average_distance", 999),
            -stats.get("matched_frames", 0),
            -(item.get("created_at") or 0),
        )
        best_key = (
            best_match["stats"].get("average_distance", 999),
            -best_match["stats"].get("matched_frames", 0),
            -(best_match["item"].get("created_at") or 0),
        )
        if current_key < best_key:
            best_match = candidate
    return best_match


def _quarantine_result(result, reason, stage="", source_url="", candidate_score=None, author=""):
    filename = str(getattr(result, "filename", "") or "").strip()
    normalized_source_url = normalize_tiktok_video_url(getattr(result, "source_url", "") or source_url) or str(getattr(result, "source_url", "") or source_url or "").strip()
    if not filename or getattr(result, "reused_existing_file", False):
        return False, ""
    if not os.path.exists(filename):
        return False, ""

    quarantine_path = move_file_to_quarantine(
        filename,
        quarantine_root=get_quarantine_dir(),
        reason_slug=stage or "filtered",
    )
    if not quarantine_path:
        return False, ""

    result.quarantine_path = quarantine_path
    try:
        size_mb = round(os.path.getsize(quarantine_path) / (1024 * 1024), 1)
    except Exception:
        size_mb = 0

    entry = {
        "id": uuid.uuid4().hex,
        "title": os.path.basename(quarantine_path),
        "filename": os.path.basename(quarantine_path),
        "original_filename": os.path.basename(filename),
        "download_dir": os.path.dirname(quarantine_path),
        "size": str(size_mb),
        "cover": getattr(result, "cover_url", "") or "",
        "quality": getattr(result, "quality", "unknown") or "unknown",
        "watermark_status": getattr(result, "watermark_status", "unknown") or "unknown",
        "watermark_detail": getattr(result, "watermark_detail", "") or "",
        "watermark_confidence": float(getattr(result, "watermark_confidence", 0.0) or 0.0),
        "stream_type": getattr(result, "stream_type", "clean") or "clean",
        "archive_pass": stage or "clean",
        "selection_score": candidate_score,
        "status": "quarantined",
        "status_detail": str(reason or "").strip(),
        "duplicate_detail": getattr(result, "duplicate_detail", "") or "",
        "source_url": normalized_source_url,
        "quarantine_stage": str(stage or "").strip(),
        "author": str(author or "").strip(),
        "created_at": time.time(),
        "timestamp": time.time(),
    }
    save_quarantine_entry(entry)
    push_storage_event()
    return True, os.path.basename(quarantine_path)


def _archive_result(result, source_url, candidate_score=None, archive_pass="clean"):
    base_name = os.path.basename(result.filename)
    normalized_source_url = normalize_tiktok_video_url(getattr(result, "source_url", "") or source_url) or str(getattr(result, "source_url", "") or source_url or "").strip()
    if history_has_filename(base_name):
        return False, base_name, "Filename already exists in archive history."

    duplicate_match = _find_duplicate_history_match(result)
    if duplicate_match:
        matched_item = duplicate_match["item"]
        stats = duplicate_match["stats"]
        result.duplicate_status = "duplicate"
        result.duplicate_detail = (
            f"Visual duplicate of {matched_item.get('filename', 'existing archive')} "
            f"(avg pHash distance {stats.get('average_distance')}, frame matches {stats.get('matched_frames')}/{stats.get('required_matches')})."
        )
        quarantined, quarantined_name = _quarantine_result(
            result,
            result.duplicate_detail,
            stage="duplicate",
            source_url=source_url,
            candidate_score=candidate_score,
        )
        label = quarantined_name or base_name
        return False, label, result.duplicate_detail

    try:
        size_mb = round(os.path.getsize(result.filename) / (1024 * 1024), 1)
    except Exception:
        size_mb = 0

    entry_id = uuid.uuid4().hex
    thumbnail, thumbnail_file = cache_thumbnail(result.cover_url, entry_id)
    stream_type = getattr(result, "stream_type", "clean") or "clean"
    status = "fallback-archived" if stream_type == "provider_watermarked" else "archived"
    entry = {
        "id": entry_id,
        "title": base_name,
        "filename": base_name,
        "download_dir": os.path.dirname(result.filename),
        "size": str(size_mb),
        "cover": result.cover_url or "",
        "thumbnail": thumbnail,
        "thumbnail_file": thumbnail_file,
        "source_url": normalized_source_url,
        "quality": result.quality,
        "watermark_status": result.watermark_status or "unknown",
        "watermark_detail": result.watermark_detail or "",
        "watermark_confidence": float(getattr(result, "watermark_confidence", 0.0) or 0.0),
        "stream_type": stream_type,
        "archive_pass": archive_pass,
        "selection_score": candidate_score,
        "status": status,
        "status_detail": "",
        "video_phashes": [str(value).strip().lower() for value in (getattr(result, "video_phashes", None) or []) if str(value).strip()],
        "created_at": time.time(),
        "timestamp": time.time(),
    }
    save_history_entry(entry)
    push_event("video_card", json.dumps(entry))
    if entry["watermark_status"] == "suspected":
        push_event("log", json.dumps({
            "msg": f"[WM FLAG] {base_name} — {entry['watermark_detail'] or 'Repeated overlay detected in sampled frames.'}",
            "type": "error",
        }))
    return True, base_name, ""


def _is_direct_tiktok_video_url(keyword):
    return is_tiktok_video_url(keyword)


def _build_search_rounds(keyword, count, extra_queries=None, wave_index=0):
    extra_queries = [str(item or "").strip() for item in (extra_queries or []) if str(item or "").strip()]
    primary_limit = min(max(count * (10 + (wave_index * 4)), 24 + (wave_index * 12)), 260)
    deep_limit = min(max(count * (16 + (wave_index * 5)), 40 + (wave_index * 16)), 320)
    rounds = [{"label": "PRIMARY", "query": keyword, "limit": primary_limit}]
    if not _is_direct_tiktok_video_url(keyword):
        rounds.append({"label": "DEEP", "query": keyword, "limit": deep_limit})
        rounds.append({"label": "VARIANT", "query": f"{keyword} viral", "limit": min(max(count * (8 + wave_index * 2), 24), 160)})
        if wave_index >= 1:
            rounds.append({"label": "TREND", "query": f"{keyword} fyp", "limit": min(max(count * 8, 28), 160)})
            rounds.append({"label": "STYLE", "query": f"{keyword} outfit", "limit": min(max(count * 8, 28), 160)})
        if wave_index >= 2:
            rounds.append({"label": "SHOP", "query": f"{keyword} tiktok shop", "limit": min(max(count * 10, 30), 180)})
            rounds.append({"label": "ALT", "query": f"{keyword} aesthetic", "limit": min(max(count * 8, 28), 160)})
        for idx, query in enumerate(extra_queries[: max(2, 2 + wave_index)], start=1):
            if query.lower() == str(keyword).strip().lower():
                continue
            rounds.append({
                "label": f"VISION-{idx}",
                "query": query,
                "limit": min(max(count * 8, 24), 160),
            })
    return rounds


def _collect_candidate_urls(keyword, count, headless_mode, extra_queries=None, existing_urls=None, wave_index=0):
    normalized_keyword = normalize_tiktok_video_url(keyword) or str(keyword or "").strip()
    if _is_direct_tiktok_video_url(normalized_keyword):
        push_event("log", json.dumps({
            "msg": "Direct TikTok video URL detected. Search stage skipped.",
            "type": "normal",
        }))
        seen_existing = {
            normalize_tiktok_video_url(item) or str(item or "").strip()
            for item in (existing_urls or [])
            if str(item or "").strip()
        }
        if normalized_keyword in seen_existing:
            return [], ""
        return [normalized_keyword], ""

    collected = []
    seen = {
        normalize_tiktok_video_url(item) or str(item or "").strip()
        for item in (existing_urls or [])
        if str(item or "").strip()
    }
    last_error = ""
    target_pool = min(max(count * (14 + wave_index * 4), 32 + wave_index * 18), 320)

    for round_index, search_round in enumerate(_build_search_rounds(keyword, count, extra_queries=extra_queries, wave_index=wave_index), start=1):
        push_event("log", json.dumps({
            "msg": f"Search wave {wave_index + 1} round {round_index}: {search_round['label']} query='{search_round['query']}' limit={search_round['limit']}",
            "type": "normal",
        }))
        search_result = search_tiktok(
            search_round["query"],
            count,
            headless=headless_mode,
            return_info=True,
            fetch_limit=search_round["limit"],
        )
        if search_result.error:
            last_error = search_result.error
            if not search_result.urls:
                push_event("log", json.dumps({
                    "msg": f"Round {round_index} search note: {search_result.error}",
                    "type": "normal" if "No search results matched this keyword on TikTok." in search_result.error else "error",
                }))

        round_added = 0
        for url in search_result.urls:
            normalized_url = normalize_tiktok_video_url(url) or str(url or "").strip()
            if not normalized_url or normalized_url in seen:
                continue
            seen.add(normalized_url)
            collected.append(normalized_url)
            round_added += 1

        push_event("log", json.dumps({
            "msg": f"Round {round_index} added {round_added} fresh candidates. Pool now {len(collected)} URLs.",
            "type": "success" if round_added else "normal",
        }))
        if getattr(search_result, "fatal", False):
            push_event("log", json.dumps({
                "msg": f"Round {round_index} hit a fatal browser startup error. Remaining rounds in this search wave were skipped.",
                "type": "error",
            }))
            break

        if len(collected) >= target_pool:
            break

    return collected, last_error


def _summarize_rejection_reasons(items):
    counts = {}
    for item in items:
        reason = (getattr(item, "reason", "") or "Unknown").strip()
        counts[reason] = counts.get(reason, 0) + 1
    ranked = sorted(counts.items(), key=lambda entry: entry[1], reverse=True)
    return [{"reason": reason, "count": count} for reason, count in ranked[:4]]


def _build_recent_reject_entries(items, limit=8):
    entries = []
    for item in items[:limit]:
        entries.append({
            "reason": str(getattr(item, "reason", "") or "Unknown").strip(),
            "stage": "prefilter",
            "url": str(getattr(item, "url", "") or "").strip(),
            "score": getattr(item, "score", None),
            "author": str(getattr(item, "author_name", "") or "").strip(),
        })
    return entries


def _discard_nonclean_download(result, reason="", stage="clean-pass", source_url="", candidate_score=None, author=""):
    filename = str(getattr(result, "filename", "") or "").strip()
    if not filename:
        return False, ""
    if getattr(result, "reused_existing_file", False):
        return False, ""
    if os.path.exists(filename):
        moved, quarantine_name = _quarantine_result(
            result,
            reason or "Rejected by clean policy.",
            stage=stage,
            source_url=source_url,
            candidate_score=candidate_score,
            author=author,
        )
        return moved, quarantine_name
    return False, ""


def _effective_allow_watermarked_fallback(allow_watermarked_fallback, strict_clean_mode):
    return bool(allow_watermarked_fallback) and not bool(strict_clean_mode)


def _result_meets_clean_policy(result, strict_clean_mode):
    watermark_status = str(getattr(result, "watermark_status", "") or "unknown").strip().lower()
    detail = getattr(result, "watermark_detail", "") or ""
    confidence = float(getattr(result, "watermark_confidence", 0.0) or 0.0)
    if strict_clean_mode:
        if watermark_status == "clean":
            return True, ""
        if watermark_status == "unknown":
            return False, detail or "Watermark scan was inconclusive, so strict clean mode rejected the file."
        return False, detail or "Suspected watermark detected."
    if watermark_status == "suspected":
        return False, detail or "Suspected watermark detected."
    if watermark_status == "unknown" and confidence >= 0.55:
        return False, detail or "Watermark risk score is too high for normal clean policy."
    return True, ""


def _apply_creator_diversity_limit(candidates):
    kept = []
    rejected = []
    seen_authors = {}
    for item in candidates:
        author_key = str(getattr(item, "author_key", "") or "").strip().lower()
        if author_key and author_key in seen_authors:
            author_label = getattr(item, "author_name", "") or author_key
            item.reason = f"One Creator Rule: duplicate author skipped (@{author_label})."
            rejected.append(item)
            continue
        kept.append(item)
        if author_key:
            seen_authors[author_key] = item.url
    return kept, rejected


def _rank_candidates(video_urls, prefer_hd, strict_clean_mode=False):
    inspections = []
    inspection_failures = []
    for index, url in enumerate(video_urls, start=1):
        inspection = inspect_tiktok_candidate(url, prefer_hd=prefer_hd)
        if inspection.success:
            inspections.append(inspection)
        else:
            inspection_failures.append(inspection)
            push_event("log", json.dumps({
                "msg": f"[PREFLIGHT MISS] Candidate {index} metadata failed: {inspection.reason}",
                "type": "error",
            }))

    clean = []
    fallback = []
    rejected = []
    for item in inspections:
        if item.eligible and item.clean_available:
            clean.append(item)
        elif item.eligible and (not item.clean_available) and item.fallback_available:
            if strict_clean_mode:
                item.reason = "Strict clean mode blocks provider-watermarked fallback streams."
                rejected.append(item)
            else:
                fallback.append(item)
        else:
            rejected.append(item)

    for item in rejected:
        if getattr(item, "watermark_status", "") == "suspected":
            push_event("log", json.dumps({
                "msg": f"[PREFLIGHT REJECT] Cover watermark suspected: {item.watermark_detail or item.url}",
                "type": "error",
            }))
        elif strict_clean_mode and "Strict clean mode blocks provider-watermarked fallback streams." in str(getattr(item, "reason", "")):
            push_event("log", json.dumps({
                "msg": f"[STRICT REJECT] Fallback-only candidate blocked: {item.url}",
                "type": "error",
            }))
        elif "One Creator Rule" in str(getattr(item, "reason", "")):
            push_event("log", json.dumps({
                "msg": f"[DIVERSITY REJECT] {item.reason}",
                "type": "normal",
            }))

    clean.sort(key=lambda item: item.score, reverse=True)
    fallback.sort(key=lambda item: item.score, reverse=True)
    clean, clean_dupes = _apply_creator_diversity_limit(clean)
    fallback, fallback_dupes = _apply_creator_diversity_limit(fallback)
    rejected.extend(clean_dupes)
    rejected.extend(fallback_dupes)

    push_event("log", json.dumps({
        "msg": f"Prefilter summary: clean-ready={len(clean)} | fallback-only={len(fallback)} | rejected={len(rejected)} | metadata-ok={len(inspections)}",
        "type": "normal",
    }))
    if clean:
        best = clean[0]
        push_event("log", json.dumps({
            "msg": f"Top clean candidate score={best.score} | {best.stats}",
            "type": "success",
        }))

    preflight_stats = {
        "total_candidates": len(video_urls),
        "metadata_ok": len(inspections),
        "metadata_failed": len(inspection_failures),
        "clean_ready": len(clean),
        "fallback_ready": len(fallback),
        "rejected": len(rejected),
        "top_score": clean[0].score if clean else (fallback[0].score if fallback else None),
        "rejected_reasons": _summarize_rejection_reasons(rejected + inspection_failures),
        "recent_rejects": _build_recent_reject_entries(rejected + inspection_failures),
        "visual_rerank_applied": False,
        "visual_rerank_candidates": 0,
    }

    return clean, fallback, preflight_stats


def _process(keyword, count, headless_mode, quality, allow_watermarked_fallback, create_session_subfolder, strict_clean_mode, image_payload=None):
    reset_batch_stats(target=count)
    push_event("session_status", "ACTIVE")
    effective_fallback = _effective_allow_watermarked_fallback(allow_watermarked_fallback, strict_clean_mode)
    push_event("log", json.dumps({"msg": f"Initializing TikCrap protocol for: {keyword or '[image-assisted search]'}...", "type": "normal"}))
    push_event("log", json.dumps({
        "msg": (
            f"Runtime: Headless={'ON' if headless_mode else 'OFF'} | Quality={quality.upper()} | "
            f"Target={count} | Fallback={'ON' if effective_fallback else 'OFF'} | "
            f"StrictClean={'ON' if strict_clean_mode else 'OFF'} | Vision={'ON' if image_payload else 'OFF'}"
        ),
        "type": "normal",
    }))
    if strict_clean_mode:
        push_event("log", json.dumps({
            "msg": "STRICT CLEAN MODE: Only files with WM Clean status will be archived. Smart Recovery fallback is locked off.",
            "type": "normal",
        }))
    resolved_keyword = keyword.strip()
    alternate_queries = []
    if image_payload:
        push_event("log", json.dumps({
            "msg": "VISION: Sending reference image to Gemini for query generation...",
            "type": "normal",
        }))
        analysis = analyze_image_with_gemini(image_payload, keyword_hint=keyword)
        resolved_keyword = analysis["primary_query"]
        push_event("log", json.dumps({
            "msg": f"VISION QUERY: {resolved_keyword} (confidence {round(analysis['confidence'] * 100)}%, model {analysis['model']}, key {analysis.get('key_label') or '-'})",
            "type": "success",
        }))
        if analysis["visual_tags"]:
            push_event("log", json.dumps({
                "msg": f"VISION TAGS: {', '.join(analysis['visual_tags'][:5])}",
                "type": "normal",
            }))
        if analysis["detected_text"]:
            push_event("log", json.dumps({
                "msg": f"VISION OCR: {', '.join(analysis['detected_text'][:5])}",
                "type": "normal",
            }))
        if analysis["alternate_queries"]:
            alternate_queries = analysis["alternate_queries"]
            push_event("log", json.dumps({
                "msg": f"VISION ALTS: {' | '.join(analysis['alternate_queries'][:3])}",
                "type": "normal",
            }))
        add_notification("Image analyzed", resolved_keyword[:80])

    output_dir = build_session_download_dir(resolved_keyword) if create_session_subfolder else get_downloads_dir()
    if create_session_subfolder:
        push_event("log", json.dumps({
            "msg": f"SESSION FOLDER: {output_dir}",
            "type": "normal",
        }))
        add_notification("Session folder created", os.path.basename(output_dir))

    add_notification("Download started", f"Keyword: {resolved_keyword}, Count: {count}")
    if is_cancel_requested():
        _finish_cancelled_batch(0, count, 0, 0, 0, [])
        return

    downloaded = 0
    skipped = 0
    clean_scanned = 0
    fallback_attempts = 0
    seen_candidate_urls = set()
    max_search_waves = 6
    search_error = ""
    for wave_index in range(max_search_waves):
        if is_cancel_requested():
            _finish_cancelled_batch(downloaded, count, skipped, clean_scanned, fallback_attempts, [])
            return
        if downloaded >= count:
            break

        remaining_target = count - downloaded
        video_urls, search_error = _collect_candidate_urls(
            resolved_keyword,
            max(remaining_target, count),
            headless_mode,
            extra_queries=alternate_queries,
            existing_urls=seen_candidate_urls,
            wave_index=wave_index,
        )
        if not video_urls:
            push_event("log", json.dumps({
                "msg": f"SEARCH WAVE {wave_index + 1}: no fresh candidates returned.",
                "type": "error" if wave_index == 0 else "normal",
            }))
            if wave_index == 0:
                detail = search_error or "No videos found for the keyword."
                set_batch_stats(
                    total_candidates=0,
                    rejected_reasons=[{"reason": detail, "count": 1}],
                    recent_rejects=[{
                        "reason": detail,
                        "stage": "search",
                        "url": "",
                        "score": None,
                        "author": "",
                    }],
                )
                add_notification("Download failed", detail[:120])
                return
            break

        seen_candidate_urls.update(video_urls)
        set_batch_stats(total_candidates=len(seen_candidate_urls))
        push_event("log", json.dumps({
            "msg": f"[SUCCESS] Wave {wave_index + 1} added {len(video_urls)} fresh candidate URLs. Pool total {len(seen_candidate_urls)}.",
            "type": "success",
        }))

        clean_candidates, fallback_candidates, preflight_stats = _rank_candidates(
            video_urls,
            prefer_hd=(quality == "hd"),
            strict_clean_mode=strict_clean_mode,
        )
        set_batch_stats(
            metadata_ok=(current_batch_stats.get("metadata_ok", 0) + preflight_stats.get("metadata_ok", 0)),
            metadata_failed=(current_batch_stats.get("metadata_failed", 0) + preflight_stats.get("metadata_failed", 0)),
            clean_ready=(current_batch_stats.get("clean_ready", 0) + preflight_stats.get("clean_ready", 0)),
            fallback_ready=(current_batch_stats.get("fallback_ready", 0) + preflight_stats.get("fallback_ready", 0)),
            rejected=(current_batch_stats.get("rejected", 0) + preflight_stats.get("rejected", 0)),
            total_candidates=len(seen_candidate_urls),
            top_score=max(
                current_batch_stats.get("top_score") or 0,
                preflight_stats.get("top_score") or 0,
            ) or None,
            rejected_reasons=preflight_stats.get("rejected_reasons", []),
            recent_rejects=preflight_stats.get("recent_rejects", []),
        )

        if image_payload and clean_candidates:
            try:
                clean_candidates, rerank_meta = rerank_candidates_with_gemini(
                    image_payload,
                    clean_candidates,
                    keyword_hint=resolved_keyword,
                )
                reranked_total = rerank_meta["candidate_count"] if rerank_meta else 0
                if fallback_candidates:
                    fallback_candidates, fallback_rerank_meta = rerank_candidates_with_gemini(
                        image_payload,
                        fallback_candidates,
                        keyword_hint=resolved_keyword,
                        max_candidates=4,
                    )
                    reranked_total += (fallback_rerank_meta or {}).get("candidate_count", 0)
                set_batch_stats(
                    visual_rerank_applied=bool(reranked_total),
                    visual_rerank_candidates=(current_batch_stats.get("visual_rerank_candidates", 0) + reranked_total),
                )
                if rerank_meta:
                    push_event("log", json.dumps({
                        "msg": (
                            f"VISUAL RERANK: Gemini reordered {reranked_total} candidates "
                            f"(model {rerank_meta['model']}, key {rerank_meta.get('key_label') or '-'})"
                        ),
                        "type": "success",
                    }))
            except Exception as exc:
                push_event("log", json.dumps({
                    "msg": f"VISUAL RERANK SKIPPED: {exc}",
                    "type": "error",
                }))

        if not clean_candidates and not fallback_candidates:
            push_event("log", json.dumps({
                "msg": f"Wave {wave_index + 1} produced no viable candidates after metadata prefilter.",
                "type": "error",
            }))
            continue

        downloaded, skipped, clean_scanned, fallback_attempts, _, cancelled = _process_candidate_batches(
            clean_candidates,
            fallback_candidates,
            count,
            downloaded,
            skipped,
            clean_scanned,
            fallback_attempts,
            output_dir,
            quality,
            strict_clean_mode,
            effective_fallback,
            reference_image_payload=image_payload,
        )
        if cancelled:
            _finish_cancelled_batch(downloaded, count, skipped, clean_scanned, fallback_attempts, [])
            return

        if downloaded < count:
            push_event("log", json.dumps({
                "msg": f"Wave {wave_index + 1} complete but target still short by {count - downloaded}. Launching deeper search...",
                "type": "normal",
            }))

    if downloaded < count:
        shortfall_reason = search_error or "candidate pool exhausted"
        push_event("log", json.dumps({
            "msg": f"TARGET SHORTFALL: archived {downloaded}/{count}. System exhausted extended search waves ({shortfall_reason}).",
            "type": "error",
        }))

    push_event("log", json.dumps({
        "msg": f"COMPLETE. Archived: {downloaded}/{count} target | Clean scanned: {clean_scanned} | Fallback attempts: {fallback_attempts} | Skipped: {skipped}",
        "type": "success",
    }))
    set_batch_stats(
        archived=downloaded,
        clean_scanned=clean_scanned,
        fallback_attempts=fallback_attempts,
        skipped=skipped,
        fallback_queue=len(fallback_candidates),
    )
    add_notification("Batch complete", f"{downloaded}/{count} videos archived, {skipped} skipped, fallback {fallback_attempts}")


# ──────────────────────────────────────────────
# Main
# ──────────────────────────────────────────────
if __name__ == "__main__":
    import multiprocessing

    multiprocessing.freeze_support()
    hide_console_window()
    PORT = pick_available_port(5757)

    def start_flask():
        try:
            app.run(host="127.0.0.1", port=PORT, debug=False, use_reloader=False)
        except Exception as exc:
            push_event("log", json.dumps({"msg": f"Flask startup failed: {exc}", "type": "error"}))
            raise

    flask_thread = threading.Thread(target=start_flask, daemon=True)
    flask_thread.start()
    server_ready, startup_error = wait_for_local_server(PORT, timeout=15)
    app_url = f"http://127.0.0.1:{PORT}"

    if not server_ready:
        print(f"\n  TikCrap — Local server failed to start on {app_url}\n  Detail: {startup_error}\n")
        sys.exit(1)

    force_embedded_webview = os.environ.get("TIKCRAP_FORCE_WEBVIEW") == "1"
    if not force_embedded_webview:
        edge_process = launch_edge_app_window(app_url)
        if edge_process is not None:
            time.sleep(1.5)
            edge_return_code = edge_process.poll()
            if edge_return_code is None:
                try:
                    edge_process.wait()
                finally:
                    sys.exit(0)
            if edge_return_code == 0:
                # Edge can exit quickly after handing the URL to an existing process.
                # In that case, the app window is already launched and we should not
                # open a second UI fallback (webview/browser). Keep backend alive.
                flask_thread.join()
                sys.exit(0)

    try:
        import webview

        webview.create_window("TikCrap | TikTok Downloader", url=app_url, width=1280, height=800)
        try:
            webview.start(gui="edgechromium")
        except Exception as exc:
            print(f"\n  TikCrap — Embedded WebView failed ({exc}). Opening in browser: {app_url}\n")
            webbrowser.open(app_url)
            flask_thread.join()
    except ImportError:
        print(f"\n  TikCrap — Opening in browser: {app_url}\n")
        webbrowser.open(app_url)
        flask_thread.join()

