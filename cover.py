"""Step 4c: clip-personalized 9:16 cover generation + lossless MP4 attached_pic embedding.

Each cover is tailored to its clip along four axes:
  1. Best-frame selection around the clip's audio/speech excitement peaks (sharp, well-lit, expressive face,
     reframed to 1080x1920 with the active --layout and zero burned-in subtitles).
  2. Mood classification ('rage', 'hype', 'shock', 'funny', 'drama') from audio dynamics + linguistic cues,
     driving the accent palette, rim atmosphere and power-word highlight colour.
  3. Condensed 2-6 word thumbnail headline (with automatic power-word highlighting).
  4. Face-aware + profile-grid-safe text placement so captions never cover the speaker's eyes/face.
"""
from dataclasses import dataclass
from functools import lru_cache
import math
from pathlib import Path
import re
import shutil
import subprocess

from clip_finder import (
    HOOK_RULES,
    PROFANITY_RE,
    AudioProfile,
    clip_bounds,
    make_cover_text,
)
from reframer import (
    FFMPEG,
    MODE_FULL,
    MODE_SPLIT,
    SplitComposer,
    _make_detector,
    _mp_detect,
    _render_blur_bg,
    _render_frame,
    _run,
    _split_cfg,
    build_geom,
    detect_faces,
    hint_corner,
    layout_zones,
    plan_shot,
    probe,
    resolve_split_boxes,
)

try:
    import cv2
    import numpy as np
except ImportError:
    cv2 = np = None

try:
    from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont
except ImportError:
    Image = ImageDraw = ImageEnhance = ImageFilter = ImageFont = None


@dataclass(frozen=True)
class MoodTheme:
    name: str
    label: str
    accent: tuple[int, int, int]      # RGB primary highlight colour
    glow: tuple[int, int, int]        # RGB atmospheric / outer-glow colour
    slant: float = 0.0                # subtle degrees of tilt (0 = horizontal)


MOOD_THEMES: dict[str, MoodTheme] = {
    "rage":  MoodTheme("rage",  "MELTDOWN", (255, 46, 67),  (255, 110, 20), -1.2),
    "hype":  MoodTheme("hype",  "HIGHLIGHT", (255, 230, 0), (255, 136, 0),  -1.0),
    "shock": MoodTheme("shock", "WAIT WHAT", (0, 240, 255), (0, 110, 255),   0.0),
    "funny": MoodTheme("funny", "CLIPPED",  (61, 255, 139), (0, 200, 120),   0.0),
    "drama": MoodTheme("drama", "HOT TAKE", (255, 77, 157), (168, 85, 247),  0.0),
}

RAGE_RE = re.compile(
    r"\b(?:asshole\w*|bitch\w*|idiot\w*|stupid|moron|dumbass|trash|garbage|bullshit|pissed|"
    r"rage\w*|quit\w*|hate|shut up|fuck (?:you|off|this|him|that)|piece of shit|loser)\b",
    re.IGNORECASE,
)
SHOCK_RE = re.compile(
    r"\b(?:wait(?:\s+what)?|what is (?:that|this|happening|going)|going to happen|gonna happen|"
    r"no way|oh my (?:god|gosh)|omg|hold (?:on|up)|are you (?:serious|kidding)|how did|wtf)\b",
    re.IGNORECASE,
)
FUNNY_RE = re.compile(
    r"\b(?:like a\b|turret|lmao|lol|funny|hilarious|joke\w*|crying|dead|bruh|chat|"
    r"look at (?:him|this|that)|bro is|this guy is like a)\b",
    re.IGNORECASE,
)
DRAMA_RE = re.compile(
    r"\b(?:is like|he said|she said|they said|here'?s the thing|let me tell you|honestly|"
    r"actually|overrated|underrated|scam|exposed|truth|opinion)\b",
    re.IGNORECASE,
)
STOP_HIGHLIGHT = {
    "a", "an", "the", "is", "are", "was", "were", "am", "be", "been", "to", "of", "in", "on", "at",
    "by", "for", "with", "from", "and", "or", "but", "so", "if", "as", "it", "its", "this", "that",
    "these", "those", "he", "she", "we", "they", "you", "i", "me", "my", "his", "her", "our", "your",
    "guy", "like", "going", "gonna", "bro", "dude",
}
PROFANITY_CENSOR_RE = re.compile(r"\b(f)(uck\w*)|(s)(hit\w*)|(b)(itch\w*)|(a)(sshole\w*)", re.IGNORECASE)


def _require_deps() -> None:
    if cv2 is None or np is None:
        raise RuntimeError("cover generation needs OpenCV: pip install opencv-python-headless")
    if Image is None:
        raise RuntimeError("cover generation needs Pillow: pip install Pillow")


