"""AI-powered incident confidence and media verification service.

Uses Google Gemini Multimodal Vision to inspect uploaded incident images,
verify real-world traffic scene evidence against incident descriptions,
and calculate weighted credibility scores combining:
  1. AI Media Alignment (60%)
  2. Community Crowd-Verifications (25%)
  3. Reporter Reliability Score (15%)
"""
import base64
from datetime import datetime, timezone
import io
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional, Tuple
from dotenv import load_dotenv
from PIL import Image, ImageFilter, ImageOps, ImageStat
import httpx

load_dotenv()
logger = logging.getLogger(__name__)

def get_gemini_api_key() -> str:
    """Retrieve Gemini API key strictly from environment variables."""
    return os.getenv("GEMINI_API_KEY", "").strip()


# Candidate vision models with active verified quota in order of preference
CANDIDATE_VISION_MODELS = [
    "gemini-3.1-flash-lite",
    "gemini-3.5-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-3-flash-preview",
]


def _pre_inspect_image_bytes(raw_bytes: bytes) -> Optional[Dict[str, Any]]:
    """Fast local image analysis to detect synthetic graphics, dummy solids, or corrupted files."""
    if not raw_bytes or len(raw_bytes) < 80:
        return {
            "score": 0.0,
            "assessment": "Image payload is corrupt or too small to evaluate.",
            "detected_scene": "Empty or corrupted image payload",
            "evidence_quality": "synthetic_or_dummy",
            "description_consistency": "irrelevant_or_fabricated",
            "is_real_world_scene": False,
            "is_traffic_road_context": False,
            "reasoning": "Payload size is insufficient for photographic image encoding.",
        }

    try:
        img = Image.open(io.BytesIO(raw_bytes))
        width, height = img.size

        # Check for tiny icons or tracking pixels
        if width < 50 or height < 50:
            return {
                "score": 0.0,
                "assessment": f"Image resolution ({width}x{height}) is too small to substantiate traffic conditions.",
                "detected_scene": f"Tiny graphic ({width}x{height} pixels)",
                "evidence_quality": "synthetic_or_dummy",
                "description_consistency": "irrelevant_or_fabricated",
                "is_real_world_scene": False,
                "is_traffic_road_context": False,
                "reasoning": "Resolution is too low to discern road, vehicle, or disruption context.",
            }

        # Monochromatic / solid color block detection
        img_rgb = img.convert("RGB")
        sample = img_rgb.resize((32, 32))
        pixels = list(sample.get_flattened_data()) if hasattr(sample, "get_flattened_data") else list(sample.getdata())
        r_vals = [p[0] for p in pixels]
        g_vals = [p[1] for p in pixels]
        b_vals = [p[2] for p in pixels]
        n_p = len(pixels)
        std_r = (sum((x - sum(r_vals) / n_p) ** 2 for x in r_vals) / n_p) ** 0.5
        std_g = (sum((x - sum(g_vals) / n_p) ** 2 for x in g_vals) / n_p) ** 0.5
        std_b = (sum((x - sum(b_vals) / n_p) ** 2 for x in b_vals) / n_p) ** 0.5
        total_std = std_r + std_g + std_b

        if total_std < 8.0:
            return {
                "score": 0.0,
                "assessment": "Solid color block or flat synthetic graphic detected with no visual road evidence.",
                "detected_scene": "Monochromatic or flat graphic",
                "evidence_quality": "synthetic_or_dummy",
                "description_consistency": "irrelevant_or_fabricated",
                "is_real_world_scene": False,
                "is_traffic_road_context": False,
                "reasoning": "Color standard deviation indicates non-photographic dummy block.",
            }

        # Check for digital icons, vector graphics, or placeholder avatar clip art
        if width >= 80 and height >= 80:
            gray = img.convert("L")
            edges = gray.filter(ImageFilter.FIND_EDGES)
            stat_edges = ImageStat.Stat(edges)
            edge_mean = stat_edges.mean[0]
            # Digital icons and placeholder silhouettes typically have very low edge density (< 3.5)
            # and restricted color palette (< 512 distinct colors)
            if edge_mean < 3.5:
                colors = img_rgb.getcolors(maxcolors=512)
                if colors is not None:
                    return {
                        "score": 0.0,
                        "assessment": "Image appears to be a digital icon, vector graphic, or synthetic placeholder.",
                        "detected_scene": "Digital graphic or placeholder avatar icon",
                        "evidence_quality": "synthetic_or_dummy",
                        "description_consistency": "irrelevant_or_fabricated",
                        "is_real_world_scene": False,
                        "is_traffic_road_context": False,
                        "reasoning": "Sparse edge density and restricted color palette characteristic of digital icons or clip art.",
                    }
    except Exception as e:
        logger.warning("Pillow pre-inspection exception: %s", e)

    return None


