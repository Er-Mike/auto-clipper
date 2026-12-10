"""Creator / Channel Profiles, ASS BGR/RGB color helpers, shared overlay geometry, and 9:16 Safe-Zone drawing.

Profiles live in `workspace/creator_profiles.json` (protected from workspace/cache cleanup) and overlay
runtime rendering, hook banner, subtitle styling, branding, and audio defaults in-memory without ever
mutating global `config.json` or publishing credentials.
"""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path

PROFILES_FILENAME = "creator_profiles.json"

HOOK_SOURCES: tuple[str, ...] = ("auto", "cover", "hook", "post_title", "custom")
HOOK_POSITIONS: tuple[str, ...] = ("top_safe", "above_seam", "upper_third")
WATERMARK_POSITIONS: tuple[str, ...] = (
    "top_left_safe",
    "top_right_safe",
    "bottom_left_safe",
    "bottom_right_safe",
)

DEFAULT_HOOK_BANNER: dict = {
    "enabled": True,
    "duration_seconds": 3.0,
    "source": "auto",
    "custom_text": "",
    "position": "top_safe",
    "font": "Montserrat ExtraBold",
    "font_size": 58,
    "text_color": "FFFFFF",
    "accent_color": "00FFFF",
    "box_color": "181410",
    "box_alpha": "38",
    "uppercase": True,
    "max_chars_per_line": 22,
    "max_lines": 2,
}

DEFAULT_BRANDING: dict = {
    "watermark": "",
    "watermark_position": "top_left_safe",
    "watermark_font_size": 34,
    "watermark_alpha": "90",
    "extra_hashtags": [],
    "caption_footer": "",
}

HEX6_RE = re.compile(r"^[0-9A-Fa-f]{6}$")
HEX2_RE = re.compile(r"^[0-9A-Fa-f]{2}$")
SLUG_BAD_RE = re.compile(r"[^a-z0-9_]+")

# Standard 9:16 social short-form UI blind spots (normalized fractions of 1080x1920)
SAFE_TOP_FRAC = 0.115       # ~221px: TikTok Following/ForYou + Reels/Shorts top bar
SAFE_BOTTOM_FRAC = 0.790    # ~1517px..1920px: username, caption, audio ticker, bottom nav
SAFE_RIGHT_X_FRAC = 0.830   # ~896px..1080px: like/comment/share/save action rail
SAFE_RIGHT_Y0_FRAC = 0.440  # ~845px: top of right-side action buttons
SAFE_LEFT_MARGIN_FRAC = 0.056  # ~60px: left visual margin


# ----------------------------------------------------------------------------- color helpers (BGR <-> RGB)
def validate_hex6(value: str | None, fallback: str = "FFFFFF") -> str:
    """Validate and normalize a 6-digit hex string (no leading '#')."""
    clean = str(value or "").strip().lstrip("#").upper()
    if HEX6_RE.fullmatch(clean):
        return clean
    return fallback.strip().lstrip("#").upper()


def validate_hex2(value: str | None, fallback: str = "38") -> str:
    """Validate and normalize a 2-digit ASS hex alpha string ('00' opaque .. 'FF' transparent)."""
    clean = str(value or "").strip().lstrip("#").upper()
    if HEX2_RE.fullmatch(clean):
        return clean
    return fallback.strip().lstrip("#").upper()


def bgr_to_rgb(bgr_hex: str, *, with_hash: bool = True) -> str:
    """Convert 6-digit ASS BGR hex ('00FFFF' yellow) to CSS/GUI RGB hex ('#FFFF00')."""
    bgr = validate_hex6(bgr_hex)
    rgb = bgr[4:6] + bgr[2:4] + bgr[0:2]
    return f"#{rgb}" if with_hash else rgb


def rgb_to_bgr(rgb_hex: str) -> str:
    """Convert CSS/GUI RGB hex ('#FFFF00' or 'FFFF00' yellow) to 6-digit ASS BGR hex ('00FFFF')."""
    rgb = validate_hex6(rgb_hex)
    return rgb[4:6] + rgb[2:4] + rgb[0:2]


def bgr_to_rgb_tuple(bgr_hex: str) -> tuple[int, int, int]:
    """Convert 6-digit ASS BGR hex into an (R, G, B) integer tuple for Pillow."""
    bgr = validate_hex6(bgr_hex)
    return (int(bgr[4:6], 16), int(bgr[2:4], 16), int(bgr[0:2], 16))


def bgr_to_cv2_tuple(bgr_hex: str) -> tuple[int, int, int]:
    """Convert 6-digit ASS BGR hex into a (B, G, R) integer tuple for OpenCV."""
    bgr = validate_hex6(bgr_hex)
    return (int(bgr[0:2], 16), int(bgr[2:4], 16), int(bgr[4:6], 16))