# ----------------------------------------------------------------------------- mood + headline helpers
def _clip_audio_stats(profile: AudioProfile | None, t0: float, t1: float) -> tuple[float, float, float]:
    """(peak_z, peak_jump_db, peak_time) inside [t0, t1]."""
    if profile is None or profile.z.size == 0:
        return 0.0, 0.0, (t0 + t1) / 2
    sl = profile.span(t0, t1)
    z_seg = profile.z[sl]
    if z_seg.size == 0:
        return 0.0, 0.0, (t0 + t1) / 2
    j_seg = profile.jump[sl]
    exc_seg = profile.exc[sl]
    k = sl.start + int(exc_seg.argmax())
    return float(z_seg.max()), float(j_seg.max()), (k + 0.5) * profile.win


def classify_mood(clip: dict, clip_text: str, profile: AudioProfile | None, t0: float, t1: float) -> MoodTheme:
    """Choose the visual mood theme that best matches this clip's emotional signature."""
    explicit = str(clip.get("mood") or "").strip().lower()
    if explicit in MOOD_THEMES:
        return MOOD_THEMES[explicit]

    hook = str(clip.get("hook") or "")
    combined = f"{hook} {clip_text}".strip()
    peak_z, peak_jump, _ = _clip_audio_stats(profile, t0, t1)
    score = float(clip.get("score") or 6.5)
    n_prof = len(PROFANITY_RE.findall(combined.lower()))
    has_q = "?" in hook
    has_ex = "!" in hook

    scores = {
        "rage":  0.0,
        "shock": 0.0,
        "funny": 0.0,
        "hype":  0.35 * max(0.0, (score - 6.5) / 2.5),
        "drama": 0.15,
    }
    if RAGE_RE.search(hook):
        scores["rage"] += 2.6
    elif RAGE_RE.search(combined):
        scores["rage"] += 1.4
    if n_prof >= 2 and peak_z >= 3.0:
        scores["rage"] += 1.5
    if has_ex and RAGE_RE.search(combined):
        scores["rage"] += 0.6

    if SHOCK_RE.search(hook):
        scores["shock"] += 2.4
    elif SHOCK_RE.search(combined):
        scores["shock"] += 1.1
    if has_q:
        scores["shock"] += 0.8
    if peak_jump >= 9.5:
        scores["shock"] += 0.9

    if FUNNY_RE.search(hook):
        scores["funny"] += 2.4
    elif FUNNY_RE.search(combined):
        scores["funny"] += 1.1

    if DRAMA_RE.search(hook):
        scores["drama"] += 2.0
    elif DRAMA_RE.search(combined):
        scores["drama"] += 0.9

    if peak_z >= 2.2:
        scores["hype"] += 1.2 + 0.35 * min(peak_z - 2.2, 2.5)
    if score >= 8.0:
        scores["hype"] += 1.4
    if re.search(r"\bbro\b|\bbruh\b|\blet'?s go\b", hook, re.IGNORECASE) and score >= 7.8:
        scores["hype"] += 0.8
    if has_ex and not RAGE_RE.search(hook):
        scores["hype"] += 0.5

    best = max(scores, key=scores.get)
    return MOOD_THEMES[best]


def _censor_token(text: str) -> str:
    def _mask(m: re.Match) -> str:
        for i in range(1, len(m.groups()), 2):
            if m.group(i):
                first, tail = m.group(i), m.group(i + 1)
                stars = "*" * max(2, len(tail) - 1) + (tail[-1] if len(tail) > 2 else "")
                return first + stars
        return m.group(0)

    return PROFANITY_CENSOR_RE.sub(_mask, text)


def _headline_tokens(clip: dict, ccfg: dict) -> tuple[list[str], set[int]]:
    """Return (display_tokens, highlighted_token_indices)."""
    max_words = max(2, int(ccfg.get("max_words", 6)))
    raw = str(clip.get("cover") or "").strip()
    if not raw or len(raw.split()) > max_words + 1:
        raw = make_cover_text(str(clip.get("hook") or clip.get("title", "").replace("_", " ")), limit=max_words)
    if ccfg.get("censor_profanity", False):
        raw = _censor_token(raw)

    raw = raw.rstrip(".")
    orig_tokens = [t for t in raw.split() if t.strip()]
    if not orig_tokens:
        orig_tokens = ["WATCH", "THIS"]

    # Score each word for power-word emphasis before uppercasing so mixed-case ALL-CAPS emphasis is noticed
    weights: list[tuple[float, int]] = []
    mixed_case = any(any(ch.islower() for ch in tok) for tok in orig_tokens)
    for idx, tok in enumerate(orig_tokens):
        clean = re.sub(r"[^A-Za-z0-9'*]", "", tok)
        low = clean.lower().replace("*", "")
        if not low:
            weights.append((-1.0, idx))
            continue
        w = 0.2 * min(len(low), 9)
        if low in STOP_HIGHLIGHT:
            w -= 2.5
        if mixed_case and len(clean) >= 2 and clean.isupper():
            w += 3.0  # e.g. "ONE" in "Rage quit over ONE pixel"
        if any(ch.isdigit() for ch in clean):
            w += 1.8
        if RAGE_RE.search(low) or PROFANITY_RE.search(low) or "*" in clean:
            w += 2.2
        if tok.endswith(("!", "?")):
            w += 1.1
        if idx == len(orig_tokens) - 1 and low not in STOP_HIGHLIGHT:
            w += 1.0  # climax / punchline word at the end of the phrase
        weights.append((w, idx))

    ranked = [idx for w, idx in sorted(weights, reverse=True) if w > 0.4]
    if not ranked:
        ranked = [len(orig_tokens) - 1]
    n_hl = 2 if len(orig_tokens) >= 5 and len(ranked) >= 2 and abs(ranked[0] - ranked[1]) == 1 else 1
    hl = set(ranked[:n_hl])

    upper = bool(ccfg.get("uppercase", True))
    tokens = [t.upper() if upper else t for t in orig_tokens]
    return tokens, hl