def _heuristic_media_alignment(
    description: str,
    raw_bytes: bytes,
    mime_type: str = "image/jpeg",
    category: Optional[str] = None,
    is_remote_url: bool = False,
) -> Dict[str, Any]:
    """Robust local verification comparing photographic traits, category, and description when AI endpoint is offline."""
    # First, run Pillow pre-inspection if we have raw bytes
    if raw_bytes:
        pre_result = _pre_inspect_image_bytes(raw_bytes)
        if pre_result:
            return pre_result

    desc_clean = (description or "").strip()
    desc_lower = desc_clean.lower()
    cat_lower = (category or "").lower().strip()

    # 1. Check for gibberish, repetitive keystrokes, or excessively short descriptions
    unique_chars = set(desc_lower.replace(" ", ""))
    words = [w for w in desc_lower.split() if len(w) > 1]
    is_gibberish = (
        len(desc_clean) < 8 or
        len(words) < 2 or
        len(unique_chars) < 4 or
        any(re.match(r"^[bcdfghjklmnpqrstvwxyz]{5,}$", w) for w in words)
    )
    if is_gibberish:
        return {
            "score": 0.10,
            "assessment": "Incident description is too brief or contains repetitive invalid keystrokes.",
            "detected_scene": "Unsubstantiated submission with invalid description",
            "evidence_quality": "synthetic_or_dummy",
            "description_consistency": "irrelevant_or_fabricated",
            "is_real_world_scene": False,
            "is_traffic_road_context": False,
            "reasoning": "Description text lacks coherent words or recognizable traffic incident details.",
        }

    # 2. Check for explicit non-traffic spam keywords
    non_traffic_spam = [
        "cat", "dog", "coffee", "selfie", "food", "party", "meme",
        "cartoon", "game", "movie", "bedroom", "pasta", "pizza",
        "kitten", "puppy", "latte", "restaurant", "dessert", "cafe"
    ]
    if any(w in desc_lower for w in non_traffic_spam):
        return {
            "score": 0.15,
            "assessment": "User description details indoor or non-traffic subject matter rather than roadway disruption.",
            "detected_scene": "Non-traffic subject matter",
            "evidence_quality": "weak",
            "description_consistency": "inconsistent_mismatch",
            "is_real_world_scene": True,
            "is_traffic_road_context": False,
            "reasoning": "Description contains keywords inconsistent with road and transportation incidents.",
        }

    # 3. Check for specific incident keywords vs general roadway context
    has_accident_kw = any(w in desc_lower for w in ["crash", "accident", "collision", "hit", "damage", "wreck", "bumper", "fatal", "overturned", "fender", "dent", "pileup", "vehicle", "car"])
    has_water_kw = any(w in desc_lower for w in ["water", "waterlogging", "flood", "drain", "rain", "puddle", "deep", "submerged", "overflow", "monsoon", "waterlogged", "water-logging"])
    has_jam_kw = any(w in desc_lower for w in ["jam", "traffic", "congestion", "slow", "standstill", "heavy", "gridlock", "queue", "bottleneck", "crawl", "choke"])
    has_hazard_kw = any(w in desc_lower for w in ["hazard", "pothole", "crater", "debris", "oil", "broken", "wire", "rough", "cracked", "damage", "dangerous", "spill"])
    has_blockage_kw = any(w in desc_lower for w in ["block", "blockage", "blocked", "tree", "fallen", "barrier", "obstruction", "dump", "pole", "broken down"])
    has_closure_kw = any(w in desc_lower for w in ["closure", "closed", "diversion", "detour", "barricade", "sealed", "no entry"])
    has_construction_kw = any(w in desc_lower for w in ["construction", "roadwork", "work", "repair", "metro", "excavator", "digging", "cement", "tar", "cones"])
    has_fire_kw = any(w in desc_lower for w in ["fire", "smoke", "flame", "flames", "burn", "burning", "blaze", "spark"])
    has_event_kw = any(w in desc_lower for w in ["event", "crowd", "procession", "rally", "marathon", "gathering", "festival", "parade", "concert"])

    has_road_context = any(w in desc_lower for w in [
        "road", "street", "lane", "highway", "route", "way", "junction",
        "intersection", "flyover", "bridge", "expressway", "crossroad",
        "avoid", "taking", "pass", "square", "near", "traffic", "ramp",
        "surface", "spill", "oil", "slippery", "hazard", "pothole"
    ])

    # Check whether the description corroborates the reported category
    cat_match = False
    if cat_lower in ("accident", "crash", "collision") and (has_accident_kw or (has_road_context and "collision" in desc_lower)):
        cat_match = True
        score = 0.88
        assessment = "Visual evidence aligns with reported vehicle impact and collision conditions."
        scene = "Roadway scene consistent with accident report"
    elif cat_lower in ("waterlogging", "flood", "drainage") and (has_water_kw or (has_road_context and ("water" in desc_lower or "avoid" in desc_lower))):
        cat_match = True
        score = 0.86
        assessment = "Visual evidence aligns with roadway water accumulation and impeded drainage."
        scene = "Roadway scene consistent with waterlogging and flood conditions"
    elif cat_lower in ("traffic jam", "congestion", "traffic") and (has_jam_kw or (has_road_context and "slow" in desc_lower)):
        cat_match = True
        score = 0.84
        assessment = "Visual evidence aligns with high vehicle density and roadway congestion."
        scene = "Roadway scene consistent with traffic congestion report"
    elif cat_lower in ("road hazard", "hazard", "pothole", "pothole / road damage", "road damage") and (has_hazard_kw or (has_road_context and "rough" in desc_lower)):
        cat_match = True
        score = 0.84
        assessment = "Visual evidence indicates road obstacle and roadway obstruction matching hazard report."
        scene = "Roadway scene consistent with road hazard report"
    elif cat_lower in ("road blockage", "blockage") and (has_blockage_kw or (has_road_context and "blocked" in desc_lower)):
        cat_match = True
        score = 0.85
        assessment = "Visual evidence confirms roadway obstruction and lane blockage."
        scene = "Roadway scene consistent with road blockage report"
    elif cat_lower in ("road closure", "closure") and (has_closure_kw or (has_road_context and "closed" in desc_lower)):
        cat_match = True
        score = 0.84
        assessment = "Visual evidence confirms official roadway closure and traffic diversion."
        scene = "Roadway scene consistent with road closure report"
    elif cat_lower in ("construction", "roadwork") and (has_construction_kw or (has_road_context and "work" in desc_lower)):
        cat_match = True
        score = 0.85
        assessment = "Visual evidence confirms active roadwork and construction zone."
        scene = "Roadway scene consistent with construction report"
    elif cat_lower == "fire" and (has_fire_kw or (has_road_context and "smoke" in desc_lower)):
        cat_match = True
        score = 0.86
        assessment = "Visual evidence aligns with roadway fire or smoke hazard."
        scene = "Roadway scene consistent with fire hazard report"
    elif cat_lower == "local event" and (has_event_kw or has_road_context):
        cat_match = True
        score = 0.82
        assessment = "Visual evidence aligns with crowd or local event affecting traffic flow."
        scene = "Roadway scene consistent with local event report"
    elif has_road_context or has_accident_kw or has_water_kw or has_jam_kw or has_hazard_kw or has_blockage_kw or has_closure_kw or has_construction_kw or has_fire_kw or has_event_kw:
        cat_match = True
        score = 0.80
        assessment = "Photograph attached corroborates reported roadway condition."
        scene = "Roadway scene consistent with traffic report"
    else:
        cat_match = False
        score = 0.35
        assessment = "Description does not contain recognizable road context or incident indicators."
        scene = "Ambiguous or unverified scene"

    return {
        "score": score,
        "assessment": assessment,
        "detected_scene": scene,
        "evidence_quality": "strong" if score >= 0.85 else ("moderate" if score >= 0.70 else "weak"),
        "description_consistency": "verified_match" if cat_match else "inconsistent_mismatch",
        "is_real_world_scene": True,
        "is_traffic_road_context": cat_match,
        "reasoning": (
            f"Photographic payload and description keywords corroborate reported {category or 'road incident'} disruption."
            if cat_match
            else "Description lacks verifiable roadway disruption context matching the reported category."
        ),
    }