def ass_alpha_to_pil_opacity(alpha_hex: str) -> int:
    """Convert ASS alpha ('00' = opaque, 'FF' = transparent) to Pillow alpha (255 = opaque, 0 = transparent)."""
    a = int(validate_hex2(alpha_hex, "38"), 16)
    return max(0, min(255, 255 - a))


# ----------------------------------------------------------------------------- config accessors & shared geometry
def hook_banner_cfg(cfg: dict) -> dict:
    """Return merged hook_banner configuration with safe defaults."""
    merged = dict(DEFAULT_HOOK_BANNER)
    raw = cfg.get("hook_banner")
    if isinstance(raw, dict):
        for k, v in raw.items():
            if not k.startswith("_") and v is not None:
                merged[k] = v
    merged["enabled"] = bool(merged.get("enabled", True))
    try:
        merged["duration_seconds"] = max(0.5, min(10.0, float(merged.get("duration_seconds", 3.0))))
    except (TypeError, ValueError):
        merged["duration_seconds"] = 3.0
    src = str(merged.get("source") or "auto").strip().lower()
    merged["source"] = src if src in HOOK_SOURCES else "auto"
    pos = str(merged.get("position") or "top_safe").strip().lower()
    merged["position"] = pos if pos in HOOK_POSITIONS else "top_safe"
    merged["font"] = str(merged.get("font") or "Montserrat ExtraBold").strip() or "Montserrat ExtraBold"
    try:
        merged["font_size"] = max(24, min(120, int(merged.get("font_size", 58))))
    except (TypeError, ValueError):
        merged["font_size"] = 58
    merged["text_color"] = validate_hex6(merged.get("text_color"), "FFFFFF")
    merged["accent_color"] = validate_hex6(merged.get("accent_color"), "00FFFF")
    merged["box_color"] = validate_hex6(merged.get("box_color"), "181410")
    merged["box_alpha"] = validate_hex2(merged.get("box_alpha"), "38")
    merged["uppercase"] = bool(merged.get("uppercase", True))
    try:
        merged["max_chars_per_line"] = max(10, min(42, int(merged.get("max_chars_per_line", 22))))
    except (TypeError, ValueError):
        merged["max_chars_per_line"] = 22
    try:
        merged["max_lines"] = max(1, min(3, int(merged.get("max_lines", 2))))
    except (TypeError, ValueError):
        merged["max_lines"] = 2
    merged["custom_text"] = str(merged.get("custom_text") or "").strip()
    return merged


def branding_cfg(cfg: dict) -> dict:
    """Return merged branding configuration with safe defaults (watermark empty by default)."""
    merged = dict(DEFAULT_BRANDING)
    raw = cfg.get("branding")
    if isinstance(raw, dict):
        for k, v in raw.items():
            if not k.startswith("_") and v is not None:
                merged[k] = v
    merged["watermark"] = str(merged.get("watermark") or "").strip()
    wpos = str(merged.get("watermark_position") or "top_left_safe").strip().lower()
    merged["watermark_position"] = wpos if wpos in WATERMARK_POSITIONS else "top_left_safe"
    try:
        merged["watermark_font_size"] = max(18, min(72, int(merged.get("watermark_font_size", 34))))
    except (TypeError, ValueError):
        merged["watermark_font_size"] = 34
    merged["watermark_alpha"] = validate_hex2(merged.get("watermark_alpha"), "90")
    raw_tags = merged.get("extra_hashtags")
    if isinstance(raw_tags, str):
        tags = [t.strip() for t in re.split(r"[\s,;]+", raw_tags) if t.strip()]
    elif isinstance(raw_tags, (list, tuple)):
        tags = [str(t).strip() for t in raw_tags if str(t).strip()]
    else:
        tags = []
    merged["extra_hashtags"] = tags
    merged["caption_footer"] = str(merged.get("caption_footer") or "").strip()
    return merged


def _split_seam_y(cfg: dict, out_h: int) -> int:
    ratio = float(cfg.get("reframe", {}).get("split", {}).get("top_ratio", 0.4))
    return int(round(out_h * ratio)) & ~1


