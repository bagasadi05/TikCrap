import logging
import os
import re
import shutil
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from io import BytesIO

import requests
from tiktok_url_utils import normalize_tiktok_video_url

# ──────────────────────────────────────────────
# Filter Configuration
# ──────────────────────────────────────────────
MAX_VIEWS = 500_000
MAX_LIKES = 50_000
MAX_FOLLOWERS = 100_000

WATERMARK_BLACKLIST = [
    "truewinner", "shopee", "tokopedia", "lazada",
    "follow me", "subscribe", "order now", "wa:", "whatsapp",
    "linktr.ee", "bit.ly", "telegram", "ig:", "instagram",
]
WATERMARK_HINTS = {
    "official", "store", "shop", "seller", "order", "checkout", "promo",
    "admin", "cs", "hubungi", "bio", "link", "join", "channel",
    "dm", "chat", "wa", "ig", "telegram",
}
GENERIC_CONTENT_WORDS = {
    "video", "viral", "fyp", "tiktok", "part", "ep", "harga", "promo",
    "diskon", "sale", "new", "rekomendasi", "review", "outfit", "cargo",
    "celana", "baju", "fashion", "tips", "tutorial", "masak", "kuliner",
}
FRAME_SAMPLE_POINTS = (0.05, 0.12, 0.22, 0.35, 0.50, 0.64, 0.78, 0.90)
VIDEO_SIGNATURE_SAMPLE_POINTS = (0.12, 0.28, 0.46, 0.64, 0.82)
REFERENCE_IMAGE_SAMPLE_POINTS = (0.03, 0.08, 0.14, 0.20, 0.28, 0.36, 0.44, 0.52, 0.60, 0.68, 0.76, 0.84, 0.92)
VIDEO_SIGNATURE_CENTER_TRIM = 0.12
OCR_REGION_SPECS = (
    (0.00, 0.68, 1.00, 1.00),  # bottom banner / seller contact strip
    (0.00, 0.00, 0.42, 0.20),  # top-left brand tag
    (0.58, 0.00, 1.00, 0.20),  # top-right handle / logo block
    (0.00, 0.18, 0.24, 0.82),  # left vertical overlay
    (0.76, 0.18, 1.00, 0.82),  # right vertical overlay
    (0.10, 0.34, 0.90, 0.70),  # center promotional slab
)
COVER_OCR_REGION_SPECS = (
    (0.00, 0.68, 1.00, 1.00),  # bottom banner / seller contact strip
    (0.00, 0.00, 0.42, 0.20),  # top-left brand tag
    (0.58, 0.00, 1.00, 0.20),  # top-right handle / logo block
    (0.10, 0.34, 0.90, 0.70),  # center promotional slab
)
PHONE_OVERLAY_RE = re.compile(r"(?:\+?\d[\d\s\-]{7,}\d)")
DEFAULT_DUPLICATE_HASH_DISTANCE = 10
DEFAULT_DUPLICATE_MIN_MATCHES = 3
DEFAULT_REFERENCE_IMAGE_MATCH_DISTANCE = 10
REFERENCE_IMAGE_FRAME_ONLY_DISTANCE_PENALTY = 2
MAX_COVER_OCR_DIMENSION = 960
MAX_COVER_WATERMARK_CACHE_SIZE = 256

_ocr_engine = None
_ocr_available = None
_cover_watermark_cache = {}


@dataclass
class DownloadResult:
    success: bool
    filename: str = ""
    cover_url: str = ""
    message: str = ""
    source_url: str = ""
    quality: str = "h264"
    watermark_status: str = "unknown"
    watermark_detail: str = ""
    watermark_confidence: float = 0.0
    failure_code: str = ""
    stream_type: str = "clean"
    video_phashes: list = None
    duplicate_status: str = "unknown"
    duplicate_detail: str = ""
    quarantine_path: str = ""
    reused_existing_file: bool = False


@dataclass
class CandidateInspection:
    url: str
    success: bool
    eligible: bool = False
    score: int = -999
    reason: str = ""
    stats: str = ""
    clean_available: bool = False
    fallback_available: bool = False
    quality: str = "h264"
    stream_type: str = "clean"
    video_data: dict = None
    watermark_status: str = "unknown"
    watermark_detail: str = ""
    watermark_confidence: float = 0.0
    cover_url: str = ""
    author_key: str = ""
    author_name: str = ""


def _finalize(result, return_info):
    if return_info:
        return result
    return result.success, result.filename, result.cover_url


def _clamp_confidence(value):
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(1.0, round(numeric, 4)))


def _watermark_confidence(best_score, total_score, repeated_frames=1):
    confidence = 0.12 + (min(best_score, 5) * 0.11) + (min(total_score, 12) * 0.035)
    if repeated_frames > 1:
        confidence += min(0.24, (repeated_frames - 1) * 0.08)
    return _clamp_confidence(confidence)


def _get_ocr():
    global _ocr_engine, _ocr_available
    if _ocr_available is not None:
        return _ocr_engine
    try:
        from rapidocr_onnxruntime import RapidOCR
        _ocr_engine = RapidOCR()
        _ocr_available = True
        logging.info("OCR engine loaded (RapidOCR)")
    except ImportError:
        _ocr_available = False
        logging.warning("RapidOCR not installed — creator watermark detection disabled")
    return _ocr_engine


def _provider_headers():
    return {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "application/json",
    }


def _normalize_text(text):
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text