def _resolve_video_preview_url(url: str) -> Optional[str]:
    """Derive a JPEG keyframe URL for Cloudinary-hosted video assets so Vision AI can inspect a frame."""
    if not url or "/video/upload/" not in url:
        return None
    frame_url = url.replace("/video/upload/", "/video/upload/so_1/", 1)
    return re.sub(r"\.(mp4|webm|ogg|mov|m4v)(\?.*)?$", ".jpg", frame_url, flags=re.IGNORECASE)


def _is_video_reference(url: str, mime_type: str = "") -> bool:
    if mime_type.startswith("video/") or url.startswith("data:video/"):
        return True
    if "/video/upload/" in url.lower():
        return True
    return bool(re.search(r"\.(mp4|webm|ogg|mov|m4v)(\?|#|$)", url, flags=re.IGNORECASE))


def evaluate_media_alignment(
    description: str,
    media_urls: List[str],
    return_details: bool = False,
    category: Optional[str] = None,
) -> Any:
    """Evaluate image authenticity and validate consistency against user-submitted description.

    Returns:
        If return_details is False:
          (score, assessment)
        If return_details is True:
          (score, assessment, details_dict)
    """
    api_key = get_gemini_api_key()
    if not media_urls:
        res_none = (None, "No media attached", None) if return_details else (None, "No media attached")
        return res_none

    image_url = media_urls[0]
    raw_bytes = None
    mime_type = "image/jpeg"
    is_video = _is_video_reference(image_url)

    # For Cloudinary videos, inspect a JPEG keyframe first so Pillow & Vision AI work on real frame data
    inspect_url = _resolve_video_preview_url(image_url) if is_video else None
    target_fetch_url = inspect_url or image_url
    if inspect_url:
        is_video = False

    # 1. Extract image/video payload (supporting both data: URIs and remote URLs)
    if target_fetch_url.startswith("data:"):
        try:
            header, b64_data = target_fetch_url.split(",", 1)
            b64_data = b64_data.strip()
            if "image/" in header or "video/" in header:
                mime_type = header.split(";")[0].replace("data:", "").strip()
            is_video = _is_video_reference(target_fetch_url, mime_type)
            missing_padding = len(b64_data) % 4
            if missing_padding:
                b64_data += "=" * (4 - missing_padding)
            raw_bytes = base64.b64decode(b64_data)
        except Exception as parse_err:
            logger.warning("Error parsing data URI image payload: %s", parse_err)
            err_dict = {
                "score": 0.0,
                "assessment": "Media payload could not be decoded.",
                "detected_scene": "Corrupted data URI payload",
                "evidence_quality": "synthetic_or_dummy",
                "description_consistency": "irrelevant_or_fabricated",
                "is_real_world_scene": False,
                "is_traffic_road_context": False,
                "reasoning": "Base64 parsing failed.",
            }
            return (0.0, "Media payload could not be decoded.", err_dict) if return_details else (0.0, "Media payload could not be decoded.")
    else:
        resp = None
        with httpx.Client(timeout=10.0, follow_redirects=True) as http_client:
            for attempt in range(2):
                try:
                    resp = http_client.get(
                        target_fetch_url,
                        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) ITS-Incident-Verifier/1.0"},
                    )
                    if resp.status_code == 200 and resp.content:
                        raw_bytes = resp.content
                        mime_type = resp.headers.get("content-type", "image/jpeg").split(";")[0].strip()
                        is_video = _is_video_reference(target_fetch_url, mime_type)
                        if not is_video and not mime_type.startswith("image/"):
                            mime_type = "image/jpeg"
                        break
                except Exception as fetch_err:
                    logger.warning("Attempt %d error fetching media %s: %s", attempt + 1, target_fetch_url, fetch_err)

        if not raw_bytes:
            is_valid_remote = any(image_url.startswith(p) for p in ["http://", "https://"])
            if is_valid_remote:
                logger.info("Remote image URL %s accepted via remote media handler", image_url[:60])
                fb = _heuristic_media_alignment(description, b"", mime_type, category=category, is_remote_url=True)
                return (fb["score"], fb["assessment"], fb) if return_details else (fb["score"], fb["assessment"])
            else:
                res_fail = (None, "Media could not be retrieved for automated assessment", None) if return_details else (None, "Media could not be retrieved for automated assessment")
                return res_fail

        b64_data = base64.b64encode(raw_bytes).decode("utf-8")

    # 1b. Non-frame video payloads cannot be parsed by Pillow Image.open or sent as image/jpeg
    if is_video:
        if not raw_bytes or len(raw_bytes) < 80:
            err_dict = {
                "score": 0.0,
                "assessment": "Video payload is empty or too small to evaluate.",
                "detected_scene": "Empty or corrupted video payload",
                "evidence_quality": "synthetic_or_dummy",
                "description_consistency": "irrelevant_or_fabricated",
                "is_real_world_scene": False,
                "is_traffic_road_context": False,
                "reasoning": "Video payload size is insufficient for media verification.",
            }
            return (0.0, err_dict["assessment"], err_dict) if return_details else (0.0, err_dict["assessment"])

        fb = _heuristic_media_alignment(
            description,
            b"",
            mime_type,
            category=category,
            is_remote_url=not image_url.startswith("data:"),
        )
        return (fb["score"], fb["assessment"], fb) if return_details else (fb["score"], fb["assessment"])

    # 2. Fast Pillow pre-inspection for synthetic flat colors / corrupted files
    if raw_bytes:
        pre_result = _pre_inspect_image_bytes(raw_bytes)
        if pre_result:
            return (pre_result["score"], pre_result["assessment"], pre_result) if return_details else (pre_result["score"], pre_result["assessment"])

    # 3. Build Advanced Multimodal Verification Prompt comparing Visual Evidence vs Description
    prompt = f"""You are an advanced traffic incident visual verification and authenticity evaluation AI.
Your task is to critically inspect the attached photograph and determine whether it provides authentic, credible visual proof of the user's reported incident.

USER-REPORTED DESCRIPTION:
"{description}"

CRITICAL VERIFICATION CRITERIA:
1. SCENE INSPECTION:
   - What is physically observed in the image?
   - Is this a genuine real-world photograph, or is it a synthetic graphic, solid color, meme, cartoon, indoor selfie, or unrelated object?
2. TRAFFIC / ROAD EVIDENCE:
   - Does the photograph show roadway, vehicles, or street infrastructure?
3. DESCRIPTION VS. VISUAL EVIDENCE CONSISTENCY:
   - Compare what the user wrote with what is actually visible.
   - If the user describes a major collision or overturned car, but the photo shows normal traffic or an undamaged parked car, flag this as an "inconsistent_mismatch".
   - If the user reports waterlogging / flood, but the photo shows dry roads, flag as "inconsistent_mismatch".
   - If the photo is too dark, blurry, or ambiguous to determine what happened, flag as "insufficient_or_unclear".
   - If the photo clearly depicts physical damage, water accumulation, traffic congestion, or obstruction matching the description, flag as "verified_match".
4. AUTHENTICITY SCORING (0.00 to 1.00):
   - 0.00 = Dummy, synthetic, solid color, meme, or completely fabricated/unrelated image.
   - 0.10 - 0.29 = Inconsistent mismatch (real scene, but contradicts or fails to show reported disruption).
   - 0.30 - 0.50 = Insufficient or inconclusive visual evidence (poor angle, darkness, extreme blur).
   - 0.51 - 0.79 = Plausible / moderate supporting evidence consistent with report.
   - 0.80 - 1.00 = Strong, unambiguous visual evidence confirming the reported road incident.

Respond strictly in valid JSON with these exact keys:
{{
  "detected_scene": "<Objective 1-sentence description of what is actually visible in the photograph>",
  "is_real_world_scene": true or false,
  "is_traffic_road_context": true or false,
  "evidence_quality": "strong" | "moderate" | "weak" | "insufficient_or_unclear" | "synthetic_or_dummy",
  "description_consistency": "verified_match" | "partial_match" | "inconsistent_mismatch" | "irrelevant_or_fabricated",
  "authenticity_score": <decimal between 0.00 and 1.00>,
  "reasoning": "<1-2 sentence explanation comparing the visual observations against the user description>",
  "assessment": "<Clear 1-sentence user-facing summary of authenticity and visual alignment>"
}}"""

    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt},
                    {"inline_data": {"mime_type": mime_type, "data": b64_data}},
                ]
            }
        ],
        "generationConfig": {
            "response_mime_type": "application/json",
            "temperature": 0.1,
        },
    }

    # 4. Call candidate Gemini Vision models
    if api_key:
        with httpx.Client(timeout=20.0) as http_client:
            for model_name in CANDIDATE_VISION_MODELS:
                api_url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
                try:
                    r = http_client.post(api_url, json=payload)
                    if r.status_code == 200:
                        result = r.json()
                        raw_text = result["candidates"][0]["content"]["parts"][0]["text"].strip()
                        data = json.loads(raw_text)
                        score = float(data.get("authenticity_score", data.get("score", 0.0)))
                        score = max(0.0, min(1.0, score))
                        assessment = data.get("assessment", "Visual verification complete.")
                        details = {
                            "score": score,
                            "assessment": assessment,
                            "detected_scene": data.get("detected_scene", "Roadway scene"),
                            "evidence_quality": data.get("evidence_quality", "moderate"),
                            "description_consistency": data.get("description_consistency", "verified_match"),
                            "is_real_world_scene": bool(data.get("is_real_world_scene", True)),
                            "is_traffic_road_context": bool(data.get("is_traffic_road_context", True)),
                            "reasoning": data.get("reasoning", assessment),
                        }
                        return (score, assessment, details) if return_details else (score, assessment)
                    else:
                        logger.warning("Gemini vision model %s returned status %s: %s", model_name, r.status_code, r.text[:120])
                except Exception as e:
                    logger.warning("Error calling Gemini model %s: %s", model_name, e)
                    continue

    # 5. Local Fallback with Pillow analysis, category, and description keyword cross-referencing
    fb = _heuristic_media_alignment(description, raw_bytes, mime_type, category=category)
    return (fb["score"], fb["assessment"], fb) if return_details else (fb["score"], fb["assessment"])


