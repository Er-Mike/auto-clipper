"""Local FastAPI backend for the auto-clipper Web UI.

Wraps the existing CLI and backend Python modules without altering backend
contracts, CLI behavior, config.json secrets, or protected workspace/ state.
"""
from __future__ import annotations

import asyncio
import base64
import codecs
import copy
from email import policy as email_policy
from email.parser import BytesParser
import io
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import buffer_pub
import clip_constraints
import clip_finder
import config_store
import downloader
import face_identity
import instagram_pub
import llm_client
import oauth_secrets
import profiles
import publisher
import renderer
import review_utils
import scheduler
import tiktok
import youtube_pub

ROOT = Path(__file__).resolve().parent
MAIN_SCRIPT = ROOT / "main.py"
CONFIG_PATH = ROOT / "config.json"
ICON_PATH = ROOT / "icon.png"
WEBUI_DIR = ROOT / "webui"

LAYOUT_OPTIONS = ["smart_split", "smart_face", "split", "blur_bg", "center"]
SPLIT_PRESET_OPTIONS = [
    "cam_bottom_left",
    "cam_bottom_right",
    "cam_top_left",
    "cam_top_right",
    "cam_bottom_left_large",
    "cam_bottom_right_large",
    "custom",
]
MODE_OPTIONS = list(clip_finder.MODES)
COUNT_MODE_OPTIONS = [
    {"value": "auto", "label": "Auto (up to max)"},
    {"value": "fixed", "label": "Fixed (exact)"},
]
LANGUAGE_OPTIONS = ["en", "it"]
WHISPER_MODEL_OPTIONS = ["small.en", "small", "medium.en", "medium", "large-v3-turbo"]
COOKIE_BROWSER_OPTIONS = [
    {"value": "", "label": "None"},
    {"value": "chrome", "label": "chrome"},
    {"value": "chromium", "label": "chromium"},
    {"value": "brave", "label": "brave"},
    {"value": "firefox", "label": "firefox"},
    {"value": "edge", "label": "edge"},
]
PUBLISH_INTERVAL_OPTIONS = [
    {"value": "0m", "label": "Immediate (0m)"},
    {"value": "15m", "label": "15 min"},
    {"value": "30m", "label": "30 min"},
    {"value": "1h", "label": "1 hour"},
    {"value": "2h", "label": "2 hours"},
    {"value": "3h", "label": "3 hours"},
    {"value": "4h", "label": "4 hours"},
    {"value": "6h", "label": "6 hours"},
    {"value": "12h", "label": "12 hours"},
    {"value": "24h", "label": "24 hours"},
]
YOUTUBE_CATEGORY_OPTIONS = [
    {"id": "24", "label": "Entertainment (24)"},
    {"id": "20", "label": "Gaming (20)"},
    {"id": "22", "label": "People & Blogs (22)"},
    {"id": "23", "label": "Comedy (23)"},
    {"id": "27", "label": "Education (27)"},
    {"id": "28", "label": "Science & Technology (28)"},
    {"id": "17", "label": "Sports (17)"},
    {"id": "10", "label": "Music (10)"},
    {"id": "25", "label": "News & Politics (25)"},
    {"id": "26", "label": "Howto & Style (26)"},
    {"id": "1", "label": "Film & Animation (1)"},
]
IG_HOSTING_OPTIONS = [
    {"value": "none", "label": "Disabled (setup required)"},
    {"value": "s3_r2", "label": "S3 / Cloudflare R2"},
    {"value": "public_url", "label": "Public HTTPS base URL"},
]
VIDEO_EXTENSIONS = frozenset({".mp4", ".mkv", ".mov", ".webm", ".m4v", ".avi", ".flv", ".ts"})

PROTECTED_WORKSPACE_FILES = scheduler.PROTECTED_FILENAMES
UI_STATE_FILENAME = "ui_state.json"
_UI_STATE_MAX_BYTES = 16_384
_UI_STATE_VIEWS = frozenset({"pipeline", "review", "clips", "publish", "settings"})
_UI_STATE_PUBLISH_TABS = frozenset({"queue", "buffer", "tiktok", "youtube", "instagram"})
_UI_STATE_SETTINGS_TABS = frozenset({"profiles", "llm", "defaults", "storage"})
_UI_STATE_STAGE_TABS = frozenset({"split", "safezone", "recent"})
_UI_STATE_PLATFORMS = frozenset({"tiktok", "youtube", "instagram", "buffer"})
_UI_STATE_THEMES = frozenset({"light", "dark"})
_UI_STATE_COUNT_MODES = frozenset({"auto", "fixed"})
_UI_STATE_SAFE_TOKEN_RE = re.compile(r"^[a-zA-Z0-9._-]{1,64}$")
_UI_STATE_SLUG_RE = re.compile(r"^[a-zA-Z0-9_-]{0,80}$")
_UI_STATE_INTERVAL_RE = re.compile(r"^[0-9]{1,4}[mhd]?$")

TOKEN_SPLIT_RE = re.compile(r"(\r\n|\n|\r)")
BATCH_PROGRESS_RE = re.compile(r"\[batch\s+(\d+)/(\d+)\]")
STEP_PREFIX_RE = re.compile(
    r"\[(download|transcribe|find|reframe|render|cover|audio|tiktok|youtube|instagram|buffer|publish|scheduler)\]",
    re.IGNORECASE,
)
PIPELINE_STEP_ORDER = ("download", "transcribe", "find", "render", "publish")
_PREFIX_TO_STEP = {
    "download": "download",
    "transcribe": "transcribe",
    "find": "find",
    "reframe": "render",
    "render": "render",
    "cover": "render",
    "audio": "render",
    "tiktok": "publish",
    "youtube": "publish",
    "instagram": "publish",
    "buffer": "publish",
    "publish": "publish",
    "scheduler": "publish",
}

_CONFIG_LOCK = threading.RLock()
_UI_STATE_LOCK = threading.RLock()


# ---------------------------------------------------------------------------
# Config, UI State & Path Helpers (Local overlay only, never mutates config.json)
# ---------------------------------------------------------------------------
def _load_config() -> dict[str, Any]:
    with _CONFIG_LOCK:
        if not CONFIG_PATH.exists():
            return {}
        return config_store.load_effective_config(CONFIG_PATH)


def _save_config_patch(patch: dict[str, Any]) -> dict[str, Any]:
    """Persist user overrides strictly to workspace/config.local.json (never writes config.json)."""
    with _CONFIG_LOCK:
        return config_store.save_local_config_patch(CONFIG_PATH, patch)


def _workspace_dir(cfg: dict[str, Any] | None = None) -> Path:
    cfg = cfg if cfg is not None else _load_config()
    return config_store.resolve_root_workspace(cfg, CONFIG_PATH.resolve().parent)


def _output_dir(cfg: dict[str, Any] | None = None) -> Path:
    cfg = cfg if cfg is not None else _load_config()
    rel = cfg.get("paths", {}).get("output", "output")
    p = Path(rel).expanduser()
    return p if p.is_absolute() else (CONFIG_PATH.resolve().parent / p)


def _ui_state_path(cfg: dict[str, Any] | None = None) -> Path:
    return _workspace_dir(cfg) / UI_STATE_FILENAME


def _sanitize_platform_list(val: Any) -> list[str] | None:
    if not isinstance(val, list):
        return None
    cleaned: list[str] = []
    for item in val:
        if isinstance(item, str):
            norm = item.strip().lower()
            if norm in _UI_STATE_PLATFORMS and norm not in cleaned:
                cleaned.append(norm)
    return cleaned


