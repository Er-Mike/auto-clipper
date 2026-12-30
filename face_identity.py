"""Local face identity recognition using OpenCV YuNet + SFace ONNX (offline after first model cache)."""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent
FACE_REFS_DIRNAME = "face_refs"
MODELS_DIRNAME = "models"
INDEX_FILENAME = "index.json"

DEFAULT_MATCH_THRESHOLD = 0.363
MAX_REF_IMAGE_BYTES = 10 * 1024 * 1024
ALLOWED_IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp"})
_SAFE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

YUNET_FILENAME = "face_detection_yunet_2023mar.onnx"
SFACE_FILENAME = "face_recognition_sface_2021dec.onnx"
YUNET_MIN_BYTES = 100_000
SFACE_MIN_BYTES = 5_000_000

YUNET_URLS = (
    "https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx",
    "https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx",
)
SFACE_URLS = (
    "https://github.com/opencv/opencv_zoo/raw/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx",
    "https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx",
)

_STORE_LOCK = threading.RLock()
_DOWNLOAD_LOCK = threading.RLock()


@dataclass(frozen=True)
class FaceRef:
    """Reference face photo entry resolved for identity matching."""
    slug: str
    name: str
    filename: str
    path: Path
    created_at: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "slug": self.slug,
            "name": self.name,
            "filename": self.filename,
            "created_at": self.created_at,
        }


# ----------------------------------------------------------------------------- workspace paths
def root_workspace(workspace: Path | str | None = None) -> Path:
    """Resolve root workspace dir, unwrapping workspace/batch/<id> slots when run inside a batch."""
    ws = (PROJECT_ROOT / "workspace") if workspace is None else Path(workspace).expanduser()
    if not ws.is_absolute():
        ws = PROJECT_ROOT / ws
    ws = ws.resolve()
    if ws.parent.name == "batch" and ws.parent.parent.exists():
        return ws.parent.parent
    return ws


def models_dir(workspace: Path | str | None = None) -> Path:
    return root_workspace(workspace) / MODELS_DIRNAME


def face_refs_dir(workspace: Path | str | None = None) -> Path:
    return root_workspace(workspace) / FACE_REFS_DIRNAME


def index_path(workspace: Path | str | None = None) -> Path:
    return face_refs_dir(workspace) / INDEX_FILENAME


# ----------------------------------------------------------------------------- ONNX model cache
def opencv_face_id_supported() -> bool:
    """True when OpenCV exposes both FaceDetectorYN (YuNet) and FaceRecognizerSF (SFace)."""
    try:
        import cv2
    except ImportError:
        return False
    return hasattr(cv2, "FaceDetectorYN") and hasattr(cv2, "FaceRecognizerSF")