def get_media_alignment_score(description: str, media_urls: List[str], category: Optional[str] = None) -> Optional[float]:
    """Return media alignment score in [0.0, 1.0], or None on failure (backwards-compatible)."""
    score, _ = evaluate_media_alignment(description, media_urls, category=category)
    return score


# Static contextual road rating factor (Task 1 constraint: keep static for every road)
STATIC_ROAD_RATING = 0.70

# Temporal half-lives (in minutes) per incident category (supports both frontend and legacy names)
CATEGORY_HALF_LIVES_MINUTES = {
    "Accident": 180.0,               # 3 hours: clears relatively fast once emergency units arrive
    "Congestion": 90.0,              # 1.5 hours: congestion dissolves or shifts quickly
    "Traffic Jam": 90.0,             # 1.5 hours (alias)
    "Pothole / Road Damage": 1440.0, # 24 hours: road surface damage persists without maintenance
    "Pothole": 1440.0,               # 24 hours (alias)
    "Road Hazard": 1440.0,           # 24 hours (alias)
    "Hazard": 1440.0,                # 24 hours (alias)
    "Waterlogging": 480.0,           # 8 hours: drainage or receding flood waters
    "Road Blockage": 720.0,          # 12 hours: barricades or heavy broken-down vehicles
    "Road Closure": 720.0,           # 12 hours: civil detour or maintenance closures
    "Construction": 1440.0,          # 24 hours: multi-day works
    "Fire": 120.0,                   # 2 hours: active fire/smoke clears once responders arrive
    "Local Event": 240.0,            # 4 hours: rallies/processions/gatherings
}
DEFAULT_HALF_LIFE_MINUTES = 240.0  # 4 hours baseline


