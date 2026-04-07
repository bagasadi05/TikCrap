import re
from urllib.parse import urlsplit, urlunsplit


TIKTOK_VIDEO_PATH_RE = re.compile(r"(?i)(/@[^/]+)?/video/(\d+)")


def normalize_tiktok_video_url(url):
    raw = str(url or "").strip()
    if not raw:
        return ""

    try:
        parts = urlsplit(raw)
    except Exception:
        return raw.rstrip("/")

    if not parts.scheme or not parts.netloc:
        return raw.rstrip("/")

    path = re.sub(r"/+$", "", parts.path or "")
    match = TIKTOK_VIDEO_PATH_RE.search(path)
    if not match:
        return raw.rstrip("/")

    username = match.group(1) or ""
    video_id = match.group(2)
    canonical_path = f"{username}/video/{video_id}" if username else f"/video/{video_id}"
    return urlunsplit(("https", "www.tiktok.com", canonical_path, "", ""))


def extract_tiktok_video_id(url):
    normalized = normalize_tiktok_video_url(url)
    match = TIKTOK_VIDEO_PATH_RE.search(normalized)
    if not match:
        return ""
    return match.group(2)


def is_tiktok_video_url(url):
    return bool(extract_tiktok_video_id(url))