def _canonical_text(text):
    text = _normalize_text(text).lower()
    text = re.sub(r"[^a-z0-9@._:/-]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _split_video_signature(signature):
    raw = _normalize_text(signature).lower()
    if not raw:
        return "full", ""

    if ":" in raw:
        variant, value = raw.split(":", 1)
        variant = re.sub(r"[^a-z0-9_-]+", "", variant).strip("-_") or "full"
    else:
        variant = "full"
        value = raw

    value = re.sub(r"[^0-9a-f]+", "", value)
    if not value:
        return variant, ""
    if len(value) % 2:
        value = f"0{value}"
    return variant, value


def _signature_variant_penalty(left_variant, right_variant):
    left = (left_variant or "full").strip().lower() or "full"
    right = (right_variant or "full").strip().lower() or "full"
    if left == right:
        return 0
    if {left, right} <= {"full", "center"}:
        return 2
    return 4


def _hash_grayscale_frame(gray_frame, cv2, np):
    resized = cv2.resize(gray_frame, (32, 32), interpolation=cv2.INTER_AREA)
    dct = cv2.dct(np.float32(resized))
    low_freq = dct[:8, :8]
    flat = low_freq.flatten()
    median = float(np.median(flat[1:])) if flat.size > 1 else 0.0
    bits = "".join("1" if value > median else "0" for value in flat)
    return f"{int(bits, 2):016x}"


def _center_crop_gray_frame(gray_frame, trim_ratio=VIDEO_SIGNATURE_CENTER_TRIM, min_dimension=24):
    height, width = gray_frame.shape[:2]
    if height <= min_dimension or width <= min_dimension:
        return None

    trim_y = max(1, int(height * trim_ratio))
    trim_x = max(1, int(width * trim_ratio))
    if width - (trim_x * 2) < min_dimension or height - (trim_y * 2) < min_dimension:
        return None

    return gray_frame[trim_y:height - trim_y, trim_x:width - trim_x]


def _build_gray_signatures(gray_frame, cv2, np):
    signatures = [("full", _hash_grayscale_frame(gray_frame, cv2, np))]
    center_crop = _center_crop_gray_frame(gray_frame)
    if center_crop is not None and float(center_crop.std()) >= 4:
        signatures.append(("center", _hash_grayscale_frame(center_crop, cv2, np)))
    return signatures


def _extract_visual_tokens(texts):
    tokens = set()
    for text in (texts or []):
        normalized = _canonical_text(text)
        if not normalized:
            continue
        for token in normalized.split():
            if len(token) < 3:
                continue
            if token in GENERIC_CONTENT_WORDS:
                continue
            tokens.add(token)
    return tokens


def _load_reference_image(image_payload):
    try:
        from PIL import Image, ImageSequence
    except ImportError:
        return None, "Pillow is not installed."

    image_bytes = b""
    if isinstance(image_payload, dict):
        image_bytes = image_payload.get("bytes") or b""
    elif isinstance(image_payload, (bytes, bytearray)):
        image_bytes = bytes(image_payload)

    if not image_bytes:
        return None, "Reference image is empty."

    try:
        with Image.open(BytesIO(image_bytes)) as image:
            frame = next(ImageSequence.Iterator(image), image)
            return frame.convert("RGB"), ""
    except Exception as e:
        return None, f"Reference image could not be decoded: {e}"


def _select_better_reference_match(left, right):
    if left is None:
        return right
    if right is None:
        return left

    left_key = (
        left.get("adjusted_distance", 999),
        left.get("distance", 999),
        -left.get("text_overlap", 0),
        0 if left.get("source") == "cover" else 1,
    )
    right_key = (
        right.get("adjusted_distance", 999),
        right.get("distance", 999),
        -right.get("text_overlap", 0),
        0 if right.get("source") == "cover" else 1,
    )
    return right if right_key < left_key else left


def _build_reference_match_candidate(
    reference_signatures,
    candidate_signatures,
    reference_tokens,
    candidate_tokens,
    max_distance,
    source,
    frame_number=None,
    frame_point=None,
):
    best = None
    for reference_variant, reference_hash in (reference_signatures or []):
        for candidate_variant, candidate_hash in (candidate_signatures or []):
            raw_distance = _hex_hamming_distance(reference_hash, candidate_hash)
            distance = raw_distance + _signature_variant_penalty(reference_variant, candidate_variant)
            candidate = {
                "distance": distance,
                "raw_distance": raw_distance,
                "reference_variant": reference_variant,
                "frame_variant": candidate_variant,
            }
            if best is None or (
                candidate["distance"],
                candidate["raw_distance"],
                candidate["reference_variant"],
                candidate["frame_variant"],
            ) < (
                best["distance"],
                best["raw_distance"],
                best["reference_variant"],
                best["frame_variant"],
            ):
                best = candidate

    if best is None:
        return None

    matched_tokens = sorted(set(reference_tokens or set()) & set(candidate_tokens or set()))
    text_overlap = len(matched_tokens)
    if source == "frame" and text_overlap == 0:
        threshold = max(1, int(max_distance) - REFERENCE_IMAGE_FRAME_ONLY_DISTANCE_PENALTY)
    else:
        threshold = int(max_distance) + min(4, text_overlap * 2)

    best.update({
        "source": source,
        "frame_number": frame_number,
        "frame_point": frame_point,
        "matched_tokens": matched_tokens[:6],
        "text_overlap": text_overlap,
        "match_threshold": threshold,
        "adjusted_distance": max(0, best["distance"] - min(4, text_overlap * 2)),
        "matched": best["distance"] <= threshold,
    })
    return best


def compare_reference_image_to_video(
    image_payload,
    video_path,
    cover_url="",
    sample_points=REFERENCE_IMAGE_SAMPLE_POINTS,
    max_distance=DEFAULT_REFERENCE_IMAGE_MATCH_DISTANCE,
):
    try:
        import cv2
        import numpy as np
    except ImportError:
        return {
            "checked": False,
            "matched": False,
            "reason": "OpenCV is not installed.",
            "best_distance": None,
            "max_distance": max_distance,
            "sampled_frames": 0,
            "reference_signatures": 0,
        }

    reference_image, reference_error = _load_reference_image(image_payload)
    if reference_image is None:
        return {
            "checked": False,
            "matched": False,
            "reason": reference_error,
            "best_distance": None,
            "max_distance": max_distance,
            "sampled_frames": 0,
            "reference_signatures": 0,
        }

    reference_gray = cv2.cvtColor(np.array(reference_image), cv2.COLOR_RGB2GRAY)
    if reference_gray.size == 0 or float(reference_gray.std()) < 4:
        return {
            "checked": False,
            "matched": False,
            "reason": "Reference image has too little visual detail.",
            "best_distance": None,
            "max_distance": max_distance,
            "sampled_frames": 0,
            "reference_signatures": 0,
        }

    reference_signatures = _build_gray_signatures(reference_gray, cv2, np)
    reference_tokens = _extract_visual_tokens(_extract_texts_from_image_regions(reference_image))
    best_match = None
    sampled_frames = 0
    if cover_url:
        try:
            from PIL import Image

            response = requests.get(cover_url, timeout=10)
            if response.status_code == 200:
                with Image.open(BytesIO(response.content)) as cover_image:
                    cover_rgb = cover_image.convert("RGB")
                cover_gray = cv2.cvtColor(np.array(cover_rgb), cv2.COLOR_RGB2GRAY)
                if cover_gray.size != 0 and float(cover_gray.std()) >= 4:
                    cover_tokens = set()
                    if reference_tokens:
                        cover_tokens = _extract_visual_tokens(_extract_texts_from_image_regions(cover_rgb))
                    cover_match = _build_reference_match_candidate(
                        reference_signatures,
                        _build_gray_signatures(cover_gray, cv2, np),
                        reference_tokens,
                        cover_tokens,
                        max_distance=max_distance,
                        source="cover",
                    )
                    best_match = _select_better_reference_match(best_match, cover_match)
        except Exception as e:
            logging.debug(f"Reference cover comparison error: {e}")

    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        if best_match is None:
            return {
                "checked": False,
                "matched": False,
                "reason": "Unable to open video for reference-image comparison.",
                "best_distance": None,
                "max_distance": max_distance,
                "sampled_frames": 0,
                "reference_signatures": len(reference_signatures),
            }
    try:
        if cap.isOpened():
            frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
            if frame_count <= 0:
                if best_match is None:
                    return {
                        "checked": False,
                        "matched": False,
                        "reason": "Video frame count unavailable for reference-image comparison.",
                        "best_distance": None,
                        "max_distance": max_distance,
                        "sampled_frames": 0,
                        "reference_signatures": len(reference_signatures),
                    }
            else:
                for point in sample_points:
                    frame_number = min(max(int(frame_count * point), 0), frame_count - 1)
                    cap.set(cv2.CAP_PROP_POS_FRAMES, frame_number)
                    ok, frame = cap.read()
                    if not ok or frame is None:
                        continue

                    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                    if gray.size == 0 or float(gray.std()) < 4:
                        continue

                    sampled_frames += 1
                    frame_tokens = set()
                    if reference_tokens:
                        try:
                            from PIL import Image

                            frame_rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                            frame_tokens = _extract_visual_tokens(_extract_texts_from_image_regions(Image.fromarray(frame_rgb)))
                        except Exception as e:
                            logging.debug(f"Reference frame OCR comparison error: {e}")

                    candidate_match = _build_reference_match_candidate(
                        reference_signatures,
                        _build_gray_signatures(gray, cv2, np),
                        reference_tokens,
                        frame_tokens,
                        max_distance=max_distance,
                        source="frame",
                        frame_number=frame_number,
                        frame_point=round(float(point), 3),
                    )
                    best_match = _select_better_reference_match(best_match, candidate_match)
                    if best_match is not None and best_match["distance"] <= 1:
                        break
    finally:
        if cap is not None:
            cap.release()

    if best_match is None:
        return {
            "checked": False,
            "matched": False,
            "reason": "No usable video frames were sampled for reference-image comparison.",
            "best_distance": None,
            "max_distance": max_distance,
            "sampled_frames": sampled_frames,
            "reference_signatures": len(reference_signatures),
        }

    matched = bool(best_match.get("matched"))
    token_detail = ""
    if best_match.get("matched_tokens"):
        token_detail = f" OCR overlap: {', '.join(best_match['matched_tokens'][:4])}."
    if best_match.get("source") == "cover":
        location_detail = "the candidate cover"
    else:
        location_detail = f"{int((best_match.get('frame_point') or 0) * 100)}% of the video"
    reason = (
        f"Best {best_match.get('source', 'frame')} match distance {best_match['distance']} at {location_detail} "
        f"(threshold {best_match.get('match_threshold', max_distance)}).{token_detail}"
        if matched
        else f"Best {best_match.get('source', 'frame')} match distance {best_match['distance']} at {location_detail} "
        f"exceeds threshold {best_match.get('match_threshold', max_distance)}.{token_detail}"
    )
    return {
        "checked": True,
        "matched": matched,
        "reason": reason,
        "best_distance": best_match["distance"],
        "best_raw_distance": best_match["raw_distance"],
        "max_distance": max_distance,
        "match_threshold": best_match.get("match_threshold", max_distance),
        "sampled_frames": sampled_frames,
        "reference_signatures": len(reference_signatures),
        "best_frame_number": best_match["frame_number"],
        "best_frame_point": best_match["frame_point"],
        "reference_variant": best_match["reference_variant"],
        "frame_variant": best_match["frame_variant"],
        "best_source": best_match.get("source", "frame"),
        "text_overlap": best_match.get("text_overlap", 0),
        "matched_tokens": best_match.get("matched_tokens", []),
    }


def _extract_ocr_texts(image, variant_limit=None):
    ocr = _get_ocr()
    if not ocr:
        return []

    try:
        variants = _build_ocr_variants(image, variant_limit=variant_limit)
    except Exception as e:
        logging.debug(f"OCR variant preparation error: {e}")
        return []

    texts = []
    seen = set()
    for variant in variants:
        try:
            buf = BytesIO()
            variant.save(buf, format="PNG")
            buf.seek(0)
            result, _ = ocr(buf.read())
        except Exception as e:
            logging.debug(f"OCR extraction error: {e}")
            continue

        if not result:
            continue
        for line in result:
            text = _normalize_text(line[1])
            normalized = _canonical_text(text)
            if len(text) < 3 or not normalized or normalized in seen:
                continue
            seen.add(normalized)
            texts.append(text)
    return texts


def _build_ocr_variants(image, variant_limit=None):
    try:
        from PIL import Image, ImageFilter, ImageOps
    except ImportError:
        return [image]

    base = image.convert("RGB")
    resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
    upscale_factor = 2 if max(base.size or (0, 0)) < 1400 else 1

    def maybe_upscale(img):
        if upscale_factor <= 1:
            return img
        return img.resize((img.width * upscale_factor, img.height * upscale_factor), resample)

    variants = []
    seen = set()

    def add_variant(label, img):
        key = (label, img.mode, img.size)
        if key in seen:
            return
        seen.add(key)
        variants.append(img)

    add_variant("base", base)

    gray = ImageOps.autocontrast(base.convert("L"))
    gray = maybe_upscale(gray)
    add_variant("gray", gray)

    sharpened = gray.filter(ImageFilter.SHARPEN)
    add_variant("sharpened", sharpened)

    binary = gray.point(lambda px: 255 if px >= 160 else 0, mode="L")
    add_variant("binary", binary)

    inverted_binary = ImageOps.invert(gray).point(lambda px: 255 if px >= 170 else 0, mode="L")
    add_variant("inverted_binary", inverted_binary)

    if variant_limit is None:
        return variants
    try:
        limit = max(1, int(variant_limit))
    except (TypeError, ValueError):
        return variants
    return variants[:limit]


def _crop_image_regions(image, region_specs):
    width, height = image.size
    regions = []
    for left_pct, top_pct, right_pct, bottom_pct in region_specs:
        left = min(max(int(width * left_pct), 0), max(width - 1, 0))
        top = min(max(int(height * top_pct), 0), max(height - 1, 0))
        right = min(max(int(width * right_pct), left + 1), width)
        bottom = min(max(int(height * bottom_pct), top + 1), height)
        if right <= left or bottom <= top:
            continue
        regions.append(image.crop((left, top, right, bottom)))
    return regions


def _extract_texts_from_image_regions(image, region_specs=OCR_REGION_SPECS, variant_limit=None):
    texts = []
    for crop_region in _crop_image_regions(image, region_specs):
        texts.extend(_extract_ocr_texts(crop_region, variant_limit=variant_limit))
    return texts


def _resize_image_for_ocr(image, max_dimension=MAX_COVER_OCR_DIMENSION):
    try:
        from PIL import Image
    except ImportError:
        return image

    if max(image.size or (0, 0)) <= max_dimension:
        return image
    resized = image.copy()
    resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
    resized.thumbnail((max_dimension, max_dimension), resample)
    return resized


def _cache_cover_watermark_assessment(cover_url, assessment):
    normalized_url = str(cover_url or "").strip()
    if not normalized_url:
        return assessment
    _cover_watermark_cache[normalized_url] = dict(assessment)
    while len(_cover_watermark_cache) > MAX_COVER_WATERMARK_CACHE_SIZE:
        _cover_watermark_cache.pop(next(iter(_cover_watermark_cache)))
    return dict(assessment)


def _score_watermark_text(text):
    normalized = _canonical_text(text)
    if not normalized:
        return 0, ""

    for pattern in WATERMARK_BLACKLIST:
        if pattern in normalized:
            return 5, f"Blacklisted watermark text detected: {pattern}"

    words = [w for w in normalized.split() if w]
    if not words:
        return 0, ""

    score = 0
    detail = ""

    if any(hint in normalized for hint in WATERMARK_HINTS):
        score += 2
        detail = f"Commercial overlay signal: {text}"
    if "@" in normalized or "http" in normalized or ".com" in normalized or ".id" in normalized:
        score += 2
        if not detail:
            detail = f"Handle/link overlay detected: {text}"
    if PHONE_OVERLAY_RE.search(normalized):
        score += 2
        if not detail:
            detail = f"Phone/contact overlay detected: {text}"
    if len(words) <= 3 and len(normalized) <= 30:
        if not any(word in GENERIC_CONTENT_WORDS for word in words):
            score += 1
            if not detail:
                detail = f"Short repeated overlay candidate: {text}"

    return score, detail


def _evaluate_watermark_texts(texts):
    suspicious_hits = []
    total_score = 0
    best_score = 0
    for text in texts:
        score, detail = _score_watermark_text(text)
        if score <= 0:
            continue
        suspicious_hits.append((score, detail or text))
        total_score += score
        best_score = max(best_score, score)
        if score >= 3:
            return True, detail or f"Suspected creator watermark: {text}", _watermark_confidence(score, total_score)

    if len(suspicious_hits) >= 2 and total_score >= 4:
        suspicious_hits.sort(key=lambda item: item[0], reverse=True)
        details = [item[1] for item in suspicious_hits[:2] if item[1]]
        return True, " | ".join(details) or "Multiple suspicious overlay texts detected.", _watermark_confidence(best_score, total_score, len(suspicious_hits))

    if suspicious_hits:
        return False, "", _clamp_confidence(0.10 + (total_score * 0.045))

    return False, "", 0.0


def detect_creator_watermark_details(cover_url):
    if not _get_ocr():
        return {"status": "unknown", "detail": "RapidOCR is not installed.", "confidence": 0.0}

    normalized_url = str(cover_url or "").strip()
    if normalized_url:
        cached = _cover_watermark_cache.get(normalized_url)
        if cached is not None:
            return dict(cached)

    try:
        from PIL import Image

        resp = requests.get(cover_url, timeout=6)
        if resp.status_code != 200:
            return _cache_cover_watermark_assessment(normalized_url, {"status": "unknown", "detail": "", "confidence": 0.0})

        with Image.open(BytesIO(resp.content)) as raw_image:
            img = _resize_image_for_ocr(raw_image.convert("RGB"))
        detected_texts = _extract_texts_from_image_regions(
            img,
            region_specs=COVER_OCR_REGION_SPECS,
            variant_limit=2,
        )

        if not detected_texts:
            return _cache_cover_watermark_assessment(normalized_url, {"status": "clean", "detail": "", "confidence": 0.0})

        suspected, detail, confidence = _evaluate_watermark_texts(detected_texts)
        return _cache_cover_watermark_assessment(normalized_url, {
            "status": "suspected" if suspected else "clean",
            "detail": detail,
            "confidence": confidence,
        })
    except Exception as e:
        logging.debug(f"Watermark detection error: {e}")
        return _cache_cover_watermark_assessment(normalized_url, {"status": "unknown", "detail": str(e), "confidence": 0.0})


def detect_creator_watermark(cover_url):
    assessment = detect_creator_watermark_details(cover_url)
    return assessment["status"] == "suspected", assessment["detail"]


def analyze_video_watermark_details(video_path):
    if not _get_ocr():
        return {"status": "unknown", "detail": "RapidOCR is not installed.", "confidence": 0.0}

    try:
        import cv2
    except ImportError:
        logging.warning("OpenCV not installed — in-video watermark detection disabled")
        return {"status": "unknown", "detail": "OpenCV is not installed.", "confidence": 0.0}

    try:
        from PIL import Image
    except ImportError:
        return {"status": "unknown", "detail": "Pillow is not installed.", "confidence": 0.0}

    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        return {"status": "unknown", "detail": "Unable to open video for watermark scan.", "confidence": 0.0}

    try:
        frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if frame_count <= 0:
            return {"status": "unknown", "detail": "Video frame count unavailable.", "confidence": 0.0}

        repeated_hits = Counter()
        frame_hits = defaultdict(set)
        detail_by_text = {}
        any_frames_scanned = False

        for index, point in enumerate(FRAME_SAMPLE_POINTS, start=1):
            frame_number = min(max(int(frame_count * point), 0), frame_count - 1)
            cap.set(cv2.CAP_PROP_POS_FRAMES, frame_number)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue

            any_frames_scanned = True
            height, width = frame.shape[:2]
            if height < 40 or width < 40:
                continue

            regions = [
                frame[int(height * 0.68):height, 0:width],
                frame[0:int(height * 0.20), 0:int(width * 0.42)],
                frame[0:int(height * 0.20), int(width * 0.58):width],
                frame[int(height * 0.18):int(height * 0.82), 0:int(width * 0.24)],
                frame[int(height * 0.18):int(height * 0.82), int(width * 0.76):width],
                frame[int(height * 0.34):int(height * 0.70), int(width * 0.10):int(width * 0.90)],
            ]
            frame_scores = {}
            frame_details = {}

            for region in regions:
                if region.size == 0:
                    continue
                rgb_region = cv2.cvtColor(region, cv2.COLOR_BGR2RGB)
                texts = _extract_ocr_texts(Image.fromarray(rgb_region))
                for text in texts:
                    normalized = _canonical_text(text)
                    if not normalized:
                        continue
                    score, detail = _score_watermark_text(text)
                    if score <= 0:
                        continue
                    if score >= 5:
                        return {
                            "status": "suspected",
                            "detail": detail or text,
                            "confidence": _watermark_confidence(score, score),
                        }
                    if score > frame_scores.get(normalized, 0):
                        frame_scores[normalized] = score
                        frame_details[normalized] = detail or text

            for normalized, score in frame_scores.items():
                repeated_hits[normalized] += score
                frame_hits[normalized].add(index)
                detail_by_text[normalized] = frame_details.get(normalized, normalized)

        if not any_frames_scanned:
            return {"status": "unknown", "detail": "No video frames could be scanned.", "confidence": 0.0}

        if not repeated_hits:
            return {"status": "clean", "detail": "No repeated overlay watermark was detected.", "confidence": 0.0}

        best_text, best_score = max(
            repeated_hits.items(),
            key=lambda item: (len(frame_hits[item[0]]), item[1], len(item[0])),
        )
        distinct_frames = len(frame_hits[best_text])
        if distinct_frames >= 2 and best_score >= 4:
            return {
                "status": "suspected",
                "detail": f"{detail_by_text.get(best_text, best_text)} (repeated across {distinct_frames} frames)",
                "confidence": _watermark_confidence(best_score, best_score, distinct_frames),
            }
        if distinct_frames >= 3:
            return {
                "status": "suspected",
                "detail": f"Repeated overlay text detected across {distinct_frames} sampled frames: {best_text}",
                "confidence": _watermark_confidence(best_score, best_score, distinct_frames),
            }
        if distinct_frames >= 2 or best_score >= 3:
            return {
                "status": "unknown",
                "detail": f"Low-confidence overlay hints detected: {detail_by_text.get(best_text, best_text)}",
                "confidence": _watermark_confidence(best_score, best_score, distinct_frames),
            }

        return {"status": "clean", "detail": "No repeated overlay watermark was detected.", "confidence": 0.0}
    except Exception as e:
        logging.debug(f"Video watermark analysis error: {e}")
        return {"status": "unknown", "detail": f"Video scan failed: {e}", "confidence": 0.0}
    finally:
        cap.release()


def analyze_video_watermark(video_path):
    assessment = analyze_video_watermark_details(video_path)
    return assessment["status"], assessment["detail"]


def compute_video_phashes(video_path, sample_points=VIDEO_SIGNATURE_SAMPLE_POINTS):
    try:
        import cv2
        import numpy as np
    except ImportError:
        return []

    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        return []

    try:
        frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if frame_count <= 0:
            return []

        hashes = []
        seen = set()
        for point in sample_points:
            frame_number = min(max(int(frame_count * point), 0), frame_count - 1)
            cap.set(cv2.CAP_PROP_POS_FRAMES, frame_number)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue

            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            if float(gray.std()) < 6:
                continue

            signatures = {"full": _hash_grayscale_frame(gray, cv2, np)}
            center_crop = _center_crop_gray_frame(gray)
            if center_crop is not None and float(center_crop.std()) >= 4:
                signatures["center"] = _hash_grayscale_frame(center_crop, cv2, np)

            for variant, signature in signatures.items():
                labeled_signature = f"{variant}:{signature}"
                if labeled_signature in seen:
                    continue
                seen.add(labeled_signature)
                hashes.append(labeled_signature)
        return hashes
    except Exception as e:
        logging.debug(f"Video signature generation error: {e}")
        return []
    finally:
        cap.release()


def _hex_hamming_distance(left_hex, right_hex):
    try:
        _, left_value_hex = _split_video_signature(left_hex)
        _, right_value_hex = _split_video_signature(right_hex)
        if not left_value_hex or not right_value_hex:
            return 64
        width = max(len(left_value_hex), len(right_value_hex), 16)
        left_value = int(left_value_hex.zfill(width), 16)
        right_value = int(right_value_hex.zfill(width), 16)
    except ValueError:
        return 64
    return (left_value ^ right_value).bit_count()


def compare_video_phash_sets(candidate_hashes, reference_hashes, max_distance=DEFAULT_DUPLICATE_HASH_DISTANCE, min_matches=DEFAULT_DUPLICATE_MIN_MATCHES):
    candidate = []
    for item in (candidate_hashes or []):
        variant, value = _split_video_signature(item)
        if value:
            candidate.append((variant, value))

    reference = []
    for item in (reference_hashes or []):
        variant, value = _split_video_signature(item)
        if value:
            reference.append((variant, value))

    if not candidate or not reference:
        return False, {}

    distances = []
    match_records = []
    used_reference_indexes = set()
    for cand_variant, cand_value in candidate:
        best_distance = None
        best_index = None
        best_record = None
        for idx, other in enumerate(reference):
            if idx in used_reference_indexes:
                continue
            ref_variant, ref_value = other
            raw_distance = _hex_hamming_distance(cand_value, ref_value)
            penalty = _signature_variant_penalty(cand_variant, ref_variant)
            distance = raw_distance + penalty
            if best_distance is None or distance < best_distance:
                best_distance = distance
                best_index = idx
                best_record = {
                    "candidate_variant": cand_variant,
                    "reference_variant": ref_variant,
                    "raw_distance": raw_distance,
                    "variant_penalty": penalty,
                    "effective_distance": distance,
                }
        if best_distance is None:
            continue
        distances.append(best_distance)
        if best_record is not None:
            match_records.append(best_record)
        used_reference_indexes.add(best_index)

    if not distances:
        return False, {}

    required_matches = min(len(candidate), len(reference), max(1, int(min_matches)))
    qualifying = [distance for distance in distances if distance <= max_distance]
    average_distance = round(sum(sorted(distances)[:required_matches]) / required_matches, 2)
    matched_frames = len(qualifying)
    is_duplicate = matched_frames >= required_matches and average_distance <= max_distance
    best_match = min(
        match_records,
        key=lambda record: (
            record["effective_distance"],
            record["raw_distance"],
            record["variant_penalty"],
        ),
    ) if match_records else {}
    return is_duplicate, {
        "matched_frames": matched_frames,
        "required_matches": required_matches,
        "average_distance": average_distance,
        "best_distance": min(distances),
        "candidate_signatures": len(candidate),
        "reference_signatures": len(reference),
        "best_candidate_variant": best_match.get("candidate_variant", ""),
        "best_reference_variant": best_match.get("reference_variant", ""),
    }


def move_file_to_quarantine(file_path, quarantine_root=None, reason_slug="review"):
    source_path = os.path.abspath(str(file_path or "").strip())
    if not source_path or not os.path.exists(source_path):
        return ""

    if quarantine_root:
        root_dir = os.path.abspath(quarantine_root)
    else:
        root_dir = os.path.join(os.path.dirname(source_path), "_quarantine")

    safe_slug = re.sub(r"[^a-z0-9_-]+", "-", str(reason_slug or "review").strip().lower()).strip("-") or "review"
    dated_dir = os.path.join(root_dir, time.strftime("%Y-%m-%d"))
    os.makedirs(dated_dir, exist_ok=True)

    base_name = os.path.basename(source_path)
    stem, ext = os.path.splitext(base_name)
    target_name = f"{stem}__{safe_slug}{ext}"
    target_path = os.path.join(dated_dir, target_name)
    suffix = 2
    while os.path.exists(target_path):
        target_name = f"{stem}__{safe_slug}-{suffix}{ext}"
        target_path = os.path.join(dated_dir, target_name)
        suffix += 1

    try:
        shutil.move(source_path, target_path)
    except Exception as e:
        logging.debug(f"Quarantine move failed: {e}")
        return ""
    return target_path


def format_number(n):
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def check_video_eligibility(video_data):
    play_count = video_data.get("play_count", 0)
    digg_count = video_data.get("digg_count", 0)

    author = video_data.get("author", {})
    if isinstance(author, dict):
        author_name = author.get("unique_id", "unknown")
        follower_count = author.get("followers", 0) or author.get("follower_count", 0)
    else:
        author_name = str(author)
        follower_count = 0

    stats = (
        f"Views: {format_number(play_count)} | Likes: {format_number(digg_count)} "
        f"| Followers: {format_number(follower_count)} | @{author_name}"
    )

    if play_count > MAX_VIEWS:
        return False, f"Views too high ({format_number(play_count)} > {format_number(MAX_VIEWS)})", stats
    if digg_count > MAX_LIKES:
        return False, f"Likes too high ({format_number(digg_count)} > {format_number(MAX_LIKES)})", stats
    if follower_count > MAX_FOLLOWERS:
        return False, f"Followers too high ({format_number(follower_count)} > {format_number(MAX_FOLLOWERS)})", stats

    return True, "OK", stats


def fetch_tiktok_metadata(tiktok_url):
    canonical_url = normalize_tiktok_video_url(tiktok_url) or str(tiktok_url or "").strip()
    api_url = "https://www.tikwm.com/api/"
    headers = _provider_headers()
    response = requests.post(api_url, data={"url": canonical_url, "hd": 1}, headers=headers, timeout=30)
    response.raise_for_status()
    data = response.json()
    if data.get("code") != 0 or "data" not in data:
        raise ValueError(f"Metadata API error: {data.get('msg', 'Unknown error')}")
    return data["data"]


def build_download_plan(video_data, prefer_hd=False, allow_watermarked_fallback=False):
    nwm_url = video_data.get("play")
    hd_url = video_data.get("hdplay")
    wm_url = video_data.get("wmplay")
    stream_type = "clean"
    quality = "hd" if prefer_hd else "h264"

    if prefer_hd:
        clean_url = hd_url or nwm_url
        quality = "hd" if hd_url else "h264"
    else:
        clean_url = nwm_url or hd_url
        quality = "h264" if nwm_url else "hd"

    download_url = clean_url
    if not download_url and wm_url and allow_watermarked_fallback:
        download_url = wm_url
        stream_type = "provider_watermarked"
        quality = "wm"

    failure_code = ""
    if not download_url:
        failure_code = "provider_only_watermarked_stream" if wm_url else "no_clean_download_url"

    return {
        "download_url": download_url,
        "quality": quality,
        "stream_type": stream_type,
        "clean_available": bool(clean_url),
        "fallback_available": bool(wm_url),
        "failure_code": failure_code,
    }


def inspect_tiktok_candidate(tiktok_url, prefer_hd=False):
    canonical_url = normalize_tiktok_video_url(tiktok_url) or str(tiktok_url or "").strip()
    try:
        video_data = fetch_tiktok_metadata(canonical_url)
    except requests.exceptions.Timeout:
        return CandidateInspection(url=canonical_url, success=False, reason="Timeout while inspecting metadata.")
    except requests.exceptions.RequestException as e:
        return CandidateInspection(url=canonical_url, success=False, reason=f"Network error during metadata inspection: {e}")
    except Exception as e:
        return CandidateInspection(url=canonical_url, success=False, reason=str(e))

    eligible, reason, stats = check_video_eligibility(video_data)
    plan = build_download_plan(video_data, prefer_hd=prefer_hd, allow_watermarked_fallback=False)
    cover_watermark_status = "unknown"
    cover_watermark_detail = ""
    cover_watermark_confidence = 0.0
    cover_url = video_data.get("cover", "")
    if cover_url:
        cover_assessment = detect_creator_watermark_details(cover_url)
        cover_watermark_status = cover_assessment["status"]
        cover_watermark_detail = cover_assessment["detail"]
        cover_watermark_confidence = cover_assessment["confidence"]
        if cover_watermark_status == "suspected":
            eligible = False
            reason = cover_watermark_detail or "Cover watermark suspected."

    play_count = max(0, int(video_data.get("play_count", 0) or 0))
    digg_count = max(0, int(video_data.get("digg_count", 0) or 0))
    author = video_data.get("author", {})
    if isinstance(author, dict):
        author_name = str(author.get("unique_id") or author.get("nickname") or author.get("id") or "unknown")
        follower_count = max(0, int(author.get("followers", 0) or author.get("follower_count", 0) or 0))
        author_key = str(author.get("unique_id") or author.get("id") or author.get("sec_uid") or author_name).strip().lower()
    else:
        author_name = str(author or "unknown")
        follower_count = 0
        author_key = author_name.strip().lower()

    score = 0
    if eligible:
        score += 40
    else:
        score -= 500

    if plan["clean_available"]:
        score += 140
    elif plan["fallback_available"]:
        score += 35
    else:
        score -= 150

    if prefer_hd and video_data.get("hdplay"):
        score += 10
    if not prefer_hd and video_data.get("play"):
        score += 10

    score -= int(cover_watermark_confidence * 70)
    score += max(0, int((1 - min(play_count / MAX_VIEWS, 1)) * 25))
    score += max(0, int((1 - min(digg_count / MAX_LIKES, 1)) * 20))
    score += max(0, int((1 - min(follower_count / MAX_FOLLOWERS, 1)) * 20))

    if plan["fallback_available"] and not plan["clean_available"]:
        reason = "Provider only offers a watermarked fallback stream."

    return CandidateInspection(
        url=canonical_url,
        success=True,
        eligible=eligible,
        score=score,
        reason=reason,
        stats=stats,
        clean_available=plan["clean_available"],
        fallback_available=plan["fallback_available"],
        quality=plan["quality"],
        stream_type=plan["stream_type"],
        video_data=video_data,
        watermark_status=cover_watermark_status,
        watermark_detail=cover_watermark_detail,
        watermark_confidence=cover_watermark_confidence,
        cover_url=cover_url,
        author_key=author_key,
        author_name=author_name,
    )


def download_tiktok_video(
    tiktok_url,
    output_dir="downloads",
    prefer_hd=False,
    return_info=False,
    allow_watermarked_fallback=False,
    prefetched_video_data=None,
    reuse_existing_file=True,
):
    canonical_url = normalize_tiktok_video_url(tiktok_url) or str(tiktok_url or "").strip()
    try:
        os.makedirs(output_dir, exist_ok=True)

        headers = _provider_headers()
        if prefetched_video_data is None:
            logging.info(f"Fetching metadata for: {canonical_url}")
            video_data = fetch_tiktok_metadata(canonical_url)
        else:
            video_data = prefetched_video_data

        eligible, reason, stats = check_video_eligibility(video_data)
        logging.info(f"Stats: {stats}")
        if not eligible:
            return _finalize(DownloadResult(False, message=reason, source_url=canonical_url), return_info)

        plan = build_download_plan(
            video_data,
            prefer_hd=prefer_hd,
            allow_watermarked_fallback=allow_watermarked_fallback,
        )
        download_url = plan["download_url"]
        quality = plan["quality"]
        stream_type = plan["stream_type"]
        failure_code = plan["failure_code"]

        if not download_url:
            detail = (
                "Downloader provider only exposed a watermarked stream."
                if failure_code == "provider_only_watermarked_stream"
                else "Provider did not return any downloadable stream."
            )
            return _finalize(
                DownloadResult(
                    False,
                    message=(
                        "Provider only returned a watermarked stream."
                        if failure_code == "provider_only_watermarked_stream"
                        else "No downloadable no-watermark URL returned by provider."
                    ),
                    source_url=canonical_url,
                    watermark_status="suspected" if failure_code == "provider_only_watermarked_stream" else "unknown",
                    watermark_detail=detail,
                    watermark_confidence=1.0 if failure_code == "provider_only_watermarked_stream" else 0.0,
                    failure_code=failure_code,
                    stream_type="provider_watermarked" if failure_code == "provider_only_watermarked_stream" else "clean",
                ),
                return_info,
            )

        cover_url = video_data.get("cover", "")
        cover_watermark_hint = ""
        cover_watermark_confidence = 0.0
        if cover_url:
            cover_assessment = detect_creator_watermark_details(cover_url)
            cover_watermark_hint = cover_assessment["detail"] or ""
            cover_watermark_confidence = cover_assessment["confidence"]
            if cover_assessment["status"] == "suspected":
                cover_watermark_hint = cover_watermark_hint or "Cover watermark suspected."
                return _finalize(
                    DownloadResult(
                        False,
                        cover_url=cover_url,
                        message="Cover watermark suspected.",
                        source_url=canonical_url,
                        quality=quality,
                        watermark_status="suspected",
                        watermark_detail=cover_watermark_hint,
                        watermark_confidence=cover_watermark_confidence,
                        failure_code="cover_watermark_suspected",
                        stream_type=stream_type,
                    ),
                    return_info,
                )

        video_title = video_data.get("title", f"tiktok_{int(time.time())}")
        clean_title = re.sub(r'[\\/*?:"<>|\n\r\t]', "", video_title).strip()
        if len(clean_title) > 100:
            clean_title = clean_title[:100].rstrip()
        if not clean_title:
            clean_title = f"tiktok_{int(time.time())}"

        filename = os.path.join(output_dir, f"{clean_title}.mp4")

        if os.path.exists(filename) and reuse_existing_file:
            watermark_assessment = analyze_video_watermark_details(filename)
            watermark_status = watermark_assessment["status"]
            watermark_detail = watermark_assessment["detail"]
            watermark_confidence = watermark_assessment["confidence"]
            video_phashes = compute_video_phashes(filename)
            if stream_type == "provider_watermarked":
                watermark_status = "suspected"
                watermark_detail = watermark_detail or "Downloaded via provider watermarked fallback stream."
                watermark_confidence = max(watermark_confidence, 1.0)
            elif cover_watermark_hint and watermark_status == "unknown":
                watermark_detail = cover_watermark_hint
                watermark_confidence = max(watermark_confidence, cover_watermark_confidence)
            message = f"File already exists: {os.path.basename(filename)}"
            return _finalize(
                DownloadResult(
                    True,
                    filename=filename,
                    cover_url=cover_url,
                    message=message,
                    source_url=canonical_url,
                    quality=quality,
                    watermark_status=watermark_status,
                    watermark_detail=watermark_detail,
                    watermark_confidence=watermark_confidence,
                    stream_type=stream_type,
                    video_phashes=video_phashes,
                    reused_existing_file=True,
                ),
                return_info,
            )
        elif os.path.exists(filename):
            # Keep previous file and generate a fresh output path for this run.
            base_name, ext = os.path.splitext(filename)
            suffix = 2
            candidate = f"{base_name} ({suffix}){ext}"
            while os.path.exists(candidate):
                suffix += 1
                candidate = f"{base_name} ({suffix}){ext}"
            filename = candidate

        logging.info(f"Downloading: {filename}")
        vid_response = requests.get(download_url, stream=True, headers=headers, timeout=60)
        vid_response.raise_for_status()

        with open(filename, "wb") as f:
            for chunk in vid_response.iter_content(chunk_size=65536):
                if chunk:
                    f.write(chunk)

        file_size = os.path.getsize(filename)
        if file_size < 10240:
            os.remove(filename)
            return _finalize(DownloadResult(False, message="Downloaded file is too small and was discarded.", source_url=canonical_url), return_info)

        watermark_assessment = analyze_video_watermark_details(filename)
        watermark_status = watermark_assessment["status"]
        watermark_detail = watermark_assessment["detail"]
        watermark_confidence = watermark_assessment["confidence"]
        video_phashes = compute_video_phashes(filename)
        if stream_type == "provider_watermarked":
            watermark_status = "suspected"
            if watermark_detail:
                watermark_detail = f"Downloaded via provider watermarked fallback stream. {watermark_detail}"
            else:
                watermark_detail = "Downloaded via provider watermarked fallback stream."
            watermark_confidence = max(watermark_confidence, 1.0)
        elif cover_watermark_hint and watermark_status == "unknown":
            watermark_detail = cover_watermark_hint
            watermark_confidence = max(watermark_confidence, cover_watermark_confidence)
        watermark_label = {
            "clean": "WM:CLEAN",
            "suspected": "WM:SUSPECTED",
            "unknown": "WM:UNKNOWN",
        }.get(watermark_status, "WM:UNKNOWN")
        message = f"Downloaded {os.path.basename(filename)} ({round(file_size / 1024 / 1024, 1)} MB, {quality.upper()}, {watermark_label})"
        logging.info(message)
        return _finalize(
            DownloadResult(
                True,
                filename=filename,
                cover_url=cover_url,
                message=message,
                source_url=canonical_url,
                quality=quality,
                watermark_status=watermark_status,
                watermark_detail=watermark_detail,
                watermark_confidence=watermark_confidence,
                stream_type=stream_type,
                video_phashes=video_phashes,
            ),
            return_info,
        )
    except requests.exceptions.Timeout:
        message = f"Timeout while downloading metadata/video for: {canonical_url}"
        logging.error(message)
        return _finalize(DownloadResult(False, message=message, source_url=canonical_url), return_info)
    except requests.exceptions.RequestException as e:
        message = f"Network error: {e}"
        logging.error(message)
        return _finalize(DownloadResult(False, message=message, source_url=canonical_url), return_info)
    except ValueError as e:
        message = str(e)
        logging.error(message)
        return _finalize(DownloadResult(False, message=message, source_url=canonical_url), return_info)
    except Exception as e:
        message = f"Unexpected error: {e}"
        logging.error(message)
        return _finalize(DownloadResult(False, message=message, source_url=canonical_url), return_info)