def _download_model(
    urls: tuple[str, ...],
    dest: Path,
    *,
    min_bytes: int,
    label: str,
    timeout: float = 120.0,
) -> Path:
    if dest.is_file():
        try:
            if dest.stat().st_size >= min_bytes:
                return dest
        except OSError:
            pass

    dest.parent.mkdir(parents=True, exist_ok=True)
    last_err: Exception | None = None
    for url in urls:
        tmp = dest.with_name(f".{dest.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            print(f"[face-id] downloading {label} -> {dest}")
            req = urllib.request.Request(url, headers={"User-Agent": "auto-clipper/1.0"})
            total = 0
            head = b""
            with urllib.request.urlopen(req, timeout=timeout) as resp, tmp.open("wb") as fh:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    if len(head) < 64:
                        head += chunk[: 64 - len(head)]
                    fh.write(chunk)
                    total += len(chunk)
            if head.startswith(b"version https://git-lfs"):
                raise RuntimeError("received Git LFS pointer instead of ONNX binary")
            if total < min_bytes:
                raise RuntimeError(f"downloaded file too small ({total} bytes)")
            os.replace(tmp, dest)
            print(f"[face-id] cached {label} ({total / (1024 * 1024):.2f} MB)")
            return dest
        except Exception as exc:
            last_err = exc
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    raise RuntimeError(f"failed to download {label}: {last_err}")


def ensure_models(workspace: Path | str | None = None) -> tuple[Path, Path]:
    """Ensure YuNet and SFace ONNX models exist in workspace/models/, downloading on first use."""
    if not opencv_face_id_supported():
        raise RuntimeError("installed OpenCV build does not include FaceDetectorYN / FaceRecognizerSF")
    mdir = models_dir(workspace)
    with _DOWNLOAD_LOCK:
        yunet = _download_model(
            YUNET_URLS,
            mdir / YUNET_FILENAME,
            min_bytes=YUNET_MIN_BYTES,
            label=YUNET_FILENAME,
        )
        sface = _download_model(
            SFACE_URLS,
            mdir / SFACE_FILENAME,
            min_bytes=SFACE_MIN_BYTES,
            label=SFACE_FILENAME,
        )
    return yunet, sface


# ----------------------------------------------------------------------------- reference photo store
def _slugify_name(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")[:48]
    if not slug or not _SAFE_SLUG_RE.fullmatch(slug):
        slug = "ref_" + hashlib.sha256(name.strip().encode("utf-8")).hexdigest()[:8]
    return slug


def _detect_ext(ext: str | None, image_bytes: bytes) -> str:
    cleaned = str(ext or "").strip().lower()
    if cleaned and not cleaned.startswith("."):
        cleaned = "." + cleaned
    if cleaned in ALLOWED_IMAGE_EXTS:
        return ".jpg" if cleaned == ".jpeg" else cleaned
    if image_bytes.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if len(image_bytes) >= 12 and image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP":
        return ".webp"
    raise ValueError("Unsupported image format. Use JPG, PNG, or WEBP.")


def _read_index_locked(workspace: Path | str | None) -> list[dict[str, Any]]:
    ipath = index_path(workspace)
    if not ipath.exists():
        return []
    try:
        raw = json.loads(ipath.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    rdir = face_refs_dir(workspace).resolve()
    valid: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        slug = str(item.get("slug") or "").strip()
        name = str(item.get("name") or "").strip()
        filename = str(item.get("filename") or "").strip()
        created_at = str(item.get("created_at") or "").strip()
        if not slug or not name or not filename or not _SAFE_SLUG_RE.fullmatch(slug):
            continue
        if "/" in filename or "\\" in filename or ".." in filename:
            continue
        img_path = (rdir / filename).resolve()
        if img_path.parent != rdir or not img_path.is_file():
            continue
        valid.append({
            "slug": slug,
            "name": name,
            "filename": filename,
            "created_at": created_at,
        })
    return valid


def _write_index_locked(workspace: Path | str | None, items: list[dict[str, Any]]) -> None:
    ipath = index_path(workspace)
    ipath.parent.mkdir(parents=True, exist_ok=True)
    tmp = ipath.with_name(f".{ipath.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    payload = json.dumps(items, indent=2, ensure_ascii=False) + "\n"
    try:
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, ipath)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def list_face_refs(workspace: Path | str | None = None) -> list[dict[str, str]]:
    """Return all saved reference photo metadata dicts from workspace/face_refs/index.json."""
    with _STORE_LOCK:
        return [dict(item) for item in _read_index_locked(workspace)]


def get_face_ref_path(workspace: Path | str | None, slug: str) -> Path | None:
    """Safely resolve the on-disk image path for a saved reference slug (anti-path-traversal)."""
    clean_slug = str(slug or "").strip()
    if not _SAFE_SLUG_RE.fullmatch(clean_slug):
        return None
    rdir = face_refs_dir(workspace).resolve()
    with _STORE_LOCK:
        for item in _read_index_locked(workspace):
            if item["slug"] == clean_slug:
                candidate = (rdir / item["filename"]).resolve()
                if candidate.parent == rdir and candidate.is_file():
                    return candidate
    return None


def _decode_image_bgr(image_bytes: bytes):
    try:
        import cv2
        import numpy as np
    except ImportError as exc:
        raise RuntimeError("OpenCV is required to process reference face images") from exc
    arr = np.frombuffer(image_bytes, dtype=np.uint8)
    if arr.size == 0:
        return None
    return cv2.imdecode(arr, cv2.IMREAD_COLOR)


def _validate_photo_has_face(workspace: Path | str | None, bgr) -> None:
    """Ensure a detectable face exists in an uploaded reference photo (YuNet+SFace, with MediaPipe offline fallback)."""
    try:
        emb = extract_primary_embedding(workspace, bgr)
    except RuntimeError as exc:
        print(f"[face-id] warning: {exc}; falling back to MediaPipe to validate uploaded photo")
        try:
            import reframer
            scfg = {
                "detect_width": 640,
                "min_confidence": 0.45,
                "model_selection": 1,
                "fullscreen_face_height": 0.22,
                "center_zone": [0.38, 0.62],
                "center_min_face_height": 0.08,
                "corner_region": {"w": 0.38, "h": 0.62},
                "auto_corner_scan": False,
            }
            with reframer._make_detector(scfg) as det:
                faces = reframer.detect_faces(det, bgr, None, scfg)
            if not faces:
                raise ValueError(
                    "No face detected in the reference photo. Please upload a clearer front-facing photo."
                )
            return
        except ValueError:
            raise
        except Exception:
            return
    if emb is None:
        raise ValueError(
            "No face detected in the reference photo. Please upload a clearer front-facing photo."
        )


def save_face_ref(
    workspace: Path | str | None,
    name: str,
    image_bytes: bytes,
    ext: str = ".jpg",
    *,
    validate_face: bool = True,
) -> dict[str, str]:
    """Validate and save a reference photo in workspace/face_refs/, returning its index entry."""
    clean_name = " ".join(str(name or "").replace("\x00", "").split()).strip()
    if not clean_name:
        raise ValueError("Please provide a person name for the reference photo.")
    if len(clean_name) > 64:
        raise ValueError("Person name must be 64 characters or fewer.")
    if not image_bytes:
        raise ValueError("Reference photo is empty.")
    if len(image_bytes) > MAX_REF_IMAGE_BYTES:
        raise ValueError("Reference photo exceeds the 10 MB size limit.")

    norm_ext = _detect_ext(ext, image_bytes)
    bgr = _decode_image_bgr(image_bytes)
    if bgr is None or bgr.size == 0:
        raise ValueError("Invalid or corrupted image file. Use JPG, PNG, or WEBP.")

    if validate_face:
        _validate_photo_has_face(workspace, bgr)

    rdir = face_refs_dir(workspace)
    rdir.mkdir(parents=True, exist_ok=True)
    base_slug = _slugify_name(clean_name)

    with _STORE_LOCK:
        items = _read_index_locked(workspace)
        existing_slugs = {it["slug"] for it in items}
        slug = base_slug
        n = 2
        while slug in existing_slugs:
            suffix = f"_{n}"
            slug = f"{base_slug[: 64 - len(suffix)]}{suffix}"
            n += 1

        filename = f"{slug}{norm_ext}"
        dest = rdir / filename
        tmp = rdir / f".{filename}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            tmp.write_bytes(image_bytes)
            os.replace(tmp, dest)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

        entry = {
            "slug": slug,
            "name": clean_name,
            "filename": filename,
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        items.append(entry)
        _write_index_locked(workspace, items)
        print(f"[face-id] saved reference photo '{clean_name}' ({slug}) -> {dest}")
        return dict(entry)


def delete_face_ref(workspace: Path | str | None, slug: str) -> bool:
    """Delete a saved reference photo by slug from workspace/face_refs/."""
    clean_slug = str(slug or "").strip()
    if not _SAFE_SLUG_RE.fullmatch(clean_slug):
        return False
    rdir = face_refs_dir(workspace).resolve()
    with _STORE_LOCK:
        items = _read_index_locked(workspace)
        kept: list[dict[str, Any]] = []
        removed_entry: dict[str, Any] | None = None
        for it in items:
            if it["slug"] == clean_slug and removed_entry is None:
                removed_entry = it
            else:
                kept.append(it)
        if removed_entry is None:
            return False
        _write_index_locked(workspace, kept)
        img_path = (rdir / removed_entry["filename"]).resolve()
        if img_path.parent == rdir:
            try:
                img_path.unlink(missing_ok=True)
            except OSError:
                pass
        print(f"[face-id] deleted reference photo '{removed_entry['name']}' ({clean_slug})")
        return True


# ----------------------------------------------------------------------------- target resolution & fingerprinting
def parse_face_ref_tokens(raw: list[str] | str | None) -> list[str]:
    """Normalize explicit --face-ref string or list into clean unique tokens."""
    if not raw:
        return []
    tokens: list[str] = []
    if isinstance(raw, str):
        parts = raw.split(",")
    else:
        parts = []
        for item in raw:
            if isinstance(item, str):
                parts.extend(item.split(","))
    seen: set[str] = set()
    for part in parts:
        tok = part.strip()
        if tok and tok.lower() not in seen:
            seen.add(tok.lower())
            tokens.append(tok)
    return tokens


def resolve_target_refs(
    workspace: Path | str | None,
    ai_instructions: str | None = "",
    explicit_refs: list[str] | str | None = None,
) -> list[FaceRef]:
    """Resolve target reference photo(s) from explicit slugs/names/paths and EN/IT name mentions in ai_instructions."""
    rdir = face_refs_dir(workspace).resolve()
    saved_entries = list_face_refs(workspace)
    saved_refs = [
        FaceRef(
            slug=it["slug"],
            name=it["name"],
            filename=it["filename"],
            path=(rdir / it["filename"]).resolve(),
            created_at=it.get("created_at", ""),
        )
        for it in saved_entries
    ]

    chosen: list[FaceRef] = []
    seen_paths: set[Path] = set()

    def _add(ref: FaceRef) -> None:
        rp = ref.path.resolve()
        if rp not in seen_paths and rp.is_file():
            seen_paths.add(rp)
            chosen.append(ref)

    # 1. Explicit selections (slug, person name, or direct image file path)
    for tok in parse_face_ref_tokens(explicit_refs):
        tok_low = tok.lower()
        matched_any = False
        for ref in saved_refs:
            if ref.slug.lower() == tok_low or ref.name.lower() == tok_low:
                _add(ref)
                matched_any = True
        if matched_any:
            continue
        candidate_path = Path(tok).expanduser()
        if candidate_path.is_file() and candidate_path.suffix.lower() in ALLOWED_IMAGE_EXTS:
            stem = candidate_path.stem.strip() or "custom_ref"
            _add(
                FaceRef(
                    slug=_slugify_name(stem),
                    name=stem,
                    filename=candidate_path.name,
                    path=candidate_path.resolve(),
                )
            )
        else:
            print(f"[face-id] warning: reference '{tok}' not found in {rdir} or on disk")

    # 2. Automatic EN/IT name matching from ai_instructions (case-insensitive word boundary)
    instr = str(ai_instructions or "").strip()
    if instr and saved_refs:
        for ref in saved_refs:
            name_clean = ref.name.strip()
            if len(name_clean) < 2:
                continue
            pat = re.compile(rf"(?<!\w){re.escape(name_clean)}(?!\w)", re.IGNORECASE)
            if pat.search(instr):
                _add(ref)

    return chosen


def refs_fingerprint(refs: list[FaceRef]) -> str:
    """Deterministic short hash over resolved reference photos for clips_meta.json cache invalidation."""
    if not refs:
        return ""
    parts: list[str] = []
    for ref in sorted(refs, key=lambda r: (r.slug, str(r.path))):
        try:
            st = ref.path.stat()
            sig = f"{ref.slug}|{ref.name}|{st.st_size}|{st.st_mtime_ns}"
        except OSError:
            sig = f"{ref.slug}|{ref.name}|{ref.path}"
        parts.append(sig)
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:16]


# ----------------------------------------------------------------------------- YuNet + SFace matching engine
def create_yunet_sface(
    workspace: Path | str | None,
    *,
    score_threshold: float = 0.6,
    nms_threshold: float = 0.3,
):
    """Instantiate OpenCV FaceDetectorYN (YuNet) and FaceRecognizerSF (SFace) from cached ONNX models."""
    import cv2

    yunet_path, sface_path = ensure_models(workspace)
    detector = cv2.FaceDetectorYN.create(
        str(yunet_path), "", (320, 320), float(score_threshold), float(nms_threshold), 5000
    )
    recognizer = cv2.FaceRecognizerSF.create(str(sface_path), "")
    return detector, recognizer


def _detect_yunet(detector, bgr, *, max_dim: int = 960):
    """Detect faces using YuNet, returning (image_in_detector_space, faces_array)."""
    import cv2

    h, w = bgr.shape[:2]
    if h < 16 or w < 16:
        return bgr, None
    img = bgr
    if max(h, w) > max_dim:
        scale = max_dim / float(max(h, w))
        img = cv2.resize(
            bgr,
            (max(16, int(round(w * scale))), max(16, int(round(h * scale)))),
            interpolation=cv2.INTER_AREA,
        )
    ih, iw = img.shape[:2]
    detector.setInputSize((iw, ih))
    _, faces = detector.detect(img)
    return img, faces


def extract_primary_embedding(
    workspace: Path | str | None,
    bgr,
    *,
    detector=None,
    recognizer=None,
):
    """Extract SFace embedding for the primary (largest * highest-confidence) face in bgr, or None."""
    if detector is None or recognizer is None:
        detector, recognizer = create_yunet_sface(workspace)
    img, faces = _detect_yunet(detector, bgr, max_dim=1024)
    if faces is None or len(faces) == 0:
        return None
    best_face = max(
        faces,
        key=lambda f: max(0.0, float(f[2])) * max(0.0, float(f[3])) * max(0.0, float(f[-1])),
    )
    aligned = recognizer.alignCrop(img, best_face)
    feat = recognizer.feature(aligned)
    return feat.copy()


def cosine_similarity(recognizer, feat_a, feat_b) -> float:
    """Compare two SFace embeddings via OpenCV cosine similarity."""
    import cv2

    return float(recognizer.match(feat_a, feat_b, cv2.FaceRecognizerSF_FR_COSINE))


def load_target_embeddings(
    target_refs: list[FaceRef],
    workspace: Path | str | None,
    *,
    detector=None,
    recognizer=None,
) -> tuple[list[tuple[FaceRef, Any]], Any, Any]:
    """Load and compute SFace embeddings for all target reference photos."""
    import cv2

    if detector is None or recognizer is None:
        detector, recognizer = create_yunet_sface(workspace)

    loaded: list[tuple[FaceRef, Any]] = []
    for ref in target_refs:
        bgr = cv2.imread(str(ref.path))
        if bgr is None or bgr.size == 0:
            print(f"[face-id] warning: could not read reference photo {ref.path}")
            continue
        emb = extract_primary_embedding(workspace, bgr, detector=detector, recognizer=recognizer)
        if emb is None:
            print(f"[face-id] warning: no face detected in reference photo '{ref.name}' ({ref.path.name})")
            continue
        loaded.append((ref, emb))
    return loaded, detector, recognizer


def frame_matches_target(
    frame,
    target_embeddings: list[tuple[FaceRef, Any]],
    detector,
    recognizer,
    *,
    threshold: float = DEFAULT_MATCH_THRESHOLD,
    max_dim: int = 960,
) -> bool:
    """True if any face in frame matches at least one target embedding above threshold."""
    img, faces = _detect_yunet(detector, frame, max_dim=max_dim)
    if faces is None or len(faces) == 0:
        return False
    for face_row in faces:
        if float(face_row[2]) < 12.0 or float(face_row[3]) < 12.0:
            continue
        aligned = recognizer.alignCrop(img, face_row)
        feat = recognizer.feature(aligned)
        for _ref, ref_emb in target_embeddings:
            if cosine_similarity(recognizer, feat, ref_emb) >= threshold:
                return True
    return False


def measure_target_face_seconds(
    source_path: Path,
    intervals: list[tuple[float, float]],
    target_refs: list[FaceRef],
    workspace: Path | str | None,
    cfg: dict,
    *,
    sample_fps: float = 2.0,
    min_target_seconds: float | None = None,
    early_exit_on_pass: bool = True,
    early_exit_on_impossible: bool = False,
) -> list[float]:
    """Estimate visible seconds of target reference face(s) in each [t0, t1] interval using YuNet + SFace."""
    try:
        import cv2
    except ImportError as exc:
        raise RuntimeError("OpenCV is required for face identity verification") from exc

    threshold = float(cfg.get("clips", {}).get("face_match_threshold", DEFAULT_MATCH_THRESHOLD))
    target_embeddings, detector, recognizer = load_target_embeddings(target_refs, workspace)
    if not target_embeddings:
        raise RuntimeError("no usable face embeddings could be extracted from the selected reference photo(s)")

    cap = cv2.VideoCapture(str(source_path))
    if not cap.isOpened():
        raise RuntimeError(f"could not open video {source_path} for face identity verification")

    results: list[float] = []
    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        if fps <= 0.0 or fps > 240.0:
            fps = 30.0
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        step = max(1, int(round(fps / max(0.5, float(sample_fps)))))
        sample_dt = step / fps

        for t0, t1 in intervals:
            dur = max(0.0, float(t1) - float(t0))
            if dur <= 0.0:
                results.append(0.0)
                continue
            start_frame = max(0, int(round(float(t0) * fps)))
            end_frame = max(start_frame + 1, int(round(float(t1) * fps)))
            if total_frames > 0:
                end_frame = min(end_frame, total_frames)

            cap.set(cv2.CAP_PROP_POS_FRAMES, start_frame)
            face_seconds = 0.0
            cur = start_frame
            while cur < end_frame:
                if (cur - start_frame) % step == 0:
                    ok, frame = cap.read()
                    if not ok or frame is None:
                        break
                    if frame_matches_target(
                        frame, target_embeddings, detector, recognizer, threshold=threshold
                    ):
                        face_seconds += sample_dt
                        if (
                            early_exit_on_pass
                            and min_target_seconds is not None
                            and face_seconds >= min_target_seconds
                        ):
                            break
                    if early_exit_on_impossible and min_target_seconds is not None:
                        rem_frames = max(0, end_frame - (cur + 1))
                        rem_samples = rem_frames // step
                        if face_seconds + rem_samples * sample_dt < min_target_seconds:
                            break
                else:
                    if not cap.grab():
                        break
                cur += 1

            results.append(min(dur, round(face_seconds, 2)))
    finally:
        cap.release()

    return results