# ----------------------------------------------------------------------------- candidate frame selection + reframing
def _candidate_timestamps(t0: float, t1: float, words_slice: list[dict], profile: AudioProfile | None,
                          count: int) -> list[tuple[float, float]]:
    """Up to `count` (timestamp, audio_text_excitement) candidates inside [t0, t1]."""
    dur = max(t1 - t0, 0.5)
    pad = min(0.35, dur * 0.08)
    lo, hi = t0 + pad, max(t0 + pad, t1 - pad)
    step = 0.25
    n_bins = max(1, int(math.ceil((hi - lo) / step)) + 1)
    times = [min(hi, lo + i * step) for i in range(n_bins)]
    exc = [0.15] * n_bins

    if profile is not None and profile.exc.size > 0:
        for i, t in enumerate(times):
            k = min(max(int(t / profile.win), 0), len(profile.exc) - 1)
            exc[i] = 0.75 * float(profile.exc[k]) + 0.25 * min(1.0, max(0.0, float(profile.z[k])) / 3.5)

    for w in words_slice:
        wt = 0.5 * (w["start"] + w["end"])
        if not lo <= wt <= hi:
            continue
        tok = w["word"]
        boost = 0.0
        if "!" in tok:
            boost += 0.25
        if "?" in tok:
            boost += 0.15
        if PROFANITY_RE.search(tok.lower()):
            boost += 0.20
        for rx, rw in HOOK_RULES[:8]:
            if rx.search(tok.lower()):
                boost += 0.15 * rw
                break
        if boost > 0:
            idx = min(max(int(round((wt - lo) / step)), 0), n_bins - 1)
            for j in range(max(0, idx - 1), min(n_bins, idx + 3)):  # reaction often peaks ~0.2s after the word
                exc[j] = min(1.0, exc[j] + boost)

    picked: list[tuple[float, float]] = []
    min_sep = max(0.9, dur / max(count * 1.5, 4.0))
    for i in sorted(range(n_bins), key=lambda k: -exc[k]):
        t = times[i]
        if all(abs(t - pt) >= min_sep for pt, _ in picked):
            picked.append((t, exc[i]))
            # Also probe slightly after the top acoustic peak to catch the full facial expression
            if len(picked) == 1 and t + 0.22 <= hi:
                picked.append((t + 0.22, exc[i] * 0.96))
        if len(picked) >= max(2, count - 2):
            break

    for frac in (0.28, 0.52, 0.74):
        if len(picked) >= count:
            break
        t = lo + (hi - lo) * frac
        if all(abs(t - pt) >= 0.6 for pt, _ in picked):
            idx = min(max(int(round((t - lo) / step)), 0), n_bins - 1)
            picked.append((t, exc[idx]))

    return sorted(picked[:count], key=lambda item: item[0])


def _read_frame(source: Path, t: float):
    """Fast, silent single-frame decode via FFmpeg pipe (handles AV1/VP9/HEVC cleanly without stderr spam)."""
    res = subprocess.run(
        [*FFMPEG, "-ss", f"{max(0.0, t):.3f}", "-i", str(source),
         "-frames:v", "1", "-f", "image2pipe", "-c:v", "bmp", "-"],
        capture_output=True,
    )
    if res.returncode != 0 or not res.stdout:
        return None
    buf = np.frombuffer(res.stdout, dtype=np.uint8)
    return cv2.imdecode(buf, cv2.IMREAD_COLOR)