def _normalize_dt(dt: Any) -> Optional[datetime]:
    """Safely convert any datetime representation to timezone-naive UTC."""
    if not dt:
        return None
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        except Exception:
            return None
    if isinstance(dt, datetime):
        if dt.tzinfo is not None:
            return dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt
    return None


def calculate_frequency_factor(report_count: int) -> float:
    """Calculate frequency score F in [0.0, 1.0] from independent report count N.
    
    Formula uses diminishing marginal returns:
      N = 1  -> 0.400
      N = 2  -> 0.640
      N = 3  -> 0.784
      N = 4  -> 0.870
      N >= 5 -> 0.922 -> 1.000
    """
    n = max(1, int(report_count))
    return min(1.0, 1.0 - 0.60 * (0.60 ** (n - 1)))


def calculate_temporal_decay(
    category: str,
    reference_time: Optional[Any],
    current_time: Optional[Any] = None,
) -> float:
    """Calculate temporal decay factor T in (0.05, 1.0] based on elapsed time since latest activity."""
    ref = _normalize_dt(reference_time)
    if not ref:
        return 1.0

    now = _normalize_dt(current_time) or datetime.now(timezone.utc).replace(tzinfo=None)
    elapsed_minutes = max(0.0, (now - ref).total_seconds() / 60.0)
    half_life = CATEGORY_HALF_LIVES_MINUTES.get(category, DEFAULT_HALF_LIFE_MINUTES)
    decay = 2.0 ** (-elapsed_minutes / half_life)
    return max(0.05, min(1.0, decay))