def subtitle_geometry(layout: str, cfg: dict) -> tuple[int, int, tuple[int, int, int, int]]:
    """Return (ass_alignment, margin_v, (x0, y0, x1, y1)) in PlayRes coordinates for spoken subtitles."""
    rcfg = cfg.get("reframe", {})
    out_w = int(rcfg.get("output_width", 1080))
    out_h = int(rcfg.get("output_height", 1920))
    scfg = cfg.get("subtitles", {})
    fsize = int(scfg.get("font_size", 84))
    box_h = max(110, int(round(fsize * 2.15)))
    margin_x = 60

    if layout == "split":
        top_h = _split_seam_y(cfg, out_h)
        margin_v = top_h + int(scfg.get("split_offset_below_seam", 90))
        y0 = margin_v
        y1 = min(out_h - 40, y0 + box_h)
        return 8, margin_v, (margin_x, y0, out_w - margin_x, y1)

    margin_v = int(scfg.get("margin_v_default", 560))
    y1 = max(box_h + 20, out_h - margin_v)
    y0 = max(20, y1 - box_h)
    return 2, margin_v, (margin_x, y0, out_w - margin_x, y1)


def hook_banner_geometry(layout: str, cfg: dict) -> tuple[int, int, tuple[int, int, int, int]]:
    """Return (ass_alignment, margin_v, (x0, y0, x1, y1)) in PlayRes coordinates for the opening hook banner.

    Shared by both `renderer.py` (ASS Layer 1) and Safe-Zone Overlay rendering so visual guides match
    rendered output accurately across all 5 layouts.
    """
    rcfg = cfg.get("reframe", {})
    out_w = int(rcfg.get("output_width", 1080))
    out_h = int(rcfg.get("output_height", 1920))
    hcfg = hook_banner_cfg(cfg)
    fsize = int(hcfg["font_size"])
    lines = int(hcfg["max_lines"])
    box_h = max(92, int(round(fsize * lines * 1.24 + 44)))
    margin_x = 90
    pos = hcfg["position"]

    if pos == "above_seam" and layout in ("split", "smart_split"):
        top_h = _split_seam_y(cfg, out_h)
        margin_v = max(200, out_h - top_h + 28)
        y1 = out_h - margin_v
        y0 = max(int(round(out_h * SAFE_TOP_FRAC)) + 8, y1 - box_h)
        return 2, margin_v, (margin_x, y0, out_w - margin_x, y1)

    if pos == "upper_third" or (pos == "above_seam" and layout not in ("split", "smart_split")):
        margin_v = int(round(out_h * 0.205))
        y0 = margin_v
        y1 = min(out_h - 40, y0 + box_h)
        return 8, margin_v, (margin_x, y0, out_w - margin_x, y1)

    # Default: top_safe (comfortably below TikTok/Reels/Shorts top bar at 11.5%)
    margin_v = int(round(out_h * 0.132))
    y0 = margin_v
    y1 = min(out_h - 40, y0 + box_h)
    return 8, margin_v, (margin_x, y0, out_w - margin_x, y1)


def watermark_geometry(cfg: dict) -> tuple[int, int, int, int, tuple[int, int, int, int]]:
    """Return (ass_alignment, margin_l, margin_r, margin_v, (x0, y0, x1, y1)) in PlayRes coordinates."""
    rcfg = cfg.get("reframe", {})
    out_w = int(rcfg.get("output_width", 1080))
    out_h = int(rcfg.get("output_height", 1920))
    bcfg = branding_cfg(cfg)
    fsize = int(bcfg["watermark_font_size"])
    text = bcfg["watermark"] or "@channel"
    est_w = min(int(out_w * 0.45), max(150, int(round(len(text) * fsize * 0.62)) + 24))
    est_h = max(42, int(round(fsize * 1.35)))
    pos = bcfg["watermark_position"]

    top_safe_y = int(round(out_h * SAFE_TOP_FRAC)) + 16       # ~237px
    bot_safe_mv = int(round(out_h * (1.0 - SAFE_BOTTOM_FRAC))) + 24  # ~427px from bottom
    left_m = int(round(out_w * SAFE_LEFT_MARGIN_FRAC)) + 4    # ~64px
    right_top_m = 64
    right_bot_m = int(round(out_w * (1.0 - SAFE_RIGHT_X_FRAC))) + 18  # ~202px clear of right rail

    if pos == "top_right_safe":
        x1 = out_w - right_top_m
        return 9, 40, right_top_m, top_safe_y, (x1 - est_w, top_safe_y, x1, top_safe_y + est_h)
    if pos == "bottom_left_safe":
        y1 = out_h - bot_safe_mv
        return 1, left_m, 40, bot_safe_mv, (left_m, y1 - est_h, left_m + est_w, y1)
    if pos == "bottom_right_safe":
        x1 = out_w - right_bot_m
        y1 = out_h - bot_safe_mv
        return 3, 40, right_bot_m, bot_safe_mv, (x1 - est_w, y1 - est_h, x1, y1)

    # Default: top_left_safe
    return 7, left_m, 40, top_safe_y, (left_m, top_safe_y, left_m + est_w, top_safe_y + est_h)


