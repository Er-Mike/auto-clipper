"""Step 4a: broadcast-quality 16:9 -> 9:16 reframing engine (always exactly 1080x1920).

Layouts (--layout):
  smart_face   OpenCV + MediaPipe face tracking with deadzone, EMA smoothing, cut snapping and no-face hold.
  smart_split  Scene-aware adaptive split-screen for Twitch VODs / edited reaction videos. The pre-cut clip is
               segmented into shots (hard cuts / zoom cuts); every shot is classified as a whole:
                 FULLSCREEN_SPEAKER  large or centred face      -> full-screen smart_face tracking
                 SPLIT_CORNER_CAM    small face in a corner     -> face-guided webcam (top 40%) + content (bottom 60%)
                 NO_CAM_CONTENT      no usable face             -> blur_bg or center fallback (config)
  split        Static webcam box on top + gameplay below, from normalized (0.0-1.0) boxes in config.json.
  center       Pure FFmpeg center crop.
  blur_bg      Full 16:9 frame over a blurred 9:16 background.

smart_face and smart_split PRE-CUT the clip first (workspace/temp_clip_X.mp4, accurate seek), analyse it with
OpenCV, then pipe raw BGR24 frames into ONE ffmpeg encode that also takes the audio from the pre-cut clip and
burns the .ass subtitles. The three pure-FFmpeg layouts seek, filter, burn subtitles and encode in a single pass.

Every crop/scale dimension is even, every output is setsar=1, nothing is ever stretched.
"""
import json
import re
import shutil
import subprocess
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from fractions import Fraction
from functools import lru_cache
from pathlib import Path

import audio_master

try:
    import cv2
    import numpy as np
except ImportError:  # only the OpenCV-based layouts and the previews need it
    cv2 = np = None

LAYOUTS = ("smart_face", "smart_split", "split", "center", "blur_bg")
MODE_FULL, MODE_SPLIT, MODE_NONE = "FULLSCREEN_SPEAKER", "SPLIT_CORNER_CAM", "NO_CAM_CONTENT"
FFMPEG = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
SAFE_NAME = re.compile(r"[A-Za-z0-9_.\-]+")


# ----------------------------------------------------------------------------- tooling helpers
def _require_tools() -> None:
    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            raise RuntimeError(f"{tool} not found in PATH (sudo apt install ffmpeg)")


def _require_cv() -> None:
    if cv2 is None:
        raise RuntimeError("this layout needs OpenCV: pip install opencv-python-headless")


def _hms(seconds: float) -> str:
    s = int(max(0, seconds))
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def _run(cmd: list[str], cwd: Path | None = None) -> None:
    result = subprocess.run(cmd, cwd=cwd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    if result.returncode != 0:
        tail = "\n".join(result.stderr.strip().splitlines()[-8:])
        raise RuntimeError(f"ffmpeg failed:\n{tail}")


@dataclass
class VideoInfo:
    width: int
    height: int
    fps: float
    fps_str: str
    duration: float


def _rate(value: str | None) -> Fraction | None:
    try:
        fr = Fraction(value or "0/0")
        return fr if fr > 0 else None
    except (ZeroDivisionError, ValueError):
        return None


def probe(path: Path) -> VideoInfo:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height,avg_frame_rate,r_frame_rate:format=duration",
         "-of", "json", str(path)],
        capture_output=True, text=True,
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise RuntimeError(f"ffprobe failed for {path}: {result.stderr.strip()}")
    data = json.loads(result.stdout)
    if not data.get("streams"):
        raise RuntimeError(f"No video stream in {path}")
    st = data["streams"][0]
    fps = _rate(st.get("avg_frame_rate")) or _rate(st.get("r_frame_rate")) or Fraction(30)
    return VideoInfo(
        width=int(st["width"]),
        height=int(st["height"]),
        fps=float(fps),
        fps_str=f"{fps.numerator}/{fps.denominator}",
        duration=float(data.get("format", {}).get("duration") or 0.0),
    )


# ----------------------------------------------------------------------------- encoder selection
@lru_cache(maxsize=1)
def _nvenc_works() -> bool:
    """Real test encode: the encoder can be compiled in yet unusable (no driver / no GPU / session limit)."""
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
         "-i", "color=c=black:s=320x240:r=25:d=0.2", "-c:v", "h264_nvenc", "-f", "null", "-"],
        capture_output=True,
    )
    return result.returncode == 0


def pick_encoder(cfg: dict) -> str:
    if cfg["encode"].get("prefer_nvenc", True) and _nvenc_works():
        return "h264_nvenc"
    return "libx264"


def _video_args(enc: str, ecfg: dict, high_quality: bool = False) -> list[str]:
    if enc == "h264_nvenc":
        cq = 14 if high_quality else ecfg.get("nvenc_cq", 23)
        return ["-c:v", "h264_nvenc", "-preset", ecfg.get("nvenc_preset", "p4"), "-rc", "vbr",
                "-cq", str(cq), "-b:v", "0", "-profile:v", "high", "-pix_fmt", "yuv420p"]
    crf = 12 if high_quality else ecfg.get("x264_crf", 20)
    return ["-c:v", "libx264", "-preset", ecfg.get("x264_preset", "veryfast"), "-crf", str(crf),
            "-profile:v", "high", "-pix_fmt", "yuv420p"]


def _audio_args(ecfg: dict, bitrate: str | None = None) -> list[str]:
    return ["-c:a", "aac", "-b:a", bitrate or ecfg.get("audio_bitrate", "192k")]


def _with_fallback(enc: str, attempt) -> None:
    """Run attempt(encoder); if NVENC fails at runtime, retry once with libx264."""
    try:
        attempt(enc)
    except RuntimeError as exc:
        if enc != "h264_nvenc":
            raise
        reason = str(exc).strip().splitlines()[-1] if str(exc).strip() else "unknown error"
        print(f"[reframe] h264_nvenc failed ({reason}); retrying with libx264")
        attempt("libx264")


# ----------------------------------------------------------------------------- layout geometry / graphs
def layout_zones(cfg: dict) -> tuple[int, int]:
    """(webcam_height, gameplay_height) of the split layouts in output pixels; renderer uses the seam position."""
    out_h = cfg["reframe"]["output_height"]
    top = int(round(out_h * cfg["reframe"]["split"]["top_ratio"])) & ~1
    return top, out_h - top


def _norm_box(box: dict) -> tuple[float, float, float, float]:
    x = min(max(float(box["x"]), 0.0), 1.0)
    y = min(max(float(box["y"]), 0.0), 1.0)
    w = min(max(float(box["w"]), 0.01), 1.0 - x)
    h = min(max(float(box["h"]), 0.01), 1.0 - y)
    if w <= 0 or h <= 0:
        raise ValueError(f"invalid normalized box {box}")
    return x, y, w, h


def resolve_split_boxes(cfg: dict, preset: str | None = None):
    scfg = cfg["reframe"]["split"]
    name = preset or scfg["preset"]
    if name not in scfg["presets"]:
        raise ValueError(f"unknown split preset '{name}' (available: {', '.join(scfg['presets'])})")
    return _norm_box(scfg["presets"][name]), _norm_box(scfg["game_region"])


def _crop_expr(box) -> str:
    """FFmpeg crop with even dimensions computed from the real input size (works for 720p/1080p/1440p/...)."""
    x, y, w, h = box
    return (f"crop=w=2*trunc(iw*{w:.6f}/2):h=2*trunc(ih*{h:.6f}/2):"
            f"x=2*trunc(iw*{x:.6f}/2):y=2*trunc(ih*{y:.6f}/2)")