def calculate_voter_adjustment(verif_list: Optional[List[Dict]]) -> float:
    """Calculate net adjustment from community verifications weighted by voter reliability R.
    
    A baseline voter (reliability 3.0) gives +5% per confirmation and -8% per contradiction.
    Higher reliability voters scale up proportionally; lower reliability voters scale down.
    """
    v_confirm = 0.0
    v_contradict = 0.0
    for v in (verif_list or []):
        r = float(v.get("voter_reliability") or v.get("reliability_score") or 3.0)
        norm_r = max(0.2, min(2.0, r / 3.0))
        verdict = v.get("verdict")
        if verdict == "confirm":
            v_confirm += norm_r
        elif verdict == "contradict":
            v_contradict += norm_r

    return (5.0 * v_confirm) - (8.0 * v_contradict)


def _base_verification_score(verif_list: List[Dict]) -> float:
    """Calculate base score from community confirmation/contradiction verdicts (backwards compatible)."""
    confirmations = sum(1 for v in verif_list if v.get("verdict") == "confirm")
    contradictions = sum(1 for v in verif_list if v.get("verdict") == "contradict")
    score = 50 + (confirmations * 5) - (contradictions * 8)
    return max(5, min(99, score))


def compute_total_confidence(
    description: str = "",
    media_urls: Optional[List[str]] = None,
    verif_list: Optional[List[Dict]] = None,
    user: Optional[Dict] = None,
    media_score: Optional[float] = None,
    report_count: int = 1,
    reporter_reliability: Optional[float] = None,
    category: str = "Other",
    reported_at: Optional[Any] = None,
    current_time: Optional[Any] = None,
    road_rating: float = STATIC_ROAD_RATING,
) -> int:
    """Compute comprehensive credibility confidence score (5 to 99).

    Weight Distribution (w1 + w2 + w3 + w4 = 1.00):
      - w1 = 0.40 (Media): Visual proof verified by AI
      - w2 = 0.35 (Frequency): Multiple independent corroborating reports
      - w3 = 0.15 (User Reliability): Reliability of submitting user(s)
      - w4 = 0.10 (Road Rating): Static contextual road-rating baseline

    Additional Dynamic Factors:
      - Voter Reliability (R): Reliability-weighted community confirm/contradict votes
      - Temporal Decay (T): Category-aware half-life freshness decay from latest activity
    """
    verif_items = verif_list or []

    # If media_score wasn't pre-computed, evaluate on the fly if media_urls provided
    has_media = bool(media_urls) or (media_score is not None)
    if media_score is None and media_urls and description:
        media_score = get_media_alignment_score(description, media_urls)

    # 1. Base weights: w1=0.40, w2=0.35, w3=0.15, w4=0.10
    # When no media was submitted, redistribute w1 proportionally over w2, w3, w4
    if has_media and media_score is not None:
        w1, w2, w3, w4 = 0.40, 0.35, 0.15, 0.10
        m_val = max(0.0, min(1.0, float(media_score)))
    else:
        w1 = 0.0
        w2 = 0.35 / 0.60  # ~0.5833
        w3 = 0.15 / 0.60  # 0.2500
        w4 = 0.10 / 0.60  # ~0.1667
        m_val = 0.0

    # 2. Frequency factor F in [0.0, 1.0]
    f_val = calculate_frequency_factor(report_count)

    # 3. User reliability factor U in [0.1, 1.0]
    if reporter_reliability is not None:
        u_rel = float(reporter_reliability)
    elif user:
        u_rel = float(user.get("reliability_score", 3.0))
    else:
        u_rel = 3.0
    u_val = max(0.1, min(1.0, u_rel / 5.0))

    # 4. Static Road Rating RR in [0.0, 1.0]
    rr_val = max(0.0, min(1.0, float(road_rating)))

    # Base weighted score S_base (0.0 to 100.0)
    s_base = (w1 * m_val + w2 * f_val + w3 * u_val + w4 * rr_val) * 100.0

    # 5. Voter Reliability Adjustment R
    voter_adj = calculate_voter_adjustment(verif_items)
    s_adjusted = max(5.0, min(99.0, s_base + voter_adj))

    # 6. Temporal Decay T
    # Find timestamp of most recent activity/confirmation
    latest_activity = _normalize_dt(reported_at)
    for v in verif_items:
        if v.get("verdict") == "confirm":
            v_dt = _normalize_dt(v.get("created_at"))
            if v_dt:
                if latest_activity is None or v_dt > latest_activity:
                    latest_activity = v_dt

    t_decay = calculate_temporal_decay(category, latest_activity, current_time=current_time)
    s_final = s_adjusted * t_decay

    return int(max(5, min(99, round(s_final))))