def _sanitize_ui_state(raw: Any) -> dict[str, Any]:
    """Keep strictly whitelisted recurring UI preference keys; ignore unknown or secret-like keys."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}

    str_enum_specs: dict[str, frozenset[str] | set[str]] = {
        "active_view": _UI_STATE_VIEWS,
        "publish_tab": _UI_STATE_PUBLISH_TABS,
        "settings_tab": _UI_STATE_SETTINGS_TABS,
        "pipeline_stage_tab": _UI_STATE_STAGE_TABS,
        "clips_preview_platform": _UI_STATE_PLATFORMS,
        "theme": _UI_STATE_THEMES,
        "layout": set(LAYOUT_OPTIONS),
        "split_preset": set(SPLIT_PRESET_OPTIONS),
        "mode": set(MODE_OPTIONS),
        "count_mode": _UI_STATE_COUNT_MODES,
        "lang": set(LANGUAGE_OPTIONS),
    }
    for key, allowed in str_enum_specs.items():
        val = raw.get(key)
        if isinstance(val, str):
            trimmed = val.strip()
            if trimmed in allowed:
                out[key] = trimmed

    bool_keys = (
        "advanced_open",
        "console_open",
        "console_autoscroll",
        "normalize_audio",
        "cut_silences",
        "pause_for_review",
        "auto_post",
        "hook_banner_enabled",
        "watermark_enabled",
    )
    for key in bool_keys:
        val = raw.get(key)
        if isinstance(val, bool):
            out[key] = val

    max_clips = raw.get("max_clips")
    if isinstance(max_clips, (int, float)) and not isinstance(max_clips, bool):
        out["max_clips"] = max(1, min(50, int(round(max_clips))))

    min_score = raw.get("min_score")
    if isinstance(min_score, (int, float)) and not isinstance(min_score, bool):
        clamped = max(1.0, min(9.5, float(min_score)))
        out["min_score"] = round(clamped * 2.0) / 2.0

    whisper_model = raw.get("whisper_model")
    if isinstance(whisper_model, str):
        wm = whisper_model.strip()
        if _UI_STATE_SAFE_TOKEN_RE.fullmatch(wm):
            out["whisper_model"] = wm

    profile = raw.get("profile")
    if isinstance(profile, str):
        slug = profile.strip()
        if _UI_STATE_SLUG_RE.fullmatch(slug):
            out["profile"] = slug

    for key in ("publish_every", "publish_interval"):
        val = raw.get(key)
        if isinstance(val, str):
            tok = val.strip().lower()
            if _UI_STATE_INTERVAL_RE.fullmatch(tok):
                out[key] = tok

    for key in ("platforms", "publish_platforms"):
        if key in raw:
            plist = _sanitize_platform_list(raw.get(key))
            if plist is not None:
                out[key] = plist

    ai_instructions = raw.get("ai_instructions")
    if isinstance(ai_instructions, str):
        out["ai_instructions"] = clip_constraints.clean_instructions(ai_instructions)

    min_face_seconds = raw.get("min_face_seconds")
    if isinstance(min_face_seconds, (int, float)) and not isinstance(min_face_seconds, bool):
        clamped_face = max(0.0, min(60.0, float(min_face_seconds)))
        out["min_face_seconds"] = round(clamped_face * 2.0) / 2.0

    face_refs = raw.get("face_refs")
    if isinstance(face_refs, list):
        cleaned_refs: list[str] = []
        for item in face_refs[:20]:
            if isinstance(item, str):
                slug = item.strip()
                if slug and _UI_STATE_SLUG_RE.fullmatch(slug) and slug not in cleaned_refs:
                    cleaned_refs.append(slug)
        out["face_refs"] = cleaned_refs

    return out


def _read_ui_state() -> dict[str, Any]:
    with _UI_STATE_LOCK:
        path = _ui_state_path()
        if not path.exists():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            return {}
        return _sanitize_ui_state(raw)


def _write_ui_state(state: dict[str, Any]) -> dict[str, Any]:
    sanitized = _sanitize_ui_state(state)
    with _UI_STATE_LOCK:
        path = _ui_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        data = json.dumps(sanitized, indent=2, ensure_ascii=False) + "\n"
        try:
            tmp_path.write_text(data, encoding="utf-8")
            os.replace(tmp_path, path)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
    return sanitized


def _delete_ui_state() -> None:
    with _UI_STATE_LOCK:
        _ui_state_path().unlink(missing_ok=True)


_mask_secret_hint = oauth_secrets.mask_hint


def _parse_only_check(text: str) -> None:
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        lo_str, _, hi_str = part.partition("-")
        lo = int(lo_str)
        hi = int(hi_str or lo_str)
        if lo < 1 or hi < lo:
            raise ValueError(f"Invalid clip range: {part!r}")


def _interval_token_from_minutes(minutes: float | int) -> str:
    m = int(round(float(minutes or 0)))
    if m <= 0:
        return "0m"
    if m % 60 == 0 and f"{m // 60}h" in {opt["value"] for opt in PUBLISH_INTERVAL_OPTIONS}:
        return f"{m // 60}h"
    if f"{m}m" in {opt["value"] for opt in PUBLISH_INTERVAL_OPTIONS}:
        return f"{m}m"
    return tiktok.format_interval(m)


def _protected_workspace_paths(workspace: Path) -> set[Path]:
    return {
        tiktok.auth_path(workspace).resolve(),
        tiktok.queue_path(workspace).resolve(),
        (workspace / tiktok.QUEUE_LOCK_FILENAME).resolve(),
        (workspace / oauth_secrets.SECRETS_FILENAME).resolve(),
        oauth_secrets.secrets_path(workspace).resolve(),
        (workspace / youtube_pub.AUTH_FILENAME).resolve(),
        (workspace / instagram_pub.AUTH_FILENAME).resolve(),
        (workspace / buffer_pub.AUTH_FILENAME).resolve(),
        buffer_pub.auth_path(workspace).resolve(),
        (workspace / publisher.MULTI_QUEUE_FILENAME).resolve(),
        (workspace / publisher.MULTI_QUEUE_LOCK_FILENAME).resolve(),
        (workspace / llm_client.KEYS_FILENAME).resolve(),
        llm_client.keys_path(workspace).resolve(),
        profiles.profiles_path(workspace).resolve(),
        (workspace / config_store.LOCAL_CONFIG_FILENAME).resolve(),
        (workspace / UI_STATE_FILENAME).resolve(),
        (workspace / face_identity.FACE_REFS_DIRNAME).resolve(),
        (workspace / face_identity.MODELS_DIRNAME).resolve(),
        (workspace / scheduler.TICK_LOCK_FILENAME).resolve(),
        (workspace / scheduler.SCHEDULER_LOG_FILENAME).resolve(),
    }


def _is_protected_workspace_entry(path: Path, protected_paths: set[Path]) -> bool:
    if path.name in PROTECTED_WORKSPACE_FILES:
        return True
    try:
        if path.resolve() in protected_paths:
            return True
    except OSError:
        pass
    return False


def _path_size_bytes(path: Path, protected_paths: set[Path]) -> int:
    if _is_protected_workspace_entry(path, protected_paths) or path.is_symlink():
        return 0
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    if path.is_dir():
        total = 0
        try:
            for child in path.iterdir():
                total += _path_size_bytes(child, protected_paths)
        except OSError:
            pass
        return total
    return 0


def _scan_workspace_cache(workspace: Path) -> tuple[list[dict[str, Any]], int]:
    if not workspace.exists():
        return [], 0
    protected = _protected_workspace_paths(workspace)
    entries: list[dict[str, Any]] = []
    total_bytes = 0
    for entry in sorted(workspace.iterdir(), key=lambda p: p.name):
        if _is_protected_workspace_entry(entry, protected):
            continue
        size = _path_size_bytes(entry, protected)
        entries.append(
            {
                "name": entry.name,
                "is_dir": entry.is_dir(),
                "bytes": size,
            }
        )
        total_bytes += size
    return entries, total_bytes


def _remove_cache_entry(path: Path, protected_paths: set[Path]) -> bool:
    if _is_protected_workspace_entry(path, protected_paths):
        return False
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
        return True
    if path.is_dir():
        removed_any = False
        kept_any = False
        for child in list(path.iterdir()):
            if _is_protected_workspace_entry(child, protected_paths):
                kept_any = True
                continue
            if _remove_cache_entry(child, protected_paths):
                removed_any = True
            else:
                kept_any = True
        if not kept_any:
            path.rmdir()
            return True
        return removed_any
    return False


def _clear_workspace_cache(workspace: Path) -> tuple[int, int, list[str]]:
    if not workspace.exists():
        return 0, 0, []
    protected = _protected_workspace_paths(workspace)
    removed = 0
    freed_bytes = 0
    errors: list[str] = []
    for entry in sorted(workspace.iterdir(), key=lambda p: p.name):
        if _is_protected_workspace_entry(entry, protected):
            continue
        entry_bytes = _path_size_bytes(entry, protected)
        try:
            if _remove_cache_entry(entry, protected):
                removed += 1
                freed_bytes += entry_bytes
        except OSError as exc:
            errors.append(f"{entry.name}: {exc}")
    return removed, freed_bytes, errors


def _validate_workspace_subdir(raw_ws: str | None) -> Path:
    root_ws = _workspace_dir().resolve()
    if not raw_ws:
        return root_ws
    candidate = Path(raw_ws).resolve()
    if candidate != root_ws and root_ws not in candidate.parents:
        raise HTTPException(status_code=400, detail="Workspace path is outside configured workspace directory.")
    return candidate


def _validate_output_filename(filename: str) -> Path:
    if "/" in filename or "\\" in filename or ".." in filename or not filename.strip():
        raise HTTPException(status_code=400, detail="Invalid filename.")
    out = _output_dir().resolve()
    target = (out / filename).resolve()
    if target.parent != out or not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="Output file not found.")
    return target


def _safe_config_snapshot(cfg: dict[str, Any], ws: Path) -> dict[str, Any]:
    """Return UI-safe config data with zero raw secrets exposed."""
    tcfg = cfg.get("tiktok", {})
    ycfg = cfg.get("youtube", {})
    icfg = cfg.get("instagram", {})
    tt_key, tt_secret, tt_redirect = oauth_secrets.resolve_tiktok_credentials(tcfg, workspace=ws)
    yt_client_id, yt_secret, yt_redirect = oauth_secrets.resolve_youtube_credentials(cfg, workspace=ws)
    ig_auth = instagram_pub.load_auth(ws)
    buf_status = buffer_pub.get_status(ws, cfg)
    lcfg = cfg.get("llm", {})
    ocfg = cfg.get("ollama", {})
    dcfg = cfg.get("download", {}) if isinstance(cfg.get("download"), dict) else {}

    return {
        "download": {
            "cookies_from_browser": str(dcfg.get("cookies_from_browser") or ""),
            "cookies_file": str(dcfg.get("cookies_file") or ""),
            "force_keyframes_at_cuts": bool(dcfg.get("force_keyframes_at_cuts", False)),
        },
        "whisper": copy.deepcopy(cfg.get("whisper", {})),
        "clips": copy.deepcopy(cfg.get("clips", {})),
        "audio": copy.deepcopy(cfg.get("audio", {})),
        "cover": copy.deepcopy(cfg.get("cover", {})),
        "encode": copy.deepcopy(cfg.get("encode", {})),
        "reframe": {
            "split": {
                "preset": cfg.get("reframe", {}).get("split", {}).get("preset", "cam_bottom_left"),
                "top_ratio": cfg.get("reframe", {}).get("split", {}).get("top_ratio", 0.4),
            }
        },
        "maintenance": copy.deepcopy(cfg.get("maintenance", {})),
        "llm": {
            "provider": lcfg.get("provider", "auto"),
            "gemini_model": lcfg.get("gemini_model", "gemini-2.5-flash"),
            "groq_model": lcfg.get("groq_model", "llama-3.3-70b-versatile"),
            "openai_base_url": lcfg.get("openai_base_url", llm_client.DEFAULT_OPENAI_BASE),
            "openai_model": lcfg.get("openai_model", "gpt-4o-mini"),
            "temperature": lcfg.get("temperature", 0.3),
            "timeout_seconds": lcfg.get("timeout_seconds", 60),
            "chunk_minutes": lcfg.get("chunk_minutes", 20),
            "use_for_social_copy": bool(lcfg.get("use_for_social_copy", True)),
            "ollama_url": ocfg.get("url", llm_client.DEFAULT_OLLAMA_URL),
            "ollama_model": ocfg.get("model", "qwen2.5:7b"),
            "key_statuses": {p: llm_client.key_status(ws, p) for p in llm_client.CLOUD_PROVIDERS},
        },
        "tiktok": {
            "has_client_key": bool(tt_key),
            "client_key_hint": _mask_secret_hint(tt_key),
            "has_client_secret": bool(tt_secret),
            "client_secret_hint": _mask_secret_hint(tt_secret),
            "redirect_uri": tt_redirect,
            "post_mode": tcfg.get("post_mode", "direct"),
            "privacy_level": tcfg.get("privacy_level", "PUBLIC_TO_EVERYONE"),
            "auto_fallback_self_only": bool(tcfg.get("auto_fallback_self_only", True)),
            "disable_comment": bool(tcfg.get("disable_comment", False)),
            "disable_duet": bool(tcfg.get("disable_duet", False)),
            "disable_stitch": bool(tcfg.get("disable_stitch", False)),
            "publish_interval_minutes": tcfg.get("publish_interval_minutes", 180),
            "auto_post_after_render": bool(tcfg.get("auto_post_after_render", False)),
            "censor_profanity_in_caption": bool(tcfg.get("censor_profanity_in_caption", True)),
            "max_hashtags": tcfg.get("max_hashtags", 7),
            "default_hashtags": list(tcfg.get("default_hashtags", ["fyp", "viral", "foryou", "clips"])),
        },
        "youtube": {
            "client_id": _mask_secret_hint(yt_client_id),
            "has_client_id": bool(yt_client_id),
            "client_id_hint": _mask_secret_hint(yt_client_id),
            "has_client_secret": bool(yt_secret),
            "client_secret_hint": _mask_secret_hint(yt_secret),
            "redirect_uri": yt_redirect,
            "privacy_status": ycfg.get("privacy_status", "public"),
            "category_id": str(ycfg.get("category_id", "24")),
            "made_for_kids": bool(ycfg.get("made_for_kids", False)),
            "append_shorts_tag": bool(ycfg.get("append_shorts_tag", True)),
            "use_native_schedule": bool(ycfg.get("use_native_schedule", True)),
            "publish_interval_minutes": ycfg.get("publish_interval_minutes", 180),
        },
        "instagram": {
            "api_version": icfg.get("api_version", instagram_pub.DEFAULT_API_VERSION),
            "share_to_feed": bool(icfg.get("share_to_feed", True)),
            "hosting_mode": instagram_pub.normalize_hosting_mode(icfg.get("hosting_mode", "none")),
            "s3_endpoint": icfg.get("s3_endpoint", ""),
            "s3_region": icfg.get("s3_region", "auto"),
            "s3_bucket": icfg.get("s3_bucket", ""),
            "public_base_url": icfg.get("public_base_url", ""),
            "cleanup_after_publish": bool(icfg.get("cleanup_after_publish", True)),
            "publish_interval_minutes": icfg.get("publish_interval_minutes", 180),
            "ig_user_id": (ig_auth.get("ig_user_id") if isinstance(ig_auth, dict) else "") or "",
            "app_id": (ig_auth.get("app_id") if isinstance(ig_auth, dict) else "") or "",
            "has_access_token": bool(isinstance(ig_auth, dict) and (ig_auth.get("access_token") or "").strip()),
            "has_app_secret": bool(isinstance(ig_auth, dict) and (ig_auth.get("app_secret") or "").strip()),
            "has_s3_access_key_id": bool(isinstance(ig_auth, dict) and (ig_auth.get("s3_access_key_id") or "").strip()),
            "has_s3_secret_access_key": bool(
                isinstance(ig_auth, dict) and (ig_auth.get("s3_secret_access_key") or "").strip()
            ),
        },
        "buffer": {
            "has_api_key": buf_status["has_api_key"],
            "api_key_hint": buf_status["api_key_hint"],
            "key_source": buf_status["key_source"],
            "enabled": buf_status["enabled"],
            "organization_id": buf_status["organization_id"],
            "channel_id": buf_status["channel_id"],
            "post_mode": buf_status["post_mode"],
            "connected": bool(buf_status["configured"]),
            "scheduling_type": buf_status["scheduling_type"],
            "include_hashtags": buf_status["include_hashtags"],
            "thumbnail_offset_ms": buf_status["thumbnail_offset_ms"],
        },
    }


# ---------------------------------------------------------------------------
# Subprocess Pipeline Runner + Live SSE Broadcaster
# ---------------------------------------------------------------------------
def _classify_log_line(line: str) -> str:
    low = line.lower()
    if "traceback" in low or "error:" in low or "failed" in low or "[error]" in low:
        return "error"
    if "warning" in low or "fallback" in low:
        return "warn"
    if "done" in low or "saved" in low or "published" in low or "completed" in low or "✓" in line:
        return "ok"
    if line.startswith("[gui] $") or line.startswith("[ui] $"):
        return "cmd"
    if STEP_PREFIX_RE.search(line):
        return "step"
    return "plain"


class PipelineRunner:
    """Manages a single background main.py subprocess and streams logs over SSE."""

    MAX_LINES = 2000

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._cancelled = False
        self._status = "idle"  # idle | running | done | error | stopped
        self._active_step: str | None = None
        self._completed_steps: list[str] = []
        self._batch_current = 0
        self._batch_total = 0
        self._is_preview = False
        self._is_review_pause = False
        self._review_ready = False
        self._preview_ready_at = 0.0
        self._exit_code: int | None = None
        self._command_label = ""
        self._lines: list[dict[str, Any]] = []
        self._seq = 0
        self._at_cr = False
        self._subscribers: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = set()

    def is_running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self._proc is not None and self._proc.poll() is None,
                "status": self._status,
                "active_step": self._active_step,
                "completed_steps": list(self._completed_steps),
                "batch_current": self._batch_current,
                "batch_total": self._batch_total,
                "is_preview": self._is_preview,
                "is_review_pause": self._is_review_pause,
                "review_ready": self._review_ready,
                "preview_ready_at": self._preview_ready_at,
                "exit_code": self._exit_code,
                "command": self._command_label,
                "lines": list(self._lines[-500:]),
            }

    def subscribe(self, loop: asyncio.AbstractEventLoop) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=400)
        with self._lock:
            self._subscribers.add((loop, q))
        return q

    def unsubscribe(self, loop: asyncio.AbstractEventLoop, q: asyncio.Queue) -> None:
        with self._lock:
            self._subscribers.discard((loop, q))

    def _broadcast(self, event_type: str, data: dict[str, Any]) -> None:
        with self._lock:
            subs = list(self._subscribers)
        payload = {"event": event_type, "data": data}
        for loop, q in subs:
            try:
                loop.call_soon_threadsafe(self._enqueue_safe, q, payload)
            except RuntimeError:
                pass

    @staticmethod
    def _enqueue_safe(q: asyncio.Queue, item: dict[str, Any]) -> None:
        if q.full():
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            q.put_nowait(item)
        except asyncio.QueueFull:
            pass

    def clear_log(self) -> None:
        with self._lock:
            self._lines.clear()
            self._at_cr = False
        self._broadcast("clear", {})

    def append_line(self, text: str, *, replace_last: bool = False) -> None:
        with self._lock:
            clean = text.rstrip("\r\n")
            if replace_last and self._lines:
                entry = self._lines[-1]
                entry["text"] = clean
                entry["kind"] = _classify_log_line(clean)
                event_payload = dict(entry)
                event_payload["replace"] = True
            else:
                self._seq += 1
                entry = {"id": self._seq, "text": clean, "kind": _classify_log_line(clean)}
                self._lines.append(entry)
                if len(self._lines) > self.MAX_LINES:
                    del self._lines[: len(self._lines) - self.MAX_LINES]
                event_payload = dict(entry)
                event_payload["replace"] = False

            self._inspect_progress_locked(clean)
            state_update = {
                "status": self._status,
                "running": self._proc is not None and self._proc.poll() is None,
                "active_step": self._active_step,
                "completed_steps": list(self._completed_steps),
                "batch_current": self._batch_current,
                "batch_total": self._batch_total,
                "review_ready": self._review_ready,
                "preview_ready_at": self._preview_ready_at,
                "exit_code": self._exit_code,
            }

        self._broadcast("log", event_payload)
        self._broadcast("state", state_update)

    def _inspect_progress_locked(self, line: str) -> None:
        m_batch = BATCH_PROGRESS_RE.search(line)
        if m_batch:
            self._batch_current = int(m_batch.group(1))
            self._batch_total = int(m_batch.group(2))
        m_step = STEP_PREFIX_RE.search(line)
        if m_step and not self._is_preview:
            step = _PREFIX_TO_STEP.get(m_step.group(1).lower())
            if step and step != self._active_step:
                if self._active_step and self._active_step not in self._completed_steps:
                    idx_prev = PIPELINE_STEP_ORDER.index(self._active_step)
                    idx_next = PIPELINE_STEP_ORDER.index(step)
                    if idx_next > idx_prev:
                        self._completed_steps.append(self._active_step)
                self._active_step = step

    def start(
        self,
        cmd: list[str],
        *,
        is_preview: bool = False,
        is_review_pause: bool = False,
        label: str = "",
    ) -> None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                raise HTTPException(status_code=409, detail="A pipeline job is already running. Stop it first.")
            self._cancelled = False
            self._status = "running"
            self._active_step = None
            self._completed_steps = []
            self._batch_current = 0
            self._batch_total = 0
            self._is_preview = is_preview
            self._is_review_pause = is_review_pause
            self._review_ready = False
            self._exit_code = None
            self._at_cr = False
            self._command_label = label or " ".join(shlex.quote(p) for p in cmd[2:])

            env = os.environ.copy()
            env["PYTHONUNBUFFERED"] = "1"
            self._proc = subprocess.Popen(
                cmd,
                cwd=str(ROOT),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=0,
                start_new_session=True,
                env=env,
            )

        pretty = " ".join(shlex.quote(part) for part in cmd)
        self.append_line(f"[ui] $ {pretty}")
        threading.Thread(target=self._reader_worker, daemon=True).start()

    def _reader_worker(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        buf = ""
        replace_next = False
        try:
            while True:
                chunk = proc.stdout.read(2048)
                if not chunk:
                    break
                buf += decoder.decode(chunk)
                parts = TOKEN_SPLIT_RE.split(buf)
                buf = parts.pop() if parts else ""
                i = 0
                while i < len(parts):
                    text = parts[i]
                    delim = parts[i + 1] if i + 1 < len(parts) else ""
                    i += 2
                    if text or delim in ("\n", "\r\n"):
                        self.append_line(text, replace_last=replace_next)
                    replace_next = delim == "\r"
            tail = buf + decoder.decode(b"", final=True)
            if tail:
                self.append_line(tail, replace_last=replace_next)
        except Exception as exc:
            self.append_line(f"[ui] stream error: {exc}")
        finally:
            rc = proc.wait()
            with self._lock:
                self._proc = None
                self._exit_code = rc
                if self._cancelled:
                    self._status = "stopped"
                elif rc == 0:
                    self._status = "done"
                    if self._active_step and self._active_step not in self._completed_steps:
                        self._completed_steps.append(self._active_step)
                    self._active_step = None
                    if self._is_preview:
                        self._preview_ready_at = time.time()
                    if self._is_review_pause:
                        self._review_ready = True
                else:
                    self._status = "error"
                final_state = {
                    "running": False,
                    "status": self._status,
                    "active_step": self._active_step,
                    "completed_steps": list(self._completed_steps),
                    "batch_current": self._batch_current,
                    "batch_total": self._batch_total,
                    "is_preview": self._is_preview,
                    "is_review_pause": self._is_review_pause,
                    "review_ready": self._review_ready,
                    "preview_ready_at": self._preview_ready_at,
                    "exit_code": rc,
                }
            if self._cancelled:
                self.append_line("[ui] Process stopped by user.")
            elif rc == 0:
                self.append_line("[ui] Finished cleanly (exit 0).")
            else:
                self.append_line(f"[ui] Process exited with code {rc}.")
            self._broadcast("done", final_state)

    def stop(self) -> bool:
        with self._lock:
            proc = self._proc
            if proc is None or proc.poll() is not None:
                return False
            self._cancelled = True
        try:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGINT)
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass

        def _escalate() -> None:
            try:
                proc.wait(timeout=3.0)
                return
            except subprocess.TimeoutExpired:
                pass
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                proc.wait(timeout=2.0)
                return
            except Exception:
                pass
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                pass

        threading.Thread(target=_escalate, daemon=True).start()
        return True


RUNNER = PipelineRunner()


# ---------------------------------------------------------------------------
# Request Schemas
# ---------------------------------------------------------------------------
class RunPipelineRequest(BaseModel):
    step: str = "all"  # all | download | transcribe | find | render | cover | copy | publish
    sources: list[str] = Field(default_factory=list)
    lang: str = "en"
    mode: str = "auto"
    count_mode: str = "auto"
    max_clips: int = 8
    min_score: float = 6.0
    ai_instructions: str = ""
    min_face_seconds: float = 0.0
    face_refs: list[str] = Field(default_factory=list)
    layout: str = "smart_split"
    split_preset: str = "cam_bottom_left"
    profile: str = ""
    only: str = ""
    time_range: str = ""
    normalize_audio: bool = True
    cut_silences: bool = False
    pause_for_review: bool = False
    force: bool = False
    preview_split: bool = False
    safe_zone: bool = False
    auto_post: bool = False
    platforms: list[str] = Field(default_factory=lambda: ["tiktok"])
    publish_every: str = "3h"
    dry_run: bool = False
    omit_urls: bool = False
    workspace_override: str | None = None
    stem_prefix_override: str = ""


class WhisperConfigRequest(BaseModel):
    model: str


class PipelineConfigRequest(BaseModel):
    download: dict[str, Any] | None = None
    whisper: dict[str, Any] | None = None
    clips: dict[str, Any] | None = None
    audio: dict[str, Any] | None = None
    cover: dict[str, Any] | None = None
    encode: dict[str, Any] | None = None


class LLMConfigRequest(BaseModel):
    provider: str = "auto"
    gemini_model: str = "gemini-2.5-flash"
    groq_model: str = "llama-3.3-70b-versatile"
    openai_base_url: str = llm_client.DEFAULT_OPENAI_BASE
    openai_model: str = "gpt-4o-mini"
    temperature: float = 0.3
    timeout_seconds: int = 60
    chunk_minutes: int = 20
    use_for_social_copy: bool = True
    ollama_url: str = llm_client.DEFAULT_OLLAMA_URL
    ollama_model: str = "qwen2.5:7b"
    keys: dict[str, str] = Field(default_factory=dict)
    clear_keys: list[str] = Field(default_factory=list)


class LLMTestRequest(BaseModel):
    provider: str = "auto"
    gemini_model: str = "gemini-2.5-flash"
    groq_model: str = "llama-3.3-70b-versatile"
    openai_base_url: str = llm_client.DEFAULT_OPENAI_BASE
    openai_model: str = "gpt-4o-mini"
    ollama_url: str = llm_client.DEFAULT_OLLAMA_URL
    ollama_model: str = "qwen2.5:7b"
    keys: dict[str, str] = Field(default_factory=dict)


class ReviewSaveRequest(BaseModel):
    workspace: str | None = None
    clips: list[dict[str, Any]]
    word_edits: dict[str, str] = Field(default_factory=dict)  # clip_index -> edited transcript text
    stem_prefix: str = ""


class ReviewNudgeRequest(BaseModel):
    workspace: str | None = None
    clip: dict[str, Any]
    field: str  # start | end
    delta: float


class GlobalReplaceRequest(BaseModel):
    workspace: str | None = None
    find_text: str
    replace_text: str
    match_case: bool = False
    whole_word: bool = False


class RegenerateSocialRequest(BaseModel):
    workspace: str | None = None
    clip: dict[str, Any]
    transcript_text: str = ""
    sibling_clips: list[dict[str, Any]] = Field(default_factory=list)
    lang: str | None = None
    variant_seed: int = 1


class ClipMetadataRequest(BaseModel):
    post_title: str = ""
    description: str = ""
    hashtags: list[str] | str = ""
    hook: str = ""


class TikTokConfigRequest(BaseModel):
    client_key: str | None = None
    client_secret: str | None = None
    redirect_uri: str = "http://127.0.0.1:8765/callback/"
    post_mode: str = "direct"
    privacy_level: str = "PUBLIC_TO_EVERYONE"
    auto_fallback_self_only: bool = True
    censor_profanity_in_caption: bool = True
    auto_post_after_render: bool = False
    default_hashtags: list[str] | str = ""
    publish_interval_minutes: int | None = None


class YouTubeConfigRequest(BaseModel):
    client_id: str | None = None
    client_secret: str | None = None
    redirect_uri: str = youtube_pub.DEFAULT_REDIRECT_URI
    privacy_status: str = "public"
    category_id: str = "24"
    made_for_kids: bool = False
    append_shorts_tag: bool = True
    use_native_schedule: bool = True
    publish_interval_minutes: int = 180


class InstagramConfigRequest(BaseModel):
    api_version: str = instagram_pub.DEFAULT_API_VERSION
    share_to_feed: bool = True
    hosting_mode: str = "none"
    s3_endpoint: str = ""
    s3_region: str = "auto"
    s3_bucket: str = ""
    public_base_url: str = ""
    cleanup_after_publish: bool = True
    publish_interval_minutes: int = 180
    ig_user_id: str = ""
    app_id: str = ""
    access_token: str | None = None
    app_secret: str | None = None
    s3_access_key_id: str | None = None
    s3_secret_access_key: str | None = None


class BufferConfigRequest(BaseModel):
    api_key: str | None = None
    clear_api_key: bool = False
    enabled: bool | None = None
    organization_id: str | None = None
    channel_id: str | None = None
    post_mode: str | None = None
    include_hashtags: bool | None = None
    thumbnail_offset_ms: int | None = None


class BufferTestRequest(BaseModel):
    api_key: str | None = None


class QueueActionRequest(BaseModel):
    action: str  # publish_now | reschedule | retry | remove | clear_failed | run_tick
    source: str = "tiktok"  # tiktok | multi
    item_id: str = ""
    when_spec: str = ""


class MaintenanceRequest(BaseModel):
    auto_clean_batch_cache: bool


class ActiveProfileRequest(BaseModel):
    slug: str = ""


class OpenPlayerRequest(BaseModel):
    filename: str


class PreviewSegmentRequest(BaseModel):
    workspace: str | None = None
    start_sec: float = 0.0
    end_sec: float = 5.0
    title: str = "Segment Preview"


_PREVIEW_LOCK = threading.Lock()
_ACTIVE_PREVIEW_HANDLE: review_utils.PreviewHandle | None = None


def stop_active_preview() -> None:
    global _ACTIVE_PREVIEW_HANDLE
    with _PREVIEW_LOCK:
        review_utils.stop_clip_preview(_ACTIVE_PREVIEW_HANDLE)
        _ACTIVE_PREVIEW_HANDLE = None


class SaveProfileRequest(BaseModel):
    profile: dict[str, Any]
    set_active: bool = False


# ---------------------------------------------------------------------------
# FastAPI App
# ---------------------------------------------------------------------------
app = FastAPI(title="auto-clipper local web UI", docs_url=None, redoc_url=None)


@app.get("/api/health")
def api_health() -> dict[str, Any]:
    return {"ok": True, "running": RUNNER.is_running()}


@app.get("/favicon.png")
def favicon() -> Response:
    if ICON_PATH.exists():
        return FileResponse(ICON_PATH, media_type="image/png")
    return Response(status_code=204)


@app.get("/")
def index() -> Response:
    idx = WEBUI_DIR / "index.html"
    if not idx.exists():
        raise HTTPException(status_code=500, detail="webui/index.html missing.")
    return FileResponse(
        idx,
        media_type="text/html",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
        },
    )


# ---------------------------------------------------------------------------
# Bootstrap & System
# ---------------------------------------------------------------------------
@app.get("/api/bootstrap")
def api_bootstrap() -> dict[str, Any]:
    cfg = _load_config()
    ws = _workspace_dir(cfg)
    out = _output_dir(cfg)
    llm_label, llm_ok = llm_client.summarize_provider_status(cfg, ws, check_ollama=False)
    plat_statuses = publisher.get_all_platform_statuses(ws, cfg, verify_remote=False)
    prof_list = profiles.list_profiles(ws)
    active_slug = profiles.get_active_profile_slug(ws)
    rendered_mp4s = sorted(out.glob("*.mp4")) if out.exists() else []
    review_targets = review_utils.discover_review_workspaces(ws)
    review_clips_count = 0
    for target in review_targets:
        cpath = target.workspace / "clips.json"
        if cpath.exists():
            try:
                cdata = json.loads(cpath.read_text(encoding="utf-8"))
                if isinstance(cdata, list):
                    review_clips_count += len(cdata)
            except Exception:
                pass
    _, cache_bytes = _scan_workspace_cache(ws)
    tt_snap = scheduler.get_queue_snapshot(ws, cfg, out)
    multi_snap = publisher.get_multi_queue_snapshot(ws)
    pending_count = sum(1 for e in tt_snap.get("schedule", []) if e.get("status") in tiktok.ACTIVE_QUEUE_STATUSES) + sum(
        1 for e in multi_snap.get("schedule", []) if e.get("status") in ("pending", "uploading")
    )

    return {
        "options": {
            "layouts": LAYOUT_OPTIONS,
            "split_presets": SPLIT_PRESET_OPTIONS,
            "modes": MODE_OPTIONS,
            "count_modes": COUNT_MODE_OPTIONS,
            "languages": LANGUAGE_OPTIONS,
            "whisper_models": WHISPER_MODEL_OPTIONS,
            "cookie_browsers": COOKIE_BROWSER_OPTIONS,
            "publish_intervals": PUBLISH_INTERVAL_OPTIONS,
            "tiktok_modes": list(tiktok.POST_MODES),
            "tiktok_privacy": list(tiktok.PRIVACY_LEVELS),
            "youtube_privacy": list(youtube_pub.PRIVACY_STATUSES),
            "youtube_categories": YOUTUBE_CATEGORY_OPTIONS,
            "ig_hosting": IG_HOSTING_OPTIONS,
            "buffer_modes": [
                {"value": "shareNow", "label": "Share Now"},
                {"value": "addToQueue", "label": "Add to Queue"},
                {"value": "customScheduled", "label": "Custom Schedule"},
            ],
            "llm_providers": list(llm_client.PROVIDER_CHOICES),
            "hook_positions": list(profiles.HOOK_POSITIONS),
            "hook_sources": list(profiles.HOOK_SOURCES),
            "watermark_positions": list(profiles.WATERMARK_POSITIONS),
        },
        "config": _safe_config_snapshot(cfg, ws),
        "llm_status": {"label": llm_label, "ready": llm_ok},
        "platforms": plat_statuses,
        "profiles": {
            "active_slug": active_slug,
            "items": prof_list,
            "default_template": profiles.profile_from_config(cfg),
        },
        "workspace": {
            "path": str(ws),
            "output_path": str(out),
            "source_exists": (ws / "source.mp4").exists(),
            "review_workspaces_count": len(review_targets),
            "review_clips_count": review_clips_count,
            "rendered_count": len(rendered_mp4s),
            "pending_queue_count": pending_count,
            "cache_bytes": cache_bytes,
        },
        "runner": RUNNER.snapshot(),
    }


@app.get("/api/fs/browse")
def api_fs_browse(path: str | None = Query(default=None)) -> dict[str, Any]:
    target = Path(path).expanduser() if path else Path.home()
    if not target.exists():
        target = Path.home()
    if target.is_file():
        target = target.parent
    try:
        resolved = target.resolve()
        items = list(resolved.iterdir())
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"Cannot read directory: {exc}")

    dirs: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    for entry in sorted(items, key=lambda p: p.name.lower()):
        if entry.name.startswith("."):
            continue
        try:
            if entry.is_dir():
                dirs.append({"name": entry.name, "path": str(entry), "kind": "dir"})
            elif entry.is_file() and entry.suffix.lower() in VIDEO_EXTENSIONS:
                files.append(
                    {
                        "name": entry.name,
                        "path": str(entry),
                        "kind": "video",
                        "bytes": entry.stat().st_size,
                    }
                )
        except OSError:
            continue
    parent = str(resolved.parent) if resolved.parent != resolved else None
    home = Path.home()
    quick_dirs: list[dict[str, str]] = [{"label": "Home", "path": str(home)}]
    for label, candidates in (
        ("Videos", ("Videos", "Video")),
        ("Downloads", ("Downloads", "Scaricati")),
        ("Desktop", ("Desktop", "Scrivania")),
    ):
        for cname in candidates:
            cand = home / cname
            if cand.is_dir():
                quick_dirs.append({"label": label, "path": str(cand)})
                break
    quick_dirs.append({"label": "Project", "path": str(ROOT)})
    return {"path": str(resolved), "parent": parent, "quick_dirs": quick_dirs, "entries": dirs + files}


@app.post("/api/system/open-output")
def api_open_output() -> dict[str, Any]:
    out = _output_dir()
    out.mkdir(parents=True, exist_ok=True)
    try:
        if sys.platform.startswith("linux"):
            subprocess.Popen(["xdg-open", str(out)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(out)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            os.startfile(str(out))  # type: ignore[attr-defined]
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Could not open output folder: {exc}")
    return {"ok": True, "path": str(out)}


@app.post("/api/system/open-player")
def api_open_external_player(req: OpenPlayerRequest) -> dict[str, Any]:
    import shutil

    target = _validate_output_filename(req.filename)
    try:
        if sys.platform.startswith("linux"):
            if shutil.which("xdg-open"):
                subprocess.Popen(
                    ["xdg-open", str(target)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            elif shutil.which("ffplay"):
                subprocess.Popen(
                    ["ffplay", "-hide_banner", "-loglevel", "error", "-autoexit", "-window_title", target.name, str(target)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            else:
                raise RuntimeError("Neither xdg-open nor ffplay is available in PATH.")
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            os.startfile(str(target))  # type: ignore[attr-defined]
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Could not launch external player: {exc}")
    return {"ok": True, "filename": target.name}


# ---------------------------------------------------------------------------
# Pipeline Runner & Live SSE Stream
# ---------------------------------------------------------------------------
def _build_main_command(req: RunPipelineRequest) -> tuple[list[str], bool, bool]:
    cfg = _load_config()
    ws = _workspace_dir(cfg)

    if req.max_clips < 1:
        raise HTTPException(status_code=400, detail="Max clips must be at least 1.")
    if req.min_face_seconds < 0:
        raise HTTPException(status_code=400, detail="Min face seconds must be >= 0.")
    if req.only.strip():
        try:
            _parse_only_check(req.only.strip())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid clip filter: {exc}")

    stop_after_find = bool(req.step == "all" and req.pause_for_review and not req.preview_split)
    want_publish = not stop_after_find and not req.preview_split and (
        req.step == "publish"
        or req.dry_run
        or (req.step in ("all", "render") and req.auto_post)
    )
    selected_platforms = [p for p in req.platforms if p in ("tiktok", "youtube", "instagram", "buffer")]
    use_multi_platforms = bool(
        want_publish
        and (
            any(p != "tiktok" for p in selected_platforms)
            or len(selected_platforms) > 1
        )
    )
    interval_raw = (req.publish_every or "").strip()
    if want_publish:
        if not selected_platforms:
            raise HTTPException(status_code=400, detail="Select at least one platform to publish.")
        try:
            tiktok.parse_interval_minutes(interval_raw or "180")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if not req.dry_run and "tiktok" in selected_platforms:
            try:
                tiktok.preflight_publish(ws, cfg, refresh=False)
            except RuntimeError as exc:
                raise HTTPException(status_code=400, detail=str(exc))

    urls = [] if req.omit_urls else [u.strip() for u in req.sources if u.strip() and not u.strip().startswith("#")]
    active_ws = _validate_workspace_subdir(req.workspace_override) if req.workspace_override else ws
    source_exists = (active_ws / "source.mp4").exists()
    needs_source = req.preview_split or req.step in ("all", "download")
    if needs_source and not urls and not source_exists:
        raise HTTPException(
            status_code=400,
            detail="Add at least one video URL or local file path first (workspace/source.mp4 does not exist yet).",
        )

    cmd = [sys.executable, "-u", str(MAIN_SCRIPT)]
    if len(urls) > 32:
        ws.mkdir(parents=True, exist_ok=True)
        urls_file = ws / ".gui_batch_urls.txt"
        urls_file.write_text("\n".join(urls) + "\n", encoding="utf-8")
        cmd.extend(["--urls-file", str(urls_file)])
    else:
        for u in urls:
            cmd.extend(["--url", u])

    if req.workspace_override:
        cmd.extend(["--workspace-dir", str(active_ws)])
    if req.stem_prefix_override:
        cmd.extend(["--stem-prefix", req.stem_prefix_override])
    if req.profile:
        cmd.extend(["--profile", req.profile])

    cmd.extend(["--lang", req.lang or "en"])
    cmd.extend(["--mode", req.mode or "auto"])
    cmd.extend(["--count-mode", req.count_mode if req.count_mode in ("auto", "fixed") else "auto"])
    cmd.extend(["--max-clips", str(req.max_clips)])
    if req.count_mode == "auto":
        min_q = round(min(9.5, max(1.0, float(req.min_score))) * 2.0) / 2.0
        cmd.extend(["--min-score", f"{min_q:.1f}"])
    ai_instructions = clip_constraints.clean_instructions(req.ai_instructions)
    if ai_instructions:
        cmd.extend(["--ai-instructions", ai_instructions])
    if req.min_face_seconds and float(req.min_face_seconds) > 0.0:
        face_s = round(max(0.0, float(req.min_face_seconds)), 2)
        cmd.extend(["--min-face-seconds", f"{face_s:.1f}"])
    face_refs = face_identity.parse_face_ref_tokens(req.face_refs)
    if face_refs:
        cmd.extend(["--face-ref", ",".join(face_refs)])
    cmd.extend(["--layout", req.layout or "smart_split"])
    cmd.extend(["--split-preset", req.split_preset or "cam_bottom_left"])

    if req.preview_split:
        cmd.append("--preview-split")
        if req.safe_zone:
            cmd.append("--safe-zone")
    else:
        cmd.extend(["--step", req.step or "all"])
        if stop_after_find:
            cmd.append("--stop-after-find")

    if want_publish:
        if use_multi_platforms:
            cmd.extend(["--platforms", ",".join(selected_platforms)])
            if req.dry_run:
                cmd.append("--dry-run-publish")
        else:
            if req.step in ("all", "render") and req.auto_post:
                cmd.append("--post-tiktok")
            if req.dry_run:
                cmd.append("--dry-run-tiktok")
        if interval_raw:
            cmd.extend(["--publish-every", interval_raw.split()[0]])

    if req.only.strip():
        cmd.extend(["--only", req.only.strip()])
    if req.time_range.strip():
        try:
            downloader.parse_time_range(req.time_range.strip())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        cmd.extend(["--time-range", req.time_range.strip()])
    if not req.normalize_audio:
        cmd.append("--no-loudnorm")
    cmd.append("--cut-silences" if req.cut_silences else "--no-cut-silences")
    if req.force:
        cmd.append("--force")
    cmd.extend(["--config", str(CONFIG_PATH)])
    return cmd, req.preview_split, stop_after_find


@app.post("/api/runner/start")
def api_runner_start(req: RunPipelineRequest) -> dict[str, Any]:
    cmd, is_preview, is_review_pause = _build_main_command(req)
    RUNNER.start(cmd, is_preview=is_preview, is_review_pause=is_review_pause)
    return {"ok": True, "runner": RUNNER.snapshot()}


@app.post("/api/runner/stop")
def api_runner_stop() -> dict[str, Any]:
    stopped = RUNNER.stop()
    return {"ok": True, "stopped": stopped}


@app.get("/api/runner/status")
def api_runner_status() -> dict[str, Any]:
    return RUNNER.snapshot()


@app.post("/api/runner/clear-log")
def api_runner_clear_log() -> dict[str, Any]:
    RUNNER.clear_log()
    return {"ok": True}


@app.get("/api/runner/stream")
async def api_runner_stream() -> StreamingResponse:
    loop = asyncio.get_running_loop()
    q = RUNNER.subscribe(loop)

    async def _gen():
        try:
            init_payload = json.dumps(RUNNER.snapshot(), ensure_ascii=False)
            yield f"event: init\ndata: {init_payload}\n\n"
            while True:
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=15.0)
                    yield f"event: {msg['event']}\ndata: {json.dumps(msg['data'], ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            RUNNER.unsubscribe(loop, q)

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------------------------------
# Split Preview & Media Streaming (Range-enabled for HTML5 <video>)
# ---------------------------------------------------------------------------
@app.get("/api/preview/split")
def api_preview_split_info() -> dict[str, Any]:
    ws = _workspace_dir()
    files = {
        "output": ws / "split_preview.png",
        "safezone": ws / "split_preview_safezone.png",
        "source": ws / "split_preview_source.png",
    }
    available = {}
    for key, p in files.items():
        if p.exists():
            st = p.stat()
            available[key] = {"exists": True, "mtime": st.st_mtime, "bytes": st.st_size}
        else:
            available[key] = {"exists": False}
    return {"available": available}


@app.get("/api/media/preview/{kind}")
def api_media_preview(kind: str, layout: str = "split") -> Response:
    ws = _workspace_dir()
    mapping = {
        "output": ws / "split_preview.png",
        "safezone": ws / "split_preview_safezone.png",
        "source": ws / "split_preview_source.png",
    }
    if kind not in mapping:
        raise HTTPException(status_code=404, detail="Unknown preview kind.")
    target = mapping[kind]
    if kind == "safezone" and not target.exists() and mapping["output"].exists():
        from PIL import Image

        cfg = _load_config()
        im = Image.open(mapping["output"]).convert("RGB")
        overlaid = profiles.draw_safe_zone_pil(im, cfg, layout=layout, show_guides=True)
        buf = io.BytesIO()
        overlaid.save(buf, format="PNG")
        return Response(content=buf.getvalue(), media_type="image/png", headers={"Cache-Control": "no-store"})
    if not target.exists():
        raise HTTPException(status_code=404, detail="Preview image has not been generated yet.")
    return FileResponse(target, media_type="image/png", headers={"Cache-Control": "no-store"})


@app.get("/api/media/source")
def api_media_source(workspace: str | None = Query(default=None)) -> Response:
    ws = _validate_workspace_subdir(workspace)
    src = ws / "source.mp4"
    if not src.exists():
        raise HTTPException(status_code=404, detail="source.mp4 not found in workspace.")
    return FileResponse(src, media_type="video/mp4")


@app.get("/api/media/output/{filename}")
def api_media_output(filename: str) -> Response:
    target = _validate_output_filename(filename)
    ext = target.suffix.lower()
    if ext == ".mp4":
        media_type = "video/mp4"
    elif ext in (".jpg", ".jpeg"):
        media_type = "image/jpeg"
    elif ext == ".png":
        media_type = "image/png"
    else:
        raise HTTPException(status_code=403, detail="Unsupported media type.")
    return FileResponse(target, media_type=media_type)


# ---------------------------------------------------------------------------
# Clips View: Review Studio (clips.json + words.json) & Rendered Output Clips
# ---------------------------------------------------------------------------
def _rendered_match_for_clip(out: Path, idx: int, title: str, stem_prefix: str = "") -> str | None:
    stem = f"{stem_prefix}{idx:02d}_{title}"
    candidate = out / f"{stem}.mp4"
    if candidate.exists():
        return candidate.name
    return None


@app.get("/api/review/frame")
def api_review_frame(
    workspace: str | None = Query(default=None),
    sec: float = Query(default=0.0),
) -> Response:
    ws = _validate_workspace_subdir(workspace)
    src = ws / "source.mp4"
    if not src.exists():
        raise HTTPException(status_code=404, detail="source.mp4 not found.")
    img = review_utils.grab_frame_at(src, max(0.0, float(sec)), size=(320, 180))
    if img is None:
        raise HTTPException(status_code=404, detail="Unable to extract frame.")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=86)
    return Response(content=buf.getvalue(), media_type="image/jpeg", headers={"Cache-Control": "private, max-age=60"})


@app.post("/api/review/preview-segment")
def api_review_preview_segment(req: PreviewSegmentRequest) -> dict[str, Any]:
    global _ACTIVE_PREVIEW_HANDLE
    ws = _validate_workspace_subdir(req.workspace)
    src = ws / "source.mp4"
    if not src.exists():
        raise HTTPException(status_code=404, detail="source.mp4 not found in workspace.")
    with _PREVIEW_LOCK:
        review_utils.stop_clip_preview(_ACTIVE_PREVIEW_HANDLE)
        _ACTIVE_PREVIEW_HANDLE = None
        try:
            _ACTIVE_PREVIEW_HANDLE = review_utils.launch_clip_preview(
                src,
                req.start_sec,
                req.end_sec,
                workspace=ws,
                title=req.title or "Segment Preview",
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc))
    return {"ok": True}


@app.get("/api/review/workspaces")
def api_review_workspaces() -> dict[str, Any]:
    ws = _workspace_dir()
    targets = review_utils.discover_review_workspaces(ws)
    return {
        "targets": [
            {
                "workspace": str(t.workspace),
                "label": t.label,
                "stem_prefix": t.stem_prefix,
                "source_entry": t.source_entry,
                "is_batch": t.is_batch,
                "batch_index": t.batch_index,
            }
            for t in targets
        ]
    }


@app.get("/api/review/bundle")
def api_review_bundle(workspace: str | None = Query(default=None), stem_prefix: str = Query(default="")) -> dict[str, Any]:
    cfg = _load_config()
    ws = _validate_workspace_subdir(workspace)
    out = _output_dir(cfg)
    clips_path = ws / "clips.json"
    if not clips_path.exists():
        return {
            "exists": False,
            "workspace": str(ws),
            "clips": [],
            "duration": None,
            "has_source": (ws / "source.mp4").exists(),
            "has_words_backup": False,
        }

    bundle = review_utils.load_review_bundle(ws, cfg)
    duration = review_utils.probe_video_duration(bundle.source_path) if bundle.source_path and bundle.source_path.exists() else None

    enriched_clips: list[dict[str, Any]] = []
    for i, clip in enumerate(bundle.clips, start=1):
        c = copy.deepcopy(clip)
        start_s, end_s = clip_finder.clip_bounds(c, cfg)
        transcript = review_utils.format_clip_transcript(bundle.words, start_s, end_s) if bundle.words else ""
        word_count = len(review_utils.tokenize_transcript_text(transcript)) if transcript else 0
        c["enabled"] = bool(c.get("enabled", True))
        c["_index"] = i
        c["_start_sec"] = round(start_s, 3)
        c["_end_sec"] = round(end_s, 3)
        c["_duration"] = round(max(0.0, end_s - start_s), 2)
        c["_transcript"] = transcript
        c["_word_count"] = word_count
        c["_rendered_mp4"] = _rendered_match_for_clip(out, i, str(c.get("title", "")), stem_prefix)
        enriched_clips.append(c)

    return {
        "exists": True,
        "workspace": str(ws),
        "has_source": bool(bundle.source_path and bundle.source_path.exists()),
        "duration": round(duration, 3) if duration is not None else None,
        "has_words_backup": bool(bundle.has_words_backup),
        "has_words": bool(bundle.words),
        "clips": enriched_clips,
    }


@app.post("/api/review/nudge")
def api_review_nudge(req: ReviewNudgeRequest) -> dict[str, Any]:
    cfg = _load_config()
    ws = _validate_workspace_subdir(req.workspace)
    src = ws / "source.mp4"
    max_dur = review_utils.probe_video_duration(src) if src.exists() else None
    clip = copy.deepcopy(req.clip)
    for k in list(clip.keys()):
        if k.startswith("_"):
            clip.pop(k, None)
    new_ts, start_s, end_s = review_utils.nudge_timestamp(clip, req.field, req.delta, cfg, max_duration=max_dur)
    clip[req.field] = new_ts

    words_path = ws / "words.json"
    transcript = ""
    if words_path.exists():
        try:
            words = json.loads(words_path.read_text(encoding="utf-8"))
            transcript = review_utils.format_clip_transcript(words, start_s, end_s)
        except Exception:
            transcript = ""
    return {
        "field": req.field,
        "timestamp": new_ts,
        "start_sec": round(start_s, 3),
        "end_sec": round(end_s, 3),
        "duration": round(max(0.0, end_s - start_s), 2),
        "transcript": transcript,
        "word_count": len(review_utils.tokenize_transcript_text(transcript)) if transcript else 0,
    }


@app.post("/api/review/save")
def api_review_save(req: ReviewSaveRequest) -> dict[str, Any]:
    cfg = _load_config()
    ws = _validate_workspace_subdir(req.workspace)
    out = _output_dir(cfg)
    words_path = ws / "words.json"

    cleaned_clips: list[dict[str, Any]] = []
    for raw_c in req.clips:
        c = {k: v for k, v in raw_c.items() if not k.startswith("_")}
        cleaned_clips.append(c)

    if req.word_edits and words_path.exists():
        for idx_str, edited_text in req.word_edits.items():
            try:
                idx = int(idx_str) - 1
            except ValueError:
                continue
            if 0 <= idx < len(cleaned_clips):
                start_s, end_s = clip_finder.clip_bounds(cleaned_clips[idx], cfg)
                review_utils.apply_word_edits(words_path, start_s, end_s, edited_text, sync_transcript=True)

    saved = review_utils.save_review_state(
        ws,
        cleaned_clips,
        cfg,
        output_dir=out,
        stem_prefix=req.stem_prefix,
    )
    return {"ok": True, "count": len(saved), "enabled_count": sum(1 for c in saved if c.get("enabled", True))}


@app.post("/api/review/global-replace")
def api_review_global_replace(req: GlobalReplaceRequest) -> dict[str, Any]:
    ws = _validate_workspace_subdir(req.workspace)
    if not req.find_text:
        raise HTTPException(status_code=400, detail="Enter text to find.")
    summary, _, _ = review_utils.global_find_replace(
        ws,
        req.find_text,
        req.replace_text,
        match_case=req.match_case,
        whole_word=req.whole_word,
        persist=True,
    )
    return {
        "ok": True,
        "words_replaced": summary.words_replaced,
        "transcript_lines_updated": summary.transcript_lines_updated,
        "clips_fields_updated": summary.clips_fields_updated,
        "total": summary.total,
    }


@app.post("/api/review/revert-words")
def api_review_revert_words(workspace: str | None = Query(default=None)) -> dict[str, Any]:
    ws = _validate_workspace_subdir(workspace)
    reverted = review_utils.revert_words_backup(ws)
    if not reverted:
        raise HTTPException(status_code=404, detail="No words.json backup available to restore.")
    return {"ok": True}


@app.post("/api/review/regenerate-social")
def api_review_regenerate_social(req: RegenerateSocialRequest) -> dict[str, Any]:
    cfg = _load_config()
    ws = _validate_workspace_subdir(req.workspace)
    clean_clip = {k: v for k, v in req.clip.items() if not k.startswith("_")}
    clean_siblings = [{k: v for k, v in s.items() if not k.startswith("_")} for s in req.sibling_clips]
    updated = review_utils.regenerate_clip_social(
        clean_clip,
        req.transcript_text,
        ws,
        cfg,
        sibling_clips=clean_siblings,
        lang=req.lang or cfg.get("whisper", {}).get("language", "en"),
        variant_seed=req.variant_seed,
        use_ollama=True,
    )
    return {"ok": True, "clip": updated}


@app.get("/api/clips/rendered")
def api_clips_rendered() -> dict[str, Any]:
    cfg = _load_config()
    ws = _workspace_dir(cfg)
    out = _output_dir(cfg)
    if not out.exists() or not any(out.glob("*.mp4")):
        return {"clips": []}

    try:
        items = tiktok.collect_post_items(ws, out, cfg, require_mp4=True)
    except RuntimeError:
        return {"clips": []}
    result: list[dict[str, Any]] = []
    for item in items:
        cover_jpg = out / f"{item.stem}.jpg"
        post_json = out / f"{item.stem}.post.json"
        hook = ""
        title_slug = item.stem
        if post_json.exists():
            try:
                pj = json.loads(post_json.read_text(encoding="utf-8"))
                hook = str(pj.get("hook", ""))
                title_slug = str(pj.get("title", item.stem))
            except Exception:
                pass
        stat = item.mp4_path.stat()
        dur = review_utils.probe_video_duration(item.mp4_path)
        previews = {
            plat: publisher.format_platform_preview(plat, item, cfg)
            for plat in publisher.PLATFORMS
        }
        result.append(
            {
                "index": item.index,
                "stem": item.stem,
                "title": title_slug,
                "filename": item.mp4_path.name,
                "cover_filename": cover_jpg.name if cover_jpg.exists() else None,
                "bytes": stat.st_size,
                "mtime": stat.st_mtime,
                "duration": round(dur, 2) if dur is not None else None,
                "hook": hook,
                "post_title": item.post_title,
                "description": item.description,
                "hashtags": list(item.hashtags),
                "caption": item.caption,
                "previews": previews,
            }
        )
    return {"clips": result}


@app.post("/api/clips/rendered/{stem}/metadata")
def api_save_rendered_metadata(stem: str, req: ClipMetadataRequest) -> dict[str, Any]:
    if "/" in stem or "\\" in stem or ".." in stem:
        raise HTTPException(status_code=400, detail="Invalid clip stem.")
    cfg = _load_config()
    ws = _workspace_dir(cfg)
    out = _output_dir(cfg)
    mp4_path = out / f"{stem}.mp4"
    if not mp4_path.exists():
        raise HTTPException(status_code=404, detail="Clip MP4 not found.")

    post_json_path = out / f"{stem}.post.json"
    existing: dict[str, Any] = {}
    if post_json_path.exists():
        try:
            existing = json.loads(post_json_path.read_text(encoding="utf-8"))
        except Exception:
            existing = {}

    if isinstance(req.hashtags, list):
        tags = clip_finder.normalize_hashtags(req.hashtags)
    else:
        raw_tags = [t.strip() for t in re.split(r"[\s,;]+", req.hashtags) if t.strip()]
        tags = clip_finder.normalize_hashtags(raw_tags)

    clip_dict = {
        "title": existing.get("title") or stem,
        "hook": req.hook.strip() or existing.get("hook", ""),
        "post_title": req.post_title.strip(),
        "description": req.description.strip(),
        "hashtags": tags,
    }
    renderer.write_post_files(out, stem, clip_dict, cfg)

    items = tiktok.collect_post_items(ws, out, cfg, mp4_paths=[mp4_path], require_mp4=True)
    previews = {}
    caption = clip_finder.compose_tiktok_caption(clip_dict)
    if items:
        caption = items[0].caption
        previews = {plat: publisher.format_platform_preview(plat, items[0], cfg) for plat in publisher.PLATFORMS}
    return {
        "ok": True,
        "stem": stem,
        "post_title": clip_dict["post_title"],
        "description": clip_dict["description"],
        "hashtags": tags,
        "hook": clip_dict["hook"],
        "caption": caption,
        "previews": previews,
    }


@app.post("/api/clips/rendered/{stem}/regenerate-copy")
def api_regenerate_rendered_copy(stem: str) -> dict[str, Any]:
    if "/" in stem or "\\" in stem or ".." in stem:
        raise HTTPException(status_code=400, detail="Invalid clip stem.")
    cfg = _load_config()
    ws = _workspace_dir(cfg)
    out = _output_dir(cfg)
    mp4_path = out / f"{stem}.mp4"
    if not mp4_path.exists():
        raise HTTPException(status_code=404, detail="Clip MP4 not found.")

    post_json_path = out / f"{stem}.post.json"
    existing: dict[str, Any] = {}
    if post_json_path.exists():
        try:
            existing = json.loads(post_json_path.read_text(encoding="utf-8"))
        except Exception:
            existing = {}

    clip_dict = {
        "title": existing.get("title") or stem,
        "hook": existing.get("hook", ""),
        "post_title": "",
        "description": "",
        "hashtags": [],
    }
    lang = cfg.get("whisper", {}).get("language", "en")
    enriched = review_utils.regenerate_clip_social(
        clip_dict,
        existing.get("description", "") or existing.get("hook", ""),
        ws,
        cfg,
        lang=lang,
        variant_seed=int(time.time()) % 97 + 1,
        use_ollama=True,
    )
    renderer.write_post_files(out, stem, enriched, cfg)
    items = tiktok.collect_post_items(ws, out, cfg, mp4_paths=[mp4_path], require_mp4=True)
    previews = (
        {plat: publisher.format_platform_preview(plat, items[0], cfg) for plat in publisher.PLATFORMS}
        if items
        else {}
    )
    return {
        "ok": True,
        "post_title": enriched.get("post_title", ""),
        "description": enriched.get("description", ""),
        "hashtags": enriched.get("hashtags", []),
        "caption": items[0].caption if items else clip_finder.compose_tiktok_caption(enriched),
        "previews": previews,
    }


# ---------------------------------------------------------------------------
# Publish View: Multi-platform Status, Queue, Accounts & Scheduler
# ---------------------------------------------------------------------------
@app.get("/api/publish/status")
def api_publish_status() -> dict[str, Any]:
    cfg = _load_config()
    ws = _workspace_dir(cfg)
    out = _output_dir(cfg)

    statuses = publisher.get_all_platform_statuses(ws, cfg, verify_remote=False)
    tt_snap = scheduler.get_queue_snapshot(ws, cfg, out)
    multi_snap = publisher.get_multi_queue_snapshot(ws)
    systemd_status = scheduler.get_systemd_scheduler_status()
    batch_count, batch_bytes = scheduler.scan_batch_media_caches(ws)

    # Read tail of scheduler.log if present
    log_tail = ""
    slog = scheduler.scheduler_log_path(ws)
    if slog.exists():
        try:
            lines = slog.read_text(encoding="utf-8", errors="replace").splitlines()
            log_tail = "\n".join(lines[-80:])
        except OSError:
            pass

    unified_queue: list[dict[str, Any]] = []
    for entry in tt_snap.get("schedule", []):
        row = dict(entry)
        row["_source"] = "tiktok"
        row["platform"] = "tiktok"
        unified_queue.append(row)
    for entry in multi_snap.get("schedule", []):
        row = dict(entry)
        row["_source"] = "multi"
        unified_queue.append(row)
    unified_queue.sort(key=lambda r: float(r.get("scheduled_epoch") or r.get("scheduled_at_epoch") or 0.0))

    unified_history: list[dict[str, Any]] = []
    for key, h in (tt_snap.get("history") or {}).items():
        if isinstance(h, dict):
            row = dict(h)
            row.setdefault("key", key)
            row.setdefault("platform", "tiktok")
            unified_history.append(row)
    for key, h in (multi_snap.get("history") or {}).items():
        if not isinstance(h, dict):
            continue
        if key in publisher.NON_TIKTOK_PLATFORMS:
            for sig, entry in h.items():
                if isinstance(entry, dict):
                    row = dict(entry)
                    row.setdefault("key", sig)
                    row.setdefault("platform", key)
                    unified_history.append(row)
        else:
            row = dict(h)
            row.setdefault("key", key)
            unified_history.append(row)
    unified_history.sort(
        key=lambda r: str(r.get("published_at") or r.get("uploaded_at") or ""),
        reverse=True,
    )

    safe_cfg = _safe_config_snapshot(cfg, ws)
    rendered_count = len(list(out.glob("*.mp4"))) if out.exists() else 0
    return {
        "platforms": statuses,
        "buffer": safe_cfg["buffer"],
        "config": safe_cfg,
        "queue": unified_queue,
        "history": unified_history[:120],
        "systemd": systemd_status,
        "batch_cache": {"count": batch_count, "bytes": batch_bytes},
        "rendered_count": rendered_count,
        "scheduler_log": log_tail,
    }


@app.post("/api/publish/config/tiktok")
def api_save_tiktok_config(req: TikTokConfigRequest) -> dict[str, Any]:
    """Save non-secret TikTok overrides to workspace/config.local.json and secrets to workspace/oauth_secrets.json (0600)."""
    prior_cfg = _load_config()
    ws = _workspace_dir(prior_cfg)
    stored_tt = oauth_secrets.load_oauth_secrets(ws).get("tiktok", {})
    legacy_tt = prior_cfg.get("tiktok", {}) if isinstance(prior_cfg.get("tiktok"), dict) else {}

    tt_key_update: str | None = None
    if req.client_key is not None and req.client_key.strip() and not req.client_key.strip().startswith("••••"):
        tt_key_update = req.client_key.strip()
    elif not stored_tt.get("client_key") and str(legacy_tt.get("client_key") or "").strip():
        tt_key_update = str(legacy_tt["client_key"]).strip()

    tt_secret_update: str | None = None
    if req.client_secret is not None and req.client_secret.strip() and not req.client_secret.strip().startswith("••••"):
        tt_secret_update = req.client_secret.strip()
    elif not stored_tt.get("client_secret") and str(legacy_tt.get("client_secret") or "").strip():
        tt_secret_update = str(legacy_tt["client_secret"]).strip()

    if tt_key_update is not None or tt_secret_update is not None:
        oauth_secrets.save_oauth_secrets(
            ws,
            tiktok_client_key=tt_key_update,
            tiktok_client_secret=tt_secret_update,
        )

    tpatch: dict[str, Any] = {
        "redirect_uri": req.redirect_uri.strip() or "http://127.0.0.1:8765/callback/",
        "post_mode": req.post_mode if req.post_mode in tiktok.POST_MODES else "direct",
        "privacy_level": req.privacy_level if req.privacy_level in tiktok.PRIVACY_LEVELS else "PUBLIC_TO_EVERYONE",
        "auto_fallback_self_only": bool(req.auto_fallback_self_only),
        "censor_profanity_in_caption": bool(req.censor_profanity_in_caption),
        "auto_post_after_render": bool(req.auto_post_after_render),
    }
    if req.publish_interval_minutes is not None:
        tpatch["publish_interval_minutes"] = max(0, int(req.publish_interval_minutes))
    if isinstance(req.default_hashtags, list):
        tags = [t.strip().lstrip("#") for t in req.default_hashtags if t.strip().lstrip("#")]
    else:
        tags = [t.strip().lstrip("#") for t in re.split(r"[\s,;]+", req.default_hashtags) if t.strip().lstrip("#")]
    if tags:
        tpatch["default_hashtags"] = tags

    cfg = _save_config_patch({"tiktok": tpatch})
    return {"ok": True, "config": _safe_config_snapshot(cfg, ws)["tiktok"]}


@app.post("/api/publish/config/youtube")
def api_save_youtube_config(req: YouTubeConfigRequest) -> dict[str, Any]:
    """Save non-secret YouTube overrides to workspace/config.local.json and secrets to workspace/oauth_secrets.json (0600)."""
    prior_cfg = _load_config()
    ws = _workspace_dir(prior_cfg)
    stored_yt = oauth_secrets.load_oauth_secrets(ws).get("youtube", {})
    legacy_yt = prior_cfg.get("youtube", {}) if isinstance(prior_cfg.get("youtube"), dict) else {}

    yt_id_update: str | None = None
    if req.client_id is not None:
        cleaned_id = req.client_id.strip()
        if not cleaned_id.startswith("••••"):
            yt_id_update = cleaned_id
    elif not stored_yt.get("client_id") and str(legacy_yt.get("client_id") or "").strip():
        yt_id_update = str(legacy_yt["client_id"]).strip()

    yt_secret_update: str | None = None
    if req.client_secret is not None and req.client_secret.strip() and not req.client_secret.strip().startswith("••••"):
        yt_secret_update = req.client_secret.strip()
    elif not stored_yt.get("client_secret") and str(legacy_yt.get("client_secret") or "").strip():
        yt_secret_update = str(legacy_yt["client_secret"]).strip()

    if yt_id_update is not None or yt_secret_update is not None:
        if not (yt_id_update == "" and yt_secret_update is None and not oauth_secrets.secrets_path(ws).exists()):
            oauth_secrets.save_oauth_secrets(
                ws,
                youtube_client_id=yt_id_update,
                youtube_client_secret=yt_secret_update,
            )

    ypatch: dict[str, Any] = {
        "redirect_uri": req.redirect_uri.strip() or youtube_pub.DEFAULT_REDIRECT_URI,
        "privacy_status": req.privacy_status if req.privacy_status in youtube_pub.PRIVACY_STATUSES else "public",
        "category_id": req.category_id.strip() or "24",
        "made_for_kids": bool(req.made_for_kids),
        "append_shorts_tag": bool(req.append_shorts_tag),
        "use_native_schedule": bool(req.use_native_schedule),
        "publish_interval_minutes": max(0, int(req.publish_interval_minutes)),
    }

    cfg = _save_config_patch({"youtube": ypatch})
    return {"ok": True, "config": _safe_config_snapshot(cfg, ws)["youtube"]}


@app.post("/api/publish/config/instagram")
def api_save_instagram_config(req: InstagramConfigRequest) -> dict[str, Any]:
    canon_mode = instagram_pub.normalize_hosting_mode(req.hosting_mode)
    ipatch: dict[str, Any] = {
        "api_version": req.api_version.strip() or instagram_pub.DEFAULT_API_VERSION,
        "share_to_feed": bool(req.share_to_feed),
        "hosting_mode": canon_mode,
        "s3_endpoint": req.s3_endpoint.strip(),
        "s3_region": req.s3_region.strip() or "auto",
        "s3_bucket": req.s3_bucket.strip(),
        "public_base_url": req.public_base_url.strip(),
        "cleanup_after_publish": bool(req.cleanup_after_publish),
        "publish_interval_minutes": max(0, int(req.publish_interval_minutes)),
    }

    cfg = _save_config_patch({"instagram": ipatch})
    ws = _workspace_dir(cfg)
    kwargs: dict[str, Any] = {
        "ig_user_id": req.ig_user_id.strip(),
        "app_id": req.app_id.strip(),
    }
    if req.access_token and req.access_token.strip():
        kwargs["access_token"] = req.access_token.strip()
    if req.app_secret and req.app_secret.strip():
        kwargs["app_secret"] = req.app_secret.strip()
    if req.s3_access_key_id and req.s3_access_key_id.strip():
        kwargs["s3_access_key_id"] = req.s3_access_key_id.strip()
    if req.s3_secret_access_key and req.s3_secret_access_key.strip():
        kwargs["s3_secret_access_key"] = req.s3_secret_access_key.strip()
    instagram_pub.save_credentials(ws, **kwargs)
    return {"ok": True, "config": _safe_config_snapshot(cfg, ws)["instagram"]}


@app.post("/api/publish/config/buffer")
def api_save_buffer_config(req: BufferConfigRequest) -> dict[str, Any]:
    """Save Buffer API key strictly to workspace/buffer_auth.json (0600) and non-secret settings to workspace/config.local.json."""
    prior_cfg = _load_config()
    ws = _workspace_dir(prior_cfg)

    if req.clear_api_key:
        buffer_pub.clear_api_key(ws)
    elif req.api_key is not None:
        cleaned_key = req.api_key.strip()
        if cleaned_key and not cleaned_key.startswith("••••"):
            buffer_pub.save_api_key(ws, cleaned_key)

    bpatch: dict[str, Any] = {}
    if req.enabled is not None:
        bpatch["enabled"] = bool(req.enabled)
    if req.organization_id is not None:
        bpatch["organization_id"] = req.organization_id.strip()
    if req.channel_id is not None:
        bpatch["channel_id"] = req.channel_id.strip()
    if req.post_mode is not None:
        mode = req.post_mode.strip()
        bpatch["post_mode"] = mode if mode in buffer_pub.POST_MODES else "shareNow"
    if req.include_hashtags is not None:
        bpatch["include_hashtags"] = bool(req.include_hashtags)
    if req.thumbnail_offset_ms is not None:
        bpatch["thumbnail_offset_ms"] = max(0, int(req.thumbnail_offset_ms))

    cfg = _save_config_patch({"buffer": bpatch} if bpatch else {})
    return {"ok": True, "config": _safe_config_snapshot(cfg, ws)["buffer"]}


@app.post("/api/publish/buffer/test")
def api_publish_buffer_test(req: BufferTestRequest | None = Body(default=None)) -> dict[str, Any]:
    """Verify Buffer API key and list connected Buffer organizations & channels."""
    cfg = _load_config()
    ws = _workspace_dir(cfg)
    key_override: str | None = None
    if req is not None and req.api_key:
        cleaned = req.api_key.strip()
        if cleaned and not cleaned.startswith("••••"):
            key_override = cleaned
    return buffer_pub.test_connection(cfg, ws, api_key_override=key_override)


@app.post("/api/publish/connect/{platform}")
def api_publish_connect(platform: str) -> dict[str, Any]:
    if platform == "tiktok":
        flag = "--tiktok-connect"
    elif platform == "youtube":
        flag = "--youtube-connect"
    else:
        raise HTTPException(status_code=400, detail="Browser OAuth is supported for TikTok and YouTube.")
    cmd = [sys.executable, "-u", str(MAIN_SCRIPT), flag, "--config", str(CONFIG_PATH)]
    RUNNER.start(cmd, label=f"{platform} connect")
    return {"ok": True}


@app.post("/api/publish/verify/{platform}")
def api_publish_verify(platform: str) -> dict[str, Any]:
    cfg = _load_config()
    ws = _workspace_dir(cfg)
    try:
        if platform == "tiktok":
            acc = tiktok.get_account_status(ws, cfg, verify_remote=True)
            if acc is None:
                return {"ok": False, "message": "TikTok is not connected yet."}
            return {"ok": True, "message": f"Verified TikTok account: {acc.display_name or acc.username or acc.open_id}"}
        if platform == "youtube":
            acc = youtube_pub.get_account_status(ws, cfg, verify_remote=True)
            if acc is None:
                return {"ok": False, "message": "YouTube is not connected yet."}
            return {"ok": True, "message": f"Verified YouTube channel: {acc.label}"}
        if platform == "instagram":
            acc = instagram_pub.get_account_status(ws, cfg, verify_remote=True)
            if acc is None:
                return {"ok": False, "message": "Missing Instagram User ID or Access Token."}
            return {"ok": True, "message": f"Verified Instagram account: {acc.label} (hosting: {acc.hosting_mode})"}
        if platform == "buffer":
            res = buffer_pub.test_connection(cfg, ws)
            if not res.get("ok"):
                return {"ok": False, "message": res.get("error") or "Buffer connection failed."}
            return {
                "ok": True,
                "message": f"Verified Buffer API ({len(res.get('organizations', []))} org(s), {len(res.get('channels', []))} channel(s))",
            }
    except Exception as exc:
        return {"ok": False, "message": tiktok._sanitize_error(str(exc))}
    raise HTTPException(status_code=400, detail="Unknown platform.")


@app.post("/api/publish/instagram/exchange-token")
def api_instagram_exchange() -> dict[str, Any]:
    cfg = _load_config()
    ws = _workspace_dir(cfg)
    try:
        res = instagram_pub.exchange_long_lived_token(ws, cfg)
        days = int(round(res.get("expires_in", 0) / 86400.0))
        return {"ok": True, "message": f"Exchanged for long-lived token (~{days} days)."}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/publish/disconnect/{platform}")
def api_publish_disconnect(platform: str) -> dict[str, Any]:
    cfg = _load_config()
    ws = _workspace_dir(cfg)
    if platform == "tiktok":
        tiktok.disconnect_account(ws, cfg)
    elif platform == "youtube":
        youtube_pub.disconnect_account(ws, cfg)
    elif platform == "instagram":
        instagram_pub.disconnect_account(ws)
    elif platform == "buffer":
        buffer_pub.clear_api_key(ws)
    else:
        raise HTTPException(status_code=400, detail="Unknown platform.")
    return {"ok": True}


@app.post("/api/publish/queue/action")
def api_publish_queue_action(req: QueueActionRequest) -> dict[str, Any]:
    cfg = _load_config()
    ws = _workspace_dir(cfg)
    out = _output_dir(cfg)

    if req.action == "run_tick":
        cmd = [sys.executable, "-u", str(MAIN_SCRIPT), "--queue-tick", "--config", str(CONFIG_PATH)]
        RUNNER.start(cmd, label="queue tick")
        return {"ok": True, "message": "Started due queue check."}

    if req.action == "publish_now":
        if not req.item_id:
            raise HTTPException(status_code=400, detail="Missing item_id.")
        cmd = [
            sys.executable,
            "-u",
            str(MAIN_SCRIPT),
            "--queue-publish-now",
            req.item_id,
            "--config",
            str(CONFIG_PATH),
        ]
        RUNNER.start(cmd, label=f"publish {req.item_id}")
        return {"ok": True, "message": f"Started immediate upload for {req.item_id}."}

    if req.action == "clear_failed":
        n1 = scheduler.clear_failed_entries(ws, cfg, out)
        n2 = publisher.clear_failed_entries(ws)
        return {"ok": True, "removed": n1 + n2, "message": f"Cleared {n1 + n2} failed queue entries."}

    if req.action == "remove":
        ok = (
            publisher.remove_queue_entry(ws, req.item_id)
            if req.source == "multi"
            else scheduler.remove_queue_entry(ws, req.item_id, cfg, out)
        )
        return {"ok": ok, "message": "Removed queue item." if ok else "Queue item not found."}

    if req.action == "retry":
        ok = (
            publisher.retry_queue_entry(ws, req.item_id)
            if req.source == "multi"
            else scheduler.retry_queue_entry(ws, req.item_id, schedule_now=True, cfg=cfg, output=out)
        )
        return {"ok": ok, "message": "Queued item for retry." if ok else "Queue item not found."}

    if req.action == "reschedule":
        if not req.when_spec.strip():
            raise HTTPException(status_code=400, detail="Enter a reschedule time (e.g. +1h, +30m, 18:30, now).")
        try:
            new_at = scheduler.reschedule_queue_entry(ws, req.item_id, req.when_spec.strip(), cfg=cfg, output=out)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"ok": True, "scheduled_at": new_at, "message": f"Rescheduled to {new_at}."}

    raise HTTPException(status_code=400, detail=f"Unknown queue action: {req.action}")


@app.post("/api/publish/systemd")
def api_publish_systemd(enable: bool = Query(...)) -> dict[str, Any]:
    if enable:
        ok, msg = scheduler.install_systemd_scheduler(ROOT, CONFIG_PATH)
    else:
        ok, msg = scheduler.uninstall_systemd_scheduler()
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"ok": True, "message": msg, "systemd": scheduler.get_systemd_scheduler_status()}


@app.post("/api/publish/maintenance")
def api_publish_maintenance(req: MaintenanceRequest) -> dict[str, Any]:
    _save_config_patch({"maintenance": {"auto_clean_batch_cache": bool(req.auto_clean_batch_cache)}})
    return {"ok": True, "auto_clean_batch_cache": bool(req.auto_clean_batch_cache)}


# ---------------------------------------------------------------------------
# Settings View: Creator Profiles, AI/LLM, Pipeline Config, UI State, Cache
# ---------------------------------------------------------------------------
@app.post("/api/config/whisper")
def api_config_whisper(req: WhisperConfigRequest) -> dict[str, Any]:
    model = req.model.strip()
    if not model:
        raise HTTPException(status_code=400, detail="Whisper model cannot be empty.")

    _save_config_patch({"whisper": {"model": model}})
    return {"ok": True, "model": model}


@app.get("/api/config")
def api_get_config() -> dict[str, Any]:
    """Return UI-safe configuration snapshot (zero raw secrets)."""
    cfg = _load_config()
    ws = _workspace_dir(cfg)
    return {"config": _safe_config_snapshot(cfg, ws)}


@app.delete("/api/config/local")
def api_reset_local_config() -> dict[str, Any]:
    """Reset workspace/config.local.json overrides back to factory config.json defaults."""
    with _CONFIG_LOCK:
        cfg = config_store.reset_local_config(CONFIG_PATH)
    ws = _workspace_dir(cfg)
    llm_label, llm_ok = llm_client.summarize_provider_status(cfg, ws, check_ollama=False)
    return {
        "ok": True,
        "config": _safe_config_snapshot(cfg, ws),
        "llm_status": {"label": llm_label, "ready": llm_ok},
    }


@app.get("/api/ui-state")
def api_get_ui_state() -> dict[str, Any]:
    """Return persisted UI preferences from workspace/ui_state.json (or {} if missing/malformed)."""
    return _read_ui_state()


@app.put("/api/ui-state")
def api_put_ui_state(payload: Any = Body(...)) -> dict[str, Any]:
    """Atomically save whitelisted recurring UI preferences to workspace/ui_state.json."""
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="UI state payload must be a JSON object.")
    raw_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if len(raw_bytes) > _UI_STATE_MAX_BYTES:
        raise HTTPException(status_code=413, detail="UI state payload exceeds size limit.")
    saved = _write_ui_state(payload)
    return {"ok": True, "state": saved}


@app.delete("/api/ui-state")
def api_delete_ui_state() -> dict[str, Any]:
    """Remove workspace/ui_state.json if present."""
    _delete_ui_state()
    return {"ok": True}


@app.post("/api/config")
@app.post("/api/config/pipeline")
def api_config_pipeline(req: PipelineConfigRequest) -> dict[str, Any]:
    """Save non-secret pipeline overrides to workspace/config.local.json (never touches config.json)."""
    allowed_sections = {
        "download": ("cookies_from_browser", "cookies_file", "force_keyframes_at_cuts"),
        "whisper": ("model", "language", "beam_size", "vad_min_silence_ms"),
        "clips": (
            "count_mode",
            "auto_min_score",
            "auto_allow_zero",
            "min_seconds",
            "max_seconds",
            "max_clips",
            "end_pad_seconds",
            "ai_instructions",
            "min_face_seconds",
            "face_match_threshold",
        ),
        "audio": ("normalize", "target_lufs", "true_peak_db", "lra", "two_pass_loudnorm", "highpass_hz", "cut_silences", "silence_threshold_db", "min_silence_seconds"),
        "cover": ("enabled", "attach_to_mp4", "jpeg_quality", "font", "max_words", "max_lines", "uppercase", "censor_profanity", "show_mood_badge"),
        "encode": ("prefer_nvenc", "nvenc_preset", "nvenc_cq", "x264_preset", "x264_crf", "audio_bitrate"),
    }

    patch: dict[str, Any] = {}
    for sec, keys in allowed_sections.items():
        incoming = getattr(req, sec, None)
        if isinstance(incoming, dict):
            sec_patch: dict[str, Any] = {}
            for k in keys:
                if k in incoming:
                    val = incoming[k]
                    if sec == "download" and k == "cookies_from_browser":
                        val = str(val or "").strip().lower()
                        if val not in downloader.BROWSER_COOKIE_OPTIONS:
                            val = ""
                    elif sec == "download" and k == "cookies_file":
                        val = str(val or "").strip()
                    elif sec == "download" and k == "force_keyframes_at_cuts":
                        val = bool(val)
                    elif sec == "clips" and k == "ai_instructions":
                        val = clip_constraints.clean_instructions(val)
                    elif sec == "clips" and k == "min_face_seconds":
                        val = round(max(0.0, float(val or 0.0)), 2)
                    elif sec == "clips" and k == "face_match_threshold":
                        val = round(min(0.95, max(0.1, float(val or face_identity.DEFAULT_MATCH_THRESHOLD))), 3)
                    sec_patch[k] = val
            if sec_patch:
                patch[sec] = sec_patch

    cfg = _save_config_patch(patch)
    ws = _workspace_dir(cfg)
    return {"ok": True, "config": _safe_config_snapshot(cfg, ws)}


@app.post("/api/config/llm")
def api_config_llm(req: LLMConfigRequest) -> dict[str, Any]:
    patch: dict[str, Any] = {
        "llm": {
            "provider": req.provider if req.provider in llm_client.PROVIDER_CHOICES else "auto",
            "gemini_model": req.gemini_model.strip() or "gemini-2.5-flash",
            "groq_model": req.groq_model.strip() or "llama-3.3-70b-versatile",
            "openai_base_url": req.openai_base_url.strip() or llm_client.DEFAULT_OPENAI_BASE,
            "openai_model": req.openai_model.strip() or "gpt-4o-mini",
            "temperature": min(1.5, max(0.0, float(req.temperature))),
            "timeout_seconds": max(10, int(req.timeout_seconds)),
            "chunk_minutes": max(3, int(req.chunk_minutes)),
            "use_for_social_copy": bool(req.use_for_social_copy),
        },
        "ollama": {
            "url": req.ollama_url.strip() or llm_client.DEFAULT_OLLAMA_URL,
            "model": req.ollama_model.strip() or "qwen2.5:7b",
        },
    }

    cfg = _save_config_patch(patch)
    ws = _workspace_dir(cfg)
    for prov in llm_client.CLOUD_PROVIDERS:
        typed = (req.keys.get(prov) or "").strip()
        if typed:
            llm_client.save_api_key(ws, prov, typed)
        elif prov in req.clear_keys:
            llm_client.save_api_key(ws, prov, "")

    llm_label, llm_ok = llm_client.summarize_provider_status(cfg, ws, check_ollama=False)
    return {
        "ok": True,
        "llm_status": {"label": llm_label, "ready": llm_ok},
        "config": _safe_config_snapshot(cfg, ws)["llm"],
    }


@app.post("/api/llm/test")
def api_llm_test(req: LLMTestRequest) -> dict[str, Any]:
    cfg = copy.deepcopy(_load_config())
    ws = _workspace_dir(cfg)
    lcfg = cfg.setdefault("llm", {})
    lcfg["provider"] = req.provider or "auto"
    lcfg["gemini_model"] = req.gemini_model.strip() or "gemini-2.5-flash"
    lcfg["groq_model"] = req.groq_model.strip() or "llama-3.3-70b-versatile"
    lcfg["openai_base_url"] = req.openai_base_url.strip() or llm_client.DEFAULT_OPENAI_BASE
    lcfg["openai_model"] = req.openai_model.strip() or "gpt-4o-mini"
    ocfg = cfg.setdefault("ollama", {})
    ocfg["url"] = req.ollama_url.strip() or llm_client.DEFAULT_OLLAMA_URL
    ocfg["model"] = req.ollama_model.strip() or "qwen2.5:7b"

    want = lcfg["provider"]
    key_override: str | None = None
    if want in llm_client.CLOUD_PROVIDERS and (req.keys.get(want) or "").strip():
        key_override = req.keys[want].strip()
    elif want == "auto":
        for p in llm_client.CLOUD_PROVIDERS:
            if (req.keys.get(p) or "").strip():
                want = p
                key_override = req.keys[p].strip()
                break

    ok, msg = llm_client.test_connection(cfg, ws, provider=want, api_key=key_override)
    return {"ok": ok, "message": msg}


@app.get("/api/profiles")
def api_profiles_list() -> dict[str, Any]:
    cfg = _load_config()
    ws = _workspace_dir(cfg)
    return {
        "active_slug": profiles.get_active_profile_slug(ws),
        "items": profiles.list_profiles(ws),
        "default_template": profiles.profile_from_config(cfg),
    }


@app.post("/api/profiles")
def api_profiles_save(req: SaveProfileRequest) -> dict[str, Any]:
    ws = _workspace_dir()
    saved = profiles.save_profile(ws, req.profile, set_active=req.set_active)
    return {
        "ok": True,
        "profile": saved,
        "active_slug": profiles.get_active_profile_slug(ws),
        "items": profiles.list_profiles(ws),
    }


@app.post("/api/profiles/active")
def api_profiles_set_active(req: ActiveProfileRequest) -> dict[str, Any]:
    ws = _workspace_dir()
    profiles.set_active_profile_slug(ws, req.slug)
    return {"ok": True, "active_slug": profiles.get_active_profile_slug(ws)}


@app.delete("/api/profiles/{slug}")
def api_profiles_delete(slug: str) -> dict[str, Any]:
    ws = _workspace_dir()
    deleted = profiles.delete_profile(ws, slug)
    if not deleted:
        raise HTTPException(status_code=404, detail="Profile not found.")
    return {
        "ok": True,
        "active_slug": profiles.get_active_profile_slug(ws),
        "items": profiles.list_profiles(ws),
    }


@app.post("/api/profiles/preview")
def api_profiles_preview(profile: dict[str, Any]) -> Response:
    cfg = _load_config()
    im = profiles.render_profile_mock_preview_pil(profile, cfg, size=(300, 533))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return Response(content=buf.getvalue(), media_type="image/png", headers={"Cache-Control": "no-store"})


@app.get("/api/workspace/cache")
def api_workspace_cache() -> dict[str, Any]:
    cfg = _load_config()
    ws = _workspace_dir(cfg)
    entries, total_bytes = _scan_workspace_cache(ws)
    batch_count, batch_bytes = scheduler.scan_batch_media_caches(ws)
    protected_present = [name for name in sorted(PROTECTED_WORKSPACE_FILES) if (ws / name).exists()]
    return {
        "workspace": str(ws),
        "entries": entries,
        "total_bytes": total_bytes,
        "batch_cache": {"count": batch_count, "bytes": batch_bytes},
        "protected_files": protected_present,
    }


@app.post("/api/workspace/cache/clear")
def api_workspace_cache_clear() -> dict[str, Any]:
    if RUNNER.is_running():
        raise HTTPException(status_code=409, detail="Stop the active pipeline job before clearing cache.")
    ws = _workspace_dir()
    removed, freed_bytes, errors = _clear_workspace_cache(ws)
    return {"ok": not errors, "removed": removed, "freed_bytes": freed_bytes, "errors": errors}


@app.post("/api/workspace/batch-cache/clean")
def api_workspace_batch_cache_clean() -> dict[str, Any]:
    if RUNNER.is_running():
        raise HTTPException(status_code=409, detail="Stop the active pipeline job before cleaning batch media.")
    cfg = _load_config()
    ws = _workspace_dir(cfg)
    out = _output_dir(cfg)
    cleaned_count, freed_bytes, errors = scheduler.clean_batch_media_caches(ws, cfg, output=out, manual=True)
    return {"ok": not errors, "cleaned": cleaned_count, "freed_bytes": freed_bytes, "errors": errors}


# ---------------------------------------------------------------------------
# Reference Photos (Local Face Identity Recognition)
# ---------------------------------------------------------------------------
def _face_ref_public(item: dict[str, str]) -> dict[str, str]:
    slug = item["slug"]
    return {
        "slug": slug,
        "name": item["name"],
        "filename": item["filename"],
        "created_at": item.get("created_at", ""),
        "url": f"/api/face-refs/{slug}/image",
    }


def _parse_face_ref_upload(content_type: str, raw_body: bytes) -> tuple[str, bytes, str]:
    ctype = (content_type or "").lower()
    if ctype.startswith("multipart/form-data"):
        header_block = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1", errors="ignore")
        msg = BytesParser(policy=email_policy.default).parsebytes(header_block + raw_body)
        name = ""
        image_bytes = b""
        ext = ""
        for part in msg.iter_parts():
            disp_name = str(part.get_param("name", header="content-disposition") or "").strip().lower()
            filename = part.get_filename()
            if filename or disp_name in ("file", "image", "photo"):
                payload = part.get_payload(decode=True)
                if payload:
                    image_bytes = payload
                    ext = Path(str(filename or "")).suffix.lower()
            elif disp_name == "name":
                content = part.get_content()
                name = str(content or "").strip()
        return name, image_bytes, ext

    try:
        data = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Expected JSON or multipart/form-data payload.") from exc
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="Invalid upload payload.")

    name = str(data.get("name") or "").strip()
    raw_b64 = str(data.get("image_base64") or data.get("data_url") or data.get("image") or "").strip()
    filename = str(data.get("filename") or "").strip()
    ext = Path(filename).suffix.lower() if filename else ""

    if raw_b64.startswith("data:"):
        header, _, b64_part = raw_b64.partition(",")
        if not ext:
            mime = header.split(";")[0].lower()
            if "png" in mime:
                ext = ".png"
            elif "webp" in mime:
                ext = ".webp"
            elif "jpeg" in mime or "jpg" in mime:
                ext = ".jpg"
        raw_b64 = b64_part

    if not raw_b64:
        raise HTTPException(status_code=400, detail="Missing image data.")
    try:
        image_bytes = base64.b64decode(raw_b64, validate=False)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid base64 image data.") from exc
    return name, image_bytes, ext


@app.get("/api/face-refs")
def api_list_face_refs() -> dict[str, Any]:
    ws = _workspace_dir()
    items = [_face_ref_public(it) for it in face_identity.list_face_refs(ws)]
    return {"items": items}


@app.get("/api/face-refs/{slug}/image")
def api_get_face_ref_image(slug: str) -> Response:
    ws = _workspace_dir()
    img_path = face_identity.get_face_ref_path(ws, slug)
    if img_path is None:
        raise HTTPException(status_code=404, detail="Reference photo not found.")
    ext = img_path.suffix.lower()
    media_type = {".png": "image/png", ".webp": "image/webp"}.get(ext, "image/jpeg")
    return FileResponse(img_path, media_type=media_type, headers={"Cache-Control": "no-store"})


@app.post("/api/face-refs")
async def api_create_face_ref(request: Request) -> dict[str, Any]:
    raw_body = await request.body()
    # Base64 JSON expands binary size by ~33%; keep generous envelope above 10 MB binary limit
    if len(raw_body) > int(face_identity.MAX_REF_IMAGE_BYTES * 1.45):
        raise HTTPException(status_code=413, detail="Reference photo exceeds the 10 MB size limit.")
    name, image_bytes, ext = _parse_face_ref_upload(request.headers.get("content-type", ""), raw_body)
    ws = _workspace_dir()
    try:
        entry = face_identity.save_face_ref(ws, name, image_bytes, ext, validate_face=True)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return {"ok": True, "item": _face_ref_public(entry)}


@app.delete("/api/face-refs/{slug}")
def api_delete_face_ref(slug: str) -> dict[str, Any]:
    ws = _workspace_dir()
    deleted = face_identity.delete_face_ref(ws, slug)
    if not deleted:
        raise HTTPException(status_code=404, detail="Reference photo not found.")
    return {"ok": True, "deleted": slug}


class _NoCacheStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope) -> Response:
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        return response


# Mount static frontend assets (CSS & JS modules) without stale browser/WebView caching
if WEBUI_DIR.exists():
    app.mount("/static", _NoCacheStaticFiles(directory=str(WEBUI_DIR)), name="static")