def _graph_center(cfg: dict) -> str:
    ow, oh = cfg["reframe"]["output_width"], cfg["reframe"]["output_height"]
    return f"[0:v]crop=2*trunc(ih*9/16/2):ih,scale={ow}:{oh}:flags=lanczos,setsar=1[vbase]"


def _graph_blur_bg(cfg: dict) -> str:
    ow, oh = cfg["reframe"]["output_width"], cfg["reframe"]["output_height"]
    bw, bh = (ow // 4) & ~1, (oh // 4) & ~1
    # Blur at quarter resolution then scale back up: sigma 7.5 here equals gblur sigma=30 at full 1080x1920,
    # looks identical on a background and runs roughly 10x faster.
    return (
        "[0:v]split=2[bgsrc][fgsrc];"
        f"[bgsrc]scale={bw}:{bh}:force_original_aspect_ratio=increase:flags=bilinear,crop={bw}:{bh},"
        f"gblur=sigma={30 / 4:g},scale={ow}:{oh}:flags=bicubic,setsar=1[bg];"
        f"[fgsrc]scale={ow}:-2:flags=lanczos,setsar=1[fg];"
        # (H-h)/2 rounded down to an even number so chroma planes stay aligned
        "[bg][fg]overlay=x=(W-w)/2:y=2*trunc((H-h)/4),setsar=1[vbase]"
    )


def _graph_split(cfg: dict, preset: str | None) -> str:
    ow = cfg["reframe"]["output_width"]
    top_h, bottom_h = layout_zones(cfg)
    cam, game = resolve_split_boxes(cfg, preset)
    return (
        "[0:v]split=2[camsrc][gamesrc];"
        f"[camsrc]{_crop_expr(cam)},scale={ow}:{top_h}:force_original_aspect_ratio=increase:flags=lanczos,"
        f"crop={ow}:{top_h},setsar=1[cam];"
        f"[gamesrc]{_crop_expr(game)},scale={ow}:{bottom_h}:force_original_aspect_ratio=increase:flags=lanczos,"
        f"crop={ow}:{bottom_h},setsar=1[game];"
        "[cam][game]vstack=inputs=2[vbase]"
    )


def _layout_graph(layout: str, cfg: dict, split_preset: str | None) -> str:
    if layout == "center":
        return _graph_center(cfg)
    if layout == "blur_bg":
        return _graph_blur_bg(cfg)
    if layout == "split":
        return _graph_split(cfg, split_preset)
    raise ValueError(f"unknown layout '{layout}' (choose from {', '.join(LAYOUTS)})")


# ----------------------------------------------------------------------------- preview drawing helpers
def _label(img, text: str, org: tuple[int, int], scale: float, fg=(255, 255, 255)) -> None:
    """Text on a black pill, clamped so it always stays inside the image."""
    thick = max(1, int(round(scale * 2)))
    (tw, th), base = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, scale, thick)
    x = int(min(max(org[0], 0), max(img.shape[1] - tw - 6, 0)))
    y = int(min(max(org[1], th + 4), img.shape[0] - base - 3))
    cv2.rectangle(img, (x, y - th - 4), (x + tw + 6, y + base + 2), (0, 0, 0), -1)
    cv2.putText(img, text, (x + 3, y - 1), cv2.FONT_HERSHEY_SIMPLEX, scale, fg, thick, cv2.LINE_AA)


def _draw_grid(img, boxes):
    """Subtle 0.0-1.0 coordinate grid (a line every 0.1 on both axes, labeled) plus the labeled crop boxes.
    boxes = [(name, (x, y, w, h) normalized, BGR color), ...]"""
    h, w = img.shape[:2]
    s = max(h / 1080.0, 0.5)
    line = max(1, int(round(s)))
    overlay = img.copy()
    for k in range(1, 10):
        x, y = int(round(w * k / 10)), int(round(h * k / 10))
        cv2.line(overlay, (x, 0), (x, h - 1), (255, 255, 255), line, cv2.LINE_AA)
        cv2.line(overlay, (0, y), (w - 1, y), (255, 255, 255), line, cv2.LINE_AA)
    img = cv2.addWeighted(overlay, 0.30, img, 0.70, 0)
    for _, (x, y, bw, bh), color in boxes:
        p0 = (int(round(x * w)), int(round(y * h)))
        p1 = (int(round((x + bw) * w)), int(round((y + bh) * h)))
        cv2.rectangle(img, p0, p1, color, max(2, int(round(5 * s))), cv2.LINE_AA)
    scale = 0.55 * s
    for k in range(0, 11):
        text = f"{k / 10:.1f}"
        _label(img, text, (int(round(w * k / 10)) + 4, int(26 * s)), scale)          # x axis (top edge)
        if k:
            _label(img, text, (4, int(round(h * k / 10)) + int(22 * s)), scale)      # y axis (left edge)
    for name, (x, y, bw, bh), color in boxes:
        _label(img, f"{name}  x={x:.2f} y={y:.2f} w={bw:.2f} h={bh:.2f}",
               (int(x * w) + 8, int(y * h) + int(60 * s)), 0.7 * s, color)
    return img


# ----------------------------------------------------------------------------- static split calibration preview
def preview_split(source: Path, workspace: Path, cfg: dict, preset: str | None = None,
                  timestamp: float | None = None, safe_zone: bool = False) -> Path:
    """workspace/split_preview.png          -> the static split layout rendered from one source frame.
       workspace/split_preview_safezone.png -> same 9:16 frame with TikTok/Reels/Shorts Safe-Zone & Hook/Sub guides.
       workspace/split_preview_source.png   -> that source frame with a labeled 0.0-1.0 grid (line every 0.1)
                                               and the webcam box (red) / gameplay box (green)."""
    import profiles

    _require_tools()
    _require_cv()
    source, workspace = Path(source).resolve(), Path(workspace).resolve()
    if not source.exists():
        raise FileNotFoundError(f"{source} not found - run the download step first")
    info = probe(source)
    t = timestamp if timestamp is not None else info.duration / 2
    t = min(max(t, 0.0), max(info.duration - 0.1, 0.0))

    out = workspace / "split_preview.png"
    _run([*FFMPEG, "-ss", f"{t:.3f}", "-i", str(source), "-filter_complex", _graph_split(cfg, preset),
          "-map", "[vbase]", "-frames:v", "1", "-update", "1", str(out)])

    safe_out = workspace / "split_preview_safezone.png"
    prev_img = cv2.imread(str(out))
    if prev_img is not None:
        sz_img = profiles.draw_safe_zone_overlay(prev_img, cfg, layout="split", show_guides=True)
        cv2.imwrite(str(safe_out), sz_img)

    cam, game = resolve_split_boxes(cfg, preset)
    frame_png = workspace / "_preview_frame.png"
    try:
        _run([*FFMPEG, "-ss", f"{t:.3f}", "-i", str(source), "-frames:v", "1", "-update", "1", str(frame_png)])
        img = cv2.imread(str(frame_png))
    finally:
        frame_png.unlink(missing_ok=True)
    if img is None:
        raise RuntimeError("could not read the extracted preview frame")

    name = preset or cfg["reframe"]["split"]["preset"]
    src_out = workspace / "split_preview_source.png"
    cv2.imwrite(str(src_out), _draw_grid(img, [("GAME", game, (0, 200, 0)), (f"CAM {name}", cam, (0, 0, 255))]))
    print(f"[reframe] preview at {t:.1f}s -> {out}")
    if safe_out.exists():
        print(f"[reframe] social safe-zone overlay -> {safe_out}")
    print(f"[reframe] grid + crop boxes drawn on source -> {src_out}")
    return safe_out if (safe_zone and safe_out.exists()) else out