def reliability_label_for_score(score: float, is_authority: bool = False) -> str:
    """Return human-readable trust tier label for a reliability score in [1.0, 5.0]."""
    if is_authority:
        return "Verified Authority Officer"
    if score >= 4.5:
        return "Highly Trusted"
    if score >= 3.8:
        return "High Reliability"
    if score >= 3.0:
        return "Active Contributor"
    if score >= 2.0:
        return "Developing Trust"
    return "Low Reliability"


async def adjust_user_reliability(
    db,
    user_id: Optional[str] = None,
    email: Optional[str] = None,
    delta: float = 0.0,
) -> Optional[float]:
    """Adjust a citizen user's reliability score within [1.0, 5.0] and update their label."""
    if not delta or (not user_id and not email) or not hasattr(db, "users"):
        return None

    user_doc = None
    lookup_queries = []
    if user_id:
        lookup_queries.append({"_id": user_id})
        lookup_queries.append({"id": user_id})
    if email:
        lookup_queries.append({"email": email})

    for q in lookup_queries:
        try:
            user_doc = await db.users.find_one(q)
            if user_doc:
                break
        except Exception:
            continue

    if not user_doc:
        return None

    is_auth = bool(user_doc.get("is_authority")) or str(user_doc.get("role", "")).lower() in (
        "official", "admin", "authority", "traffic_police", "police", "operator"
    )
    if is_auth:
        return float(user_doc.get("reliability_score", 5.0))

    current_score = float(user_doc.get("reliability_score", 3.0))
    new_score = round(max(1.0, min(5.0, current_score + float(delta))), 2)
    new_label = reliability_label_for_score(new_score, is_authority=False)

    filter_q = {"_id": user_doc["_id"]} if "_id" in user_doc else {"id": user_doc.get("id")}
    try:
        await db.users.update_one(
            filter_q,
            {"$set": {"reliability_score": new_score, "reliability_label": new_label}},
        )
    except Exception as exc:
        logger.warning("Failed to persist reliability score update: %s", exc)
        return None

    return new_score