# ----------------------------------------------------------------------------- creator profiles store
def _resolve_root_workspace(workspace: Path) -> Path:
    ws = Path(workspace).resolve()
    if ws.parent.name == "batch":
        return ws.parent.parent
    return ws


def profiles_path(workspace: Path) -> Path:
    return _resolve_root_workspace(workspace) / PROFILES_FILENAME


def slugify_profile(name: str) -> str:
    slug = SLUG_BAD_RE.sub("_", str(name or "").strip().lower()).strip("_")[:40]
    return slug or "creator"


def profile_from_config(
    cfg: dict,
    *,
    name: str = "New Creator",
    slug: str = "",
    layout: str = "smart_split",
    split_preset: str | None = None,
    lang: str | None = None,
    mode: str = "auto",
) -> dict:
    """Build a complete creator profile dict seeded from current config defaults."""
    scfg = cfg.get("subtitles", {})
    hcfg = hook_banner_cfg(cfg)
    bcfg = branding_cfg(cfg)
    acfg = cfg.get("audio", {})
    def_preset = split_preset or str(cfg.get("reframe", {}).get("split", {}).get("preset", "cam_bottom_left"))
    def_lang = lang or str(cfg.get("whisper", {}).get("language", "en"))

    return normalize_profile(
        {
            "slug": slug or slugify_profile(name),
            "name": name.strip() or "New Creator",
            "description": "",
            "layout": layout,
            "split_preset": def_preset,
            "lang": def_lang,
            "mode": mode,
            "subtitles": {
                "font": str(scfg.get("font", "Montserrat ExtraBold")),
                "font_size": int(scfg.get("font_size", 84)),
                "uppercase": bool(scfg.get("uppercase", True)),
                "text_color": validate_hex6(scfg.get("text_color"), "FFFFFF"),
                "highlight_color": validate_hex6(scfg.get("highlight_color"), "00FFFF"),
                "outline_color": validate_hex6(scfg.get("outline_color"), "000000"),
                "margin_v_default": int(scfg.get("margin_v_default", 560)),
                "split_offset_below_seam": int(scfg.get("split_offset_below_seam", 90)),
            },
            "hook_banner": dict(hcfg),
            "branding": dict(bcfg),
            "audio": {
                "normalize": bool(acfg.get("normalize", True)),
                "cut_silences": bool(acfg.get("cut_silences", False)),
                "target_lufs": float(acfg.get("target_lufs", -14.0)),
            },
        }
    )


def normalize_profile(raw: dict) -> dict:
    """Validate and normalize a creator profile dictionary."""
    name = " ".join(str(raw.get("name") or raw.get("slug") or "Creator").split()).strip() or "Creator"
    slug = slugify_profile(str(raw.get("slug") or name))
    layout = str(raw.get("layout") or "smart_split").strip()
    if layout not in ("smart_split", "smart_face", "split", "blur_bg", "center"):
        layout = "smart_split"
    split_preset = str(raw.get("split_preset") or "cam_bottom_left").strip() or "cam_bottom_left"
    lang = str(raw.get("lang") or "en").strip() or "en"
    mode = str(raw.get("mode") or "auto").strip()
    if mode not in ("auto", "hybrid", "llm", "ollama", "manual"):
        mode = "auto"

    sub_in = raw.get("subtitles") if isinstance(raw.get("subtitles"), dict) else {}
    try:
        sub_size = max(36, min(140, int(sub_in.get("font_size", 84))))
    except (TypeError, ValueError):
        sub_size = 84
    try:
        sub_mv = max(120, min(1200, int(sub_in.get("margin_v_default", 560))))
    except (TypeError, ValueError):
        sub_mv = 560
    try:
        sub_split_off = max(10, min(500, int(sub_in.get("split_offset_below_seam", 90))))
    except (TypeError, ValueError):
        sub_split_off = 90
    subtitles = {
        "font": str(sub_in.get("font") or "Montserrat ExtraBold").strip() or "Montserrat ExtraBold",
        "font_size": sub_size,
        "uppercase": bool(sub_in.get("uppercase", True)),
        "text_color": validate_hex6(sub_in.get("text_color"), "FFFFFF"),
        "highlight_color": validate_hex6(sub_in.get("highlight_color"), "00FFFF"),
        "outline_color": validate_hex6(sub_in.get("outline_color"), "000000"),
        "margin_v_default": sub_mv,
        "split_offset_below_seam": sub_split_off,
    }

    hook_banner = hook_banner_cfg({"hook_banner": raw.get("hook_banner") or {}})
    branding = branding_cfg({"branding": raw.get("branding") or {}})

    aud_in = raw.get("audio") if isinstance(raw.get("audio"), dict) else {}
    try:
        lufs = max(-24.0, min(-6.0, float(aud_in.get("target_lufs", -14.0))))
    except (TypeError, ValueError):
        lufs = -14.0
    audio = {
        "normalize": bool(aud_in.get("normalize", True)),
        "cut_silences": bool(aud_in.get("cut_silences", False)),
        "target_lufs": round(lufs, 1),
    }

    return {
        "slug": slug,
        "name": name,
        "description": str(raw.get("description") or "").strip(),
        "layout": layout,
        "split_preset": split_preset,
        "lang": lang,
        "mode": mode,
        "subtitles": subtitles,
        "hook_banner": hook_banner,
        "branding": branding,
        "audio": audio,
    }