# ----------------------------------------------------------------------------- smart_face: geometry
@dataclass
class CropGeom:
    src_w: int
    src_h: int
    out_w: int
    out_h: int
    win_w: float   # exact 9:16 window width in source pixels (e.g. 607.5 for 1080p)
    win_h: float
    y0: int
    scale: float   # one uniform scale factor for both axes -> zero distortion

    @property
    def max_x(self) -> float:
        return max(0.0, self.src_w - self.win_w)

    @property
    def crop_w(self) -> int:  # integer even crop used when downscaling
        return int(self.win_w) & ~1

    @property
    def crop_h(self) -> int:
        return int(self.win_h) & ~1


def build_geom(src_w: int, src_h: int, out_w: int, out_h: int) -> CropGeom:
    if src_w * out_h < src_h * out_w:  # source already narrower than 9:16: crop vertically instead
        win_w = float(src_w)
        win_h = win_w * out_h / out_w
    else:  # normal case: full source height, 9:16 window sliding horizontally
        win_h = float(src_h & ~1)
        win_w = win_h * out_w / out_h
    y0 = int((src_h - win_h) / 2) & ~1
    return CropGeom(src_w, src_h, out_w, out_h, win_w, win_h, y0, out_h / win_h)


def _render_frame(frame, g: CropGeom, x: float):
    """Crop the 9:16 window at (sub-pixel) x and scale to out_w x out_h in a single resampling step."""
    if g.scale >= 1.0:  # upscaling: sub-pixel translation + Lanczos keeps slow pans perfectly smooth
        m = np.float32([[g.scale, 0, -x * g.scale], [0, g.scale, -g.y0 * g.scale]])
        return cv2.warpAffine(frame, m, (g.out_w, g.out_h), flags=cv2.INTER_LANCZOS4,
                              borderMode=cv2.BORDER_REPLICATE)
    xi = int(x) & ~1  # downscaling (>1080p sources): integer even crop + area resampling avoids aliasing
    crop = frame[g.y0:g.y0 + g.crop_h, xi:xi + g.crop_w]
    return cv2.resize(crop, (g.out_w, g.out_h), interpolation=cv2.INTER_AREA)


# ----------------------------------------------------------------------------- smart_face: virtual camera
class FaceCamera:
    """Tripod-style virtual camera. Feed it one detection result per frame via step(); it appends the
    camera centre (source pixels) for every frame to self.centers.

    - Deadzone with hysteresis: the camera only starts moving once the face is > deadzone from the camera
      centre, and keeps going until it has (almost) caught up.
    - EMA smoothing (alpha is defined per 30 fps frame and rescaled for other frame rates).
    - Snapping: a histogram cut, or a sustained jump of the largest face by > scene_cut_jump of the frame
      width, resets the camera instantly. Snaps are back-filled to where the cut/switch really started so
      there is never a half-second pan across empty background.
    - No face: hold the last position for hold_seconds, then ease back toward the horizontal centre.
    """

    def __init__(self, src_w: int, fps: float, scfg: dict):
        norm = 30.0 / fps
        self.center = src_w / 2
        self.cam = self.center
        self.deadzone = scfg["deadzone"] * src_w
        self.release = self.deadzone * 0.25
        self.jump_px = scfg["scene_cut_jump"] * src_w
        self.hist_cut_threshold = scfg["hist_cut_threshold"]
        self.detect_step = max(1, int(scfg["detect_every_n_frames"]))
        self.hold_frames = int(round(scfg["hold_seconds"] * fps))
        self.snap_window = int(round(0.5 * fps))
        self.confirm = int(scfg.get("jump_confirm_detections", 3))
        self.alpha = 1 - (1 - scfg["alpha"]) ** norm
        self.ease = 1 - (1 - scfg["ease_back_alpha"]) ** norm

        self.centers: list[float] = []
        self.face_x: float | None = None
        self.last_seen = -10 ** 9
        self.ever_seen = False
        self.moving = False
        self.pending = 0
        self.pending_start = 0
        self.snap_until = 0
        self.backfill_from: int | None = 0  # leading frames before the first face adopt its position

    def needs_detection(self, idx: int) -> bool:
        return idx % self.detect_step == 0 or idx < self.snap_until

    def mark_cut(self, idx: int) -> None:
        self.snap_until = idx + self.snap_window
        if self.ever_seen:
            self.backfill_from = idx

    def _snap(self, idx: int, fx: float) -> None:
        self.cam = self.face_x = fx
        self.last_seen = idx
        self.moving = False
        self.pending = 0
        self.ever_seen = True
        if self.backfill_from is not None:
            for i in range(self.backfill_from, len(self.centers)):
                self.centers[i] = fx
            self.backfill_from = None

    def step(self, idx: int, fx: float | None) -> None:
        if fx is not None:
            in_cut = idx < self.snap_until
            if not self.ever_seen or (in_cut and abs(fx - self.cam) > self.deadzone):
                self._snap(idx, fx)
            elif not in_cut and abs(fx - self.face_x) > self.jump_px:
                # Large jump (other speaker became the largest face): require several consecutive
                # detections so a momentary mis-detection never yanks the camera around.
                if self.pending == 0:
                    self.pending_start = idx
                self.pending += 1
                if self.pending >= self.confirm:
                    self.backfill_from = self.pending_start
                    self._snap(idx, fx)
            else:
                self.pending = 0
                self.face_x = fx
                self.last_seen = idx

        if self.face_x is not None and idx - self.last_seen <= self.hold_frames:
            delta = self.face_x - self.cam
            if self.moving:
                if abs(delta) < self.release:
                    self.moving = False
            elif abs(delta) > self.deadzone:
                self.moving = True
            if self.moving:
                self.cam += self.alpha * delta
        else:  # no face for longer than hold_seconds: ease gently back to centre
            self.cam += self.ease * (self.center - self.cam)
            self.moving = False
        self.centers.append(self.cam)


def _detect_face_x(detector, frame, det_w: int) -> float | None:
    """Centre x (source pixels) of the largest detected face, or None."""
    h, w = frame.shape[:2]
    if w > det_w:
        frame = cv2.resize(frame, (det_w, max(1, int(h * det_w / w))), interpolation=cv2.INTER_AREA)
    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
    rgb.flags.writeable = False
    result = detector.process(rgb)
    if not result.detections:
        return None
    box = max(
        (d.location_data.relative_bounding_box for d in result.detections),
        key=lambda b: b.width * b.height,
    )
    return (box.xmin + box.width / 2) * w