def _sharpness(bgr) -> float:
    h, w = bgr.shape[:2]
    if h < 8 or w < 8:
        return 0.0
    if w > 480:
        bgr = cv2.resize(bgr, (480, max(1, int(h * 480 / w))), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    return float(cv2.Laplacian(gray, cv2.CV_64F).var())


def _score_frame(frame, exc: float, faces: list) -> float:
    h, w = frame.shape[:2]
    small = cv2.resize(frame, (320, max(1, int(h * 320 / w))), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    mean_y, std_y = float(gray.mean()), float(gray.std())
    if mean_y < 14.0 or mean_y > 244.0 or std_y < 10.0:
        exposure = 0.05  # fade-to-black, flashbang or blank transition screen
    else:
        exposure = min(1.0, std_y / 52.0) * (1.0 - 0.5 * abs(mean_y - 118.0) / 128.0)

    sharp = _sharpness(frame)
    face_score = 0.0
    if faces:
        best = max(faces, key=lambda f: f.area)
        x0 = max(0, int((best.cx - best.w / 2) * w))
        y0 = max(0, int((best.cy - best.h / 2) * h))
        x1 = min(w, int((best.cx + best.w / 2) * w))
        y1 = min(h, int((best.cy + best.h / 2) * h))
        if x1 - x0 >= 16 and y1 - y0 >= 16:
            crop = frame[y0:y1, x0:x1]
            sharp = 0.65 * _sharpness(crop) + 0.35 * sharp  # prioritise a sharp face over motion-blurred game action
            # Lower-half mouth/jaw contrast rewards expressive reactions (shouting, laughing, shock)
            mouth = crop[crop.shape[0] // 2:, :]
            expr = min(1.0, float(cv2.cvtColor(mouth, cv2.COLOR_BGR2GRAY).std()) / 48.0) if mouth.size else 0.5
            edge_ok = 1.0 if (0.03 <= best.cx - best.w / 2 and best.cx + best.w / 2 <= 0.97
                              and 0.02 <= best.cy - best.h / 2) else 0.65
            size_bonus = min(1.0, math.sqrt(best.area) / 0.22)
            face_score = edge_ok * (0.45 * size_bonus + 0.35 * expr + 0.20)

    norm_sharp = min(1.0, math.log1p(max(sharp, 0.0)) / math.log1p(420.0))
    return 0.32 * norm_sharp + 0.30 * exc + 0.26 * face_score + 0.12 * exposure


def _crop_scale_fill(frame, box: tuple[float, float, float, float], out_w: int, out_h: int):
    """Exact OpenCV equivalent of FFmpeg crop + scale(force_original_aspect_ratio=increase) + center crop."""
    fh, fw = frame.shape[:2]
    x, y, bw, bh = box
    x0, y0 = int(round(x * fw)) & ~1, int(round(y * fh)) & ~1
    cw = max(2, min(int(round(bw * fw)) & ~1, fw - x0))
    ch = max(2, min(int(round(bh * fh)) & ~1, fh - y0))
    crop = frame[y0:y0 + ch, x0:x0 + cw]
    scale = max(out_w / cw, out_h / ch)
    sw, sh = max(out_w, int(round(cw * scale))), max(out_h, int(round(ch * scale)))
    interp = cv2.INTER_LANCZOS4 if scale >= 1.0 else cv2.INTER_AREA
    resized = cv2.resize(crop, (sw, sh), interpolation=interp)
    sx, sy = (sw - out_w) // 2, (sh - out_h) // 2
    return resized[sy:sy + out_h, sx:sx + out_w]


def _reframe_clean_frame(frame, faces: list, layout: str, cfg: dict, split_preset: str | None) -> tuple[object, str]:
    """Reframe one clean BGR source frame to 1080x1920 matching `layout`; returns (bgr_1080x1920, effective_mode)."""
    rcfg = cfg["reframe"]
    ow, oh = int(rcfg["output_width"]), int(rcfg["output_height"])
    sh, sw = frame.shape[:2]
    geom = build_geom(sw, sh, ow, oh)

    if layout == "center":
        return _render_frame(frame, geom, geom.max_x / 2), "center"
    if layout == "blur_bg":
        return _render_blur_bg(frame, geom, ow, oh), "blur_bg"
    if layout == "split":
        top_h, bottom_h = layout_zones(cfg)
        cam_box, game_box = resolve_split_boxes(cfg, split_preset)
        return np.vstack((_crop_scale_fill(frame, cam_box, ow, top_h),
                          _crop_scale_fill(frame, game_box, ow, bottom_h))), "split"
    if layout == "smart_face":
        if faces:
            best = max(faces, key=lambda f: f.area)
            x = min(max(best.cx * sw - geom.win_w / 2, 0.0), geom.max_x)
        else:
            x = geom.max_x / 2
        return _render_frame(frame, geom, x), "smart_face"
    if layout == "smart_split":
        scfg = _split_cfg(cfg)
        top_h, bottom_h = layout_zones(cfg)
        hint = hint_corner(cfg, split_preset)
        shot = plan_shot(0, 1, [(0, faces)], hint, geom, top_h, bottom_h, scfg)
        if shot.mode == MODE_FULL:
            fx = shot.face_px[0] if shot.face_px else sw / 2
            shot.xs = [min(max(fx - geom.win_w / 2, 0.0), geom.max_x)]
        composed = SplitComposer([shot], geom, cfg)(0, frame)
        return composed, ("split" if shot.mode == MODE_SPLIT else "smart_face" if shot.mode == MODE_FULL else "blur_bg")
    raise ValueError(f"unknown layout '{layout}'")


# ----------------------------------------------------------------------------- typography + visual styling
@lru_cache(maxsize=16)
def _resolve_font_path(family: str) -> str | None:
    if shutil.which("fc-match") is None:
        return None
    for query in (family, "Montserrat:style=Black", "Montserrat:style=ExtraBold", "Ubuntu:style=Bold", "DejaVu Sans:style=Bold"):
        if not query:
            continue
        res = subprocess.run(["fc-match", "-f", "%{file}\n", query], capture_output=True, text=True)
        path = res.stdout.strip().splitlines()[0] if res.returncode == 0 and res.stdout.strip() else ""
        if path and Path(path).is_file():
            return path
    return None


def _load_font(family: str, size: int):
    path = _resolve_font_path(family)
    if path:
        try:
            return ImageFont.truetype(path, size=size)
        except OSError:
            pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _wrap_tokens(tokens: list[str], hl_indices: set[int], max_lines: int) -> list[list[tuple[str, bool]]]:
    """Partition tokens into 1..max_lines visually balanced lines (preserving word order and highlight flags)."""
    tagged = [(tok, i in hl_indices) for i, tok in enumerate(tokens)]
    n = len(tagged)
    if n <= 1 or max_lines <= 1:
        return [tagged]
    if n == 2:
        return [[tagged[0]], [tagged[1]]] if sum(len(t) for t, _ in tagged) >= 9 else [tagged]

    best_lines, best_cost = [tagged], float("inf")
    for k in range(2, min(max_lines, n) + 1):
        # Enumerate contiguous partitions of `n` items into `k` non-empty lines (n <= 7, tiny search space)
        def _splits(start: int, rem: int):
            if rem == 1:
                yield [tagged[start:]]
                return
            for cut in range(start + 1, n - rem + 2):
                for rest in _splits(cut, rem - 1):
                    yield [tagged[start:cut], *rest]

        for cand in _splits(0, k):
            widths = [sum(len(w) for w, _ in line) + len(line) - 1 for line in cand]
            mean_w = sum(widths) / k
            variance = sum((w - mean_w) ** 2 for w in widths) / k
            max_w = max(widths)
            # Prefer pyramid / balanced widths up to ~14 chars per line for bold mobile readability
            cost = variance * 1.4 + max(0.0, max_w - 14) * 9.0 + k * 1.5
            if cost < best_cost:
                best_cost, best_lines = cost, cand
    return best_lines


def _fit_typography(lines: list[list[tuple[str, bool]]], family: str, max_w: int):
    """Choose the largest font size in [68, 124] whose widest line fits inside `max_w`."""
    probe_img = Image.new("RGBA", (16, 16))
    draw = ImageDraw.Draw(probe_img)
    for size in range(124, 66, -4):
        font = _load_font(family, size)
        stroke = max(7, size // 10)
        widest = 0
        for line in lines:
            text = " ".join(w for w, _ in line)
            box = draw.textbbox((0, 0), text, font=font, stroke_width=stroke)
            widest = max(widest, box[2] - box[0])
        if widest <= max_w:
            return font, size, stroke
    font = _load_font(family, 68)
    return font, 68, 7


def _detect_canvas_faces(detector, bgr_canvas) -> list[tuple[int, int, int, int]]:
    """Face bounding boxes (x0, y0, x1, y1) in 1080x1920 output pixels, expanded slightly for forehead/chin."""
    oh, ow = bgr_canvas.shape[:2]
    boxes = []
    for x, y, w, h in _mp_detect(detector, bgr_canvas, 540):
        if w * h < 0.004:
            continue
        x0 = max(0, int((x - 0.08 * w) * ow))
        y0 = max(0, int((y - 0.28 * h) * oh))
        x1 = min(ow, int((x + 1.08 * w) * ow))
        y1 = min(oh, int((y + 1.14 * h) * oh))
        boxes.append((x0, y0, x1, y1))
    return boxes


def _choose_text_y(block_h: int, out_h: int, out_w: int, faces: list[tuple[int, int, int, int]],
                   effective_mode: str, cfg: dict) -> int:
    """Pick top Y of the text block inside the 3:4 profile-grid safe zone while avoiding every detected face."""
    safe_top = int(out_h * 0.145)                  # ~278 px (safe inside 3:4 grid crop [240..1680])
    safe_bottom = int(out_h * 0.835) - block_h     # ~1603 - block_h (above Reels/TikTok bottom chrome)
    if safe_bottom <= safe_top:
        return max(40, (out_h - block_h) // 2)

    top_h, _ = layout_zones(cfg)
    if effective_mode == "split":
        sweet_top = top_h + 36                     # right below the webcam/gameplay seam
    elif effective_mode == "blur_bg":
        fg_h = int(round(out_w * 9 / 16))
        sweet_top = min(safe_bottom, (out_h + fg_h) // 2 + 24)
    elif faces:
        main_face = max(faces, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))
        sweet_top = main_face[3] + 44              # comfortably below the speaker's chin
        if sweet_top > safe_bottom:
            sweet_top = max(safe_top, main_face[1] - block_h - 44)
    else:
        sweet_top = int(out_h * 0.60) - block_h // 2

    sweet_top = min(max(sweet_top, safe_top), safe_bottom)
    pad_x = int(out_w * 0.07)

    best_y, best_cost = sweet_top, float("inf")
    for y in range(safe_top, safe_bottom + 1, 10):
        y1 = y + block_h
        overlap = 0
        for fx0, fy0, fx1, fy1 in faces:
            ix = max(0, min(out_w - pad_x, fx1) - max(pad_x, fx0))
            iy = max(0, min(y1 + 18, fy1) - max(y - 18, fy0))
            overlap += ix * iy
        seam_penalty = 0.0
        if effective_mode == "split" and y < top_h < y1:
            seam_penalty = 400.0  # prefer sitting cleanly below the split seam rather than straddling the webcam chin
        cost = overlap * 50.0 + abs(y - sweet_top) + seam_penalty
        if cost < best_cost:
            best_cost, best_y = cost, y
    return best_y


def _enhance_canvas(bgr_canvas, faces: list[tuple[int, int, int, int]], theme: MoodTheme,
                    text_y: int, block_h: int, effective_mode: str, cfg: dict):
    """Apply subtle clarity/vibrancy pop, subject-aware vignette, mood atmosphere and text readability scrim."""
    oh, ow = bgr_canvas.shape[:2]
    rgb = cv2.cvtColor(bgr_canvas, cv2.COLOR_BGR2RGB)
    pil = Image.fromarray(rgb)
    pil = pil.filter(ImageFilter.UnsharpMask(radius=1.5, percent=115, threshold=3))
    pil = ImageEnhance.Contrast(pil).enhance(1.07)
    pil = ImageEnhance.Color(pil).enhance(1.12)
    arr = np.asarray(pil, dtype=np.float32)

    # Subject-aware vignette: keep a bright spotlight on the main face (or upper-middle) and darken outer edges
    if faces:
        fx0, fy0, fx1, fy1 = max(faces, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))
        cx, cy = 0.5 * (fx0 + fx1) / ow, 0.5 * (fy0 + fy1) / oh
    else:
        cx, cy = 0.5, 0.42
    yy, xx = np.mgrid[0:oh, 0:ow].astype(np.float32)
    dist2 = ((xx / ow - cx) / 0.62) ** 2 + ((yy / oh - cy) / 0.66) ** 2
    vignette = np.clip(1.0 - 0.26 * np.clip(dist2 - 0.22, 0.0, 1.4), 0.64, 1.0)[..., None]
    arr *= vignette

    # Localized smooth dark scrim right behind the headline block so text is readable on bright backgrounds
    band_center = text_y + block_h * 0.5
    sigma = max(block_h * 0.68, 110.0)
    scrim = 0.46 * np.exp(-0.5 * ((yy - band_center) / sigma) ** 2)[..., None]
    arr *= (1.0 - scrim)

    # Subtle bottom-edge mood glow (14% max) for instant visual personality without tinting faces
    bottom_ramp = np.clip((yy / oh - 0.68) / 0.32, 0.0, 1.0)[..., None] ** 1.6
    glow_rgb = np.array(theme.glow, dtype=np.float32).reshape((1, 1, 3))
    arr = arr * (1.0 - 0.15 * bottom_ramp) + glow_rgb * (0.15 * bottom_ramp)

    # Sleek glowing accent line along the webcam/gameplay seam in split layouts
    if effective_mode == "split":
        top_h, _ = layout_zones(cfg)
        seam_band = np.exp(-0.5 * ((yy - top_h) / 3.0) ** 2)[..., None]
        accent_rgb = np.array(theme.accent, dtype=np.float32).reshape((1, 1, 3))
        arr = arr * (1.0 - 0.85 * seam_band) + accent_rgb * (0.85 * seam_band)

    return Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), mode="RGB")


def _render_headline_layer(size: tuple[int, int], lines: list[list[tuple[str, bool]]], theme: MoodTheme,
                           text_y: int, ccfg: dict):
    """Render stacked multi-line headline with mood glow, 3D extruded stroke and power-word colour onto RGBA."""
    ow, oh = size
    family = str(ccfg.get("font", "Montserrat Black"))
    max_w = int(ow * 0.86)
    font, font_size, stroke = _fit_typography(lines, family, max_w)
    line_gap = max(10, int(font_size * 0.14))
    space_w = max(16, int(font_size * 0.27))

    # Measure every word so mixed white + accent words on the same line align with exact spacing
    dummy = ImageDraw.Draw(Image.new("RGBA", (16, 16)))
    measured = []
    total_h = 0
    for line in lines:
        word_boxes = []
        line_w, line_h = 0, 0
        for i, (word, is_hl) in enumerate(line):
            b = dummy.textbbox((0, 0), word, font=font, stroke_width=stroke)
            ww, wh = b[2] - b[0], b[3] - b[1]
            word_boxes.append((word, is_hl, ww, wh, b[0], b[1]))
            line_w += ww + (space_w if i > 0 else 0)
            line_h = max(line_h, wh)
        measured.append((line_w, line_h, word_boxes))
        total_h += line_h
    total_h += line_gap * max(0, len(measured) - 1)

    glow_layer = Image.new("RGBA", (ow, oh), (0, 0, 0, 0))
    shadow_layer = Image.new("RGBA", (ow, oh), (0, 0, 0, 0))
    text_layer = Image.new("RGBA", (ow, oh), (0, 0, 0, 0))
    g_draw = ImageDraw.Draw(glow_layer)
    s_draw = ImageDraw.Draw(shadow_layer)
    t_draw = ImageDraw.Draw(text_layer)

    # Optional mood pill badge above the headline (off by default unless enabled in config.json -> cover.show_mood_badge)
    if ccfg.get("show_mood_badge", False):
        b_font = _load_font(family, max(28, int(font_size * 0.32)))
        bb = dummy.textbbox((0, 0), theme.label, font=b_font)
        bw, bh = bb[2] - bb[0] + 40, bb[3] - bb[1] + 20
        bx, by = (ow - bw) // 2, max(40, text_y - bh - 22)
        t_draw.rounded_rectangle((bx, by, bx + bw, by + bh), radius=bh // 2,
                                 fill=(*theme.accent, 235), outline=(0, 0, 0, 220), width=4)
        fg = (12, 12, 16, 255) if sum(theme.accent) > 420 else (255, 255, 255, 255)
        t_draw.text((bx + 20 - bb[0], by + 10 - bb[1]), theme.label, font=b_font, fill=fg)

    cur_y = text_y
    extrude = max(5, font_size // 16)
    for line_w, line_h, word_boxes in measured:
        cur_x = (ow - line_w) // 2
        for word, is_hl, ww, _, bx0, by0 in word_boxes:
            px, py = cur_x - bx0, cur_y - by0
            # Soft ambient drop shadow
            s_draw.text((px, py + extrude + 4), word, font=font, fill=(0, 0, 0, 210),
                        stroke_width=stroke + 4, stroke_fill=(0, 0, 0, 210))
            if is_hl:
                g_draw.text((px, py), word, font=font, fill=(*theme.accent, 155),
                            stroke_width=stroke + 10, stroke_fill=(*theme.glow, 135))
            # Solid 3D black extrusion + crisp foreground letterform
            t_draw.text((px, py + extrude), word, font=font, fill=(0, 0, 0, 255),
                        stroke_width=stroke, stroke_fill=(0, 0, 0, 255))
            fill = (*theme.accent, 255) if is_hl else (255, 255, 255, 255)
            t_draw.text((px, py), word, font=font, fill=fill,
                        stroke_width=stroke, stroke_fill=(0, 0, 0, 255))
            cur_x += ww + space_w
        cur_y += line_h + line_gap

    shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(radius=12))
    glow_layer = glow_layer.filter(ImageFilter.GaussianBlur(radius=16))
    combined = Image.alpha_composite(shadow_layer, glow_layer)
    combined = Image.alpha_composite(combined, text_layer)
    if abs(theme.slant) > 0.1:
        combined = combined.rotate(-theme.slant, resample=Image.Resampling.BICUBIC,
                                   center=(ow / 2, text_y + total_h / 2))
    return combined, total_h


def _estimate_block_height(lines: list[list[tuple[str, bool]]], family: str, out_w: int) -> int:
    _, font_size, stroke = _fit_typography(lines, family, int(out_w * 0.86))
    return len(lines) * (font_size + stroke * 2) + max(0, len(lines) - 1) * max(10, int(font_size * 0.14))


# ----------------------------------------------------------------------------- public API
def attach_cover(mp4_path: Path, cover_path: Path) -> None:
    """Losslessly mux `cover_path` into `mp4_path` as an MP4 attached_pic stream (replaces any prior attached_pic)."""
    mp4_path, cover_path = Path(mp4_path).resolve(), Path(cover_path).resolve()
    if not mp4_path.exists():
        raise FileNotFoundError(f"video file not found: {mp4_path}")
    if not cover_path.exists():
        raise FileNotFoundError(f"cover file not found: {cover_path}")
    tmp = mp4_path.with_name(f"_tmp_cover_{mp4_path.name}")
    cmd = [
        *FFMPEG,
        "-i", str(mp4_path),
        "-i", str(cover_path),
        "-map", "0:v:0",
        "-map", "0:a?",
        "-map", "1:v:0",
        "-c", "copy",
        "-disposition:v:1", "attached_pic",
        "-movflags", "+faststart",
        str(tmp),
    ]
    try:
        _run(cmd)
        tmp.replace(mp4_path)
    finally:
        tmp.unlink(missing_ok=True)


def generate_cover(source: Path, clip: dict, out_dir: Path, stem: str, layout: str, cfg: dict,
                   words: list[dict], profile: AudioProfile | None = None,
                   split_preset: str | None = None, mp4_path: Path | None = None) -> Path:
    """Create personalized 1080x1920 cover image `out_dir/<stem>.jpg` and optionally attach it to `mp4_path`."""
    _require_deps()
    ccfg = cfg.get("cover", {})
    rcfg = cfg["reframe"]
    ow, oh = int(rcfg["output_width"]), int(rcfg["output_height"])
    t0, t1 = clip_bounds(clip, cfg)

    clip_ws = [w for w in words if w["end"] > t0 and w["start"] < t1]
    clip_text = " ".join(w["word"] for w in clip_ws)
    theme = classify_mood(clip, clip_text, profile, t0, t1)
    tokens, hl = _headline_tokens(clip, ccfg)
    lines = _wrap_tokens(tokens, hl, max(1, int(ccfg.get("max_lines", 3))))

    scfg = _split_cfg(cfg)
    hint = hint_corner(cfg, split_preset) if layout in ("split", "smart_split") else None
    n_cands = max(3, int(ccfg.get("candidate_frames", 8)))
    cands = _candidate_timestamps(t0, t1, clip_ws, profile, n_cands)

    detector = _make_detector(scfg)
    try:
        best_frame, best_faces, best_t, best_score = None, [], (t0 + t1) / 2, -1.0
        for t, exc in cands:
            frame = _read_frame(source, t)
            if frame is None:
                continue
            faces = detect_faces(detector, frame, hint, scfg)
            s = _score_frame(frame, exc, faces)
            if s > best_score:
                best_frame, best_faces, best_t, best_score = frame, faces, t, s

        if best_frame is None:
            info = probe(source)
            mid = min(max((t0 + t1) / 2, 0.0), max(info.duration - 0.1, 0.0))
            best_frame = _read_frame(source, mid)
            if best_frame is None:
                raise RuntimeError(f"could not decode any cover frame for {stem}")
            best_faces, best_t = detect_faces(detector, best_frame, hint, scfg), mid

        canvas_bgr, eff_mode = _reframe_clean_frame(best_frame, best_faces, layout, cfg, split_preset)
        canvas_faces = _detect_canvas_faces(detector, canvas_bgr)
    finally:
        detector.close()

    family = str(ccfg.get("font", "Montserrat Black"))
    est_h = _estimate_block_height(lines, family, ow)
    text_y = _choose_text_y(est_h, oh, ow, canvas_faces, eff_mode, cfg)
    base_rgb = _enhance_canvas(canvas_bgr, canvas_faces, theme, text_y, est_h, eff_mode, cfg)
    overlay_rgba, _ = _render_headline_layer((ow, oh), lines, theme, text_y, ccfg)
    final_rgb = Image.alpha_composite(base_rgb.convert("RGBA"), overlay_rgba).convert("RGB")

    ext = "png" if str(ccfg.get("format", "jpg")).lower().lstrip(".") == "png" else "jpg"
    out_dir.mkdir(parents=True, exist_ok=True)
    cover_path = out_dir / f"{stem}.{ext}"
    if ext == "png":
        final_rgb.save(cover_path, format="PNG", optimize=True)
    else:
        quality = min(100, max(75, int(ccfg.get("jpeg_quality", 94))))
        final_rgb.save(cover_path, format="JPEG", quality=quality, subsampling=0, optimize=True)

    headline_preview = " / ".join(" ".join(w for w, _ in ln) for ln in lines)
    print(f"[cover] {cover_path.name}  (mood={theme.name}, frame={best_t - t0:+.1f}s, text={headline_preview!r})")

    if mp4_path is not None and mp4_path.exists() and bool(ccfg.get("attach_to_mp4", True)):
        attach_cover(mp4_path, cover_path)
    return cover_path