def load_profiles_store(workspace: Path) -> dict:
    """Load `workspace/creator_profiles.json`; returns {'active': str, 'profiles': {slug: profile}}."""
    path = profiles_path(workspace)
    store: dict = {"active": "", "profiles": {}}
    if not path.is_file():
        return store
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return store
        profs_raw = raw.get("profiles")
        if isinstance(profs_raw, dict):
            for k, v in profs_raw.items():
                if isinstance(v, dict):
                    item = dict(v)
                    item.setdefault("slug", k)
                    norm = normalize_profile(item)
                    store["profiles"][norm["slug"]] = norm
        active = str(raw.get("active") or "").strip()
        if active in store["profiles"]:
            store["active"] = active
    except (OSError, ValueError):
        return {"active": "", "profiles": {}}
    return store


def save_profiles_store(workspace: Path, store: dict) -> Path:
    """Atomically write `workspace/creator_profiles.json`."""
    path = profiles_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    clean_profiles = {}
    for k, v in (store.get("profiles") or {}).items():
        if isinstance(v, dict):
            item = dict(v)
            item.setdefault("slug", k)
            norm = normalize_profile(item)
            clean_profiles[norm["slug"]] = norm
    active = str(store.get("active") or "").strip()
    if active not in clean_profiles:
        active = ""
    payload = {"active": active, "profiles": clean_profiles}
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path


def list_profiles(workspace: Path) -> list[dict]:
    store = load_profiles_store(workspace)
    return sorted(store["profiles"].values(), key=lambda p: (p["name"].lower(), p["slug"]))


def get_profile(workspace: Path, slug: str) -> dict | None:
    if not slug:
        return None
    store = load_profiles_store(workspace)
    key = slug.strip().lower()
    if key in store["profiles"]:
        return copy.deepcopy(store["profiles"][key])
    # Also allow matching by slugified name or exact case-insensitive name
    slugged = slugify_profile(slug)
    if slugged in store["profiles"]:
        return copy.deepcopy(store["profiles"][slugged])
    for prof in store["profiles"].values():
        if prof["name"].lower() == key:
            return copy.deepcopy(prof)
    return None


def get_active_profile_slug(workspace: Path) -> str:
    return load_profiles_store(workspace).get("active", "")


def set_active_profile_slug(workspace: Path, slug: str) -> None:
    store = load_profiles_store(workspace)
    store["active"] = slug if slug in store["profiles"] else ""
    save_profiles_store(workspace, store)


def save_profile(workspace: Path, profile: dict, *, set_active: bool = False) -> dict:
    norm = normalize_profile(profile)
    store = load_profiles_store(workspace)
    store["profiles"][norm["slug"]] = norm
    if set_active:
        store["active"] = norm["slug"]
    save_profiles_store(workspace, store)
    return norm


def delete_profile(workspace: Path, slug: str) -> bool:
    store = load_profiles_store(workspace)
    if slug not in store["profiles"]:
        return False
    del store["profiles"][slug]
    if store.get("active") == slug:
        store["active"] = ""
    save_profiles_store(workspace, store)
    return True


def apply_profile_to_config(cfg: dict, profile: dict) -> dict:
    """Return a deep copy of `cfg` with creator profile visual/branding/audio overrides merged in-memory.

    Never mutates the caller's dict, disk config.json, whisper settings, LLM settings, or publishing credentials.
    """
    merged = copy.deepcopy(cfg)
    norm = normalize_profile(profile)

    for section in ("subtitles", "hook_banner", "branding", "audio"):
        base_sec = merged.get(section)
        if not isinstance(base_sec, dict):
            base_sec = {}
            merged[section] = base_sec
        for k, v in norm.get(section, {}).items():
            if not k.startswith("_"):
                base_sec[k] = copy.deepcopy(v)

    split_sec = merged.setdefault("reframe", {}).setdefault("split", {})
    if isinstance(split_sec, dict) and norm.get("split_preset"):
        presets = split_sec.get("presets", {})
        if not presets or norm["split_preset"] in presets:
            split_sec["preset"] = norm["split_preset"]

    return merged