def _analyze_faces(clip: Path, geom: CropGeom, fps: float, scfg: dict) -> list[float]:
    """Pass 1: per-frame crop-window left edge (source pixels, clamped to [0, src_w - win_w])."""
    if cv2 is None:
        raise RuntimeError("smart_face needs OpenCV: pip install opencv-python-headless")
    try:
        import mediapipe as mp
    except ImportError as exc:
        raise RuntimeError("smart_face needs MediaPipe: pip install mediapipe==0.10.14") from exc

    camera = FaceCamera(geom.src_w, fps, scfg)
    detector = mp.solutions.face_detection.FaceDetection(
        model_selection=scfg.get("model_selection", 1),
        min_detection_confidence=scfg.get("min_confidence", 0.5),
    )
    cap = cv2.VideoCapture(str(clip))
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 1
    det_w = int(scfg.get("detect_width", 640))
    prev_hist, idx = None, 0
    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            tiny = cv2.cvtColor(cv2.resize(frame, (160, 90), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
            hist = cv2.calcHist([tiny], [0], None, [64], [0, 256])
            cv2.normalize(hist, hist, 1.0, 0.0, cv2.NORM_L1)
            if prev_hist is not None and cv2.compareHist(prev_hist, hist, cv2.HISTCMP_BHATTACHARYYA) \
                    > camera.hist_cut_threshold:
                camera.mark_cut(idx)
            prev_hist = hist

            fx = _detect_face_x(detector, frame, det_w) if camera.needs_detection(idx) else None
            camera.step(idx, fx)
            idx += 1
            if idx % 150 == 0:
                print(f"\r[reframe] tracking faces {idx}/{total} frames", end="", flush=True)
    finally:
        cap.release()
        detector.close()
    if idx >= 150:
        print()
    if not camera.centers:
        raise RuntimeError(f"Could not decode any frames from {clip}")
    if not camera.ever_seen:
        print("[reframe] no face found in this clip, using a static center crop")
    return [min(max(c - geom.win_w / 2, 0.0), geom.max_x) for c in camera.centers]


# ----------------------------------------------------------------------------- smart_split: faces + voting
@dataclass
class Face:
    """Centre and size, all normalised 0-1 relative to the FULL source frame."""
    cx: float
    cy: float
    w: float
    h: float

    @property
    def area(self) -> float:
        return self.w * self.h


def _face(cx: float, cy: float, w: float, h: float) -> Face:
    clamp = lambda v: min(max(v, 0.0), 1.0)
    return Face(clamp(cx), clamp(cy), clamp(w), clamp(h))


def corner_of(cx: float, cy: float) -> str:
    """'tl' | 'tr' | 'bl' | 'br' for a normalized point."""
    return ("t" if cy < 0.5 else "b") + ("l" if cx < 0.5 else "r")


def hint_corner(cfg: dict, preset: str | None) -> str | None:
    """Corner implied by the webcam preset (its box centre); used as the first place to look for the webcam."""
    (x, y, w, h), _ = resolve_split_boxes(cfg, preset)
    return corner_of(x + w / 2, y + h / 2)


def _split_cfg(cfg: dict) -> dict:
    """smart_split settings on top of smart_face's (tracking params are shared)."""
    return {**cfg["reframe"]["smart_face"], **cfg["reframe"]["smart_split"]}


def _make_detector(scfg: dict):
    try:
        import mediapipe as mp
    except ImportError as exc:
        raise RuntimeError("smart_split needs MediaPipe: pip install mediapipe==0.10.14") from exc
    return mp.solutions.face_detection.FaceDetection(
        model_selection=scfg.get("model_selection", 1),
        min_detection_confidence=scfg.get("min_confidence", 0.5),
    )


def _mp_detect(detector, bgr, max_w: int) -> list[tuple[float, float, float, float]]:
    """Relative boxes (xmin, ymin, w, h) of all faces in `bgr`, relative to `bgr` itself."""
    h, w = bgr.shape[:2]
    if h < 8 or w < 8:
        return []
    if w > max_w:
        bgr = cv2.resize(bgr, (max_w, max(1, int(h * max_w / w))), interpolation=cv2.INTER_AREA)
    rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
    rgb.flags.writeable = False
    result = detector.process(rgb)
    boxes = []
    for d in result.detections or []:
        b = d.location_data.relative_bounding_box
        boxes.append((b.xmin, b.ymin, b.width, b.height))
    return boxes


def vote_face(face: Face, scfg: dict) -> str | None:
    """'full' (big or centred face), a corner label ('tl'/'tr'/'bl'/'br') for a side/corner face, or None
    (small face in the middle of the frame: not a webcam, ignored)."""
    if face.h >= scfg["fullscreen_face_height"]:
        return "full"
    lo, hi = scfg["center_zone"]
    if lo <= face.cx <= hi:
        return "full" if face.h >= scfg["center_min_face_height"] else None
    return corner_of(face.cx, face.cy)


def detect_faces(detector, frame, hint: str | None, scfg: dict) -> list[Face]:
    """All faces in one frame.

    MediaPipe's detector works on a ~192 px internal image, so a webcam face in a corner of a 1080p frame is only
    a few pixels there. So after the full-frame pass (which finds big / zoomed-in faces) the hinted corner region
    is cropped from the ORIGINAL frame and detected separately; if nothing usable was found anywhere, the other
    three corners are scanned too (auto-detected webcam corner).
    """
    fh, fw = frame.shape[:2]
    max_w = int(scfg.get("detect_width", 640))
    faces = [_face(x + w / 2, y + h / 2, w, h) for x, y, w, h in _mp_detect(detector, frame, max_w)]
    if faces and max(f.h for f in faces) >= scfg["fullscreen_face_height"]:
        return faces  # zoomed-in speaker: corner scans would only produce partial-face noise

    rw, rh = scfg["corner_region"]["w"], scfg["corner_region"]["h"]

    def scan(corner: str) -> int:
        x0 = 0.0 if corner[1] == "l" else 1.0 - rw
        y0 = 0.0 if corner[0] == "t" else 1.0 - rh
        crop = frame[int(y0 * fh):int((y0 + rh) * fh), int(x0 * fw):int((x0 + rw) * fw)]
        found = 0
        for x, y, w, h in _mp_detect(detector, crop, max_w):
            faces.append(_face(x0 + (x + w / 2) * rw, y0 + (y + h / 2) * rh, w * rw, h * rh))
            found += 1
        return found

    found = scan(hint) if hint else 0
    if not found and not any(vote_face(f, scfg) for f in faces) and scfg.get("auto_corner_scan", True):
        for corner in ("tl", "tr", "bl", "br"):
            if corner != hint:
                scan(corner)
    return faces


# ----------------------------------------------------------------------------- smart_split: shots
@dataclass
class Shot:
    start: int                       # first frame (inclusive) in the pre-cut clip
    end: int                         # last frame (exclusive)
    mode: str
    corner: str | None = None
    votes: list = field(default_factory=list)    # [(frame_idx, Face, vote)] voted dominant face per sample
    samples: list = field(default_factory=list)  # [(frame_idx, [Face])]
    face_px: tuple | None = None                 # median face (cx, cy, w, h) in source pixels
    cam_win: tuple | None = None                 # split: webcam window (x, y, w, h), even ints, source pixels
    content_win: tuple | None = None             # split: content window (x, y, w, h)
    xs: list | None = None                       # fullscreen: crop-window left edge per frame


def classify_shot(samples, hint: str | None, scfg: dict):
    """Classify a whole shot at once (never frame by frame), so the layout can't flicker inside a shot."""
    votes = []
    for idx, faces in samples:
        best = None
        for f in faces:
            v = vote_face(f, scfg)
            if v and (best is None or f.area > best[1].area):
                best = (idx, f, v)
        if best:
            votes.append(best)
    need = max(1, int(round(scfg["min_face_ratio"] * len(samples))))
    if len(votes) < need:
        return MODE_NONE, None, votes
    n_full = sum(1 for _, _, v in votes if v == "full")
    corners = Counter(v for _, _, v in votes if v != "full")
    if n_full >= sum(corners.values()):
        return MODE_FULL, None, votes
    top = corners.most_common(1)[0][0]
    corner = hint if hint in corners and corners[hint] * 2 >= corners[top] else top
    return MODE_SPLIT, corner, votes


def _snap_window(x0: float, y0: float, cw: float, ch: float, src_w: int, src_h: int, aspect: float):
    """Clamp a float window inside the frame and convert it to even integers that keep the exact aspect ratio."""
    wi = min(int(round(cw)) & ~1, src_w & ~1)
    hi = int(round(wi / aspect)) & ~1
    if hi > (src_h & ~1):
        hi = src_h & ~1
        wi = int(round(hi * aspect)) & ~1
    xi = int(round(min(max(x0, 0.0), src_w - wi))) & ~1
    yi = int(round(min(max(y0, 0.0), src_h - hi))) & ~1
    xi = min(xi, (src_w - wi) & ~1)
    yi = min(yi, (src_h - hi) & ~1)
    return xi, yi, wi, hi


def cam_window(face_px, src_w: int, src_h: int, out_w: int, top_h: int, scfg: dict):
    """Face-guided webcam crop: exact top-panel aspect, height ~2.8x the face (head, headphones, shoulders),
    face centre placed `headroom` (42%) from the top of the window, clamped inside the frame."""
    cx, cy, _, fh = face_px
    aspect = out_w / top_h
    ch = min(max(scfg["cam_height_factor"] * fh, scfg["cam_min_height"] * src_h), scfg["cam_max_height"] * src_h)
    cw = ch * aspect
    if cw > src_w:
        cw = float(src_w)
        ch = cw / aspect
    return _snap_window(cx - cw / 2, cy - scfg["headroom"] * ch, cw, ch, src_w, src_h, aspect)


def content_window(face_px, corner: str, src_w: int, src_h: int, out_w: int, bottom_h: int, scfg: dict):
    """Bottom-panel crop: full source height, horizontally shifted AWAY from the webcam corner just far enough
    to clear the streamer's shoulders/arms, so the streamer is not duplicated in the content panel."""
    aspect = out_w / bottom_h
    ch = float(src_h)
    cw = ch * aspect
    if cw > src_w:
        cw = float(src_w)
        ch = cw / aspect
    slack = src_w - cw
    x0 = slack / 2
    cx, _, fw, _ = face_px
    reach = scfg["body_half_width"] * fw
    if corner[1] == "l":
        x0 = max(x0, cx + reach)           # window starts right of the streamer
    else:
        x0 = min(x0, cx - reach - cw)      # window ends left of the streamer
    limit = scfg["bottom_shift_limit"] * slack / 2
    x0 = min(max(x0, slack / 2 - limit), slack / 2 + limit)
    return _snap_window(x0, (src_h - ch) / 2, cw, ch, src_w, src_h, aspect)


def plan_shot(start: int, end: int, samples, hint, geom: CropGeom, top_h: int, bottom_h: int, scfg: dict) -> Shot:
    mode, corner, votes = classify_shot(samples, hint, scfg)
    shot = Shot(start, end, mode, corner, votes, samples)
    if mode == MODE_NONE:
        return shot
    pick = "full" if mode == MODE_FULL else corner
    faces = [f for _, f, v in votes if v == pick]
    cx, cy, w, h = (float(np.median([getattr(f, a) for f in faces])) for a in ("cx", "cy", "w", "h"))
    shot.face_px = (cx * geom.src_w, cy * geom.src_h, w * geom.src_w, h * geom.src_h)
    if mode == MODE_SPLIT:
        shot.cam_win = cam_window(shot.face_px, geom.src_w, geom.src_h, geom.out_w, top_h, scfg)
        shot.content_win = content_window(shot.face_px, corner, geom.src_w, geom.src_h, geom.out_w, bottom_h, scfg)
    return shot


def track_fullscreen(shot: Shot, geom: CropGeom, fps: float, scfg: dict) -> list[float]:
    """Per-frame 9:16 window left edge for a FULLSCREEN_SPEAKER shot: a fresh FaceCamera per shot, so it snaps
    to the speaker at the shot start and then glides with deadzone + EMA."""
    cam = FaceCamera(geom.src_w, fps, scfg)
    fx = {idx - shot.start: f.cx * geom.src_w for idx, f, v in shot.votes if v == "full"}
    for i in range(shot.end - shot.start):
        cam.step(i, fx.get(i))
    return [min(max(c - geom.win_w / 2, 0.0), geom.max_x) for c in cam.centers]


def _stabilize(shots: list[Shot]) -> None:
    """Consecutive split shots framing the same webcam keep identical windows, so a false cut inside one scene
    can never make the top panel jump."""
    prev = None
    for s in shots:
        if s.mode == MODE_SPLIT and prev is not None and prev.mode == MODE_SPLIT and prev.corner == s.corner:
            pcx, pcy, _, ph = prev.face_px
            cx, cy, _, h = s.face_px
            if abs(cx - pcx) < 0.5 * ph and abs(cy - pcy) < 0.5 * ph and 0.8 <= h / max(ph, 1e-6) <= 1.25:
                s.face_px, s.cam_win, s.content_win = prev.face_px, prev.cam_win, prev.content_win
        prev = s


def _signature(frame):
    """(HSV histogram, grayscale thumbnail) used for shot-cut detection."""
    tiny = cv2.resize(frame, (160, 90), interpolation=cv2.INTER_AREA)
    hsv = cv2.cvtColor(tiny, cv2.COLOR_BGR2HSV)
    hist = cv2.calcHist([hsv], [0, 1], None, [16, 8], [0, 180, 0, 256])
    cv2.normalize(hist, hist, 1.0, 0.0, cv2.NORM_L1)
    return hist, cv2.cvtColor(tiny, cv2.COLOR_BGR2GRAY)


def _is_cut(prev_hist, hist, prev_gray, gray, scfg: dict) -> bool:
    if cv2.compareHist(prev_hist, hist, cv2.HISTCMP_BHATTACHARYYA) > scfg["shot_hist_threshold"]:
        return True
    return float(cv2.absdiff(prev_gray, gray).mean()) > scfg["shot_diff_threshold"]


def analyze_shots(clip: Path, info: VideoInfo, geom: CropGeom, cfg: dict, hint: str | None) -> list[Shot]:
    """Pass 1: segment the pre-cut clip into shots, detect faces on sampled frames, classify each shot."""
    _require_cv()
    scfg = _split_cfg(cfg)
    top_h, bottom_h = layout_zones(cfg)
    min_len = max(2, int(round(scfg["min_shot_seconds"] * info.fps)))
    step = max(1, int(scfg["sample_every_n_frames"]))
    detector = _make_detector(scfg)
    cap = cv2.VideoCapture(str(clip))
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 1

    raw, samples = [], []
    shot_start, idx = 0, 0
    prev_hist = prev_gray = None
    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            hist, gray = _signature(frame)
            if prev_hist is not None and idx - shot_start >= min_len \
                    and _is_cut(prev_hist, hist, prev_gray, gray, scfg):
                raw.append((shot_start, idx, samples))
                shot_start, samples = idx, []
            prev_hist, prev_gray = hist, gray
            if (idx - shot_start) % step == 0:  # sampled relative to the shot start: every shot gets a sample
                samples.append((idx, detect_faces(detector, frame, hint, scfg)))
            idx += 1
            if idx % 90 == 0:
                print(f"\r[reframe] analysing shots {idx}/{total} frames", end="", flush=True)
    except cv2.error as exc:
        raise RuntimeError(f"OpenCV failed while analysing {clip.name}: {exc}") from exc
    finally:
        cap.release()
        detector.close()
    if idx >= 90:
        print()
    if idx == 0:
        raise RuntimeError(f"Could not decode any frames from {clip}")
    raw.append((shot_start, idx, samples))

    shots = [plan_shot(a, b, smp, hint, geom, top_h, bottom_h, scfg) for a, b, smp in raw]
    for s in shots:
        if s.mode == MODE_FULL:
            s.xs = track_fullscreen(s, geom, info.fps, scfg)
    _stabilize(shots)
    return shots


def _print_shots(shots: list[Shot], fps: float) -> None:
    print(f"[reframe] {len(shots)} shot(s):")
    for n, s in enumerate(shots, 1):
        extra = f"  corner={s.corner}" if s.corner else ""
        print(f"[reframe]   shot {n:02d}  {s.start / fps:6.1f}s - {s.end / fps:6.1f}s  {s.mode}{extra}")


# ----------------------------------------------------------------------------- smart_split: frame composition
def _crop_resize(frame, win, out_w: int, out_h: int):
    """Integer even window (exact target aspect) -> out_w x out_h in one resampling step."""
    x, y, w, h = win
    crop = frame[y:y + h, x:x + w]
    interp = cv2.INTER_AREA if w >= out_w else cv2.INTER_LANCZOS4
    return cv2.resize(crop, (out_w, out_h), interpolation=interp)


def _render_blur_bg(frame, g: CropGeom, ow: int, oh: int):
    """Full 16:9 frame (scaled to the output width) centred over a blurred 9:16 fill of the same frame."""
    sh, sw = frame.shape[:2]
    fg_h = int(round(sh * ow / sw)) & ~1
    if fg_h >= oh:  # source is not wider than 9:16: nothing to letterbox
        return _render_frame(frame, g, g.max_x / 2)
    bw, bh = (ow // 4) & ~1, (oh // 4) & ~1
    xi = int(g.max_x / 2) & ~1
    small = cv2.resize(frame[g.y0:g.y0 + g.crop_h, xi:xi + g.crop_w], (bw, bh), interpolation=cv2.INTER_AREA)
    small = cv2.GaussianBlur(small, (0, 0), sigmaX=30 / 4)  # same look as gblur sigma=30 at full size
    canvas = cv2.resize(small, (ow, oh), interpolation=cv2.INTER_CUBIC)
    fg = cv2.resize(frame, (ow, fg_h), interpolation=cv2.INTER_AREA if sw >= ow else cv2.INTER_LANCZOS4)
    y = ((oh - fg_h) // 2) & ~1
    canvas[y:y + fg_h] = fg
    return canvas


class SplitComposer:
    """Callable (frame_index, frame) -> 1080x1920 BGR frame for the shot list of one pre-cut clip."""

    def __init__(self, shots: list[Shot], geom: CropGeom, cfg: dict):
        self.shots, self.geom = shots, geom
        self.ow, self.oh = geom.out_w, geom.out_h
        self.top_h, self.bottom_h = layout_zones(cfg)
        self.fallback = cfg["reframe"]["smart_split"].get("fallback_layout", "blur_bg")
        self.k = 0

    def _shot_for(self, i: int) -> Shot:
        if i < self.shots[self.k].start:  # restarted (e.g. NVENC -> libx264 retry)
            self.k = 0
        while self.k + 1 < len(self.shots) and i >= self.shots[self.k].end:
            self.k += 1
        return self.shots[self.k]

    def __call__(self, i: int, frame):
        shot = self._shot_for(i)
        if shot.mode == MODE_FULL:
            xs = shot.xs or [self.geom.max_x / 2]
            return _render_frame(frame, self.geom, xs[min(max(i - shot.start, 0), len(xs) - 1)])
        if shot.mode == MODE_SPLIT:
            cam = _crop_resize(frame, shot.cam_win, self.ow, self.top_h)
            content = _crop_resize(frame, shot.content_win, self.ow, self.bottom_h)
            return np.vstack((cam, content))
        if self.fallback == "center":
            return _render_frame(frame, self.geom, self.geom.max_x / 2)
        return _render_blur_bg(frame, self.geom, self.ow, self.oh)


# ----------------------------------------------------------------------------- smart_split: contact-sheet preview
def _grab_burst(source: Path, t: float, count: int, spacing: float, tmp: Path) -> list:
    _run([*FFMPEG, "-ss", f"{t:.3f}", "-i", str(source), "-vf", f"fps={1 / spacing:g}",
          "-frames:v", str(count), str(tmp / "f_%02d.png")])
    frames = [cv2.imread(str(p)) for p in sorted(tmp.glob("f_*.png"))]
    return [f for f in frames if f is not None]


def _preview_column(frame, faces, shot: Shot, result, t: float, col_w: int, scfg: dict, geom: CropGeom):
    """One contact-sheet column: title bar, annotated source frame, final 9:16 result."""
    sh, sw = frame.shape[:2]
    k = col_w / sw
    thick = max(3, int(round(8 * sh / 1080.0)))
    ann = frame.copy()
    tags = []
    for f in faces:
        vote = vote_face(f, scfg)
        color = (0, 215, 255) if vote == "full" else (0, 220, 0) if vote else (170, 170, 170)
        p0 = (int((f.cx - f.w / 2) * sw), int((f.cy - f.h / 2) * sh))
        p1 = (int((f.cx + f.w / 2) * sw), int((f.cy + f.h / 2) * sh))
        cv2.rectangle(ann, p0, p1, color, thick)
        tags.append((f"face h={f.h:.2f} {vote or 'ignored'}", p0, color))
    if shot.mode == MODE_SPLIT and shot.cam_win:
        for win, color, name in ((shot.cam_win, (255, 255, 0), "cam crop"),
                                 (shot.content_win, (255, 0, 255), "content crop")):
            x, y, w, h = win
            cv2.rectangle(ann, (x, y), (x + w, y + h), color, thick)
            tags.append((name, (x, y + h), color))
    elif shot.mode == MODE_FULL and shot.xs:
        x = int(shot.xs[0])
        cv2.rectangle(ann, (x, geom.y0), (x + int(geom.win_w), geom.y0 + int(geom.win_h)), (0, 0, 255), thick)
        tags.append(("9:16 window", (x, geom.y0 + int(geom.win_h)), (0, 0, 255)))
    ann = cv2.resize(ann, (col_w, int(round(sh * k))), interpolation=cv2.INTER_AREA)
    for text, (px, py), color in tags:
        _label(ann, text, (int(px * k), int(py * k) - 4), 0.42, color)
    res = cv2.resize(result, (col_w, int(round(result.shape[0] * col_w / result.shape[1]))),
                     interpolation=cv2.INTER_AREA)
    bar = np.zeros((46, col_w, 3), np.uint8)
    title = f"@{_hms(t)}  {shot.mode}" + (f" [{shot.corner}]" if shot.corner else "")
    cv2.putText(bar, title, (8, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 1, cv2.LINE_AA)
    return np.vstack((bar, ann, res))


def preview_smart_split(source: Path, workspace: Path, cfg: dict, preset: str | None = None,
                        window: tuple[float, float] | None = None, at: float | None = None,
                        safe_zone: bool = False) -> Path:
    """Contact sheet workspace/split_preview.png (+ workspace/split_preview_safezone.png with Social UI Safe-Zone
    & Hook/Subtitle guides): for 3 timestamps (20/50/80% of `window`, default the whole video; or the single
    timestamp `at`) one column showing the annotated source frame, shot classification, and final 1080x1920 result."""
    import profiles

    _require_tools()
    _require_cv()
    source, workspace = Path(source).resolve(), Path(workspace).resolve()
    if not source.exists():
        raise FileNotFoundError(f"{source} not found - run the download step first")
    info = probe(source)
    scfg = _split_cfg(cfg)
    rcfg = cfg["reframe"]
    lo, hi = window if window else (0.0, info.duration)
    lo, hi = max(lo, 0.0), min(hi, info.duration)
    stamps = [at] if at is not None else [lo + (hi - lo) * f for f in (0.2, 0.5, 0.8)]
    stamps = [min(max(t, 0.0), max(info.duration - 1.5, 0.0)) for t in stamps]

    hint = hint_corner(cfg, preset)
    geom = build_geom(info.width, info.height, rcfg["output_width"], rcfg["output_height"])
    top_h, bottom_h = layout_zones(cfg)
    detector = _make_detector(scfg)
    columns = []
    columns_sz = []
    try:
        with tempfile.TemporaryDirectory() as td:
            for n, t in enumerate(stamps):
                burst_dir = Path(td) / f"b{n}"
                burst_dir.mkdir()
                frames = _grab_burst(source, t, 5, 0.2, burst_dir)
                if not frames:
                    raise RuntimeError(f"could not read frames at {t:.1f}s")
                samples = [(i, detect_faces(detector, f, hint, scfg)) for i, f in enumerate(frames)]
                shot = plan_shot(0, len(frames), samples, hint, geom, top_h, bottom_h, scfg)
                if shot.mode == MODE_FULL:
                    shot.xs = track_fullscreen(shot, geom, info.fps, scfg)
                result = SplitComposer([shot], geom, cfg)(0, frames[0])
                columns.append(_preview_column(frames[0], samples[0][1], shot, result, t, 560, scfg, geom))
                sz_result = profiles.draw_safe_zone_overlay(result, cfg, layout="smart_split", show_guides=True)
                columns_sz.append(_preview_column(frames[0], samples[0][1], shot, sz_result, t, 560, scfg, geom))
                print(f"[reframe] @ {_hms(t)} -> {shot.mode}"
                      + (f" corner={shot.corner}" if shot.corner else "")
                      + f"  ({len(shot.votes)}/{len(samples)} frames with a usable face)")
    finally:
        detector.close()

    out = workspace / "split_preview.png"
    safe_out = workspace / "split_preview_safezone.png"
    cv2.imwrite(str(out), np.hstack(columns))
    cv2.imwrite(str(safe_out), np.hstack(columns_sz))
    print(f"[reframe] smart_split contact sheet -> {out}")
    print(f"[reframe] social safe-zone contact sheet -> {safe_out}")
    return safe_out if safe_zone else out


# ----------------------------------------------------------------------------- encoding passes
def precut(source: Path, start: float, end: float, out: Path, enc: str, cfg: dict,
           timeline: audio_master.TimelineMap | None = None) -> None:
    """Accurate trim into a high-quality intermediate (input-side -ss + re-encode is frame-accurate).
    When `timeline` has jump-cuts, applies synchronized trim+atrim+afade+concat directly during pre-cut."""
    cmd = [*FFMPEG, "-ss", f"{start:.3f}", "-t", f"{end - start:.3f}", "-i", str(source)]
    if timeline is not None and timeline.is_cut and audio_master.probe_has_audio(source):
        fade_ms = float(audio_master.audio_cfg(cfg).get("cut_fade_ms", 12))
        jc_graph = audio_master.build_jumpcut_av_filtergraph(
            timeline, cut_fade_ms=fade_ms, v_in="0:v:0", a_in="0:a:0", v_out="vcut", a_out="acut"
        )
        cmd.extend(["-filter_complex", jc_graph, "-map", "[vcut]", "-map", "[acut]"])
    else:
        cmd.extend(["-map", "0:v:0", "-map", "0:a:0?"])
    cmd.extend([*_video_args(enc, cfg["encode"], high_quality=True), *_audio_args(cfg["encode"], "256k"), str(out)])
    try:
        _run(cmd)
    except RuntimeError:
        out.unlink(missing_ok=True)
        raise


def _encode_filtergraph(source: Path, start: float, duration: float, graph: str, out: Path,
                        sub_name: str | None, cwd: Path | None, enc: str, cfg: dict,
                        timeline: audio_master.TimelineMap | None = None,
                        audio_filter: str | None = None) -> None:
    tail = "format=yuv420p" if not sub_name else f"ass={sub_name},format=yuv420p"
    has_cut = timeline is not None and timeline.is_cut and audio_master.probe_has_audio(source)
    if has_cut:
        fade_ms = float(audio_master.audio_cfg(cfg).get("cut_fade_ms", 12))
        jc_graph = audio_master.build_jumpcut_av_filtergraph(
            timeline, cut_fade_ms=fade_ms, v_in="0:v:0", a_in="0:a:0", v_out="vcut", a_out="acut"
        )
        layout_graph = graph.replace("[0:v]", "[vcut]")
        if audio_filter:
            fc = f"{jc_graph};{layout_graph};[vbase]{tail}[vout];[acut]{audio_filter}[aout]"
            a_map = ["-map", "[aout]"]
        else:
            fc = f"{jc_graph};{layout_graph};[vbase]{tail}[vout]"
            a_map = ["-map", "[acut]"]
    else:
        if audio_filter:
            fc = f"{graph};[vbase]{tail}[vout];[0:a:0]{audio_filter}[aout]"
            a_map = ["-map", "[aout]"]
        else:
            fc = f"{graph};[vbase]{tail}[vout]"
            a_map = ["-map", "0:a:0?"]

    cmd = [*FFMPEG, "-ss", f"{start:.3f}", "-t", f"{duration:.3f}", "-i", str(source),
           "-filter_complex", fc,
           "-map", "[vout]", *a_map,
           *_video_args(enc, cfg["encode"]), *_audio_args(cfg["encode"]),
           "-movflags", "+faststart", str(out)]
    try:
        _run(cmd, cwd)
    except RuntimeError:
        out.unlink(missing_ok=True)
        raise


def _encode_piped(clip: Path, compose, size: tuple[int, int], fps_str: str, out: Path,
                  sub_name: str | None, cwd: Path | None, enc: str, cfg: dict,
                  audio_filter: str | None = None) -> None:
    """Pass 2: compose(i, frame) -> BGR frame of `size`; frames are piped as raw BGR24 into ffmpeg, audio comes
    straight from the pre-cut clip, subtitles are burned in the same encode."""
    ow, oh = size
    vf = "setsar=1,format=yuv420p" if not sub_name else f"setsar=1,ass={sub_name},format=yuv420p"
    af_args = ["-af", audio_filter] if audio_filter else []
    cmd = [*FFMPEG,
           "-f", "rawvideo", "-pixel_format", "bgr24", "-video_size", f"{ow}x{oh}",
           "-framerate", fps_str, "-i", "pipe:0",
           "-i", str(clip),
           "-map", "0:v:0", "-map", "1:a:0?",
           "-vf", vf, *af_args, *_video_args(enc, cfg["encode"]), *_audio_args(cfg["encode"]),
           "-shortest", "-movflags", "+faststart", str(out)]
    log = tempfile.TemporaryFile()
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=log, cwd=cwd)
    cap = cv2.VideoCapture(str(clip))
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 1
    i = 0
    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            proc.stdin.write(compose(i, frame).tobytes())
            i += 1
            if i % 150 == 0:
                print(f"\r[reframe] encoding {i}/{total} frames", end="", flush=True)
    except OSError:  # BrokenPipeError: ffmpeg exited early (e.g. -shortest or an encoder error); checked below
        pass
    except cv2.error as exc:
        out.unlink(missing_ok=True)
        log.close()
        raise RuntimeError(f"OpenCV failed while composing frame {i}: {exc}") from exc
    finally:
        cap.release()
        try:
            proc.stdin.close()
        except OSError:
            pass
        code = proc.wait()
    if i >= 150:
        print()
    if code != 0:
        log.seek(0)
        tail = "\n".join(log.read().decode(errors="replace").strip().splitlines()[-8:])
        log.close()
        out.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg failed:\n{tail}")
    log.close()


def _render_smart_face(source: Path, start: float, end: float, out: Path, sub_name: str | None,
                       cwd: Path | None, enc: str, cfg: dict, workspace: Path, clip_id: str,
                       tmp_files: list[Path],
                       timeline: audio_master.TimelineMap | None = None) -> None:
    _require_cv()
    temp = workspace / f"temp_clip_{clip_id}.mp4"
    tmp_files.append(temp)
    print(f"[reframe] pre-cutting {end - start:.1f}s segment")
    _with_fallback(enc, lambda e: precut(source, start, end, temp, e, cfg, timeline=timeline))

    info = probe(temp)
    rcfg = cfg["reframe"]
    geom = build_geom(info.width, info.height, rcfg["output_width"], rcfg["output_height"])
    xs = _analyze_faces(temp, geom, info.fps, rcfg["smart_face"])
    audio_filter = audio_master.build_audio_master_filter(temp, cfg, already_cut=True)
    compose = lambda i, frame: _render_frame(frame, geom, xs[min(i, len(xs) - 1)])
    _with_fallback(enc, lambda e: _encode_piped(
        temp, compose, (geom.out_w, geom.out_h), info.fps_str, out, sub_name, cwd, e, cfg,
        audio_filter=audio_filter))


def _render_smart_split(source: Path, start: float, end: float, out: Path, sub_name: str | None,
                        cwd: Path | None, enc: str, cfg: dict, workspace: Path, clip_id: str,
                        tmp_files: list[Path], split_preset: str | None,
                        timeline: audio_master.TimelineMap | None = None) -> None:
    _require_cv()
    rcfg = cfg["reframe"]
    fallback = rcfg["smart_split"].get("fallback_layout", "blur_bg")
    if fallback not in ("blur_bg", "center"):
        raise ValueError(f"reframe.smart_split.fallback_layout must be 'blur_bg' or 'center', got {fallback!r}")
    hint = hint_corner(cfg, split_preset)

    temp = workspace / f"temp_clip_{clip_id}.mp4"
    tmp_files.append(temp)
    print(f"[reframe] pre-cutting {end - start:.1f}s segment")
    _with_fallback(enc, lambda e: precut(source, start, end, temp, e, cfg, timeline=timeline))

    info = probe(temp)
    geom = build_geom(info.width, info.height, rcfg["output_width"], rcfg["output_height"])
    shots = analyze_shots(temp, info, geom, cfg, hint)
    _print_shots(shots, info.fps)
    audio_filter = audio_master.build_audio_master_filter(temp, cfg, already_cut=True)
    composer = SplitComposer(shots, geom, cfg)
    _with_fallback(enc, lambda e: _encode_piped(
        temp, composer, (geom.out_w, geom.out_h), info.fps_str, out, sub_name, cwd, e, cfg,
        audio_filter=audio_filter))


# ----------------------------------------------------------------------------- subtitles + public API
def _prepare_subs(ass_path: Path | None, clip_id: str, tmp_files: list[Path]):
    """Return (filename, cwd). ffmpeg runs inside the .ass folder and references it by bare filename, so
    colons, spaces or other special characters in the full path can never break the filter string."""
    if ass_path is None:
        return None, None
    ass_path = Path(ass_path).resolve()
    if not ass_path.exists():
        raise FileNotFoundError(f"subtitle file not found: {ass_path}")
    name = ass_path.name
    if not SAFE_NAME.fullmatch(name):
        safe = ass_path.with_name(f"_sub_{clip_id}.ass")
        shutil.copyfile(ass_path, safe)
        tmp_files.append(safe)
        name = safe.name
    return name, ass_path.parent


def render_clip(source: Path, start: float, end: float, layout: str, out_path: Path, cfg: dict,
                workspace: Path, ass_path: Path | None = None, clip_id: str | int = "0",
                split_preset: str | None = None,
                timeline: audio_master.TimelineMap | None = None) -> Path:
    """Reframe source[start:end] to 1080x1920 using `layout`, burn in ass_path (if given), encode to out_path."""
    if layout not in LAYOUTS:
        raise ValueError(f"unknown layout '{layout}' (choose from {', '.join(LAYOUTS)})")
    if end <= start:
        raise ValueError(f"invalid clip range {start:.2f}-{end:.2f}")
    _require_tools()

    source, out_path, workspace = Path(source).resolve(), Path(out_path).resolve(), Path(workspace).resolve()
    if not source.exists():
        raise FileNotFoundError(f"{source} not found - run the download step first")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    workspace.mkdir(parents=True, exist_ok=True)

    clip_id = re.sub(r"\W", "_", str(clip_id))
    enc = pick_encoder(cfg)
    active_timeline = timeline if timeline is not None else audio_master.plan_clip_timeline(source, start, end, cfg)
    tmp_files: list[Path] = []
    try:
        sub_name, cwd = _prepare_subs(ass_path, clip_id, tmp_files)
        if layout == "smart_face":
            _render_smart_face(
                source, start, end, out_path, sub_name, cwd, enc, cfg, workspace, clip_id, tmp_files,
                timeline=active_timeline,
            )
        elif layout == "smart_split":
            _render_smart_split(
                source, start, end, out_path, sub_name, cwd, enc, cfg, workspace, clip_id,
                tmp_files, split_preset, timeline=active_timeline,
            )
        else:
            graph = _layout_graph(layout, cfg, split_preset)
            audio_filter = audio_master.build_audio_master_filter(
                source, cfg, start=start, duration=end - start, timeline=active_timeline, already_cut=False
            )
            _with_fallback(enc, lambda e: _encode_filtergraph(
                source, start, end - start, graph, out_path, sub_name, cwd, e, cfg,
                timeline=active_timeline, audio_filter=audio_filter))
    finally:
        for tmp in tmp_files:
            tmp.unlink(missing_ok=True)
    print(f"[reframe] wrote {out_path}")
    return out_path