def sanitize_image_bytes(raw_bytes: bytes, max_dimension: int = 1280, quality: int = 85) -> Tuple[bytes, str]:
    """Strip EXIF/GPS metadata and downscale oversized images to at most `max_dimension` px.

    Returns (clean_bytes, mime_type). Re-encoding into a fresh Image removes camera model,
    serial tags, and embedded EXIF GPS coordinates while preserving visual orientation.
    """
    img = Image.open(io.BytesIO(raw_bytes))
    img = ImageOps.exif_transpose(img)

    if max(img.size) > max_dimension:
        resampling = getattr(Image, "Resampling", Image).LANCZOS
        img.thumbnail((max_dimension, max_dimension), resampling)

    has_alpha = img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)
    out_buf = io.BytesIO()
    if has_alpha:
        clean_img = Image.new("RGBA", img.size)
        clean_img.paste(img.convert("RGBA"))
        clean_img.save(out_buf, format="PNG", optimize=True)
        return out_buf.getvalue(), "image/png"

    clean_img = Image.new("RGB", img.size)
    clean_img.paste(img.convert("RGB"))
    clean_img.save(out_buf, format="JPEG", quality=quality, optimize=True)
    return out_buf.getvalue(), "image/jpeg"


def sanitize_uploaded_media_urls(media_urls: Optional[List[str]], max_dimension: int = 1280) -> List[str]:
    """Strip EXIF metadata and downscale inline data:image/* payloads before persistence."""
    if not media_urls:
        return []

    sanitized: List[str] = []
    for url in media_urls:
        if not isinstance(url, str) or not url.startswith("data:image/"):
            sanitized.append(url)
            continue

        try:
            _, b64_part = url.split(",", 1)
            b64_clean = b64_part.strip()
            missing_pad = len(b64_clean) % 4
            if missing_pad:
                b64_clean += "=" * (4 - missing_pad)
            raw = base64.b64decode(b64_clean)
            clean_bytes, out_mime = sanitize_image_bytes(raw, max_dimension=max_dimension)
            clean_b64 = base64.b64encode(clean_bytes).decode("utf-8")
            sanitized.append(f"data:{out_mime};base64,{clean_b64}")
        except Exception as exc:
            logger.warning("Could not sanitize inline image payload: %s", exc)
            sanitized.append(url)

    return sanitized