# ----------------------------------------------------------------------------- 9:16 Social UI Safe-Zone Overlay
def _load_pil_font(size: int, bold: bool = True):
    from PIL import ImageFont

    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    ]
    for fp in candidates:
        if Path(fp).is_file():
            try:
                return ImageFont.truetype(fp, max(10, int(size)))
            except OSError:
                pass
    return ImageFont.load_default()


def _draw_dashed_rect(
    draw,
    box: tuple[int, int, int, int],
    color: tuple[int, int, int, int],
    width: int = 3,
    dash: int = 16,
    gap: int = 10,
) -> None:
    x0, y0, x1, y1 = box
    x = x0
    while x < x1:
        nx = min(x + dash, x1)
        draw.line([(x, y0), (nx, y0)], fill=color, width=width)
        draw.line([(x, y1), (nx, y1)], fill=color, width=width)
        x += dash + gap
    y = y0
    while y < y1:
        ny = min(y + dash, y1)
        draw.line([(x0, y), (x0, ny)], fill=color, width=width)
        draw.line([(x1, y), (x1, ny)], fill=color, width=width)
        y += dash + gap


def _draw_pill_label(
    draw,
    xy: tuple[int, int],
    text: str,
    font,
    bg_rgba: tuple[int, int, int, int],
    fg_rgba: tuple[int, int, int, int] = (255, 255, 255, 255),
    pad_x: int = 10,
    pad_y: int = 5,
) -> None:
    bbox = draw.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    x, y = xy
    draw.rounded_rectangle(
        [x, y, x + tw + pad_x * 2, y + th + pad_y * 2],
        radius=6,
        fill=bg_rgba,
    )
    draw.text((x + pad_x - bbox[0], y + pad_y - bbox[1]), text, font=font, fill=fg_rgba)


def draw_safe_zone_pil(
    image,
    cfg: dict,
    *,
    layout: str = "split",
    show_guides: bool = True,
):
    """Composite a TikTok / Reels / YouTube Shorts 9:16 Safe-Zone & Hook/Subtitle/Watermark overlay onto a PIL image."""
    from PIL import Image, ImageDraw

    base = image.convert("RGBA")
    w, h = base.size
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay, "RGBA")

    rcfg = cfg.get("reframe", {})
    ref_w = max(1, int(rcfg.get("output_width", 1080)))
    ref_h = max(1, int(rcfg.get("output_height", 1920)))
    sx, sy = w / ref_w, h / ref_h

    font_sm = _load_pil_font(max(12, int(round(22 * sx))), bold=True)
    font_xs = _load_pil_font(max(11, int(round(18 * sx))), bold=False)
    lw = max(2, int(round(3 * sx)))

    # 1. Social UI blind spots (TikTok / Reels / YouTube Shorts union)
    top_y = int(round(h * SAFE_TOP_FRAC))
    bot_y = int(round(h * SAFE_BOTTOM_FRAC))
    right_x = int(round(w * SAFE_RIGHT_X_FRAC))
    right_y0 = int(round(h * SAFE_RIGHT_Y0_FRAC))
    left_x = int(round(w * SAFE_LEFT_MARGIN_FRAC))

    danger_fill = (220, 38, 38, 72)
    danger_edge = (248, 113, 113, 215)
    rail_fill = (234, 88, 12, 74)
    rail_edge = (251, 146, 60, 220)

    # Top bar blind spot
    draw.rectangle([0, 0, w, top_y], fill=danger_fill)
    draw.line([(0, top_y), (w, top_y)], fill=danger_edge, width=lw)
    _draw_pill_label(
        draw,
        (int(18 * sx), int(18 * sy)),
        "TOP UI BLIND SPOT (TikTok / Reels / Shorts)",
        font_sm,
        (127, 29, 29, 215),
    )

    # Right action rail (Like / Comment / Share / Audio)
    draw.rectangle([right_x, right_y0, w, bot_y], fill=rail_fill)
    draw.rectangle([right_x, right_y0, w - 1, bot_y], outline=rail_edge, width=lw)
    # Draw 4 subtle action button rings along the right rail
    cx = int(round((right_x + w) * 0.5))
    r_btn = max(8, int(round(28 * sx)))
    for frac in (0.50, 0.59, 0.68, 0.75):
        cy = int(round(h * frac))
        draw.ellipse([cx - r_btn, cy - r_btn, cx + r_btn, cy + r_btn], outline=(255, 237, 213, 185), width=max(1, lw - 1))
    _draw_pill_label(
        draw,
        (max(8, right_x - int(115 * sx)), max(top_y + 8, right_y0 - int(44 * sy))),
        "RIGHT RAIL",
        font_xs,
        (154, 52, 18, 220),
    )

    # Bottom caption / username / progress / nav bar blind spot
    draw.rectangle([0, bot_y, w, h], fill=danger_fill)
    draw.line([(0, bot_y), (w, bot_y)], fill=danger_edge, width=lw)
    _draw_pill_label(
        draw,
        (int(18 * sx), min(h - int(54 * sy), bot_y + int(18 * sy))),
        "BOTTOM UI BLIND SPOT (Caption / Handle / Nav)",
        font_sm,
        (127, 29, 29, 215),
    )

    # Subtle inner safe-area frame
    _draw_dashed_rect(
        draw,
        (left_x, top_y + 2, right_x - 2, bot_y - 2),
        (148, 163, 184, 130),
        width=max(1, lw - 1),
        dash=max(8, int(14 * sx)),
        gap=max(6, int(10 * sx)),
    )

    if show_guides:
        # 2. Live Opening Hook Banner guide box
        hcfg = hook_banner_cfg(cfg)
        if hcfg["enabled"]:
            _, _, (hx0, hy0, hx1, hy1) = hook_banner_geometry(layout, cfg)
            hbox = (int(hx0 * sx), int(hy0 * sy), int(hx1 * sx), int(hy1 * sy))
            box_rgb = bgr_to_rgb_tuple(hcfg["box_color"])
            box_a = min(175, max(70, int(ass_alpha_to_pil_opacity(hcfg["box_alpha"]) * 0.75)))
            draw.rounded_rectangle(hbox, radius=max(6, int(12 * sx)), fill=(*box_rgb, box_a))
            _draw_dashed_rect(draw, hbox, (34, 211, 238, 240), width=lw, dash=max(8, int(16 * sx)), gap=max(5, int(9 * sx)))
            dur_s = float(hcfg["duration_seconds"])
            lbl = f"HOOK BANNER (0.0s–{dur_s:g}s • {hcfg['position']})"
            _draw_pill_label(draw, (hbox[0] + int(10 * sx), max(top_y + 6, hbox[1] + int(8 * sy))), lbl, font_xs, (8, 51, 68, 225), (103, 232, 249, 255))

        # 3. Live Subtitles guide box
        _, _, (sx0, sy0, sx1, sy1) = subtitle_geometry(layout, cfg)
        sbox = (int(sx0 * sx), int(sy0 * sy), int(sx1 * sx), int(sy1 * sy))
        draw.rounded_rectangle(sbox, radius=max(6, int(12 * sx)), fill=(16, 185, 129, 44))
        _draw_dashed_rect(draw, sbox, (52, 211, 153, 240), width=lw, dash=max(8, int(16 * sx)), gap=max(5, int(9 * sx)))
        sub_lbl = f"SUBTITLES ({layout})"
        _draw_pill_label(draw, (sbox[0] + int(10 * sx), sbox[1] + int(8 * sy)), sub_lbl, font_xs, (6, 78, 59, 225), (110, 231, 183, 255))

        # 4. Optional Watermark guide box
        bcfg = branding_cfg(cfg)
        if bcfg["watermark"]:
            _, _, _, _, (wx0, wy0, wx1, wy1) = watermark_geometry(cfg)
            wbox = (int(wx0 * sx), int(wy0 * sy), int(wx1 * sx), int(wy1 * sy))
            draw.rounded_rectangle(wbox, radius=max(4, int(8 * sx)), fill=(192, 38, 211, 68), outline=(232, 121, 249, 235), width=max(1, lw - 1))
            _draw_pill_label(
                draw,
                (wbox[0] + int(6 * sx), wbox[1] + int(4 * sy)),
                bcfg["watermark"][:24],
                font_xs,
                (74, 4, 78, 220),
                (245, 208, 254, 255),
                pad_x=6,
                pad_y=3,
            )

    return Image.alpha_composite(base, overlay).convert("RGB")


def draw_safe_zone_overlay(bgr_frame, cfg: dict, *, layout: str = "split", show_guides: bool = True):
    """OpenCV/NumPy wrapper around `draw_safe_zone_pil` for `reframer.py` previews (takes & returns BGR ndarray)."""
    import numpy as np
    from PIL import Image

    rgb = bgr_frame[:, :, ::-1]
    pil_in = Image.fromarray(rgb)
    pil_out = draw_safe_zone_pil(pil_in, cfg, layout=layout, show_guides=show_guides)
    return np.asarray(pil_out)[:, :, ::-1].copy()


def render_profile_mock_preview_pil(profile: dict, base_cfg: dict, *, size: tuple[int, int] = (270, 480)):
    """Render a crisp synthetic 9:16 layout & safe-zone thumbnail for the Profile Manager dialog (no video needed)."""
    from PIL import Image, ImageDraw

    eff_cfg = apply_profile_to_config(base_cfg, profile)
    layout = profile.get("layout", "smart_split")
    w, h = size
    canvas = Image.new("RGB", (w, h), (15, 23, 42))
    draw = ImageDraw.Draw(canvas)

    # Background representation of layout zones
    if layout in ("split", "smart_split"):
        top_h = int(round(h * float(eff_cfg.get("reframe", {}).get("split", {}).get("top_ratio", 0.4))))
        draw.rectangle([0, 0, w, top_h], fill=(30, 41, 59))
        draw.rectangle([0, top_h, w, h], fill=(17, 24, 39))
        draw.line([(0, top_h), (w, top_h)], fill=(71, 85, 105), width=2)
        f_lbl = _load_pil_font(11, bold=False)
        draw.text((10, max(8, top_h - 18)), "WEBCAM PANEL", fill=(148, 163, 184), font=f_lbl)
        draw.text((10, top_h + 6), "GAMEPLAY / CONTENT", fill=(100, 116, 139), font=f_lbl)
    else:
        draw.rectangle([0, 0, w, h], fill=(22, 29, 44))
        f_lbl = _load_pil_font(11, bold=False)
        draw.text((12, h // 2 - 8), f"9:16 FRAME ({layout})", fill=(100, 116, 139), font=f_lbl)

    # Draw Safe-Zone & live guide boxes at 2x scale then downsample for sharp antialiasing
    hi = canvas.resize((540, 960), Image.Resampling.NEAREST)
    composited = draw_safe_zone_pil(hi, eff_cfg, layout=layout, show_guides=True)

    # Overlay sample subtitle + hook text colors so the creator sees color choices live
    draw_hi = ImageDraw.Draw(composited)
    scfg = eff_cfg.get("subtitles", {})
    _, _, (sx0, sy0, sx1, sy1) = subtitle_geometry(layout, eff_cfg)
    f_sub = _load_pil_font(22, bold=True)
    sub_cx = int(((sx0 + sx1) * 0.5) * (540 / 1080))
    sub_cy = int(((sy0 + sy1) * 0.5) * (960 / 1920))
    sample_a = "WAIT " if scfg.get("uppercase", True) else "Wait "
    sample_b = "WHAT?!" if scfg.get("uppercase", True) else "what?!"
    ba = draw_hi.textbbox((0, 0), sample_a, font=f_sub)
    bb = draw_hi.textbbox((0, 0), sample_b, font=f_sub)
    tot_w = (ba[2] - ba[0]) + (bb[2] - bb[0])
    tx = sub_cx - tot_w // 2
    ty = sub_cy - (ba[3] - ba[1]) // 2 + 8
    out_rgb = bgr_to_rgb_tuple(scfg.get("outline_color", "000000"))
    txt_rgb = bgr_to_rgb_tuple(scfg.get("text_color", "FFFFFF"))
    hl_rgb = bgr_to_rgb_tuple(scfg.get("highlight_color", "00FFFF"))
    for dx, dy in ((-2, 0), (2, 0), (0, -2), (0, 2)):
        draw_hi.text((tx + dx, ty + dy), sample_a + sample_b, font=f_sub, fill=out_rgb)
    draw_hi.text((tx, ty), sample_a, font=f_sub, fill=txt_rgb)
    draw_hi.text((tx + (ba[2] - ba[0]), ty), sample_b, font=f_sub, fill=hl_rgb)

    hcfg = hook_banner_cfg(eff_cfg)
    if hcfg["enabled"]:
        _, _, (hx0, hy0, hx1, hy1) = hook_banner_geometry(layout, eff_cfg)
        f_hk = _load_pil_font(18, bold=True)
        h_cx = int(((hx0 + hx1) * 0.5) * (540 / 1080))
        h_cy = int(((hy0 + hy1) * 0.5) * (960 / 1920))
        hk_a = "HE DIDN'T SEE " if hcfg["uppercase"] else "He didn't see "
        hk_b = "THIS!" if hcfg["uppercase"] else "this!"
        ha = draw_hi.textbbox((0, 0), hk_a, font=f_hk)
        hb = draw_hi.textbbox((0, 0), hk_b, font=f_hk)
        htw = (ha[2] - ha[0]) + (hb[2] - hb[0])
        htx = h_cx - htw // 2
        hty = h_cy - (ha[3] - ha[1]) // 2 + 8
        draw_hi.text((htx, hty), hk_a, font=f_hk, fill=bgr_to_rgb_tuple(hcfg["text_color"]))
        draw_hi.text((htx + (ha[2] - ha[0]), hty), hk_b, font=f_hk, fill=bgr_to_rgb_tuple(hcfg["accent_color"]))

    return composited.resize((w, h), Image.Resampling.LANCZOS)
