#!/usr/bin/env python3
"""Modern dark-mode CustomTkinter Desktop GUI for auto-clipper."""
from __future__ import annotations

import codecs
import copy
from dataclasses import dataclass, field
import json
import os
import queue
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox

import customtkinter as ctk
from PIL import Image

import clip_finder
import instagram_pub
import llm_client
import profiles
import publisher
import renderer
import review_utils
import scheduler
import tiktok
import ui_theme as th
import youtube_pub
from ui_theme import (
    BG_CARD,
    BG_CONSOLE,
    BG_INPUT,
    BG_ROOT,
    BORDER_INPUT,
    BORDER_SUBTLE,
    BTN_DANGER,
    BTN_DANGER_HOVER,
    BTN_PINK,
    BTN_PINK_HOVER,
    BTN_PRIMARY,
    BTN_PRIMARY_HOVER,
    BTN_REVIEW,
    BTN_REVIEW_HOVER,
    BTN_SECONDARY,
    BTN_SECONDARY_HOVER,
    BTN_TEAL,
    BTN_TEAL_HOVER,
    COLOR_INSTAGRAM,
    COLOR_INSTAGRAM_HOVER,
    COLOR_TIKTOK,
    COLOR_TIKTOK_HOVER,
    COLOR_YOUTUBE,
    COLOR_YOUTUBE_HOVER,
    TEXT_DIM,
    TEXT_MUTED,
    TEXT_PRIMARY,
    attach_tooltip,
)

ROOT = Path(__file__).resolve().parent
MAIN_SCRIPT = ROOT / "main.py"
CONFIG_PATH = ROOT / "config.json"
ICON_PATH = ROOT / "icon.png"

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
MODE_OPTIONS = ["auto", "hybrid", "llm", "ollama", "manual"]
COUNT_MODE_LABELS: dict[str, str] = {
    "auto": "Auto (up to max)",
    "fixed": "Fixed (exact)",
}
COUNT_MODE_BY_LABEL: dict[str, str] = {v: k for k, v in COUNT_MODE_LABELS.items()}
COUNT_MODE_OPTIONS = list(COUNT_MODE_LABELS.values())
LANGUAGE_OPTIONS = ["en", "it"]
WHISPER_MODEL_OPTIONS = ["small.en", "medium.en", "large-v3-turbo"]
PUBLISH_INTERVAL_OPTIONS = [
    "0m (Immediate)",
    "15m",
    "30m",
    "1h",
    "2h",
    "3h",
    "4h",
    "6h",
    "12h",
    "24h",
]
TIKTOK_MODE_OPTIONS = list(tiktok.POST_MODES)
TIKTOK_PRIVACY_OPTIONS = list(tiktok.PRIVACY_LEVELS)

TOKEN_SPLIT_RE = re.compile(r"(\r\n|\n|\r)")
BATCH_PROGRESS_RE = re.compile(r"\[batch\s+(\d+)/(\d+)\]")
STEP_PREFIX_RE = re.compile(
    r"\[(download|transcribe|find|reframe|render|cover|audio|tiktok|youtube|instagram|publish|scheduler)\]",
    re.IGNORECASE,
)
PIPELINE_STEP_SPECS: list[tuple[str, str]] = [
    ("download", "1. Download"),
    ("transcribe", "2. Transcribe"),
    ("find", "3. Find Clips"),
    ("render", "4. Render"),
    ("publish", "5. Publish"),
]
_PREFIX_TO_STEP: dict[str, str] = {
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
    "publish": "publish",
    "scheduler": "publish",
}
QUEUE_PLACEHOLDER = "Paste one or more YouTube/Twitch URLs or local video paths (one per line)"
DEFAULT_PROFILE_LABEL = "Default (config.json)"
PROTECTED_WORKSPACE_FILES = frozenset(
    {
        tiktok.AUTH_FILENAME,
        tiktok.QUEUE_FILENAME,
        tiktok.QUEUE_LOCK_FILENAME,
        "youtube_auth.json",
        "instagram_auth.json",
        "publish_queue.json",
        ".publish_queue.lock",
        llm_client.KEYS_FILENAME,
        profiles.PROFILES_FILENAME,
        scheduler.TICK_LOCK_FILENAME,
        scheduler.SCHEDULER_LOG_FILENAME,
    }
)

BADGE_STYLES: dict[str, tuple[str, str]] = {
    "Idle": (th.STATUS_NEUTRAL_BG, th.STATUS_NEUTRAL_FG),
    "Running...": (th.STATUS_INFO_BG, th.STATUS_INFO_FG),
    "Done": (th.STATUS_SUCCESS_BG, th.STATUS_SUCCESS_FG),
    "Error": (th.STATUS_ERROR_BG, th.STATUS_ERROR_FG),
}


def _parse_only_check(text: str) -> None:
    """Validate --only syntax ('1,3,5-7') before spawning main.py."""
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        lo_str, _, hi_str = part.partition("-")
        lo = int(lo_str)
        hi = int(hi_str or lo_str)
        if lo < 1 or hi < lo:
            raise ValueError(f"Invalid clip range: {part!r}")


def _format_bytes(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    if num_bytes < 1024 * 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} MB"
    return f"{num_bytes / (1024 * 1024 * 1024):.2f} GB"


def _protected_workspace_paths(workspace: Path) -> set[Path]:
    return {
        tiktok.auth_path(workspace).resolve(),
        tiktok.queue_path(workspace).resolve(),
        (workspace / "youtube_auth.json").resolve(),
        (workspace / "instagram_auth.json").resolve(),
        (workspace / "publish_queue.json").resolve(),
        (workspace / llm_client.KEYS_FILENAME).resolve(),
        llm_client.keys_path(workspace).resolve(),
        profiles.profiles_path(workspace).resolve(),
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


def _scan_workspace_cache(workspace: Path) -> tuple[list[Path], int]:
    """Return removable cache entries in workspace/ and their total size in bytes, excluding TikTok state."""
    if not workspace.exists():
        return [], 0
    protected = _protected_workspace_paths(workspace)
    entries: list[Path] = []
    total_bytes = 0
    for entry in sorted(workspace.iterdir(), key=lambda p: p.name):
        if _is_protected_workspace_entry(entry, protected):
            continue
        entries.append(entry)
        total_bytes += _path_size_bytes(entry, protected)
    return entries, total_bytes


def _remove_cache_entry(path: Path, protected_paths: set[Path]) -> bool:
    """Remove a single cache file, symlink, or directory while skipping protected TikTok files."""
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
    """Clear pipeline cache artifacts in workspace/ while preserving TikTok auth and queue files."""
    entries, _ = _scan_workspace_cache(workspace)
    if not entries:
        return 0, 0, []
    protected = _protected_workspace_paths(workspace)
    removed = 0
    freed_bytes = 0
    errors: list[str] = []
    for entry in entries:
        entry_bytes = _path_size_bytes(entry, protected)
        try:
            if _remove_cache_entry(entry, protected):
                removed += 1
                freed_bytes += entry_bytes
        except OSError as exc:
            errors.append(f"{entry.name}: {exc}")
    return removed, freed_bytes, errors


class SplitPreviewWindow(ctk.CTkToplevel):
    """Resizable dark-mode window displaying workspace/split_preview.png, Social Safe-Zone Overlay, and source grid."""

    def __init__(
        self,
        master: ctk.CTk,
        preview_path: Path,
        source_grid_path: Path,
        *,
        safe_zone_path: Path | None = None,
        cfg_provider=None,
        layout_provider=None,
    ) -> None:
        super().__init__(master, fg_color=BG_ROOT)
        self.title("Auto-Clipper — Split & Safe-Zone Preview")
        self.geometry("1020x860")
        self.minsize(680, 540)

        self._preview_path = preview_path
        self._source_grid_path = source_grid_path
        self._safe_zone_path = safe_zone_path or (preview_path.parent / "split_preview_safezone.png")
        self._cfg_provider = cfg_provider
        self._layout_provider = layout_provider
        self._active_path = preview_path
        self._pil_image: Image.Image | None = None
        self._ctk_image: ctk.CTkImage | None = None
        self._resize_after_id: str | None = None
        self.safe_zone_var = tk.BooleanVar(value=True)

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        # Header toolbar
        bar = ctk.CTkFrame(
            self, fg_color=BG_CARD, corner_radius=10, border_width=1, border_color=BORDER_SUBTLE
        )
        bar.grid(row=0, column=0, sticky="ew", padx=14, pady=(14, 6))
        bar.grid_columnconfigure(2, weight=1)

        self._view_selector = ctk.CTkSegmentedButton(
            bar,
            values=["Split Preview", "Source Grid (0.0–1.0)"],
            command=self._on_switch_view,
            fg_color=BG_INPUT,
            selected_color=BTN_PRIMARY,
            selected_hover_color=BTN_PRIMARY_HOVER,
            unselected_color=BG_INPUT,
            unselected_hover_color=BTN_SECONDARY_HOVER,
        )
        self._view_selector.grid(row=0, column=0, padx=(12, 10), pady=10, sticky="w")
        self._view_selector.set("Split Preview")

        self._safe_zone_cb = ctk.CTkCheckBox(
            bar,
            text="Safe-Zone Overlay",
            variable=self.safe_zone_var,
            checkbox_width=18,
            checkbox_height=18,
            border_color=BORDER_INPUT,
            fg_color=BTN_TEAL,
            hover_color=BTN_TEAL_HOVER,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_toggle_safe_zone,
        )
        self._safe_zone_cb.grid(row=0, column=1, padx=(0, 10), pady=10, sticky="w")
        attach_tooltip(
            self._safe_zone_cb,
            "Show TikTok / Instagram Reels / YouTube Shorts UI blind spots plus live Hook Banner, Subtitle, and Watermark guides.",
        )

        self._meta_label = ctk.CTkLabel(
            bar, text="", text_color=TEXT_MUTED, font=ctk.CTkFont(size=12)
        )
        self._meta_label.grid(row=0, column=2, padx=8, pady=10, sticky="w")

        ctk.CTkButton(
            bar,
            text="Open External Viewer",
            width=160,
            height=32,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            command=self._open_external,
        ).grid(row=0, column=3, padx=(6, 12), pady=10)

        # Compact safe-zone color legend bar
        self._legend_bar = ctk.CTkFrame(
            self, fg_color=BG_CARD, corner_radius=8, border_width=1, border_color=BORDER_SUBTLE
        )
        self._legend_bar.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 6))
        ctk.CTkLabel(
            self._legend_bar,
            text=(
                "SAFE-ZONE LEGEND:   ■ Red/Orange = TikTok / Reels / Shorts UI Blind Spots   •   "
                "■ Cyan = Opening Hook Banner   •   ■ Green = Subtitles   •   ■ Purple = Watermark"
            ),
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11),
        ).grid(row=0, column=0, sticky="w", padx=12, pady=5)

        # Image canvas frame
        self._canvas_frame = ctk.CTkFrame(
            self, fg_color=BG_CONSOLE, corner_radius=10, border_width=1, border_color=BORDER_SUBTLE
        )
        self._canvas_frame.grid(row=2, column=0, sticky="nsew", padx=14, pady=(0, 14))
        self._canvas_frame.grid_columnconfigure(0, weight=1)
        self._canvas_frame.grid_rowconfigure(0, weight=1)

        self._image_label = ctk.CTkLabel(self._canvas_frame, text="", fg_color="transparent")
        self._image_label.grid(row=0, column=0, sticky="nsew", padx=12, pady=12)
        self._canvas_frame.bind("<Configure>", self._on_canvas_configure)

        self.refresh_images(preview_path, source_grid_path, safe_zone_path=self._safe_zone_path)
        self.after(80, self._bring_to_front)

    def _bring_to_front(self) -> None:
        if self.winfo_exists():
            self.lift()
            self.focus_force()

    def refresh_images(
        self,
        preview_path: Path,
        source_grid_path: Path,
        *,
        safe_zone_path: Path | None = None,
    ) -> None:
        self._preview_path = preview_path
        self._source_grid_path = source_grid_path
        self._safe_zone_path = safe_zone_path or (preview_path.parent / "split_preview_safezone.png")
        if self._view_selector.get().startswith("Source") and source_grid_path.exists():
            self._active_path = source_grid_path
        else:
            self._view_selector.set("Split Preview")
            self._active_path = preview_path
        self._sync_legend_visibility()
        self._load_active_image()

    def _sync_legend_visibility(self) -> None:
        show = bool(self.safe_zone_var.get()) and not self._view_selector.get().startswith("Source")
        if show:
            self._legend_bar.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 6))
        else:
            self._legend_bar.grid_remove()

    def _on_toggle_safe_zone(self) -> None:
        self._sync_legend_visibility()
        self._load_active_image()

    def _on_switch_view(self, choice: str) -> None:
        if choice.startswith("Source"):
            if not self._source_grid_path.exists():
                self._meta_label.configure(
                    text="Source grid is only generated by static '--layout split' preview."
                )
                self._view_selector.set("Split Preview")
                return
            self._active_path = self._source_grid_path
        else:
            self._active_path = self._preview_path
        self._sync_legend_visibility()
        self._load_active_image()

    def _load_active_image(self) -> None:
        if not self._active_path.exists():
            self._pil_image = None
            self._image_label.configure(
                image=None, text=f"Preview file not found:\n{self._active_path}"
            )
            self._meta_label.configure(text="")
            return

        is_source = self._view_selector.get().startswith("Source")
        use_safe = bool(self.safe_zone_var.get()) and not is_source

        with Image.open(self._active_path) as img:
            base_pil = img.convert("RGB")

        shown_name = self._active_path.name
        if use_safe:
            w, h = base_pil.size
            is_pure_9_16 = h > 0 and abs((w / h) - (9.0 / 16.0)) < 0.04
            if is_pure_9_16 and self._cfg_provider is not None:
                # Single 9:16 preview: composite live using active Creator Profile / config so guides always match!
                eff_cfg = self._cfg_provider()
                cur_layout = self._layout_provider() if self._layout_provider is not None else "split"
                self._pil_image = profiles.draw_safe_zone_pil(
                    base_pil, eff_cfg, layout=cur_layout, show_guides=True
                )
                shown_name = f"{self._active_path.name} + Safe-Zone Overlay"
            elif self._safe_zone_path.exists():
                with Image.open(self._safe_zone_path) as sz_img:
                    self._pil_image = sz_img.convert("RGB")
                shown_name = self._safe_zone_path.name
            else:
                self._pil_image = base_pil
        else:
            self._pil_image = base_pil

        w, h = self._pil_image.size
        self._meta_label.configure(text=f"{shown_name}  ({w} × {h} px)")
        self._render_scaled()

    def _on_canvas_configure(self, _event: tk.Event) -> None:
        if self._resize_after_id is not None:
            self.after_cancel(self._resize_after_id)
        self._resize_after_id = self.after(60, self._render_scaled)

    def _render_scaled(self) -> None:
        self._resize_after_id = None
        if self._pil_image is None or not self.winfo_exists():
            return
        avail_w = max(200, self._canvas_frame.winfo_width() - 32)
        avail_h = max(200, self._canvas_frame.winfo_height() - 32)
        src_w, src_h = self._pil_image.size
        scale = min(avail_w / src_w, avail_h / src_h)
        disp_w = max(1, int(src_w * scale))
        disp_h = max(1, int(src_h * scale))
        resized = self._pil_image.resize((disp_w, disp_h), Image.Resampling.LANCZOS)
        self._ctk_image = ctk.CTkImage(
            light_image=resized, dark_image=resized, size=(disp_w, disp_h)
        )
        self._image_label.configure(image=self._ctk_image, text="")

    def _open_external(self) -> None:
        target = self._active_path
        if (
            self.safe_zone_var.get()
            and not self._view_selector.get().startswith("Source")
            and self._safe_zone_path.exists()
        ):
            target = self._safe_zone_path
        if target.exists():
            subprocess.Popen(
                ["xdg-open", str(target)],
                start_new_session=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )


def _interval_preset_label(minutes: float) -> str:
    if minutes <= 0:
        return "0m (Immediate)"
    if minutes >= 60 and abs(minutes % 60) < 1e-6:
        return f"{int(round(minutes / 60))}h"
    if abs(minutes - round(minutes)) < 1e-6:
        return f"{int(round(minutes))}m"
    return f"{minutes:g}m"


QUEUE_STATUS_STYLES: dict[str, tuple[str, str, str]] = {
    "pending": ("PENDING", "#1e3a8a", "#60a5fa"),
    "uploading": ("UPLOADING", "#0f766e", "#2dd4bf"),
    "PUBLISH_COMPLETE": ("PUBLISHED", "#064e3b", "#34d399"),
    "SEND_TO_USER_INBOX": ("INBOX", "#064e3b", "#34d399"),
    "PROCESSING_UPLOAD": ("PROCESSING", "#78350f", "#fbbf24"),
    "failed": ("FAILED", "#7f1d1d", "#f87171"),
    "cancelled": ("CANCELLED", "#232938", "#94a3b8"),
}


class TikTokManagerWindow(ctk.CTkToplevel):
    """Dark-mode window for TikTok queue/scheduler control, OAuth setup, and clip copy editing."""

    def __init__(self, app: AutoClipperApp) -> None:
        super().__init__(app, fg_color=BG_ROOT)
        self._app = app
        self.title("Auto-Clipper — TikTok Queue, Scheduler & Account")
        self.geometry("950x730")
        self.minsize(820, 620)
        self._auto_poll_after_id: str | None = None
        self._last_queue_sig: str = ""

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        # Top account status bar
        top = ctk.CTkFrame(
            self, fg_color=BG_CARD, corner_radius=10, border_width=1, border_color=BORDER_SUBTLE
        )
        top.grid(row=0, column=0, sticky="ew", padx=14, pady=(14, 8))
        top.grid_columnconfigure(1, weight=1)

        self._acc_badge = ctk.CTkLabel(
            top,
            text="  ●  Not connected  ",
            corner_radius=12,
            height=28,
            padx=10,
            font=ctk.CTkFont(size=12, weight="bold"),
        )
        self._acc_badge.grid(row=0, column=0, padx=12, pady=10, sticky="w")

        self._acc_detail = ctk.CTkLabel(
            top, text="", text_color=TEXT_MUTED, font=ctk.CTkFont(size=12)
        )
        self._acc_detail.grid(row=0, column=1, padx=6, pady=10, sticky="w")

        ctk.CTkButton(
            top,
            text="Connect via Browser (OAuth)",
            width=205,
            height=32,
            fg_color=BTN_PINK,
            hover_color=BTN_PINK_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_connect_oauth,
        ).grid(row=0, column=2, padx=6, pady=10)

        ctk.CTkButton(
            top,
            text="Disconnect",
            width=100,
            height=32,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=12),
            command=self._on_disconnect,
        ).grid(row=0, column=3, padx=(0, 12), pady=10)

        # Tabs: 1) Queue & Scheduler, 2) Titles, Descriptions & Hashtags, 3) API & Account Settings
        self._tabs = ctk.CTkTabview(
            self,
            fg_color=BG_CARD,
            segmented_button_fg_color=BG_INPUT,
            segmented_button_selected_color=BTN_PRIMARY,
            segmented_button_selected_hover_color=BTN_PRIMARY_HOVER,
            segmented_button_unselected_color=BG_INPUT,
            border_width=1,
            border_color=BORDER_SUBTLE,
            corner_radius=10,
        )
        self._tabs.grid(row=1, column=0, sticky="nsew", padx=14, pady=(0, 14))
        tab_queue = self._tabs.add("Queue & Scheduler")
        tab_copy = self._tabs.add("Titles, Descriptions & Hashtags")
        tab_api = self._tabs.add("API & Account Settings")

        self._build_queue_tab(tab_queue)
        self._build_copy_tab(tab_copy)
        self._build_api_tab(tab_api)
        self.refresh_state()
        self.protocol("WM_DELETE_WINDOW", self._on_close_window)
        self.after(80, self._bring_to_front)
        self._schedule_queue_poll()

    def _on_close_window(self) -> None:
        if self._auto_poll_after_id is not None:
            self.after_cancel(self._auto_poll_after_id)
            self._auto_poll_after_id = None
        self.destroy()

    def _schedule_queue_poll(self) -> None:
        if not self.winfo_exists():
            return
        self._refresh_queue_tab(only_if_changed=True)
        self._auto_poll_after_id = self.after(4500, self._schedule_queue_poll)

    def _bring_to_front(self) -> None:
        if self.winfo_exists():
            self.lift()
            self.focus_force()

    def _build_queue_tab(self, parent: ctk.CTkFrame) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(1, weight=1)

        cfg = self._app._load_config()
        mcfg = cfg.get("maintenance", {})
        self._auto_clean_batch_var = tk.BooleanVar(
            value=bool(mcfg.get("auto_clean_batch_cache", False))
        )
        self._scheduler_active = False

        # Row 0: Background scheduler bar
        sched_bar = ctk.CTkFrame(
            parent, fg_color=BG_INPUT, corner_radius=8, border_width=1, border_color=BORDER_SUBTLE
        )
        sched_bar.grid(row=0, column=0, sticky="ew", padx=10, pady=(8, 8))
        sched_bar.grid_columnconfigure(1, weight=1)

        self._sched_badge = ctk.CTkLabel(
            sched_bar,
            text="  ●  Inactive  ",
            corner_radius=12,
            height=26,
            padx=10,
            fg_color="#232938",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=12, weight="bold"),
        )
        self._sched_badge.grid(row=0, column=0, padx=(10, 8), pady=10, sticky="w")

        self._sched_detail_label = ctk.CTkLabel(
            sched_bar, text="", text_color=TEXT_MUTED, font=ctk.CTkFont(size=12)
        )
        self._sched_detail_label.grid(row=0, column=1, padx=4, pady=10, sticky="w")

        self._sched_toggle_btn = ctk.CTkButton(
            sched_bar,
            text="Enable Background Scheduler",
            width=206,
            height=30,
            fg_color=BTN_PRIMARY,
            hover_color=BTN_PRIMARY_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_toggle_scheduler,
        )
        self._sched_toggle_btn.grid(row=0, column=2, padx=4, pady=10)

        self._tick_now_btn = ctk.CTkButton(
            sched_bar,
            text="Run Queue Tick Now",
            width=154,
            height=30,
            fg_color=BTN_TEAL,
            hover_color=BTN_TEAL_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_run_tick_now,
        )
        self._tick_now_btn.grid(row=0, column=3, padx=4, pady=10)

        ctk.CTkButton(
            sched_bar,
            text="Clear Failed",
            width=96,
            height=30,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=12),
            command=self._on_clear_failed,
        ).grid(row=0, column=4, padx=4, pady=10)

        ctk.CTkButton(
            sched_bar,
            text="Refresh",
            width=76,
            height=30,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=12),
            command=lambda: self._refresh_queue_tab(only_if_changed=False),
        ).grid(row=0, column=5, padx=(4, 10), pady=10)

        # Row 1: Scrollable list of queued items
        self._queue_scroll = ctk.CTkScrollableFrame(
            parent,
            fg_color=BG_CONSOLE,
            corner_radius=8,
            border_width=1,
            border_color=BORDER_SUBTLE,
        )
        self._queue_scroll.grid(row=1, column=0, sticky="nsew", padx=10, pady=(0, 8))
        self._queue_scroll.grid_columnconfigure(0, weight=1)

        # Row 2: Batch media cache cleanup & maintenance footer
        maint_bar = ctk.CTkFrame(parent, fg_color="transparent")
        maint_bar.grid(row=2, column=0, sticky="ew", padx=10, pady=(2, 6))
        maint_bar.grid_columnconfigure(2, weight=1)

        ctk.CTkCheckBox(
            maint_bar,
            text="Auto-clean heavy batch media cache after publish",
            variable=self._auto_clean_batch_var,
            command=self._on_toggle_auto_clean_batch,
            checkbox_width=18,
            checkbox_height=18,
            border_color=BORDER_INPUT,
            fg_color=BTN_PRIMARY,
            hover_color=BTN_PRIMARY_HOVER,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(size=12),
        ).grid(row=0, column=0, sticky="w", padx=(2, 12))

        self._clean_batch_btn = ctk.CTkButton(
            maint_bar,
            text="Clean Batch Cache",
            width=158,
            height=30,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_clean_batch_cache,
        )
        self._clean_batch_btn.grid(row=0, column=1, padx=(0, 10))

        self._queue_feedback = ctk.CTkLabel(
            maint_bar, text="", text_color=TEXT_MUTED, font=ctk.CTkFont(size=12)
        )
        self._queue_feedback.grid(row=0, column=2, sticky="w")

    def _refresh_queue_tab(self, *, only_if_changed: bool = False) -> None:
        if not self.winfo_exists():
            return
        cfg = self._app._load_config()
        ws = self._app._workspace_dir()
        out = self._app._output_dir()
        sys_st = scheduler.get_systemd_scheduler_status()
        qdata = scheduler.get_queue_snapshot(ws, cfg, output=out)
        schedule: list[dict] = qdata.get("schedule", [])
        history: dict = qdata.get("history", {})
        cache_folders, cache_bytes = scheduler.scan_batch_media_caches(ws)

        sig_payload = json.dumps(
            {
                "sys": sys_st["label"],
                "sched": schedule,
                "hist_len": len(history),
                "cache": [cache_folders, cache_bytes],
            },
            sort_keys=True,
        )
        if only_if_changed and sig_payload == self._last_queue_sig:
            return
        self._last_queue_sig = sig_payload

        self._scheduler_active = bool(sys_st["active"] or sys_st["installed"])
        if sys_st["active"]:
            self._sched_badge.configure(
                text="  ●  Active (systemd)  ", fg_color="#064e3b", text_color="#34d399"
            )
            self._sched_toggle_btn.configure(
                text="Disable Background Scheduler",
                fg_color=BTN_SECONDARY,
                hover_color=BTN_SECONDARY_HOVER,
            )
        elif sys_st["installed"]:
            self._sched_badge.configure(
                text="  ●  Installed (inactive)  ", fg_color="#78350f", text_color="#fbbf24"
            )
            self._sched_toggle_btn.configure(
                text="Enable Background Scheduler",
                fg_color=BTN_PRIMARY,
                hover_color=BTN_PRIMARY_HOVER,
            )
        else:
            self._sched_badge.configure(
                text="  ●  Inactive  ", fg_color="#232938", text_color=TEXT_MUTED
            )
            self._sched_toggle_btn.configure(
                text="Enable Background Scheduler",
                fg_color=BTN_PRIMARY,
                hover_color=BTN_PRIMARY_HOVER,
            )

        pend_n = sum(1 for e in schedule if e.get("status") in ("pending", "uploading"))
        fail_n = sum(1 for e in schedule if e.get("status") == "failed")
        self._sched_detail_label.configure(
            text=f"{pend_n} pending  •  {fail_n} failed  •  {len(history)} published in history"
        )
        cache_str = _format_bytes(cache_bytes) if cache_bytes > 0 else "0 MB"
        self._clean_batch_btn.configure(
            text=f"Clean Batch Cache ({cache_str})" if cache_bytes > 0 else "Clean Batch Cache"
        )
        self._auto_clean_batch_var.set(
            bool(cfg.get("maintenance", {}).get("auto_clean_batch_cache", False))
        )

        for child in self._queue_scroll.winfo_children():
            child.destroy()

        if not schedule:
            ctk.CTkLabel(
                self._queue_scroll,
                text=(
                    "Queue is currently empty.\n"
                    "Click '▲ Publish to TikTok' on the main window (or enable 'Auto-post after Render') "
                    "to enqueue clips non-blockingly."
                ),
                text_color=TEXT_DIM,
                justify="center",
                font=ctk.CTkFont(size=12),
            ).grid(row=0, column=0, padx=16, pady=36)
            return

        # Order: active/failed first by scheduled_epoch, then recently completed
        def _row_sort_key(e: dict) -> tuple[int, float]:
            st = str(e.get("status") or "pending")
            bucket = 0 if st in ("uploading", "pending", "failed") else 1
            ep = float(e.get("scheduled_epoch") or 0.0)
            return (bucket, ep if bucket == 0 else -ep)

        for row_idx, entry in enumerate(sorted(schedule, key=_row_sort_key)):
            self._build_queue_item_row(row_idx, entry)

    def _build_queue_item_row(self, row_idx: int, entry: dict) -> None:
        item_id = str(entry.get("id") or "")
        raw_status = str(entry.get("status") or "pending")
        badge_txt, badge_bg, badge_fg = QUEUE_STATUS_STYLES.get(
            raw_status, (raw_status.upper()[:12], "#232938", TEXT_MUTED)
        )
        is_done = raw_status in tiktok.TERMINAL_PUBLISHED_STATUSES
        is_uploading = raw_status == "uploading"

        row_card = ctk.CTkFrame(
            self._queue_scroll,
            fg_color=BG_CARD,
            corner_radius=8,
            border_width=1,
            border_color=BORDER_SUBTLE,
        )
        row_card.grid(row=row_idx, column=0, sticky="ew", padx=6, pady=4)
        row_card.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            row_card,
            text=f" {badge_txt} ",
            corner_radius=8,
            width=92,
            height=24,
            fg_color=badge_bg,
            text_color=badge_fg,
            font=ctk.CTkFont(size=11, weight="bold"),
        ).grid(row=0, column=0, rowspan=2, padx=(10, 8), pady=8, sticky="w")

        when_txt = str(entry.get("published_at") or entry.get("scheduled_at") or "n/a")
        mode_txt = str(entry.get("post_mode") or "direct")
        att = int(entry.get("attempts") or 0)
        att_sfx = f"  •  attempts: {att}" if att > 0 else ""
        meta_str = f"{when_txt}  •  {mode_txt}{att_sfx}  •  {entry.get('file', '')}"

        ctk.CTkLabel(
            row_card,
            text=meta_str,
            text_color=TEXT_PRIMARY if not is_done else TEXT_MUTED,
            anchor="w",
            font=ctk.CTkFont(size=12, weight="bold"),
        ).grid(row=0, column=1, sticky="ew", padx=4, pady=(7, 0))

        sub_text = str(entry.get("post_title") or "")
        sub_color = TEXT_MUTED
        if entry.get("last_error") and raw_status in ("failed", "pending"):
            sub_text = f"Error: {entry['last_error']}"
            sub_color = "#f87171"

        ctk.CTkLabel(
            row_card,
            text=sub_text[:105] + ("..." if len(sub_text) > 105 else ""),
            text_color=sub_color,
            anchor="w",
            font=ctk.CTkFont(size=11),
        ).grid(row=1, column=1, sticky="ew", padx=4, pady=(0, 7))

        btns = ctk.CTkFrame(row_card, fg_color="transparent")
        btns.grid(row=0, column=2, rowspan=2, padx=(6, 10), pady=6, sticky="e")

        if not is_done and not is_uploading:
            ctk.CTkButton(
                btns,
                text="Publish Now",
                width=92,
                height=26,
                fg_color=BTN_PINK,
                hover_color=BTN_PINK_HOVER,
                font=ctk.CTkFont(size=11, weight="bold"),
                command=lambda eid=item_id: self._on_item_publish_now(eid),
            ).grid(row=0, column=0, padx=2)

            ctk.CTkButton(
                btns,
                text="Reschedule",
                width=86,
                height=26,
                fg_color=BTN_SECONDARY,
                hover_color=BTN_SECONDARY_HOVER,
                border_width=1,
                border_color=BORDER_INPUT,
                font=ctk.CTkFont(size=11),
                command=lambda eid=item_id, cur_t=when_txt: self._on_item_reschedule(eid, cur_t),
            ).grid(row=0, column=1, padx=2)

        if raw_status in ("failed", "cancelled"):
            ctk.CTkButton(
                btns,
                text="Retry",
                width=58,
                height=26,
                fg_color=BTN_PRIMARY,
                hover_color=BTN_PRIMARY_HOVER,
                font=ctk.CTkFont(size=11, weight="bold"),
                command=lambda eid=item_id: self._on_item_retry(eid),
            ).grid(row=0, column=2, padx=2)

        if not is_uploading:
            ctk.CTkButton(
                btns,
                text="Remove",
                width=68,
                height=26,
                fg_color=BTN_SECONDARY,
                hover_color=BTN_DANGER_HOVER,
                border_width=1,
                border_color=BORDER_INPUT,
                font=ctk.CTkFont(size=11),
                command=lambda eid=item_id: self._on_item_remove(eid),
            ).grid(row=0, column=3, padx=(2, 0))

    def _on_toggle_scheduler(self) -> None:
        sys_st = scheduler.get_systemd_scheduler_status()
        want_disable = bool(sys_st["active"])
        self._queue_feedback.configure(
            text="Updating systemd --user timer...", text_color="#60a5fa"
        )

        def _worker() -> None:
            if want_disable:
                ok, msg = scheduler.uninstall_systemd_scheduler()
            else:
                ok, msg = scheduler.install_systemd_scheduler(
                    project_root=ROOT, config_path=CONFIG_PATH
                )

            def _done() -> None:
                self._app._append_log(f"[gui] {msg}\n")
                if not self.winfo_exists():
                    return
                short_msg = msg.splitlines()[0]
                self._queue_feedback.configure(
                    text=short_msg[:88],
                    text_color="#34d399" if ok else "#fbbf24",
                )
                self._refresh_queue_tab(only_if_changed=False)
                self._app._refresh_tiktok_badge()

            self.after(0, _done)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_run_tick_now(self) -> None:
        if self._app._proc is not None:
            self._queue_feedback.configure(
                text="Another pipeline task is running — wait or stop it first.",
                text_color="#fbbf24",
            )
            return
        self._queue_feedback.configure(text="Running queue tick...", text_color="#60a5fa")
        self._app.start_queue_command(["--queue-tick"])

    def _on_clear_failed(self) -> None:
        cfg = self._app._load_config()
        ws = self._app._workspace_dir()
        out = self._app._output_dir()
        removed = scheduler.clear_failed_entries(ws, cfg, output=out)
        self._queue_feedback.configure(
            text=f"Cleared {removed} failed/cancelled item(s) ✓", text_color="#34d399"
        )
        self._refresh_queue_tab(only_if_changed=False)
        self._app._refresh_tiktok_badge()

    def _on_item_publish_now(self, item_id: str) -> None:
        if self._app._proc is not None:
            self._queue_feedback.configure(
                text="Another task is already running — stop it first.",
                text_color="#fbbf24",
            )
            return
        self._queue_feedback.configure(
            text=f"Uploading {item_id} now (see main log console)...", text_color="#60a5fa"
        )
        self._app.start_queue_command(["--queue-publish-now", item_id])

    def _on_item_reschedule(self, item_id: str, current_time: str) -> None:
        dialog = ctk.CTkInputDialog(
            text=(
                f"Current time: {current_time}\n"
                "Enter new schedule (e.g. +30m, +3h, now, 18:30, or YYYY-MM-DD HH:MM):"
            ),
            title="Reschedule Queued Clip",
        )
        spec = dialog.get_input()
        if spec is None or not spec.strip():
            return
        try:
            new_iso = scheduler.reschedule_queue_entry(
                self._app._workspace_dir(),
                item_id,
                spec.strip(),
                cfg=self._app._load_config(),
                output=self._app._output_dir(),
            )
            self._queue_feedback.configure(
                text=f"Rescheduled for {new_iso} ✓", text_color="#34d399"
            )
            self._app._append_log(f"[gui] Rescheduled queue item {item_id} -> {new_iso}\n")
            self._refresh_queue_tab(only_if_changed=False)
            self._app._refresh_tiktok_badge()
        except ValueError as exc:
            self._queue_feedback.configure(text=f"Invalid time: {exc}", text_color="#f87171")

    def _on_item_retry(self, item_id: str) -> None:
        ok = scheduler.retry_queue_entry(
            self._app._workspace_dir(),
            item_id,
            schedule_now=True,
            cfg=self._app._load_config(),
            output=self._app._output_dir(),
        )
        if ok:
            self._queue_feedback.configure(
                text=f"Reset {item_id} to pending (ready for next tick) ✓", text_color="#34d399"
            )
            self._refresh_queue_tab(only_if_changed=False)
            self._app._refresh_tiktok_badge()

    def _on_item_remove(self, item_id: str) -> None:
        ok = scheduler.remove_queue_entry(
            self._app._workspace_dir(),
            item_id,
            cfg=self._app._load_config(),
            output=self._app._output_dir(),
        )
        if ok:
            self._queue_feedback.configure(
                text=f"Removed {item_id} from schedule ✓", text_color="#94a3b8"
            )
            self._refresh_queue_tab(only_if_changed=False)
            self._app._refresh_tiktok_badge()

    def _on_toggle_auto_clean_batch(self) -> None:
        enabled = bool(self._auto_clean_batch_var.get())
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            maint = cfg.setdefault("maintenance", {})
            maint["auto_clean_batch_cache"] = enabled
            maint.setdefault("keep_batch_days", 7)
            CONFIG_PATH.write_text(
                json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
            state_txt = "enabled" if enabled else "disabled"
            self._queue_feedback.configure(
                text=f"Auto-clean batch cache {state_txt} in config.json ✓", text_color="#34d399"
            )
            self._app._append_log(
                f"[gui] Updated config.json -> maintenance.auto_clean_batch_cache = {enabled}\n"
            )
        except Exception as exc:
            self._queue_feedback.configure(text=f"Config error: {exc}", text_color="#f87171")

    def _on_clean_batch_cache(self) -> None:
        if self._app._proc is not None:
            self._queue_feedback.configure(
                text="Cannot clean batch cache while a pipeline process is running.",
                text_color="#fbbf24",
            )
            return
        cfg = self._app._load_config()
        ws = self._app._workspace_dir()
        out = self._app._output_dir()
        cleaned, freed_b, _ = scheduler.clean_batch_media_caches(ws, cfg, output=out, manual=True)
        freed_mb = freed_b / (1024 * 1024)
        if cleaned or freed_b > 0:
            msg = f"Cleaned {cleaned} batch folder(s) — freed {freed_mb:.1f} MB ✓"
            self._queue_feedback.configure(text=msg, text_color="#34d399")
            self._app._append_log(
                f"[gui] {msg} (transcripts, output/, and TikTok state preserved)\n"
            )
        else:
            self._queue_feedback.configure(
                text="No heavy batch media caches found to clean.", text_color=TEXT_MUTED
            )
        self._app._refresh_source_hint()
        self._refresh_queue_tab(only_if_changed=False)

    def _build_api_tab(self, parent: ctk.CTkFrame) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_columnconfigure(1, weight=1)

        cfg = self._app._load_config()
        tcfg = cfg.get("tiktok", {})

        self._client_key_var = tk.StringVar(value=str(tcfg.get("client_key", "")))
        self._client_secret_var = tk.StringVar(value=str(tcfg.get("client_secret", "")))
        self._redirect_uri_var = tk.StringVar(
            value=str(tcfg.get("redirect_uri", "http://127.0.0.1:8765/callback/"))
        )
        self._post_mode_var = tk.StringVar(value=str(tcfg.get("post_mode", "direct")))
        self._privacy_var = tk.StringVar(value=str(tcfg.get("privacy_level", "PUBLIC_TO_EVERYONE")))
        default_tags = tcfg.get("default_hashtags") or ["fyp", "viral", "foryou", "clips"]
        self._default_tags_var = tk.StringVar(value=", ".join(str(t).lstrip("#") for t in default_tags))
        self._fallback_self_var = tk.BooleanVar(value=bool(tcfg.get("auto_fallback_self_only", True)))
        self._censor_var = tk.BooleanVar(value=bool(tcfg.get("censor_profanity_in_caption", True)))
        self._show_secret_var = tk.BooleanVar(value=False)

        help_lbl = ctk.CTkLabel(
            parent,
            text=(
                "1. Create an app at developers.tiktok.com with 'Login Kit' + 'Content Posting API' "
                "(scopes: user.info.basic, video.publish, video.upload).\n"
                "2. Add the Redirect URI below in the TikTok Developer Portal, paste Client Key & Client Secret, "
                "then click 'Connect via Browser (OAuth)'."
            ),
            text_color=TEXT_MUTED,
            justify="left",
            wraplength=740,
            font=ctk.CTkFont(size=12),
        )
        help_lbl.grid(row=0, column=0, columnspan=2, sticky="w", padx=12, pady=(8, 12))

        self._add_field(parent, 1, 0, "TikTok Client Key", self._client_key_var)
        self._secret_entry = self._add_field(
            parent, 1, 1, "TikTok Client Secret", self._client_secret_var, show="•"
        )

        show_cb = ctk.CTkCheckBox(
            parent,
            text="Show Client Secret",
            variable=self._show_secret_var,
            command=lambda: self._secret_entry.configure(
                show="" if self._show_secret_var.get() else "•"
            ),
            checkbox_width=18,
            checkbox_height=18,
            font=ctk.CTkFont(size=12),
            text_color=TEXT_MUTED,
        )
        show_cb.grid(row=2, column=1, sticky="w", padx=12, pady=(0, 8))

        self._add_field(parent, 3, 0, "OAuth Redirect URI", self._redirect_uri_var, colspan=2)

        # Post mode & Privacy dropdowns
        mode_frame = ctk.CTkFrame(parent, fg_color="transparent")
        mode_frame.grid(row=4, column=0, sticky="ew", padx=12, pady=6)
        mode_frame.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            mode_frame, text="Publish Mode", text_color=TEXT_MUTED, font=ctk.CTkFont(size=12)
        ).grid(row=0, column=0, sticky="w", pady=(0, 3))
        ctk.CTkOptionMenu(
            mode_frame,
            variable=self._post_mode_var,
            values=TIKTOK_MODE_OPTIONS,
            height=34,
            fg_color=BG_INPUT,
            button_color=BTN_SECONDARY,
            button_hover_color=BTN_SECONDARY_HOVER,
            dropdown_fg_color=BG_CARD,
        ).grid(row=1, column=0, sticky="ew")

        priv_frame = ctk.CTkFrame(parent, fg_color="transparent")
        priv_frame.grid(row=4, column=1, sticky="ew", padx=12, pady=6)
        priv_frame.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            priv_frame, text="Default Privacy Level", text_color=TEXT_MUTED, font=ctk.CTkFont(size=12)
        ).grid(row=0, column=0, sticky="w", pady=(0, 3))
        ctk.CTkOptionMenu(
            priv_frame,
            variable=self._privacy_var,
            values=TIKTOK_PRIVACY_OPTIONS,
            height=34,
            fg_color=BG_INPUT,
            button_color=BTN_SECONDARY,
            button_hover_color=BTN_SECONDARY_HOVER,
            dropdown_fg_color=BG_CARD,
        ).grid(row=1, column=0, sticky="ew")

        self._add_field(
            parent, 5, 0, "Default Hashtags (comma separated)", self._default_tags_var, colspan=2
        )

        opts = ctk.CTkFrame(parent, fg_color="transparent")
        opts.grid(row=6, column=0, columnspan=2, sticky="ew", padx=12, pady=(6, 10))
        ctk.CTkCheckBox(
            opts,
            text="Auto-fallback to SELF_ONLY on unaudited TikTok Sandbox apps",
            variable=self._fallback_self_var,
            checkbox_width=18,
            checkbox_height=18,
            font=ctk.CTkFont(size=12),
        ).grid(row=0, column=0, sticky="w", padx=(0, 20), pady=4)
        ctk.CTkCheckBox(
            opts,
            text="Mask profanity in generated titles & descriptions",
            variable=self._censor_var,
            checkbox_width=18,
            checkbox_height=18,
            font=ctk.CTkFont(size=12),
        ).grid(row=0, column=1, sticky="w", pady=4)

        btn_row = ctk.CTkFrame(parent, fg_color="transparent")
        btn_row.grid(row=7, column=0, columnspan=2, sticky="ew", padx=12, pady=(8, 10))
        ctk.CTkButton(
            btn_row,
            text="Save TikTok Settings",
            width=180,
            height=36,
            fg_color=BTN_PRIMARY,
            hover_color=BTN_PRIMARY_HOVER,
            font=ctk.CTkFont(size=13, weight="bold"),
            command=self._save_api_settings,
        ).grid(row=0, column=0, padx=(0, 10))

        self._api_feedback = ctk.CTkLabel(
            btn_row, text="", text_color=TEXT_MUTED, font=ctk.CTkFont(size=12)
        )
        self._api_feedback.grid(row=0, column=1, sticky="w")

    def _add_field(
        self,
        parent: ctk.CTkFrame,
        row: int,
        col: int,
        label: str,
        var: tk.StringVar,
        *,
        colspan: int = 1,
        show: str = "",
    ) -> ctk.CTkEntry:
        wrap = ctk.CTkFrame(parent, fg_color="transparent")
        wrap.grid(row=row, column=col, columnspan=colspan, sticky="ew", padx=12, pady=5)
        wrap.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            wrap, text=label, text_color=TEXT_MUTED, font=ctk.CTkFont(size=12)
        ).grid(row=0, column=0, sticky="w", pady=(0, 3))
        entry = ctk.CTkEntry(
            wrap,
            textvariable=var,
            height=34,
            fg_color=BG_INPUT,
            border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY,
            show=show,
            font=ctk.CTkFont(size=13),
        )
        entry.grid(row=1, column=0, sticky="ew")
        return entry

    def _build_copy_tab(self, parent: ctk.CTkFrame) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(4, weight=1)

        bar = ctk.CTkFrame(parent, fg_color="transparent")
        bar.grid(row=0, column=0, sticky="ew", padx=12, pady=(8, 6))
        bar.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            bar, text="Clip:", text_color=TEXT_MUTED, font=ctk.CTkFont(size=12, weight="bold")
        ).grid(row=0, column=0, padx=(0, 8))

        self._clip_selector_var = tk.StringVar(value="")
        self._clip_selector = ctk.CTkOptionMenu(
            bar,
            variable=self._clip_selector_var,
            values=["(no clips yet)"],
            command=self._on_select_clip_copy,
            height=32,
            fg_color=BG_INPUT,
            button_color=BTN_SECONDARY,
            button_hover_color=BTN_SECONDARY_HOVER,
            dropdown_fg_color=BG_CARD,
        )
        self._clip_selector.grid(row=0, column=1, sticky="ew", padx=(0, 8))

        ctk.CTkButton(
            bar,
            text="Reload Clips",
            width=110,
            height=32,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            command=self._reload_clip_list,
        ).grid(row=0, column=2)

        self._copy_title_var = tk.StringVar(value="")
        self._copy_tags_var = tk.StringVar(value="")
        self._add_field(parent, 1, 0, "Generated Title (post_title)", self._copy_title_var)
        self._add_field(parent, 2, 0, "Generated Hashtags (space or comma separated)", self._copy_tags_var)

        desc_wrap = ctk.CTkFrame(parent, fg_color="transparent")
        desc_wrap.grid(row=3, column=0, sticky="ew", padx=12, pady=5)
        desc_wrap.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            desc_wrap, text="Generated Description", text_color=TEXT_MUTED, font=ctk.CTkFont(size=12)
        ).grid(row=0, column=0, sticky="w", pady=(0, 3))
        self._copy_desc_box = ctk.CTkTextbox(
            desc_wrap,
            height=90,
            fg_color=BG_INPUT,
            border_width=1,
            border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY,
            wrap="word",
            font=ctk.CTkFont(size=13),
        )
        self._copy_desc_box.grid(row=1, column=0, sticky="ew")

        foot = ctk.CTkFrame(parent, fg_color="transparent")
        foot.grid(row=4, column=0, sticky="new", padx=12, pady=(8, 8))
        foot.grid_columnconfigure(3, weight=1)

        ctk.CTkButton(
            foot,
            text="Save Clip Copy",
            width=140,
            height=34,
            fg_color=BTN_PRIMARY,
            hover_color=BTN_PRIMARY_HOVER,
            font=ctk.CTkFont(size=13, weight="bold"),
            command=self._save_selected_clip_copy,
        ).grid(row=0, column=0, padx=(0, 8))

        ctk.CTkButton(
            foot,
            text="Auto-Regenerate Copy",
            width=165,
            height=34,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=12),
            command=self._regenerate_selected_clip_copy,
        ).grid(row=0, column=1, padx=(0, 8))

        ctk.CTkButton(
            foot,
            text="Regenerate All Clips",
            width=160,
            height=34,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=12),
            command=self._regenerate_all_clips_copy,
        ).grid(row=0, column=2, padx=(0, 10))

        self._copy_feedback = ctk.CTkLabel(
            foot, text="", text_color=TEXT_MUTED, font=ctk.CTkFont(size=12)
        )
        self._copy_feedback.grid(row=0, column=3, sticky="w")

        self._clip_records: dict[str, dict] = {}
        self._regen_seed: int = 0

    def _save_api_settings(self) -> bool:
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            tcfg = cfg.setdefault("tiktok", {})
            tcfg["client_key"] = self._client_key_var.get().strip()
            tcfg["client_secret"] = self._client_secret_var.get().strip()
            tcfg["redirect_uri"] = (
                self._redirect_uri_var.get().strip() or "http://127.0.0.1:8765/callback/"
            )
            tcfg["post_mode"] = self._post_mode_var.get().strip() or "direct"
            tcfg["privacy_level"] = self._privacy_var.get().strip() or "PUBLIC_TO_EVERYONE"
            tcfg["auto_fallback_self_only"] = bool(self._fallback_self_var.get())
            tcfg["censor_profanity_in_caption"] = bool(self._censor_var.get())
            raw_tags = [
                t.strip().lstrip("#")
                for t in re.split(r"[\s,;]+", self._default_tags_var.get())
                if t.strip().lstrip("#")
            ]
            if raw_tags:
                tcfg["default_hashtags"] = raw_tags
            CONFIG_PATH.write_text(
                json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
            self._api_feedback.configure(text="Saved to config.json ✓", text_color="#34d399")
            self._app._append_log("[gui] Saved TikTok settings to config.json\n")
            return True
        except Exception as exc:
            self._api_feedback.configure(text=f"Error: {exc}", text_color="#f87171")
            return False

    def _on_connect_oauth(self) -> None:
        if not self._save_api_settings():
            return
        self._app.start_tiktok_connect()

    def _on_disconnect(self) -> None:
        cfg = self._app._load_config()
        ws = self._app._workspace_dir()
        removed = tiktok.disconnect_account(ws, cfg)
        self._app._append_log(
            "[gui] Disconnected TikTok account.\n"
            if removed
            else "[gui] No TikTok account was connected.\n"
        )
        self.refresh_state()
        self._app._refresh_tiktok_badge()

    def refresh_state(self) -> None:
        cfg = self._app._load_config()
        ws = self._app._workspace_dir()
        acc = tiktok.get_account_status(ws, cfg, verify_remote=False)
        if acc is None:
            self._acc_badge.configure(
                text="  ●  Not connected  ", fg_color="#232938", text_color="#94a3b8"
            )
            self._acc_detail.configure(text="Link your TikTok account via OAuth 2.0 to enable posting.")
        elif acc.refresh_expires_at > 0 and acc.refresh_expires_at <= time.time():
            self._acc_badge.configure(
                text=f"  ●  Expired: {acc.label}  ", fg_color="#78350f", text_color="#fbbf24"
            )
            self._acc_detail.configure(text="Refresh token expired — click 'Connect via Browser (OAuth)' to reconnect.")
        else:
            self._acc_badge.configure(
                text=f"  ●  Connected: {acc.label}  ", fg_color="#064e3b", text_color="#34d399"
            )
            priv = ", ".join(acc.privacy_options) if acc.privacy_options else "default"
            self._acc_detail.configure(text=f"Connected  |  Allowed privacy: {priv}")
        self._refresh_queue_tab(only_if_changed=False)
        self._reload_clip_list()

    def _reload_clip_list(self) -> None:
        cfg = self._app._load_config()
        ws = self._app._workspace_dir()
        out = self._app._output_dir()
        lang = self._app.lang_var.get() or cfg.get("whisper", {}).get("language", "en")
        self._clip_records.clear()

        def _load_from_ws(target_ws: Path, stem_prefix: str = "") -> None:
            c_path = target_ws / "clips.json"
            t_path = target_ws / "transcript.txt"
            if not (c_path.exists() and t_path.exists()):
                return
            try:
                segs = clip_finder.load_segments(t_path)
                clips = clip_finder.read_clips(
                    c_path, segs, cfg.get("clips", {}), tcfg=cfg.get("tiktok", {}), lang=lang
                )
                clean_pref = stem_prefix.strip().strip("_")
                for i, c in enumerate(clips, 1):
                    stem = f"{clean_pref}_{i:02d}_{c['title']}" if clean_pref else f"{i:02d}_{c['title']}"
                    post_json = out / f"{stem}.post.json"
                    if post_json.exists():
                        try:
                            saved = json.loads(post_json.read_text(encoding="utf-8"))
                            for k in ("post_title", "description", "hashtags"):
                                if saved.get(k):
                                    c[k] = saved[k]
                        except (OSError, ValueError):
                            pass
                    w_text = " ".join(
                        t for s, e, t in segs
                        if e > clip_finder.parse_hms(c["start"]) and s < clip_finder.parse_hms(c["end"])
                    )
                    self._clip_records[stem] = {
                        "index": i,
                        "stem": stem,
                        "clip": c,
                        "window_text": w_text,
                        "workspace": target_ws,
                        "stem_prefix": clean_pref,
                    }
            except Exception:
                pass

        # 1. Single-video root workspace clips
        _load_from_ws(ws, "")

        # 2. Batch per-video workspaces under workspace/batch/<key>/
        batch_root = ws / "batch"
        if batch_root.is_dir():
            batch_entries: list[tuple[int, str, Path, str]] = []
            for bdir in batch_root.iterdir():
                if not bdir.is_dir():
                    continue
                b_idx = 9999
                b_pref = ""
                meta_file = bdir / ".batch_meta.json"
                if meta_file.exists():
                    try:
                        bmeta = json.loads(meta_file.read_text(encoding="utf-8"))
                        b_idx = int(bmeta.get("batch_index", 9999))
                        b_pref = str(bmeta.get("stem_prefix", ""))
                    except (OSError, ValueError, TypeError):
                        pass
                batch_entries.append((b_idx, bdir.name, bdir, b_pref))
            for _, _, bdir, b_pref in sorted(batch_entries, key=lambda x: (x[0], x[1])):
                if b_pref:
                    _load_from_ws(bdir, b_pref)

        # 3. Any rendered .post.json sidecars in output/ (including batch-prefixed clips without cached workspace)
        if out.is_dir():
            for post_json in sorted(out.glob("*.post.json")):
                stem = post_json.name.removesuffix(".post.json")
                if stem in self._clip_records:
                    continue
                try:
                    saved = json.loads(post_json.read_text(encoding="utf-8"))
                    if not isinstance(saved, dict):
                        continue
                    raw_title = str(saved.get("title") or re.sub(r"^(?:v\d+_[a-zA-Z0-9_-]+_)?\d+_", "", stem))
                    c = {
                        "title": raw_title,
                        "start": "00:00:00",
                        "end": "00:00:30",
                        "hook": str(saved.get("hook") or raw_title.replace("_", " ")),
                        "post_title": str(saved.get("post_title") or ""),
                        "description": str(saved.get("description") or ""),
                        "hashtags": saved.get("hashtags") or [],
                    }
                    clip_finder.enrich_clip_social(c, c["hook"], tcfg=cfg.get("tiktok", {}), lang=lang)
                    self._clip_records[stem] = {
                        "index": 0,
                        "stem": stem,
                        "clip": c,
                        "window_text": f"{c['hook']}. {c['post_title']}".strip(),
                        "workspace": None,
                        "stem_prefix": "",
                    }
                except Exception:
                    pass

        keys = list(self._clip_records.keys())
        if not keys:
            self._clip_selector.configure(values=["(no clips yet)"])
            self._clip_selector_var.set("(no clips yet)")
            self._copy_title_var.set("")
            self._copy_tags_var.set("")
            self._copy_desc_box.delete("1.0", "end")
            return

        cur = self._clip_selector_var.get()
        selected = cur if cur in self._clip_records else keys[0]
        self._clip_selector.configure(values=keys)
        self._clip_selector_var.set(selected)
        self._on_select_clip_copy(selected)

    def _on_select_clip_copy(self, stem: str) -> None:
        rec = self._clip_records.get(stem)
        if not rec:
            return
        c = rec["clip"]
        self._copy_title_var.set(str(c.get("post_title") or ""))
        tags = clip_finder.normalize_hashtags(c.get("hashtags"), max_tags=12)
        self._copy_tags_var.set(" ".join(tags))
        self._copy_desc_box.delete("1.0", "end")
        self._copy_desc_box.insert("1.0", str(c.get("description") or ""))
        self._copy_feedback.configure(text="")

    def _regenerate_selected_clip_copy(self) -> None:
        stem = self._clip_selector_var.get()
        rec = self._clip_records.get(stem)
        if not rec:
            return
        self._regen_seed += 1
        cfg = self._app._load_config()
        rec_ws: Path = rec.get("workspace") or self._app._workspace_dir()
        lang = self._app.lang_var.get() or cfg.get("whisper", {}).get("language", "en")
        transcript_path = rec_ws / "transcript.txt"
        segs = clip_finder.load_segments(transcript_path) if (rec.get("workspace") and transcript_path.exists()) else None
        profile = (
            clip_finder.load_audio_profile(rec_ws / "audio.wav", cfg.get("auto", {}))
            if rec.get("workspace")
            else None
        )
        tagger = clip_finder.make_tagger(profile, cfg.get("auto", {}))

        # Build full batch with sibling clips first so the selected clip gets copy distinct from every sibling
        ordered_stems = [k for k in self._clip_records if k != stem] + [stem]
        batch = []
        for k in ordered_stems:
            entry = dict(self._clip_records[k]["clip"])
            entry.setdefault("start", "00:00:00")
            entry.setdefault("end", "00:00:30")
            if k == stem:
                entry.pop("post_title", None)
                entry.pop("description", None)
                entry.pop("hashtags", None)
                entry["_window_text"] = rec.get("window_text", "")
            batch.append(entry)

        clip_finder.enrich_clips_social_batch(
            batch,
            segs,
            tcfg=cfg.get("tiktok", {}),
            lang=lang,
            tagger=tagger,
            overwrite=False,
            diversify_existing=True,
            variant_seed=self._regen_seed,
        )
        updated_clip = batch[-1]
        c = rec["clip"]
        c["post_title"] = updated_clip["post_title"]
        c["description"] = updated_clip["description"]
        c["hashtags"] = updated_clip["hashtags"]
        self._on_select_clip_copy(stem)
        self._copy_feedback.configure(text="Regenerated distinct copy ✓ (click Save to persist)", text_color="#60a5fa")

    def _regenerate_all_clips_copy(self) -> None:
        if not self._clip_records:
            return
        self._regen_seed += 1
        seed = self._regen_seed
        cfg = self._app._load_config()
        out = self._app._output_dir()
        lang = self._app.lang_var.get() or cfg.get("whisper", {}).get("language", "en")
        ws_targets: list[tuple[Path, str]] = []
        seen_ws: set[tuple[str, str]] = set()
        standalone_stems: list[str] = []
        for stem_k, rec_k in self._clip_records.items():
            r_ws = rec_k.get("workspace")
            r_pref = str(rec_k.get("stem_prefix") or "")
            if r_ws is not None and (r_ws / "clips.json").exists() and (r_ws / "transcript.txt").exists():
                key = (str(r_ws), r_pref)
                if key not in seen_ws:
                    seen_ws.add(key)
                    ws_targets.append((r_ws, r_pref))
            else:
                standalone_stems.append(stem_k)
        self._copy_feedback.configure(text="Generating distinct copy for all clips...", text_color="#60a5fa")

        def _worker() -> None:
            try:
                for target_ws, target_pref in ws_targets:
                    renderer.render_post_copy(
                        target_ws, out, cfg, lang=lang, variant_seed=seed, stem_prefix=target_pref
                    )
                if standalone_stems:
                    batch = []
                    for sk in standalone_stems:
                        rk = self._clip_records[sk]
                        entry = dict(rk["clip"])
                        entry.setdefault("start", "00:00:00")
                        entry.setdefault("end", "00:00:30")
                        entry["_window_text"] = rk.get("window_text", "")
                        batch.append(entry)
                    clip_finder.enrich_clips_social_batch(
                        batch, None, tcfg=cfg.get("tiktok", {}), lang=lang, overwrite=True, variant_seed=seed
                    )
                    out.mkdir(parents=True, exist_ok=True)
                    for sk, updated_c in zip(standalone_stems, batch):
                        renderer.write_post_files(out, sk, updated_c)
                err_msg = ""
            except Exception as exc:
                err_msg = str(exc)

            def _done() -> None:
                if not self.winfo_exists():
                    return
                if err_msg:
                    self._copy_feedback.configure(text=f"Error: {err_msg}", text_color="#f87171")
                    return
                self._reload_clip_list()
                self._copy_feedback.configure(
                    text=f"Regenerated & saved all {len(self._clip_records)} clips ✓",
                    text_color="#34d399",
                )

            self.after(0, _done)

        threading.Thread(target=_worker, daemon=True).start()

    def _save_selected_clip_copy(self) -> None:
        stem = self._clip_selector_var.get()
        rec = self._clip_records.get(stem)
        if not rec:
            return
        out = self._app._output_dir()
        out.mkdir(parents=True, exist_ok=True)
        c = rec["clip"]
        c["post_title"] = " ".join(self._copy_title_var.get().split()).strip()
        c["description"] = " ".join(self._copy_desc_box.get("1.0", "end").split()).strip()
        c["hashtags"] = clip_finder.normalize_hashtags(self._copy_tags_var.get(), max_tags=12)
        renderer.write_post_files(out, stem, c)

        # Also update clips.json in the clip's workspace (root or batch subfolder) if matching index exists
        rec_ws: Path | None = rec.get("workspace")
        if rec_ws is not None and rec.get("index", 0) >= 1:
            clips_path = rec_ws / "clips.json"
            if clips_path.exists():
                try:
                    raw_list = json.loads(clips_path.read_text(encoding="utf-8"))
                    idx = int(rec["index"]) - 1
                    if isinstance(raw_list, list) and 0 <= idx < len(raw_list):
                        raw_list[idx]["post_title"] = c["post_title"]
                        raw_list[idx]["description"] = c["description"]
                        raw_list[idx]["hashtags"] = c["hashtags"]
                        clips_path.write_text(
                            json.dumps(raw_list, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
                        )
                except Exception:
                    pass
        # Also update any pending queue item for this clip stem so scheduled posts use the edited copy
        ws = self._app._workspace_dir()
        target_file = f"{stem}.mp4"

        def _sync_pending_copy(qd: dict) -> None:
            new_cap = clip_finder.compose_tiktok_caption(c)
            for e in qd["schedule"]:
                if e.get("status") == "pending" and e.get("file") == target_file:
                    e["post_title"] = c["post_title"]
                    e["description"] = c["description"]
                    e["hashtags"] = list(c["hashtags"])
                    e["caption"] = new_cap

        try:
            tiktok.mutate_queue(ws, _sync_pending_copy, output=out, tcfg=self._app._load_config().get("tiktok", {}))
        except Exception:
            pass

        caption_len = len(clip_finder.compose_tiktok_caption(c).encode("utf-16-le")) // 2
        self._copy_feedback.configure(
            text=f"Saved {stem}.post.json & .txt ({caption_len}/2200 chars) ✓",
            text_color="#34d399",
        )
        self._refresh_queue_tab(only_if_changed=False)


@dataclass
class _WorkspaceReviewSession:
    target: review_utils.WorkspaceTarget
    clips: list[dict]
    words: list[dict]
    orig_clips_json: str
    orig_words: list[dict]
    source_path: Path
    video_duration: float | None = None
    has_words_backup: bool = False
    selected_idx: int = 0
    pending_global_replaces: list[tuple[str, str, bool, bool]] = field(default_factory=list)

    def is_dirty(self) -> bool:
        if self.pending_global_replaces:
            return True
        cur_clips_json = json.dumps(self.clips, sort_keys=True, ensure_ascii=False)
        if cur_clips_json != self.orig_clips_json:
            return True
        return self.words != self.orig_words


class GlobalReplaceDialog(ctk.CTkToplevel):
    """Modal dialog for Find & Replace across words.json, transcript.txt, and clip metadata."""

    def __init__(
        self,
        parent: ClipReviewWindow,
        initial_find: str = "",
    ) -> None:
        super().__init__(parent, fg_color=BG_ROOT)
        self.title("Global Find & Replace")
        self.geometry("480x325")
        self.resizable(False, False)
        self.transient(parent)

        self._parent = parent
        self.find_var = tk.StringVar(value=initial_find.strip())
        self.replace_var = tk.StringVar(value="")
        self.match_case_var = tk.BooleanVar(value=False)
        self.whole_word_var = tk.BooleanVar(value=True)

        self.grid_columnconfigure(0, weight=1)

        card = ctk.CTkFrame(
            self, fg_color=BG_CARD, corner_radius=10, border_width=1, border_color=BORDER_SUBTLE
        )
        card.grid(row=0, column=0, sticky="nsew", padx=14, pady=14)
        card.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            card,
            text="Fix Recurring Whisper Typo Across Full Transcript",
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(size=14, weight="bold"),
        ).grid(row=0, column=0, columnspan=2, sticky="w", padx=14, pady=(12, 4))

        ctk.CTkLabel(
            card,
            text="Updates spoken words (words.json), transcript.txt lines, and clip titles/descriptions/hashtags.",
            text_color=TEXT_MUTED,
            wraplength=430,
            justify="left",
            font=ctk.CTkFont(size=11),
        ).grid(row=1, column=0, columnspan=2, sticky="w", padx=14, pady=(0, 10))

        ctk.CTkLabel(
            card, text="Find:", text_color=TEXT_PRIMARY, font=ctk.CTkFont(size=12, weight="bold")
        ).grid(row=2, column=0, sticky="w", padx=(14, 8), pady=6)
        self._find_entry = ctk.CTkEntry(
            card,
            textvariable=self.find_var,
            height=32,
            fg_color=BG_INPUT,
            border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY,
            placeholder_text="e.g. medical distribs",
        )
        self._find_entry.grid(row=2, column=1, sticky="ew", padx=(0, 14), pady=6)

        ctk.CTkLabel(
            card, text="Replace:", text_color=TEXT_PRIMARY, font=ctk.CTkFont(size=12, weight="bold")
        ).grid(row=3, column=0, sticky="w", padx=(14, 8), pady=6)
        self._replace_entry = ctk.CTkEntry(
            card,
            textvariable=self.replace_var,
            height=32,
            fg_color=BG_INPUT,
            border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY,
            placeholder_text="e.g. medical care",
        )
        self._replace_entry.grid(row=3, column=1, sticky="ew", padx=(0, 14), pady=6)

        opts = ctk.CTkFrame(card, fg_color="transparent")
        opts.grid(row=4, column=0, columnspan=2, sticky="w", padx=14, pady=(6, 10))
        ctk.CTkCheckBox(
            opts,
            text="Whole word / phrase",
            variable=self.whole_word_var,
            checkbox_width=18,
            checkbox_height=18,
            border_color=BORDER_INPUT,
            fg_color=BTN_PRIMARY,
            hover_color=BTN_PRIMARY_HOVER,
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=12),
        ).grid(row=0, column=0, padx=(0, 18))
        ctk.CTkCheckBox(
            opts,
            text="Match case",
            variable=self.match_case_var,
            checkbox_width=18,
            checkbox_height=18,
            border_color=BORDER_INPUT,
            fg_color=BTN_PRIMARY,
            hover_color=BTN_PRIMARY_HOVER,
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=12),
        ).grid(row=0, column=1)

        btns = ctk.CTkFrame(card, fg_color="transparent")
        btns.grid(row=5, column=0, columnspan=2, sticky="e", padx=14, pady=(6, 14))
        ctk.CTkButton(
            btns,
            text="Cancel",
            width=94,
            height=32,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            command=self.destroy,
        ).grid(row=0, column=0, padx=(0, 8))
        ctk.CTkButton(
            btns,
            text="Replace All",
            width=120,
            height=32,
            fg_color=BTN_PRIMARY,
            hover_color=BTN_PRIMARY_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_apply,
        ).grid(row=0, column=1)

        self._find_entry.bind("<Return>", lambda _e: self._on_apply())
        self._replace_entry.bind("<Return>", lambda _e: self._on_apply())
        self.after(80, self._focus_initial)

    def _focus_initial(self) -> None:
        if not self.winfo_exists():
            return
        self.lift()
        if self.find_var.get().strip():
            self._replace_entry.focus_set()
        else:
            self._find_entry.focus_set()

    def _on_apply(self) -> None:
        needle = self.find_var.get().strip()
        if not needle:
            messagebox.showwarning("Find & Replace", "Please enter text to find.", parent=self)
            return
        self._parent.apply_global_replace(
            needle,
            self.replace_var.get(),
            match_case=self.match_case_var.get(),
            whole_word=self.whole_word_var.get(),
        )
        self.destroy()


class ClipReviewWindow(ctk.CTkToplevel):
    """Interactive Clip Review & Transcript Correction Studio."""

    THUMB_SIZE = (232, 130)

    def __init__(
        self,
        app: AutoClipperApp,
        targets: list[review_utils.WorkspaceTarget],
        *,
        continue_pipeline: bool = False,
    ) -> None:
        super().__init__(app, fg_color=BG_ROOT)
        self._app = app
        self._continue_pipeline = continue_pipeline
        self.title("Auto-Clipper — Clip Review & Transcript Correction Studio")
        self.geometry("1290x880")
        self.minsize(1040, 720)

        self._targets: list[review_utils.WorkspaceTarget] = list(targets)
        self._target_by_label: dict[str, review_utils.WorkspaceTarget] = {
            t.label: t for t in self._targets
        }
        self._sessions: dict[Path, _WorkspaceReviewSession] = {}
        self._active_target: review_utils.WorkspaceTarget | None = None

        self._loading_inspector = False
        self._loaded_clip_bounds: tuple[float, float] | None = None
        self._loaded_transcript_text: str = ""
        self._regen_seed = 0

        self._thumb_req_id = 0
        self._thumb_debounce_id: str | None = None
        self._thumb_images: list[ctk.CTkImage | None] = [None, None, None]
        self._preview_handle: review_utils.PreviewHandle | None = None
        self._preview_poll_id: str | None = None
        self._replace_dialog: GlobalReplaceDialog | None = None

        # Tk variables for inspector
        self.ws_selector_var = tk.StringVar(value=self._targets[0].label if self._targets else "")
        default_min_q = f"{self._app.min_score_var.get():.1f}"
        self.reject_threshold_var = tk.StringVar(value=default_min_q)

        self.start_var = tk.StringVar(value="")
        self.end_var = tk.StringVar(value="")
        self.slug_var = tk.StringVar(value="")
        self.cover_var = tk.StringVar(value="")
        self.hook_var = tk.StringVar(value="")
        self.post_title_var = tk.StringVar(value="")
        self.hashtags_var = tk.StringVar(value="")

        self._clip_row_widgets: list[dict] = []

        self._build_layout()
        if self._targets:
            self._activate_target(self._targets[0])

        self.protocol("WM_DELETE_WINDOW", self._on_cancel)
        self.after(80, self._bring_to_front)
        self._schedule_preview_poll()

    def _bring_to_front(self) -> None:
        if self.winfo_exists():
            self.lift()
            self.focus_force()

    def reconfigure_mode(
        self, targets: list[review_utils.WorkspaceTarget], *, continue_pipeline: bool
    ) -> None:
        """Refresh workspace targets and render button label when re-opening an existing window."""
        self._continue_pipeline = continue_pipeline
        render_text = (
            "▶  Save & Continue to Render"
            if self._continue_pipeline
            else "▶  Save & Render Approved Clips"
        )
        self._save_render_btn.configure(text=render_text)
        if targets:
            self._targets = list(targets)
            self._target_by_label = {t.label: t for t in self._targets}
            labels = [t.label for t in self._targets]
            self._ws_menu.configure(values=labels)
            if self._active_target is None or self._active_target.label not in self._target_by_label:
                self.ws_selector_var.set(labels[0])
                self._activate_target(self._targets[0])

    # ------------------------------------------------------------------ UI construction
    def _build_layout(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        # 1. Top Workspace / Header Bar
        top_bar = ctk.CTkFrame(
            self, fg_color=BG_CARD, corner_radius=10, border_width=1, border_color=BORDER_SUBTLE
        )
        top_bar.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 8))
        top_bar.grid_columnconfigure(1, weight=1)

        title_col = ctk.CTkFrame(top_bar, fg_color="transparent")
        title_col.grid(row=0, column=0, sticky="w", padx=14, pady=10)
        ctk.CTkLabel(
            title_col,
            text="Clip Review & Transcript Correction Studio",
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(size=16, weight="bold"),
        ).grid(row=0, column=0, sticky="w")
        self._summary_label = ctk.CTkLabel(
            title_col,
            text="",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=12),
        )
        self._summary_label.grid(row=1, column=0, sticky="w")

        ws_box = ctk.CTkFrame(top_bar, fg_color="transparent")
        ws_box.grid(row=0, column=2, sticky="e", padx=14, pady=10)
        ctk.CTkLabel(
            ws_box,
            text="VIDEO / WORKSPACE:",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11, weight="bold"),
        ).grid(row=0, column=0, padx=(0, 8))

        ws_labels = [t.label for t in self._targets] or ["No workspace"]
        self._ws_menu = ctk.CTkOptionMenu(
            ws_box,
            variable=self.ws_selector_var,
            values=ws_labels,
            width=340,
            height=32,
            fg_color=BG_INPUT,
            button_color=BTN_SECONDARY,
            button_hover_color=BTN_SECONDARY_HOVER,
            dropdown_fg_color=BG_CARD,
            dropdown_hover_color=BTN_SECONDARY_HOVER,
            text_color=TEXT_PRIMARY,
            command=self._on_switch_workspace_label,
        )
        self._ws_menu.grid(row=0, column=1, padx=(0, 8))

        ctk.CTkButton(
            ws_box,
            text="↻ Reload",
            width=86,
            height=32,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=12),
            command=self._on_reload_workspace,
        ).grid(row=0, column=2)

        # 2. Main Split Body: Left Clip List + Right Clip Inspector
        body = ctk.CTkFrame(self, fg_color="transparent")
        body.grid(row=1, column=0, sticky="nsew", padx=14, pady=0)
        body.grid_columnconfigure(0, weight=0, minsize=380)
        body.grid_columnconfigure(1, weight=1)
        body.grid_rowconfigure(0, weight=1)

        self._build_left_panel(body)
        self._build_right_panel(body)

        # 3. Bottom Action Bar
        bottom = ctk.CTkFrame(
            self, fg_color=BG_CARD, corner_radius=10, border_width=1, border_color=BORDER_SUBTLE
        )
        bottom.grid(row=2, column=0, sticky="ew", padx=14, pady=(8, 12))
        bottom.grid_columnconfigure(0, weight=1)

        self._feedback_label = ctk.CTkLabel(
            bottom,
            text="Review clips, fix Whisper subtitle typos, and render only approved moments.",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=12),
        )
        self._feedback_label.grid(row=0, column=0, sticky="w", padx=14, pady=10)

        act_box = ctk.CTkFrame(bottom, fg_color="transparent")
        act_box.grid(row=0, column=1, sticky="e", padx=14, pady=10)

        ctk.CTkButton(
            act_box,
            text="Cancel",
            width=96,
            height=36,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=13),
            command=self._on_cancel,
        ).grid(row=0, column=0, padx=(0, 8))

        ctk.CTkButton(
            act_box,
            text="Save Changes",
            width=136,
            height=36,
            fg_color=BTN_TEAL,
            hover_color=BTN_TEAL_HOVER,
            font=ctk.CTkFont(size=13, weight="bold"),
            command=self._on_save_only,
        ).grid(row=0, column=1, padx=(0, 8))

        render_text = (
            "▶  Save & Continue to Render"
            if self._continue_pipeline
            else "▶  Save & Render Approved Clips"
        )
        self._save_render_btn = ctk.CTkButton(
            act_box,
            text=render_text,
            width=236,
            height=36,
            fg_color=BTN_PRIMARY,
            hover_color=BTN_PRIMARY_HOVER,
            font=ctk.CTkFont(size=13, weight="bold"),
            command=self._on_save_and_render,
        )
        self._save_render_btn.grid(row=0, column=2)

    def _build_left_panel(self, parent: ctk.CTkFrame) -> None:
        left = ctk.CTkFrame(
            parent,
            fg_color=BG_CARD,
            corner_radius=10,
            border_width=1,
            border_color=BORDER_SUBTLE,
            width=385,
        )
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        left.grid_propagate(False)
        left.grid_columnconfigure(0, weight=1)
        left.grid_rowconfigure(1, weight=1)

        hdr = ctk.CTkFrame(left, fg_color="transparent")
        hdr.grid(row=0, column=0, sticky="ew", padx=12, pady=(10, 4))
        hdr.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            hdr,
            text="DETECTED CLIPS",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11, weight="bold"),
        ).grid(row=0, column=0, sticky="w")
        self._left_count_badge = ctk.CTkLabel(
            hdr,
            text="0 clips",
            fg_color="#232938",
            text_color=TEXT_MUTED,
            corner_radius=6,
            padx=8,
            pady=2,
            font=ctk.CTkFont(size=11, weight="bold"),
        )
        self._left_count_badge.grid(row=0, column=1, sticky="e")

        self._clip_list_scroll = ctk.CTkScrollableFrame(
            left,
            fg_color=BG_CONSOLE,
            corner_radius=8,
            border_width=1,
            border_color=BORDER_SUBTLE,
        )
        self._clip_list_scroll.grid(row=1, column=0, sticky="nsew", padx=10, pady=4)
        self._clip_list_scroll.grid_columnconfigure(0, weight=1)

        bulk = ctk.CTkFrame(left, fg_color="transparent")
        bulk.grid(row=2, column=0, sticky="ew", padx=10, pady=(4, 10))
        bulk.grid_columnconfigure(0, weight=1)
        bulk.grid_columnconfigure(1, weight=0)
        bulk.grid_columnconfigure(2, weight=0)
        bulk.grid_columnconfigure(3, weight=1)

        ctk.CTkButton(
            bulk,
            text="Approve All",
            height=30,
            width=92,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=12),
            command=self._on_approve_all,
        ).grid(row=0, column=0, sticky="ew", padx=(0, 4))

        ctk.CTkButton(
            bulk,
            text="Reject <",
            height=30,
            width=74,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=12),
            command=self._on_reject_below_score,
        ).grid(row=0, column=1, padx=(2, 2))

        ctk.CTkEntry(
            bulk,
            textvariable=self.reject_threshold_var,
            width=48,
            height=30,
            justify="center",
            fg_color=BG_INPUT,
            border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(size=12),
        ).grid(row=0, column=2, padx=(0, 4))

        ctk.CTkButton(
            bulk,
            text="Delete Rejected",
            height=30,
            width=112,
            fg_color="#3b1820",
            hover_color=BTN_DANGER_HOVER,
            border_width=1,
            border_color="#7f1d1d",
            text_color="#fca5a5",
            font=ctk.CTkFont(size=12),
            command=self._on_delete_rejected,
        ).grid(row=0, column=3, sticky="ew", padx=(2, 0))

    def _build_right_panel(self, parent: ctk.CTkFrame) -> None:
        right_card = ctk.CTkFrame(
            parent, fg_color=BG_CARD, corner_radius=10, border_width=1, border_color=BORDER_SUBTLE
        )
        right_card.grid(row=0, column=1, sticky="nsew")
        right_card.grid_columnconfigure(0, weight=1)
        right_card.grid_rowconfigure(0, weight=1)

        insp = ctk.CTkScrollableFrame(right_card, fg_color="transparent")
        insp.grid(row=0, column=0, sticky="nsew", padx=6, pady=6)
        insp.grid_columnconfigure(0, weight=1)

        # --- Section A: Visual Frame Strip ---
        strip_card = ctk.CTkFrame(
            insp, fg_color=BG_CONSOLE, corner_radius=8, border_width=1, border_color=BORDER_SUBTLE
        )
        strip_card.grid(row=0, column=0, sticky="ew", padx=6, pady=(4, 8))
        for col in range(3):
            strip_card.grid_columnconfigure(col, weight=1)

        self._thumb_labels: list[ctk.CTkLabel] = []
        self._thumb_captions: list[ctk.CTkLabel] = []
        slot_titles = ("START FRAME", "MID FRAME", "END FRAME")
        for col, slot_name in enumerate(slot_titles):
            cell = ctk.CTkFrame(strip_card, fg_color=BG_INPUT, corner_radius=6)
            cell.grid(row=0, column=col, sticky="ew", padx=6, pady=8)
            cell.grid_columnconfigure(0, weight=1)

            img_lbl = ctk.CTkLabel(
                cell,
                text="No preview",
                width=self.THUMB_SIZE[0],
                height=self.THUMB_SIZE[1],
                fg_color=BG_INPUT,
                text_color=TEXT_DIM,
                font=ctk.CTkFont(size=11),
            )
            img_lbl.grid(row=0, column=0, padx=4, pady=(4, 2))
            cap_lbl = ctk.CTkLabel(
                cell,
                text=slot_name,
                text_color=TEXT_MUTED,
                font=ctk.CTkFont(family="DejaVu Sans Mono", size=11),
            )
            cap_lbl.grid(row=1, column=0, pady=(0, 4))
            self._thumb_labels.append(img_lbl)
            self._thumb_captions.append(cap_lbl)

        # --- Section B: Trim Controls & Segment Playback ---
        trim_card = ctk.CTkFrame(
            insp, fg_color=BG_CONSOLE, corner_radius=8, border_width=1, border_color=BORDER_SUBTLE
        )
        trim_card.grid(row=1, column=0, sticky="ew", padx=6, pady=(0, 8))
        trim_card.grid_columnconfigure(2, weight=1)

        # Start controls
        ctk.CTkLabel(
            trim_card,
            text="START:",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11, weight="bold"),
        ).grid(row=0, column=0, sticky="w", padx=(12, 6), pady=(10, 6))
        self._start_entry = ctk.CTkEntry(
            trim_card,
            textvariable=self.start_var,
            width=112,
            height=30,
            fg_color=BG_INPUT,
            border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family="DejaVu Sans Mono", size=12),
        )
        self._start_entry.grid(row=0, column=1, sticky="w", pady=(10, 6))
        self._start_entry.bind("<Return>", lambda _e: self._on_manual_timestamp_edit("start"))
        self._start_entry.bind("<FocusOut>", lambda _e: self._on_manual_timestamp_edit("start"))

        s_nudges = ctk.CTkFrame(trim_card, fg_color="transparent")
        s_nudges.grid(row=0, column=2, sticky="w", padx=8, pady=(10, 6))
        for col_i, (lbl, delta) in enumerate((("-2s", -2.0), ("-0.5s", -0.5), ("+0.5s", 0.5), ("+2s", 2.0))):
            ctk.CTkButton(
                s_nudges,
                text=lbl,
                width=50,
                height=28,
                fg_color=BTN_SECONDARY,
                hover_color=BTN_SECONDARY_HOVER,
                border_width=1,
                border_color=BORDER_INPUT,
                font=ctk.CTkFont(size=11),
                command=lambda d=delta: self._on_nudge("start", d),
            ).grid(row=0, column=col_i, padx=2)

        self._duration_badge = ctk.CTkLabel(
            trim_card,
            text="Duration: --",
            fg_color="#064e3b",
            text_color="#34d399",
            corner_radius=6,
            padx=10,
            pady=4,
            font=ctk.CTkFont(size=12, weight="bold"),
        )
        self._duration_badge.grid(row=0, column=3, sticky="e", padx=12, pady=(10, 6))

        # End controls
        ctk.CTkLabel(
            trim_card,
            text="END:",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11, weight="bold"),
        ).grid(row=1, column=0, sticky="w", padx=(12, 6), pady=(2, 10))
        self._end_entry = ctk.CTkEntry(
            trim_card,
            textvariable=self.end_var,
            width=112,
            height=30,
            fg_color=BG_INPUT,
            border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family="DejaVu Sans Mono", size=12),
        )
        self._end_entry.grid(row=1, column=1, sticky="w", pady=(2, 10))
        self._end_entry.bind("<Return>", lambda _e: self._on_manual_timestamp_edit("end"))
        self._end_entry.bind("<FocusOut>", lambda _e: self._on_manual_timestamp_edit("end"))

        e_nudges = ctk.CTkFrame(trim_card, fg_color="transparent")
        e_nudges.grid(row=1, column=2, sticky="w", padx=8, pady=(2, 10))
        for col_i, (lbl, delta) in enumerate((("-2s", -2.0), ("-0.5s", -0.5), ("+0.5s", 0.5), ("+2s", 2.0))):
            ctk.CTkButton(
                e_nudges,
                text=lbl,
                width=50,
                height=28,
                fg_color=BTN_SECONDARY,
                hover_color=BTN_SECONDARY_HOVER,
                border_width=1,
                border_color=BORDER_INPUT,
                font=ctk.CTkFont(size=11),
                command=lambda d=delta: self._on_nudge("end", d),
            ).grid(row=0, column=col_i, padx=2)

        self._play_btn = ctk.CTkButton(
            trim_card,
            text="▶  Play Segment (Audio+Video)",
            width=226,
            height=32,
            fg_color=BTN_TEAL,
            hover_color=BTN_TEAL_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_toggle_playback,
        )
        self._play_btn.grid(row=1, column=3, sticky="e", padx=12, pady=(2, 10))

        # --- Section C: Editable Subtitle Transcript Box ---
        sub_card = ctk.CTkFrame(
            insp, fg_color=BG_CONSOLE, corner_radius=8, border_width=1, border_color=BORDER_SUBTLE
        )
        sub_card.grid(row=2, column=0, sticky="ew", padx=6, pady=(0, 8))
        sub_card.grid_columnconfigure(0, weight=1)

        sub_hdr = ctk.CTkFrame(sub_card, fg_color="transparent")
        sub_hdr.grid(row=0, column=0, sticky="ew", padx=10, pady=(8, 4))
        sub_hdr.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            sub_hdr,
            text="SUBTITLE TRANSCRIPT (words.json → .ass)",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11, weight="bold"),
        ).grid(row=0, column=0, sticky="w")

        self._word_count_label = ctk.CTkLabel(
            sub_hdr,
            text="0 words",
            text_color=TEXT_DIM,
            font=ctk.CTkFont(size=11),
        )
        self._word_count_label.grid(row=0, column=1, padx=(0, 10))

        ctk.CTkButton(
            sub_hdr,
            text="Global Find & Replace...",
            height=28,
            width=160,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=11, weight="bold"),
            command=self._open_global_replace_dialog,
        ).grid(row=0, column=2, padx=(0, 6))

        self._regen_copy_btn = ctk.CTkButton(
            sub_hdr,
            text="↻ Regenerate Social Copy from Fixed Text",
            height=28,
            width=244,
            fg_color=BTN_REVIEW,
            hover_color=BTN_REVIEW_HOVER,
            font=ctk.CTkFont(size=11, weight="bold"),
            command=self._on_regenerate_social_from_text,
        )
        self._regen_copy_btn.grid(row=0, column=3)

        self._transcript_box = ctk.CTkTextbox(
            sub_card,
            height=108,
            fg_color=BG_INPUT,
            border_width=1,
            border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY,
            wrap="word",
            font=ctk.CTkFont(size=13),
        )
        self._transcript_box.grid(row=1, column=0, sticky="ew", padx=10, pady=(2, 4))
        self._transcript_box.bind("<KeyRelease>", self._on_transcript_key_release)
        self._transcript_box.bind("<FocusOut>", lambda _e: self._commit_current_inspector(commit_words=True))

        sub_foot = ctk.CTkFrame(sub_card, fg_color="transparent")
        sub_foot.grid(row=2, column=0, sticky="ew", padx=10, pady=(0, 8))
        sub_foot.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            sub_foot,
            text="Tip: 1-to-1 word edits keep exact word timestamps; split or merged words subdivide/merge spans smoothly.",
            text_color=TEXT_DIM,
            font=ctk.CTkFont(size=11),
        ).grid(row=0, column=0, sticky="w")
        self._revert_words_btn = ctk.CTkButton(
            sub_foot,
            text="Revert Transcript Backup",
            height=24,
            width=158,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=11),
            command=self._on_revert_words_backup,
        )
        self._revert_words_btn.grid(row=0, column=1, sticky="e")

        # --- Section D: Metadata Fields ---
        meta_card = ctk.CTkFrame(
            insp, fg_color=BG_CONSOLE, corner_radius=8, border_width=1, border_color=BORDER_SUBTLE
        )
        meta_card.grid(row=3, column=0, sticky="ew", padx=6, pady=(0, 6))
        meta_card.grid_columnconfigure(0, weight=1)
        meta_card.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            meta_card,
            text="CLIP & SOCIAL METADATA",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11, weight="bold"),
        ).grid(row=0, column=0, columnspan=2, sticky="w", padx=10, pady=(8, 4))

        # Row 1: Title (slug) + Cover Headline
        slug_cell = ctk.CTkFrame(meta_card, fg_color="transparent")
        slug_cell.grid(row=1, column=0, sticky="ew", padx=(10, 5), pady=3)
        slug_cell.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            slug_cell, text="Title (slug)", text_color=TEXT_MUTED, font=ctk.CTkFont(size=11)
        ).grid(row=0, column=0, sticky="w")
        slug_entry = ctk.CTkEntry(
            slug_cell,
            textvariable=self.slug_var,
            height=30,
            fg_color=BG_INPUT,
            border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family="DejaVu Sans Mono", size=12),
        )
        slug_entry.grid(row=1, column=0, sticky="ew")
        slug_entry.bind("<FocusOut>", lambda _e: self._on_metadata_changed(refresh_row=True))
        slug_entry.bind("<Return>", lambda _e: self._on_metadata_changed(refresh_row=True))

        cover_cell = ctk.CTkFrame(meta_card, fg_color="transparent")
        cover_cell.grid(row=1, column=1, sticky="ew", padx=(5, 10), pady=3)
        cover_cell.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            cover_cell, text="Cover Headline (2–6 words)", text_color=TEXT_MUTED, font=ctk.CTkFont(size=11)
        ).grid(row=0, column=0, sticky="w")
        cover_entry = ctk.CTkEntry(
            cover_cell,
            textvariable=self.cover_var,
            height=30,
            fg_color=BG_INPUT,
            border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY,
        )
        cover_entry.grid(row=1, column=0, sticky="ew")
        cover_entry.bind("<FocusOut>", lambda _e: self._on_metadata_changed())

        # Row 2: Hook + Post Title
        hook_cell = ctk.CTkFrame(meta_card, fg_color="transparent")
        hook_cell.grid(row=2, column=0, sticky="ew", padx=(10, 5), pady=3)
        hook_cell.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            hook_cell, text="Caption Hook", text_color=TEXT_MUTED, font=ctk.CTkFont(size=11)
        ).grid(row=0, column=0, sticky="w")
        hook_entry = ctk.CTkEntry(
            hook_cell,
            textvariable=self.hook_var,
            height=30,
            fg_color=BG_INPUT,
            border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY,
        )
        hook_entry.grid(row=1, column=0, sticky="ew")
        hook_entry.bind("<FocusOut>", lambda _e: self._on_metadata_changed())

        ptitle_cell = ctk.CTkFrame(meta_card, fg_color="transparent")
        ptitle_cell.grid(row=2, column=1, sticky="ew", padx=(5, 10), pady=3)
        ptitle_cell.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            ptitle_cell, text="Post Title (TikTok / Reels / Shorts)", text_color=TEXT_MUTED, font=ctk.CTkFont(size=11)
        ).grid(row=0, column=0, sticky="w")
        ptitle_entry = ctk.CTkEntry(
            ptitle_cell,
            textvariable=self.post_title_var,
            height=30,
            fg_color=BG_INPUT,
            border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY,
        )
        ptitle_entry.grid(row=1, column=0, sticky="ew")
        ptitle_entry.bind("<KeyRelease>", lambda _e: self._update_caption_counter())
        ptitle_entry.bind("<FocusOut>", lambda _e: self._on_metadata_changed())

        # Row 3: Description
        desc_cell = ctk.CTkFrame(meta_card, fg_color="transparent")
        desc_cell.grid(row=3, column=0, columnspan=2, sticky="ew", padx=10, pady=3)
        desc_cell.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            desc_cell, text="Description", text_color=TEXT_MUTED, font=ctk.CTkFont(size=11)
        ).grid(row=0, column=0, sticky="w")
        self._desc_box = ctk.CTkTextbox(
            desc_cell,
            height=64,
            fg_color=BG_INPUT,
            border_width=1,
            border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY,
            wrap="word",
            font=ctk.CTkFont(size=12),
        )
        self._desc_box.grid(row=1, column=0, sticky="ew")
        self._desc_box.bind("<KeyRelease>", lambda _e: self._update_caption_counter())
        self._desc_box.bind("<FocusOut>", lambda _e: self._on_metadata_changed())

        # Row 4: Hashtags
        tags_cell = ctk.CTkFrame(meta_card, fg_color="transparent")
        tags_cell.grid(row=4, column=0, columnspan=2, sticky="ew", padx=10, pady=(3, 10))
        tags_cell.grid_columnconfigure(0, weight=1)
        tags_hdr = ctk.CTkFrame(tags_cell, fg_color="transparent")
        tags_hdr.grid(row=0, column=0, sticky="ew")
        tags_hdr.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            tags_hdr, text="Hashtags", text_color=TEXT_MUTED, font=ctk.CTkFont(size=11)
        ).grid(row=0, column=0, sticky="w")
        self._caption_len_label = ctk.CTkLabel(
            tags_hdr, text="0 / 2200 chars", text_color=TEXT_DIM, font=ctk.CTkFont(size=11)
        )
        self._caption_len_label.grid(row=0, column=1, sticky="e")

        tags_entry = ctk.CTkEntry(
            tags_cell,
            textvariable=self.hashtags_var,
            height=30,
            fg_color=BG_INPUT,
            border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY,
        )
        tags_entry.grid(row=1, column=0, sticky="ew")
        tags_entry.bind("<KeyRelease>", lambda _e: self._update_caption_counter())
        tags_entry.bind("<FocusOut>", lambda _e: self._on_metadata_changed())

    # ------------------------------------------------------------------ session & workspace management
    def _current_session(self) -> _WorkspaceReviewSession | None:
        if self._active_target is None:
            return None
        return self._sessions.get(self._active_target.workspace.resolve())

    def _load_or_get_session(
        self, target: review_utils.WorkspaceTarget, *, force_reload: bool = False
    ) -> _WorkspaceReviewSession:
        key = target.workspace.resolve()
        if not force_reload and key in self._sessions:
            return self._sessions[key]
        cfg = self._app._load_config()
        lang = self._app.lang_var.get() or cfg.get("whisper", {}).get("language", "en")
        bundle = review_utils.load_review_bundle(target.workspace, cfg, lang=lang)
        vid_dur = review_utils.probe_video_duration(bundle.source_path) if bundle.source_path.exists() else None
        sess = _WorkspaceReviewSession(
            target=target,
            clips=copy.deepcopy(bundle.clips),
            words=copy.deepcopy(bundle.words),
            orig_clips_json=json.dumps(bundle.clips, sort_keys=True, ensure_ascii=False),
            orig_words=copy.deepcopy(bundle.words),
            source_path=bundle.source_path,
            video_duration=vid_dur,
            has_words_backup=bundle.has_words_backup,
            selected_idx=0 if bundle.clips else -1,
        )
        self._sessions[key] = sess
        return sess

    def _activate_target(self, target: review_utils.WorkspaceTarget, *, force_reload: bool = False) -> None:
        self._stop_playback()
        if self._active_target is not None and not force_reload:
            self._commit_current_inspector(commit_words=True)
        try:
            sess = self._load_or_get_session(target, force_reload=force_reload)
        except Exception as exc:
            messagebox.showerror("Load Workspace Failed", str(exc), parent=self)
            return
        self._active_target = target
        self.ws_selector_var.set(target.label)
        self._revert_words_btn.configure(state="normal" if sess.has_words_backup else "disabled")
        self._rebuild_clip_list()
        if sess.clips:
            idx = max(0, min(sess.selected_idx, len(sess.clips) - 1))
            self._select_clip(idx, commit_previous=False)
        else:
            self._clear_inspector_empty()
        self._refresh_summary_banner()

    def _on_switch_workspace_label(self, label: str) -> None:
        target = self._target_by_label.get(label)
        if target is None or target == self._active_target:
            return
        self._activate_target(target, force_reload=False)

    def _on_reload_workspace(self) -> None:
        if self._active_target is None:
            return
        self._commit_current_inspector(commit_words=True)
        sess = self._current_session()
        if sess is not None and sess.is_dirty():
            ok = messagebox.askyesno(
                "Discard Unsaved Edits?",
                "Reloading from disk will discard unsaved edits in this workspace. Continue?",
                parent=self,
            )
            if not ok:
                return
        self._activate_target(self._active_target, force_reload=True)
        self._set_feedback("Reloaded clips.json and words.json from disk.", TEXT_MUTED)

    def _refresh_summary_banner(self) -> None:
        sess = self._current_session()
        if sess is None:
            self._summary_label.configure(text="No workspace loaded")
            self._left_count_badge.configure(text="0 clips")
            return
        total = len(sess.clips)
        approved = sum(1 for c in sess.clips if c.get("enabled", True) is not False)
        src_status = "source.mp4 ready" if sess.source_path.exists() else "source.mp4 missing (media cache cleaned)"
        dirty_count = sum(1 for s in self._sessions.values() if s.is_dirty())
        dirty_tag = f"  •  {dirty_count} workspace(s) with unsaved edits" if dirty_count else ""
        self._summary_label.configure(
            text=f"{approved} / {total} approved  •  {len(sess.words)} words  •  {src_status}{dirty_tag}"
        )
        self._left_count_badge.configure(text=f"{approved}/{total} approved")

    # ------------------------------------------------------------------ clip list & bulk operations
    @staticmethod
    def _score_badge_colors(score: float | None) -> tuple[str, str]:
        if score is None:
            return ("#232938", TEXT_MUTED)
        if score >= 7.5:
            return ("#064e3b", "#34d399")
        if score >= 6.0:
            return ("#1e3a8a", "#60a5fa")
        return ("#78350f", "#fbbf24")

    def _rebuild_clip_list(self) -> None:
        for child in self._clip_list_scroll.winfo_children():
            child.destroy()
        self._clip_row_widgets.clear()

        sess = self._current_session()
        if sess is None or not sess.clips:
            ctk.CTkLabel(
                self._clip_list_scroll,
                text="No clips in this workspace.",
                text_color=TEXT_DIM,
                font=ctk.CTkFont(size=12),
            ).grid(row=0, column=0, pady=24)
            return

        cfg = self._app._load_config()
        ccfg = cfg.get("clips", {})
        min_s = float(ccfg.get("min_seconds", 15))
        max_s = float(ccfg.get("max_seconds", 60))

        for idx, clip in enumerate(sess.clips):
            enabled = clip.get("enabled", True) is not False
            is_sel = idx == sess.selected_idx
            row_card = ctk.CTkFrame(
                self._clip_list_scroll,
                fg_color="#1c2536" if is_sel else BG_CARD,
                corner_radius=8,
                border_width=2 if is_sel else 1,
                border_color=BTN_PRIMARY if is_sel else BORDER_SUBTLE,
            )
            row_card.grid(row=idx, column=0, sticky="ew", padx=4, pady=3)
            row_card.grid_columnconfigure(1, weight=1)

            chk_var = tk.BooleanVar(value=enabled)
            chk = ctk.CTkCheckBox(
                row_card,
                text="Approved" if enabled else "Skipped",
                variable=chk_var,
                width=86,
                checkbox_width=18,
                checkbox_height=18,
                fg_color=BTN_TEAL,
                hover_color=BTN_TEAL_HOVER,
                border_color=BORDER_INPUT,
                text_color="#34d399" if enabled else TEXT_DIM,
                font=ctk.CTkFont(size=11, weight="bold"),
            )
            chk.configure(command=lambda i=idx, v=chk_var: self._on_toggle_clip_enabled(i, v.get()))
            chk.grid(row=0, column=0, padx=(8, 4), pady=(7, 2), sticky="w")

            meta_right = ctk.CTkFrame(row_card, fg_color="transparent")
            meta_right.grid(row=0, column=1, sticky="e", padx=8, pady=(7, 2))

            t0, t1 = clip_finder.clip_bounds(clip, cfg)
            dur = max(0.0, t1 - t0)
            dur_ok = min_s <= dur <= max_s
            dur_lbl = ctk.CTkLabel(
                meta_right,
                text=f"{dur:.1f}s",
                text_color=TEXT_MUTED if dur_ok else "#f87171",
                font=ctk.CTkFont(family="DejaVu Sans Mono", size=11, weight="bold"),
            )
            dur_lbl.grid(row=0, column=0, padx=(0, 6))

            score_val = clip.get("score")
            s_bg, s_fg = self._score_badge_colors(score_val)
            score_txt = f"★ {float(score_val):.1f}" if score_val is not None else "—"
            score_lbl = ctk.CTkLabel(
                meta_right,
                text=score_txt,
                fg_color=s_bg,
                text_color=s_fg,
                corner_radius=5,
                padx=6,
                pady=1,
                font=ctk.CTkFont(size=11, weight="bold"),
            )
            score_lbl.grid(row=0, column=1)

            slug_txt = f"#{idx + 1:02d}  {clip.get('title', 'untitled')}"
            title_lbl = ctk.CTkLabel(
                row_card,
                text=slug_txt if len(slug_txt) <= 42 else f"{slug_txt[:39]}...",
                text_color=TEXT_PRIMARY if enabled else TEXT_DIM,
                anchor="w",
                font=ctk.CTkFont(family="DejaVu Sans Mono", size=12, weight="bold" if is_sel else "normal"),
            )
            title_lbl.grid(row=1, column=0, columnspan=2, sticky="ew", padx=10, pady=(0, 7))

            for widget in (row_card, meta_right, dur_lbl, score_lbl, title_lbl):
                widget.bind("<Button-1>", lambda _e, i=idx: self._select_clip(i, commit_previous=True))

            self._clip_row_widgets.append(
                {
                    "card": row_card,
                    "chk": chk,
                    "chk_var": chk_var,
                    "dur_lbl": dur_lbl,
                    "title_lbl": title_lbl,
                }
            )

    def _refresh_single_row(self, idx: int) -> None:
        sess = self._current_session()
        if sess is None or not (0 <= idx < len(self._clip_row_widgets)) or not (0 <= idx < len(sess.clips)):
            return
        cfg = self._app._load_config()
        ccfg = cfg.get("clips", {})
        min_s, max_s = float(ccfg.get("min_seconds", 15)), float(ccfg.get("max_seconds", 60))
        clip = sess.clips[idx]
        w = self._clip_row_widgets[idx]
        enabled = clip.get("enabled", True) is not False
        is_sel = idx == sess.selected_idx

        w["card"].configure(
            fg_color="#1c2536" if is_sel else BG_CARD,
            border_width=2 if is_sel else 1,
            border_color=BTN_PRIMARY if is_sel else BORDER_SUBTLE,
        )
        w["chk_var"].set(enabled)
        w["chk"].configure(
            text="Approved" if enabled else "Skipped",
            text_color="#34d399" if enabled else TEXT_DIM,
        )
        t0, t1 = clip_finder.clip_bounds(clip, cfg)
        dur = max(0.0, t1 - t0)
        w["dur_lbl"].configure(
            text=f"{dur:.1f}s",
            text_color=TEXT_MUTED if (min_s <= dur <= max_s) else "#f87171",
        )
        slug_txt = f"#{idx + 1:02d}  {clip.get('title', 'untitled')}"
        w["title_lbl"].configure(
            text=slug_txt if len(slug_txt) <= 42 else f"{slug_txt[:39]}...",
            text_color=TEXT_PRIMARY if enabled else TEXT_DIM,
            font=ctk.CTkFont(family="DejaVu Sans Mono", size=12, weight="bold" if is_sel else "normal"),
        )

    def _on_toggle_clip_enabled(self, idx: int, enabled: bool) -> None:
        sess = self._current_session()
        if sess is None or not (0 <= idx < len(sess.clips)):
            return
        sess.clips[idx]["enabled"] = bool(enabled)
        self._refresh_single_row(idx)
        self._refresh_summary_banner()

    def _on_approve_all(self) -> None:
        sess = self._current_session()
        if sess is None or not sess.clips:
            return
        for idx, clip in enumerate(sess.clips):
            clip["enabled"] = True
            self._refresh_single_row(idx)
        self._refresh_summary_banner()
        self._set_feedback(f"Approved all {len(sess.clips)} clips.", "#34d399")

    def _on_reject_below_score(self) -> None:
        sess = self._current_session()
        if sess is None or not sess.clips:
            return
        try:
            threshold = float(self.reject_threshold_var.get().strip())
        except ValueError:
            messagebox.showwarning("Invalid Score", "Enter a numeric score threshold (e.g. 6.5).", parent=self)
            return
        rejected = 0
        for idx, clip in enumerate(sess.clips):
            sc = clip.get("score")
            if sc is not None and float(sc) < threshold:
                clip["enabled"] = False
                rejected += 1
                self._refresh_single_row(idx)
        self._refresh_summary_banner()
        self._set_feedback(f"Marked {rejected} clip(s) below score {threshold:.1f} as Skipped.", "#fbbf24")

    def _on_delete_rejected(self) -> None:
        sess = self._current_session()
        if sess is None or not sess.clips:
            return
        self._commit_current_inspector(commit_words=True)
        rejected_count = sum(1 for c in sess.clips if c.get("enabled", True) is False)
        if rejected_count == 0:
            self._set_feedback("No skipped/rejected clips to delete.", TEXT_MUTED)
            return
        if rejected_count == len(sess.clips):
            ok = messagebox.askyesno(
                "Delete All Clips?",
                f"All {rejected_count} clips are currently marked Skipped. Remove all clips from this workspace?",
                parent=self,
            )
        else:
            ok = messagebox.askyesno(
                "Delete Rejected Clips",
                f"Remove {rejected_count} skipped clip(s) from this workspace's clip list?",
                parent=self,
            )
        if not ok:
            return
        sess.clips = [c for c in sess.clips if c.get("enabled", True) is not False]
        sess.selected_idx = min(max(0, sess.selected_idx), len(sess.clips) - 1) if sess.clips else -1
        self._rebuild_clip_list()
        if sess.clips:
            self._select_clip(sess.selected_idx, commit_previous=False)
        else:
            self._clear_inspector_empty()
        self._refresh_summary_banner()
        self._set_feedback(f"Removed {rejected_count} skipped clip(s) (click Save to persist).", "#60a5fa")

    # ------------------------------------------------------------------ inspector selection & editing
    def _clear_inspector_empty(self) -> None:
        self._loading_inspector = True
        try:
            self._loaded_clip_bounds = None
            self._loaded_transcript_text = ""
            for var in (
                self.start_var,
                self.end_var,
                self.slug_var,
                self.cover_var,
                self.hook_var,
                self.post_title_var,
                self.hashtags_var,
            ):
                var.set("")
            self._transcript_box.delete("1.0", "end")
            self._desc_box.delete("1.0", "end")
            self._duration_badge.configure(text="Duration: --", fg_color="#232938", text_color=TEXT_MUTED)
            self._word_count_label.configure(text="0 words")
            self._caption_len_label.configure(text="0 / 2200 chars")
            for idx, name in enumerate(("START FRAME", "MID FRAME", "END FRAME")):
                self._thumb_labels[idx].configure(image=None, text="No clip selected")
                self._thumb_captions[idx].configure(text=name)
        finally:
            self._loading_inspector = False

    def _select_clip(self, idx: int, *, commit_previous: bool = True) -> None:
        sess = self._current_session()
        if sess is None or not (0 <= idx < len(sess.clips)):
            return
        if commit_previous and sess.selected_idx != idx and 0 <= sess.selected_idx < len(sess.clips):
            self._commit_current_inspector(commit_words=True)
        self._stop_playback()

        prev_idx = sess.selected_idx
        sess.selected_idx = idx
        if 0 <= prev_idx < len(self._clip_row_widgets):
            self._refresh_single_row(prev_idx)
        self._refresh_single_row(idx)

        clip = sess.clips[idx]
        cfg = self._app._load_config()
        t0, t1 = clip_finder.clip_bounds(clip, cfg)
        spoken_text = review_utils.format_clip_transcript(sess.words, t0, t1)

        self._loading_inspector = True
        try:
            self._loaded_clip_bounds = (t0, t1)
            self._loaded_transcript_text = spoken_text

            self.start_var.set(str(clip.get("start", "")))
            self.end_var.set(str(clip.get("end", "")))
            self._start_entry.configure(border_color=BORDER_INPUT)
            self._end_entry.configure(border_color=BORDER_INPUT)

            self.slug_var.set(str(clip.get("title", "")))
            self.cover_var.set(str(clip.get("cover", "")))
            self.hook_var.set(str(clip.get("hook", "")))
            self.post_title_var.set(str(clip.get("post_title", "")))
            tags = clip_finder.normalize_hashtags(clip.get("hashtags"), max_tags=12)
            self.hashtags_var.set(" ".join(tags))

            self._transcript_box.delete("1.0", "end")
            if spoken_text:
                self._transcript_box.insert("1.0", spoken_text)

            self._desc_box.delete("1.0", "end")
            if clip.get("description"):
                self._desc_box.insert("1.0", str(clip["description"]))

            self._refresh_duration_badge(t0, t1, cfg)
            self._update_word_counter(spoken_text)
            self._update_caption_counter()
        finally:
            self._loading_inspector = False

        self._schedule_thumbnails_refresh(t0, t1)

    def _refresh_duration_badge(self, t0: float, t1: float, cfg: dict) -> None:
        ccfg = cfg.get("clips", {})
        min_s = float(ccfg.get("min_seconds", 15))
        max_s = float(ccfg.get("max_seconds", 60))
        dur = t1 - t0
        if dur <= 0 or dur < min_s or dur > max_s:
            self._duration_badge.configure(
                text=f"Duration: {dur:.1f}s  (target {min_s:.0f}–{max_s:.0f}s)",
                fg_color="#7f1d1d",
                text_color="#f87171",
            )
        else:
            self._duration_badge.configure(
                text=f"Duration: {dur:.1f}s  ({min_s:.0f}–{max_s:.0f}s)",
                fg_color="#064e3b",
                text_color="#34d399",
            )

    def _update_word_counter(self, text: str | None = None) -> None:
        raw = self._transcript_box.get("1.0", "end-1c") if text is None else text
        n_words = len(review_utils.tokenize_transcript_text(raw))
        self._word_count_label.configure(text=f"{n_words} word{'s' if n_words != 1 else ''} in window")

    def _update_caption_counter(self) -> None:
        preview_clip = {
            "post_title": " ".join(self.post_title_var.get().split()).strip(),
            "description": " ".join(self._desc_box.get("1.0", "end-1c").split()).strip(),
            "hashtags": clip_finder.normalize_hashtags(self.hashtags_var.get(), max_tags=12),
        }
        cap = clip_finder.compose_tiktok_caption(preview_clip)
        u16_len = len(cap.encode("utf-16-le")) // 2
        color = "#f87171" if u16_len > 2200 else TEXT_DIM
        self._caption_len_label.configure(text=f"{u16_len} / 2200 chars", text_color=color)

    def _on_transcript_key_release(self, _event: tk.Event | None = None) -> None:
        if not self._loading_inspector:
            self._update_word_counter()

    def _on_metadata_changed(self, *, refresh_row: bool = False) -> None:
        if self._loading_inspector:
            return
        self._commit_current_inspector(commit_words=False)
        sess = self._current_session()
        if refresh_row and sess is not None and 0 <= sess.selected_idx < len(sess.clips):
            self.slug_var.set(sess.clips[sess.selected_idx]["title"])
            self._refresh_single_row(sess.selected_idx)
        self._refresh_summary_banner()

    def _commit_current_inspector(self, *, commit_words: bool = True) -> bool:
        """Flush active right-panel widgets into the selected clip dict and working words list."""
        if self._loading_inspector:
            return True
        sess = self._current_session()
        if sess is None or not (0 <= sess.selected_idx < len(sess.clips)):
            return True

        clip = sess.clips[sess.selected_idx]
        start_raw = self.start_var.get().strip()
        end_raw = self.end_var.get().strip()
        try:
            s_val = clip_finder.parse_hms(start_raw)
            e_val = clip_finder.parse_hms(end_raw)
            if s_val < 0 or e_val <= s_val:
                raise ValueError("End timestamp must be greater than Start timestamp")
        except ValueError:
            self._start_entry.configure(border_color=BTN_DANGER)
            self._end_entry.configure(border_color=BTN_DANGER)
            return False

        self._start_entry.configure(border_color=BORDER_INPUT)
        self._end_entry.configure(border_color=BORDER_INPUT)

        if commit_words and self._loaded_clip_bounds is not None:
            edited_text = " ".join(self._transcript_box.get("1.0", "end-1c").split())
            if edited_text != self._loaded_transcript_text:
                old_t0, old_t1 = self._loaded_clip_bounds
                sess.words, changed = review_utils.patch_words_in_memory(
                    sess.words, old_t0, old_t1, edited_text
                )
                if changed:
                    self._loaded_transcript_text = review_utils.format_clip_transcript(
                        sess.words, old_t0, old_t1
                    )

        clip["start"] = start_raw
        clip["end"] = end_raw
        clip["title"] = clip_finder._slug(self.slug_var.get(), f"clip_{sess.selected_idx + 1:02d}")
        clip["cover"] = " ".join(self.cover_var.get().split()).strip()
        clip["hook"] = " ".join(self.hook_var.get().split()).strip() or clip["title"].replace("_", " ")
        clip["post_title"] = " ".join(self.post_title_var.get().split()).strip()
        clip["description"] = " ".join(self._desc_box.get("1.0", "end-1c").split()).strip()
        clip["hashtags"] = clip_finder.normalize_hashtags(self.hashtags_var.get(), max_tags=12)

        cfg = self._app._load_config()
        self._loaded_clip_bounds = clip_finder.clip_bounds(clip, cfg)
        self._refresh_summary_banner()
        return True

    # ------------------------------------------------------------------ trim nudging & live thumbnails
    def _on_nudge(self, field: str, delta: float) -> None:
        sess = self._current_session()
        if sess is None or not (0 <= sess.selected_idx < len(sess.clips)):
            return
        # Commit any in-progress word fixes on the previous window before shifting bounds
        self._commit_current_inspector(commit_words=True)

        clip = sess.clips[sess.selected_idx]
        cfg = self._app._load_config()
        new_stamp, t0, t1 = review_utils.nudge_timestamp(
            clip, field, delta, cfg, max_duration=sess.video_duration
        )
        clip[field] = new_stamp

        self._loading_inspector = True
        try:
            if field == "start":
                self.start_var.set(new_stamp)
            else:
                self.end_var.set(new_stamp)
            self._start_entry.configure(border_color=BORDER_INPUT)
            self._end_entry.configure(border_color=BORDER_INPUT)
            self._apply_window_bounds_refresh(sess, t0, t1, cfg)
        finally:
            self._loading_inspector = False

        self._refresh_single_row(sess.selected_idx)
        self._refresh_summary_banner()
        self._schedule_thumbnails_refresh(t0, t1)

    def _on_manual_timestamp_edit(self, field: str) -> None:
        if self._loading_inspector:
            return
        sess = self._current_session()
        if sess is None or not (0 <= sess.selected_idx < len(sess.clips)):
            return
        raw_start = self.start_var.get().strip()
        raw_end = self.end_var.get().strip()
        try:
            s_val = clip_finder.parse_hms(raw_start)
            e_val = clip_finder.parse_hms(raw_end)
            if s_val < 0 or e_val <= s_val:
                raise ValueError
        except ValueError:
            entry = self._start_entry if field == "start" else self._end_entry
            entry.configure(border_color=BTN_DANGER)
            return

        # Commit pending word edits on the old bounds before moving to new manual bounds
        if self._loaded_clip_bounds is not None:
            edited_text = " ".join(self._transcript_box.get("1.0", "end-1c").split())
            if edited_text != self._loaded_transcript_text:
                old_t0, old_t1 = self._loaded_clip_bounds
                sess.words, _ = review_utils.patch_words_in_memory(
                    sess.words, old_t0, old_t1, edited_text
                )

        clip = sess.clips[sess.selected_idx]
        if clip.get("start") == raw_start and clip.get("end") == raw_end:
            self._start_entry.configure(border_color=BORDER_INPUT)
            self._end_entry.configure(border_color=BORDER_INPUT)
            return

        clip["start"] = raw_start
        clip["end"] = raw_end
        cfg = self._app._load_config()
        t0, t1 = clip_finder.clip_bounds(clip, cfg)

        self._loading_inspector = True
        try:
            self._start_entry.configure(border_color=BORDER_INPUT)
            self._end_entry.configure(border_color=BORDER_INPUT)
            self._apply_window_bounds_refresh(sess, t0, t1, cfg)
        finally:
            self._loading_inspector = False

        self._refresh_single_row(sess.selected_idx)
        self._refresh_summary_banner()
        self._schedule_thumbnails_refresh(t0, t1)

    def _apply_window_bounds_refresh(
        self, sess: _WorkspaceReviewSession, t0: float, t1: float, cfg: dict
    ) -> None:
        spoken_text = review_utils.format_clip_transcript(sess.words, t0, t1)
        self._loaded_clip_bounds = (t0, t1)
        self._loaded_transcript_text = spoken_text
        self._transcript_box.delete("1.0", "end")
        if spoken_text:
            self._transcript_box.insert("1.0", spoken_text)
        self._refresh_duration_badge(t0, t1, cfg)
        self._update_word_counter(spoken_text)

    def _schedule_thumbnails_refresh(self, t0: float, t1: float) -> None:
        if self._thumb_debounce_id is not None:
            self.after_cancel(self._thumb_debounce_id)
            self._thumb_debounce_id = None
        self._thumb_debounce_id = self.after(95, lambda: self._start_thumbnails_worker(t0, t1))

    def _start_thumbnails_worker(self, t0: float, t1: float) -> None:
        self._thumb_debounce_id = None
        sess = self._current_session()
        if sess is None:
            return
        self._thumb_req_id += 1
        req_id = self._thumb_req_id
        src = sess.source_path
        mid = 0.5 * (t0 + t1)
        end_sample = max(t0, t1 - 0.06)
        stamps = (
            ("START", t0),
            ("MID", mid),
            ("END", end_sample),
        )
        for idx, (tag, sec) in enumerate(stamps):
            self._thumb_captions[idx].configure(text=f"{tag} • {clip_finder.fmt_time(sec)}")

        if not src.exists():
            for lbl in self._thumb_labels:
                lbl.configure(image=None, text="source.mp4 not cached")
            return

        def _worker() -> None:
            pil_frames = [
                review_utils.grab_frame_at(src, sec, size=self.THUMB_SIZE) for _, sec in stamps
            ]

            def _apply() -> None:
                if not self.winfo_exists() or req_id != self._thumb_req_id:
                    return
                for idx, pil_img in enumerate(pil_frames):
                    if pil_img is not None:
                        ctk_img = ctk.CTkImage(
                            light_image=pil_img, dark_image=pil_img, size=self.THUMB_SIZE
                        )
                        self._thumb_images[idx] = ctk_img
                        self._thumb_labels[idx].configure(image=ctk_img, text="")
                    else:
                        self._thumb_images[idx] = None
                        self._thumb_labels[idx].configure(image=None, text="Frame unavailable")

            self.after(0, _apply)

        threading.Thread(target=_worker, daemon=True).start()

    # ------------------------------------------------------------------ audio+video segment preview
    def _on_toggle_playback(self) -> None:
        if self._preview_handle is not None and self._preview_handle.is_running():
            self._stop_playback()
            return
        sess = self._current_session()
        if sess is None or not (0 <= sess.selected_idx < len(sess.clips)):
            return
        if not self._commit_current_inspector(commit_words=False):
            messagebox.showwarning("Invalid Timestamps", "Fix Start/End timestamps before playing.", parent=self)
            return
        if not sess.source_path.exists():
            messagebox.showwarning(
                "Source Video Missing",
                f"{sess.source_path} is not present on disk (heavy media cache may have been cleaned).",
                parent=self,
            )
            return
        clip = sess.clips[sess.selected_idx]
        cfg = self._app._load_config()
        t0, t1 = clip_finder.clip_bounds(clip, cfg)
        try:
            self._preview_handle = review_utils.launch_clip_preview(
                sess.source_path,
                t0,
                t1,
                workspace=sess.target.workspace,
                title=f"Clip #{sess.selected_idx + 1:02d} — {clip['title']}",
            )
            if self._preview_handle.mode == "ffplay":
                self._play_btn.configure(
                    text="■  Stop Playback",
                    fg_color=BTN_DANGER,
                    hover_color=BTN_DANGER_HOVER,
                )
            else:
                self._set_feedback("Opened fast preview snippet via xdg-open.", "#60a5fa")
        except Exception as exc:
            messagebox.showerror("Preview Error", str(exc), parent=self)

    def _stop_playback(self) -> None:
        if self._preview_handle is not None:
            review_utils.stop_clip_preview(self._preview_handle)
            self._preview_handle = None
        if self.winfo_exists():
            self._play_btn.configure(
                text="▶  Play Segment (Audio+Video)",
                fg_color=BTN_TEAL,
                hover_color=BTN_TEAL_HOVER,
            )

    def _schedule_preview_poll(self) -> None:
        if not self.winfo_exists():
            return
        if self._preview_handle is not None and not self._preview_handle.is_running():
            self._preview_handle = None
            self._play_btn.configure(
                text="▶  Play Segment (Audio+Video)",
                fg_color=BTN_TEAL,
                hover_color=BTN_TEAL_HOVER,
            )
        self._preview_poll_id = self.after(260, self._schedule_preview_poll)

    # ------------------------------------------------------------------ transcript correction & social copy
    def _open_global_replace_dialog(self) -> None:
        if self._current_session() is None:
            return
        selected_text = ""
        try:
            selected_text = self._transcript_box.get("sel.first", "sel.last").strip()
        except tk.TclError:
            selected_text = ""
        if self._replace_dialog is not None and self._replace_dialog.winfo_exists():
            if selected_text:
                self._replace_dialog.find_var.set(selected_text)
            self._replace_dialog.lift()
            self._replace_dialog.focus_force()
            return
        self._replace_dialog = GlobalReplaceDialog(self, initial_find=selected_text)

    def apply_global_replace(
        self, find_text: str, replace_text: str, *, match_case: bool, whole_word: bool
    ) -> None:
        sess = self._current_session()
        if sess is None:
            return
        self._commit_current_inspector(commit_words=True)
        summary, new_clips, new_words = review_utils.global_find_replace(
            sess.target.workspace,
            find_text,
            replace_text,
            match_case=match_case,
            whole_word=whole_word,
            clips_in_memory=sess.clips,
            words_in_memory=sess.words,
            persist=False,
        )
        if summary.words_replaced == 0 and summary.clips_fields_updated == 0 and summary.transcript_lines_updated == 0:
            self._set_feedback(f"No matches found for {find_text!r}.", "#fbbf24")
            return

        sess.clips = new_clips
        sess.words = new_words
        sess.pending_global_replaces.append((find_text, replace_text, match_case, whole_word))
        self._rebuild_clip_list()
        if 0 <= sess.selected_idx < len(sess.clips):
            self._select_clip(sess.selected_idx, commit_previous=False)
        self._refresh_summary_banner()
        self._set_feedback(
            f"Replaced {summary.words_replaced} word(s), {summary.transcript_lines_updated} transcript line(s), "
            f"and {summary.clips_fields_updated} clip metadata field(s) (click Save to persist).",
            "#34d399",
        )

    def _on_revert_words_backup(self) -> None:
        sess = self._current_session()
        if sess is None or not sess.has_words_backup:
            return
        ok = messagebox.askyesno(
            "Revert Transcript Backup",
            "Restore original Whisper words.json and transcript.txt from words.original.json?",
            parent=self,
        )
        if not ok:
            return
        if review_utils.revert_words_backup(sess.target.workspace):
            raw_words = json.loads((sess.target.workspace / "words.json").read_text(encoding="utf-8"))
            restored = sorted(
                [
                    {"word": str(w["word"]).strip(), "start": float(w["start"]), "end": float(w["end"])}
                    for w in raw_words
                    if isinstance(w, dict) and str(w.get("word", "")).strip()
                ],
                key=lambda item: item["start"],
            )
            sess.words = copy.deepcopy(restored)
            sess.orig_words = copy.deepcopy(restored)
            sess.pending_global_replaces.clear()
            if 0 <= sess.selected_idx < len(sess.clips):
                self._select_clip(sess.selected_idx, commit_previous=False)
            self._refresh_summary_banner()
            self._set_feedback("Restored original Whisper transcript from words.original.json ✓", "#34d399")

    def _on_regenerate_social_from_text(self) -> None:
        sess = self._current_session()
        if sess is None or not (0 <= sess.selected_idx < len(sess.clips)):
            return
        if not self._commit_current_inspector(commit_words=True):
            messagebox.showwarning("Invalid Timestamps", "Fix Start/End timestamps first.", parent=self)
            return

        fixed_text = " ".join(self._transcript_box.get("1.0", "end-1c").split()).strip()
        if not fixed_text:
            messagebox.showwarning("Empty Transcript", "Subtitle transcript box is empty.", parent=self)
            return

        self._regen_seed += 1
        seed = self._regen_seed
        target_idx = sess.selected_idx
        target_ws = sess.target.workspace
        clip_snapshot = copy.deepcopy(sess.clips[target_idx])
        siblings_snapshot = copy.deepcopy(sess.clips)
        cfg = self._app._load_config()
        lang = self._app.lang_var.get() or cfg.get("whisper", {}).get("language", "en")

        self._regen_copy_btn.configure(state="disabled", text="Regenerating...")
        self._set_feedback("Regenerating social copy from corrected transcript text...", "#60a5fa")

        def _worker() -> None:
            err = ""
            refreshed: dict = {}
            try:
                refreshed = review_utils.regenerate_clip_social(
                    clip_snapshot,
                    fixed_text,
                    target_ws,
                    cfg,
                    sibling_clips=siblings_snapshot,
                    lang=lang,
                    variant_seed=seed,
                    use_ollama=True,
                )
            except Exception as exc:
                err = str(exc)

            def _apply() -> None:
                if not self.winfo_exists():
                    return
                self._regen_copy_btn.configure(
                    state="normal", text="↻ Regenerate Social Copy from Fixed Text"
                )
                if err:
                    self._set_feedback(f"Social copy error: {err}", "#f87171")
                    return
                cur_sess = self._sessions.get(target_ws.resolve())
                if cur_sess is None or not (0 <= target_idx < len(cur_sess.clips)):
                    return
                dest = cur_sess.clips[target_idx]
                for key in ("hook", "cover", "post_title", "description", "hashtags"):
                    if refreshed.get(key):
                        dest[key] = refreshed[key]
                if self._current_session() is cur_sess and cur_sess.selected_idx == target_idx:
                    self._select_clip(target_idx, commit_previous=False)
                self._refresh_summary_banner()
                self._set_feedback(
                    "Regenerated Cover Headline, Hook, Post Title, Description & Hashtags ✓", "#34d399"
                )

            self.after(0, _apply)

        threading.Thread(target=_worker, daemon=True).start()

    # ------------------------------------------------------------------ persistence & actions
    def _set_feedback(self, message: str, color: str = TEXT_MUTED) -> None:
        if self.winfo_exists():
            self._feedback_label.configure(text=message, text_color=color)

    def _has_any_unsaved_changes(self) -> bool:
        self._commit_current_inspector(commit_words=True)
        return any(s.is_dirty() for s in self._sessions.values())

    def _persist_all_sessions(self) -> bool:
        if not self._commit_current_inspector(commit_words=True):
            messagebox.showerror(
                "Invalid Timestamps",
                "Please fix the highlighted Start / End timestamps (End must be after Start) before saving.",
                parent=self,
            )
            return False

        cfg = self._app._load_config()
        out_dir = self._app._output_dir()
        active_sess = self._current_session()
        saved_workspaces = 0

        for sess in self._sessions.values():
            if not sess.is_dirty() and sess is not active_sess:
                continue
            try:
                cleaned_clips = review_utils.save_review_state(
                    sess.target.workspace,
                    sess.clips,
                    cfg,
                    words=sess.words,
                    old_words=sess.orig_words,
                    output_dir=out_dir,
                    stem_prefix=sess.target.stem_prefix,
                    pending_transcript_replaces=sess.pending_global_replaces,
                )
                sess.clips = copy.deepcopy(cleaned_clips)
                sess.orig_clips_json = json.dumps(sess.clips, sort_keys=True, ensure_ascii=False)
                sess.orig_words = copy.deepcopy(sess.words)
                sess.pending_global_replaces.clear()
                sess.has_words_backup = (
                    sess.target.workspace / review_utils.WORDS_BACKUP_FILENAME
                ).exists()
                saved_workspaces += 1
            except Exception as exc:
                messagebox.showerror(
                    "Save Failed",
                    f"Could not save {sess.target.label}:\n{exc}",
                    parent=self,
                )
                return False

        if active_sess is not None:
            self._revert_words_btn.configure(
                state="normal" if active_sess.has_words_backup else "disabled"
            )
            self._rebuild_clip_list()
            if 0 <= active_sess.selected_idx < len(active_sess.clips):
                self._select_clip(active_sess.selected_idx, commit_previous=False)
        self._refresh_summary_banner()
        self._app._append_log(
            f"[gui] Saved reviewed clips & transcript edits across {max(1, saved_workspaces)} workspace(s).\n"
        )
        return True

    def _on_save_only(self) -> None:
        if self._persist_all_sessions():
            sess = self._current_session()
            approved = (
                sum(1 for c in sess.clips if c.get("enabled", True) is not False)
                if sess is not None
                else 0
            )
            self._set_feedback(
                f"Saved clips.json + words.json ({approved} approved clip(s) ready to render) ✓",
                "#34d399",
            )

    def _on_save_and_render(self) -> None:
        if self._app._proc is not None:
            messagebox.showwarning(
                "Process Busy",
                "Another pipeline process is currently running. Stop it before starting Render.",
                parent=self,
            )
            return
        if not self._persist_all_sessions():
            return

        sess = self._current_session()
        queued = self._app.get_queued_sources()
        is_multi_batch_render = len(queued) >= 2 and (
            self._continue_pipeline
            or (
                self._active_target is not None
                and self._active_target.is_batch
                and any(self._active_target.source_entry == u for u in queued)
            )
        )
        if (
            not is_multi_batch_render
            and sess is not None
            and not any(c.get("enabled", True) is not False for c in sess.clips)
        ):
            messagebox.showwarning(
                "No Approved Clips",
                "Every clip in this workspace is marked Skipped. Approve at least one clip to render.",
                parent=self,
            )
            return

        target = self._active_target
        cont = self._continue_pipeline
        self._close_immediately()
        self._app.start_render_from_review(target, continue_pipeline=cont)

    def _on_cancel(self) -> None:
        if self._has_any_unsaved_changes():
            discard = messagebox.askyesno(
                "Unsaved Changes",
                "You have unsaved clip or transcript edits.\n\nDiscard changes and close Review Studio?",
                parent=self,
            )
            if not discard:
                return
        self._close_immediately()

    def _close_immediately(self) -> None:
        if self._preview_poll_id is not None:
            self.after_cancel(self._preview_poll_id)
            self._preview_poll_id = None
        if self._thumb_debounce_id is not None:
            self.after_cancel(self._thumb_debounce_id)
            self._thumb_debounce_id = None
        self._stop_playback()
        if self._replace_dialog is not None and self._replace_dialog.winfo_exists():
            self._replace_dialog.destroy()
        self.destroy()


class LLMSettingsWindow(ctk.CTkToplevel):
    """Dark-mode Cloud & Local LLM provider configuration dialog (keys stored in workspace/llm_keys.json 0600)."""

    def __init__(self, app: AutoClipperApp) -> None:
        super().__init__(app, fg_color=BG_ROOT)
        self._app = app
        self.title("Auto-Clipper — AI / Cloud LLM Provider Setup")
        self.geometry("760x760")
        self.minsize(680, 660)
        self.transient(app)

        cfg = app._load_config()
        lcfg = llm_client.llm_cfg(cfg)
        ocfg = cfg.get("ollama", {})

        self.provider_var = tk.StringVar(value=str(lcfg.get("provider", "auto")))
        self.gemini_model_var = tk.StringVar(value=str(lcfg.get("gemini_model", "gemini-2.5-flash")))
        self.groq_model_var = tk.StringVar(value=str(lcfg.get("groq_model", "llama-3.3-70b-versatile")))
        self.openai_url_var = tk.StringVar(value=str(lcfg.get("openai_base_url", llm_client.DEFAULT_OPENAI_BASE)))
        self.openai_model_var = tk.StringVar(value=str(lcfg.get("openai_model", "gpt-4o-mini")))
        self.ollama_url_var = tk.StringVar(value=str(ocfg.get("url", llm_client.DEFAULT_OLLAMA_URL)))
        self.ollama_model_var = tk.StringVar(value=str(ocfg.get("model", "qwen2.5:7b")))

        self.use_social_var = tk.BooleanVar(value=bool(lcfg.get("use_for_social_copy", True)))
        self.chunk_mins_var = tk.StringVar(value=str(lcfg.get("chunk_minutes", 20)))
        self.timeout_var = tk.StringVar(value=str(lcfg.get("timeout_seconds", 60)))
        self.temp_var = tk.StringVar(value=str(lcfg.get("temperature", 0.3)))

        # API key inputs: empty means keep existing saved key unless explicitly cleared
        self._key_vars: dict[str, tk.StringVar] = {
            "gemini": tk.StringVar(value=""),
            "groq": tk.StringVar(value=""),
            "openai_compat": tk.StringVar(value=""),
        }
        self._key_cleared: set[str] = set()
        self._key_entries: dict[str, ctk.CTkEntry] = {}
        self._key_status_labels: dict[str, ctk.CTkLabel] = {}
        self._key_visible: dict[str, bool] = {"gemini": False, "groq": False, "openai_compat": False}

        self._build_ui()
        self._refresh_key_badges()
        self.after(80, self._bring_to_front)

    def _bring_to_front(self) -> None:
        if self.winfo_exists():
            self.lift()
            self.focus_force()

    def _build_ui(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        # Header
        hdr = ctk.CTkFrame(
            self, fg_color=BG_CARD, corner_radius=10, border_width=1, border_color=BORDER_SUBTLE
        )
        hdr.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 8))
        hdr.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            hdr,
            text="AI / Cloud LLM Provider Settings",
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(size=16, weight="bold"),
        ).grid(row=0, column=0, sticky="w", padx=14, pady=(10, 2))
        ctk.CTkLabel(
            hdr,
            text=(
                "API keys are stored securely in workspace/llm_keys.json (0600, gitignored) — never in config.json. "
                "Environment variables (GEMINI_API_KEY, GROQ_API_KEY, OPENAI_API_KEY, LLM_API_KEY) take precedence."
            ),
            text_color=TEXT_MUTED,
            wraplength=700,
            justify="left",
            font=ctk.CTkFont(size=11),
        ).grid(row=1, column=0, sticky="w", padx=14, pady=(0, 10))

        scroll = ctk.CTkScrollableFrame(self, fg_color="transparent")
        scroll.grid(row=1, column=0, sticky="nsew", padx=10, pady=0)
        scroll.grid_columnconfigure(0, weight=1)

        # 1. Active Provider card
        prov_card = ctk.CTkFrame(
            scroll, fg_color=BG_CARD, corner_radius=10, border_width=1, border_color=BORDER_SUBTLE
        )
        prov_card.grid(row=0, column=0, sticky="ew", padx=4, pady=(2, 8))
        prov_card.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            prov_card,
            text="Active Provider:",
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(size=12, weight="bold"),
        ).grid(row=0, column=0, sticky="w", padx=(14, 10), pady=10)
        ctk.CTkOptionMenu(
            prov_card,
            variable=self.provider_var,
            values=list(llm_client.PROVIDER_CHOICES),
            width=190,
            height=32,
            fg_color=BG_INPUT,
            button_color=BTN_SECONDARY,
            button_hover_color=BTN_SECONDARY_HOVER,
            dropdown_fg_color=BG_CARD,
            dropdown_hover_color=BTN_SECONDARY_HOVER,
            text_color=TEXT_PRIMARY,
        ).grid(row=0, column=1, sticky="w", pady=10)
        ctk.CTkLabel(
            prov_card,
            text="auto: Gemini → Groq → OpenAI-compat → local Ollama → offline heuristics",
            text_color=TEXT_DIM,
            font=ctk.CTkFont(size=11),
        ).grid(row=1, column=0, columnspan=2, sticky="w", padx=14, pady=(0, 10))

        # 2. Gemini card
        self._build_cloud_provider_card(
            scroll,
            row=1,
            provider="gemini",
            title="Google Gemini API",
            env_hint="Env: GEMINI_API_KEY",
            model_var=self.gemini_model_var,
            model_placeholder="gemini-2.5-flash",
        )

        # 3. Groq card
        self._build_cloud_provider_card(
            scroll,
            row=2,
            provider="groq",
            title="Groq Cloud (Fast OpenAI-Compatible)",
            env_hint="Env: GROQ_API_KEY",
            model_var=self.groq_model_var,
            model_placeholder="llama-3.3-70b-versatile",
        )

        # 4. OpenAI-Compatible card
        self._build_cloud_provider_card(
            scroll,
            row=3,
            provider="openai_compat",
            title="OpenAI-Compatible Endpoint (OpenAI, OpenRouter, DeepSeek, Together, LM Studio)",
            env_hint="Env: OPENAI_API_KEY or LLM_API_KEY",
            model_var=self.openai_model_var,
            model_placeholder="gpt-4o-mini",
            base_url_var=self.openai_url_var,
        )

        # 5. Ollama + Generation Options card
        opt_card = ctk.CTkFrame(
            scroll, fg_color=BG_CARD, corner_radius=10, border_width=1, border_color=BORDER_SUBTLE
        )
        opt_card.grid(row=4, column=0, sticky="ew", padx=4, pady=(0, 6))
        opt_card.grid_columnconfigure(1, weight=1)
        opt_card.grid_columnconfigure(3, weight=1)

        ctk.CTkLabel(
            opt_card,
            text="Local Ollama & Generation Defaults",
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(size=12, weight="bold"),
        ).grid(row=0, column=0, columnspan=4, sticky="w", padx=14, pady=(10, 6))

        ctk.CTkLabel(opt_card, text="Ollama URL:", text_color=TEXT_MUTED, font=ctk.CTkFont(size=11)).grid(
            row=1, column=0, sticky="w", padx=(14, 6), pady=4
        )
        ctk.CTkEntry(
            opt_card,
            textvariable=self.ollama_url_var,
            height=30,
            fg_color=BG_INPUT,
            border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY,
        ).grid(row=1, column=1, sticky="ew", padx=(0, 10), pady=4)

        ctk.CTkLabel(opt_card, text="Ollama Model:", text_color=TEXT_MUTED, font=ctk.CTkFont(size=11)).grid(
            row=1, column=2, sticky="w", padx=(4, 6), pady=4
        )
        ctk.CTkEntry(
            opt_card,
            textvariable=self.ollama_model_var,
            height=30,
            fg_color=BG_INPUT,
            border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY,
        ).grid(row=1, column=3, sticky="ew", padx=(0, 14), pady=4)

        tuning = ctk.CTkFrame(opt_card, fg_color="transparent")
        tuning.grid(row=2, column=0, columnspan=4, sticky="ew", padx=14, pady=(6, 6))
        ctk.CTkLabel(tuning, text="Chunk min:", text_color=TEXT_MUTED, font=ctk.CTkFont(size=11)).grid(
            row=0, column=0, padx=(0, 4)
        )
        ctk.CTkEntry(
            tuning, textvariable=self.chunk_mins_var, width=58, height=28, fg_color=BG_INPUT, border_color=BORDER_INPUT
        ).grid(row=0, column=1, padx=(0, 14))
        ctk.CTkLabel(tuning, text="Timeout (s):", text_color=TEXT_MUTED, font=ctk.CTkFont(size=11)).grid(
            row=0, column=2, padx=(0, 4)
        )
        ctk.CTkEntry(
            tuning, textvariable=self.timeout_var, width=58, height=28, fg_color=BG_INPUT, border_color=BORDER_INPUT
        ).grid(row=0, column=3, padx=(0, 14))
        ctk.CTkLabel(tuning, text="Temperature:", text_color=TEXT_MUTED, font=ctk.CTkFont(size=11)).grid(
            row=0, column=4, padx=(0, 4)
        )
        ctk.CTkEntry(
            tuning, textvariable=self.temp_var, width=58, height=28, fg_color=BG_INPUT, border_color=BORDER_INPUT
        ).grid(row=0, column=5)

        ctk.CTkCheckBox(
            opt_card,
            text="Use active LLM to polish TikTok titles, descriptions & hashtags (auto/hybrid/review)",
            variable=self.use_social_var,
            checkbox_width=18,
            checkbox_height=18,
            border_color=BORDER_INPUT,
            fg_color=BTN_PRIMARY,
            hover_color=BTN_PRIMARY_HOVER,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(size=12),
        ).grid(row=3, column=0, columnspan=4, sticky="w", padx=14, pady=(4, 12))

        # Bottom action bar
        bottom = ctk.CTkFrame(
            self, fg_color=BG_CARD, corner_radius=10, border_width=1, border_color=BORDER_SUBTLE
        )
        bottom.grid(row=2, column=0, sticky="ew", padx=14, pady=(8, 12))
        bottom.grid_columnconfigure(0, weight=1)

        self._status_lbl = ctk.CTkLabel(
            bottom,
            text="Enter a key and click Test Connection to verify latency & model access.",
            text_color=TEXT_MUTED,
            wraplength=390,
            justify="left",
            font=ctk.CTkFont(size=11),
        )
        self._status_lbl.grid(row=0, column=0, sticky="w", padx=14, pady=10)

        btns = ctk.CTkFrame(bottom, fg_color="transparent")
        btns.grid(row=0, column=1, sticky="e", padx=14, pady=10)

        self._test_btn = ctk.CTkButton(
            btns,
            text="Test Connection",
            width=128,
            height=34,
            fg_color=BTN_TEAL,
            hover_color=BTN_TEAL_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_test_connection,
        )
        self._test_btn.grid(row=0, column=0, padx=(0, 8))

        ctk.CTkButton(
            btns,
            text="Save Settings",
            width=118,
            height=34,
            fg_color=BTN_PRIMARY,
            hover_color=BTN_PRIMARY_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_save,
        ).grid(row=0, column=1, padx=(0, 8))

        ctk.CTkButton(
            btns,
            text="Close",
            width=80,
            height=34,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            command=self.destroy,
        ).grid(row=0, column=2)

    def _build_cloud_provider_card(
        self,
        parent: ctk.CTkScrollableFrame,
        *,
        row: int,
        provider: str,
        title: str,
        env_hint: str,
        model_var: tk.StringVar,
        model_placeholder: str,
        base_url_var: tk.StringVar | None = None,
    ) -> None:
        card = ctk.CTkFrame(
            parent, fg_color=BG_CARD, corner_radius=10, border_width=1, border_color=BORDER_SUBTLE
        )
        card.grid(row=row, column=0, sticky="ew", padx=4, pady=(0, 8))
        card.grid_columnconfigure(1, weight=1)

        top = ctk.CTkFrame(card, fg_color="transparent")
        top.grid(row=0, column=0, columnspan=4, sticky="ew", padx=14, pady=(10, 4))
        top.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            top, text=title, text_color=TEXT_PRIMARY, font=ctk.CTkFont(size=12, weight="bold")
        ).grid(row=0, column=0, sticky="w")
        badge = ctk.CTkLabel(
            top,
            text="not set",
            fg_color="#232938",
            text_color=TEXT_DIM,
            corner_radius=6,
            padx=8,
            pady=2,
            font=ctk.CTkFont(size=10, weight="bold"),
        )
        badge.grid(row=0, column=1, sticky="e")
        self._key_status_labels[provider] = badge

        cur_row = 1
        if base_url_var is not None:
            ctk.CTkLabel(card, text="Base URL:", text_color=TEXT_MUTED, font=ctk.CTkFont(size=11)).grid(
                row=cur_row, column=0, sticky="w", padx=(14, 8), pady=4
            )
            ctk.CTkEntry(
                card,
                textvariable=base_url_var,
                height=30,
                fg_color=BG_INPUT,
                border_color=BORDER_INPUT,
                text_color=TEXT_PRIMARY,
                placeholder_text="https://api.openai.com/v1",
            ).grid(row=cur_row, column=1, columnspan=3, sticky="ew", padx=(0, 14), pady=4)
            cur_row += 1

        ctk.CTkLabel(card, text="Model:", text_color=TEXT_MUTED, font=ctk.CTkFont(size=11)).grid(
            row=cur_row, column=0, sticky="w", padx=(14, 8), pady=4
        )
        ctk.CTkEntry(
            card,
            textvariable=model_var,
            height=30,
            fg_color=BG_INPUT,
            border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY,
            placeholder_text=model_placeholder,
        ).grid(row=cur_row, column=1, columnspan=3, sticky="ew", padx=(0, 14), pady=4)
        cur_row += 1

        ctk.CTkLabel(card, text="API Key:", text_color=TEXT_MUTED, font=ctk.CTkFont(size=11)).grid(
            row=cur_row, column=0, sticky="w", padx=(14, 8), pady=(4, 10)
        )
        entry = ctk.CTkEntry(
            card,
            textvariable=self._key_vars[provider],
            show="•",
            height=30,
            fg_color=BG_INPUT,
            border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY,
            placeholder_text=f"Paste key to save/replace ({env_hint})",
        )
        entry.grid(row=cur_row, column=1, sticky="ew", padx=(0, 6), pady=(4, 10))
        self._key_entries[provider] = entry

        ctk.CTkButton(
            card,
            text="Show",
            width=58,
            height=28,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=11),
            command=lambda p=provider: self._toggle_key_visibility(p),
        ).grid(row=cur_row, column=2, padx=(0, 4), pady=(4, 10))

        ctk.CTkButton(
            card,
            text="Clear",
            width=58,
            height=28,
            fg_color="#3b1820",
            hover_color=BTN_DANGER_HOVER,
            border_width=1,
            border_color="#7f1d1d",
            text_color="#fca5a5",
            font=ctk.CTkFont(size=11),
            command=lambda p=provider: self._mark_clear_key(p),
        ).grid(row=cur_row, column=3, padx=(0, 14), pady=(4, 10))

    def _toggle_key_visibility(self, provider: str) -> None:
        self._key_visible[provider] = not self._key_visible[provider]
        self._key_entries[provider].configure(show="" if self._key_visible[provider] else "•")

    def _mark_clear_key(self, provider: str) -> None:
        self._key_vars[provider].set("")
        self._key_cleared.add(provider)
        self._key_status_labels[provider].configure(
            text="will clear on Save", fg_color="#78350f", text_color="#fbbf24"
        )

    def _refresh_key_badges(self) -> None:
        ws = self._app._workspace_dir()
        for prov, lbl in self._key_status_labels.items():
            src = llm_client.key_status(ws, prov)
            if src == "env":
                lbl.configure(text="key: env var", fg_color="#064e3b", text_color="#34d399")
            elif src == "file":
                lbl.configure(text="key: saved (0600)", fg_color="#1e3a8a", text_color="#60a5fa")
            else:
                lbl.configure(text="key: not set", fg_color="#232938", text_color=TEXT_DIM)

    def _draft_cfg(self) -> dict:
        cfg = copy.deepcopy(self._app._load_config())
        lcfg = cfg.setdefault("llm", {})
        lcfg["provider"] = self.provider_var.get().strip() or "auto"
        lcfg["gemini_model"] = self.gemini_model_var.get().strip() or "gemini-2.5-flash"
        lcfg["groq_model"] = self.groq_model_var.get().strip() or "llama-3.3-70b-versatile"
        lcfg["openai_base_url"] = self.openai_url_var.get().strip() or llm_client.DEFAULT_OPENAI_BASE
        lcfg["openai_model"] = self.openai_model_var.get().strip() or "gpt-4o-mini"
        lcfg["use_for_social_copy"] = bool(self.use_social_var.get())
        try:
            lcfg["chunk_minutes"] = max(3, int(float(self.chunk_mins_var.get().strip())))
        except ValueError:
            lcfg["chunk_minutes"] = 20
        try:
            lcfg["timeout_seconds"] = max(10, int(float(self.timeout_var.get().strip())))
        except ValueError:
            lcfg["timeout_seconds"] = 60
        try:
            lcfg["temperature"] = min(1.5, max(0.0, float(self.temp_var.get().strip())))
        except ValueError:
            lcfg["temperature"] = 0.3

        ocfg = cfg.setdefault("ollama", {})
        ocfg["url"] = self.ollama_url_var.get().strip() or llm_client.DEFAULT_OLLAMA_URL
        ocfg["model"] = self.ollama_model_var.get().strip() or "qwen2.5:7b"
        return cfg

    def _on_test_connection(self) -> None:
        draft_cfg = self._draft_cfg()
        ws = self._app._workspace_dir()
        want = draft_cfg["llm"]["provider"]
        key_override: str | None = None
        if want in llm_client.CLOUD_PROVIDERS:
            entered = self._key_vars[want].get().strip()
            if entered:
                key_override = entered
        elif want == "auto":
            for p in llm_client.CLOUD_PROVIDERS:
                entered = self._key_vars[p].get().strip()
                if entered:
                    want = p
                    key_override = entered
                    break

        self._test_btn.configure(state="disabled", text="Testing...")
        self._status_lbl.configure(text=f"Testing {want} connection...", text_color="#60a5fa")

        def _worker() -> None:
            ok, msg = llm_client.test_connection(
                draft_cfg, ws, provider=want, api_key=key_override
            )

            def _apply() -> None:
                if not self.winfo_exists():
                    return
                self._test_btn.configure(state="normal", text="Test Connection")
                self._status_lbl.configure(
                    text=msg, text_color="#34d399" if ok else "#f87171"
                )

            self.after(0, _apply)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_save(self) -> None:
        ws = self._app._workspace_dir()
        try:
            # 1. Surgically update ONLY llm & ollama blocks in config.json (preserving tiktok/whisper/subtitles/reframe)
            raw_cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            draft = self._draft_cfg()
            existing_llm = raw_cfg.get("llm") if isinstance(raw_cfg.get("llm"), dict) else {}
            existing_llm.update(draft["llm"])
            raw_cfg["llm"] = existing_llm
            existing_ollama = raw_cfg.get("ollama") if isinstance(raw_cfg.get("ollama"), dict) else {}
            existing_ollama["url"] = draft["ollama"]["url"]
            existing_ollama["model"] = draft["ollama"]["model"]
            raw_cfg["ollama"] = existing_ollama
            CONFIG_PATH.write_text(
                json.dumps(raw_cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )

            # 2. Save/clear keys ONLY in workspace/llm_keys.json (0600)
            for prov in llm_client.CLOUD_PROVIDERS:
                typed = self._key_vars[prov].get().strip()
                if typed:
                    llm_client.save_api_key(ws, prov, typed)
                    self._key_vars[prov].set("")
                    self._key_cleared.discard(prov)
                elif prov in self._key_cleared:
                    llm_client.save_api_key(ws, prov, "")
                    self._key_cleared.discard(prov)
        except Exception as exc:
            self._status_lbl.configure(text=f"Save failed: {exc}", text_color="#f87171")
            return

        self._refresh_key_badges()
        self._app._refresh_llm_badge()
        self._app._append_log(
            f"[gui] Saved AI/LLM settings (provider={draft['llm']['provider']}); keys stored in workspace/{llm_client.KEYS_FILENAME}.\n"
        )
        self._status_lbl.configure(
            text=f"Saved! Active provider: {draft['llm']['provider']} ✓", text_color="#34d399"
        )


class AutoClipperApp(ctk.CTk):
    """Main desktop GUI window for auto-clipper."""

    def __init__(self) -> None:
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")
        super().__init__(fg_color=BG_ROOT, className="auto-clipper")

        self.title("Auto-Clipper")
        self.geometry("1160x920")
        self.minsize(960, 740)

        self._icon_photo: tk.PhotoImage | None = None
        self._header_icon: ctk.CTkImage | None = None
        self._apply_window_icon()

        # Runtime state
        self._proc: subprocess.Popen[bytes] | None = None
        self._cancelled = False
        self._is_preview_run = False
        self._is_review_pause_run = False
        self._event_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self._at_line_overwrite = False
        self._batch_log_tail = ""
        self._queue_placeholder_active = False
        self._preview_window: SplitPreviewWindow | None = None
        self._tiktok_window: TikTokManagerWindow | None = None
        self._review_window: ClipReviewWindow | None = None
        self._llm_window: LLMSettingsWindow | None = None
        self._publish_window = None
        self._profile_window = None
        self._active_profile_slug: str = ""
        self._profile_slug_by_label: dict[str, str] = {}
        self._copy_feedback_after_id: str | None = None
        self._action_buttons: list[ctk.CTkButton] = []
        self._settings_collapsed = False
        self._active_pipeline_step: str | None = None
        self._completed_pipeline_steps: set[str] = set()
        self._step_pill_labels: dict[str, ctk.CTkLabel] = {}
        self._plat_dot_labels: dict[str, ctk.CTkLabel] = {}
        self._plat_tooltips: dict[str, th.ToolTip] = {}

        # Read current config.json values without altering config.json
        cfg = self._load_config()
        whisper_cfg = cfg.get("whisper", {})
        clips_cfg = cfg.get("clips", {})
        tiktok_cfg = cfg.get("tiktok", {})
        audio_cfg = cfg.get("audio", {})
        current_whisper_model = str(whisper_cfg.get("model", "small.en"))
        current_lang = str(whisper_cfg.get("language", "en"))
        if current_lang not in LANGUAGE_OPTIONS:
            current_lang = "en"
        try:
            default_max_clips = max(1, int(clips_cfg.get("max_clips", 8)))
        except (TypeError, ValueError):
            default_max_clips = 8
        default_count_mode = str(clips_cfg.get("count_mode", "auto")).strip().lower()
        if default_count_mode not in COUNT_MODE_LABELS:
            default_count_mode = "auto"
        try:
            raw_min_q = float(clips_cfg.get("auto_min_score", 6.0))
            default_min_score = round(min(9.5, max(1.0, raw_min_q)) * 2.0) / 2.0
        except (TypeError, ValueError):
            default_min_score = 6.0

        model_choices = list(WHISPER_MODEL_OPTIONS)
        if current_whisper_model not in model_choices:
            model_choices.insert(0, current_whisper_model)

        # Tkinter variables
        self.url_var = tk.StringVar(value="")
        self.force_var = tk.BooleanVar(value=False)
        self.layout_var = tk.StringVar(value="smart_split")
        self.split_preset_var = tk.StringVar(value="cam_bottom_left")
        self.mode_var = tk.StringVar(value="auto")
        self.count_mode_label_var = tk.StringVar(value=COUNT_MODE_LABELS[default_count_mode])
        self.max_clips_var = tk.StringVar(value=str(default_max_clips))
        self.min_score_var = tk.DoubleVar(value=default_min_score)
        self.lang_var = tk.StringVar(value=current_lang)
        self.only_var = tk.StringVar(value="")
        self.whisper_model_var = tk.StringVar(value=current_whisper_model)
        self.autoscroll_var = tk.BooleanVar(value=True)
        default_interval_min = float(tiktok_cfg.get("publish_interval_minutes", 180))
        self.publish_every_var = tk.StringVar(value=_interval_preset_label(default_interval_min))
        self.auto_post_tiktok_var = tk.BooleanVar(
            value=bool(tiktok_cfg.get("auto_post_after_render", False))
        )
        ws_init = self._workspace_dir()
        yt_connected_init = youtube_pub.get_account_status(ws_init, cfg, verify_remote=False) is not None
        ig_connected_init = instagram_pub.get_account_status(ws_init, cfg, verify_remote=False) is not None
        self.plat_tiktok_var = tk.BooleanVar(value=True)
        self.plat_youtube_var = tk.BooleanVar(value=yt_connected_init)
        self.plat_instagram_var = tk.BooleanVar(value=ig_connected_init)
        self.normalize_audio_var = tk.BooleanVar(value=bool(audio_cfg.get("normalize", True)))
        self.cut_silences_var = tk.BooleanVar(value=bool(audio_cfg.get("cut_silences", False)))
        self.pause_for_review_var = tk.BooleanVar(value=False)
        self.profile_label_var = tk.StringVar(value=DEFAULT_PROFILE_LABEL)

        self._build_ui(model_choices, default_max_clips)
        self.refresh_creator_profiles_ui(apply_active=True)
        self._refresh_source_hint()
        self.refresh_platform_statuses()
        self._refresh_llm_badge()
        self._set_status("Idle")
        self._reset_pipeline_tracker()

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(50, self._poll_events)

    # ------------------------------------------------------------------ window & config helpers
    def _apply_window_icon(self) -> None:
        if not ICON_PATH.exists():
            return
        try:
            self._icon_photo = tk.PhotoImage(file=str(ICON_PATH))
            self.iconphoto(True, self._icon_photo)
            with Image.open(ICON_PATH) as pil_icon:
                rgba = pil_icon.convert("RGBA")
            self._header_icon = ctk.CTkImage(light_image=rgba, dark_image=rgba, size=(34, 34))
        except Exception:
            self._icon_photo = None
            self._header_icon = None

    def _load_config(self) -> dict:
        try:
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception as exc:
            self._enqueue_log(f"[gui] warning: could not read config.json: {exc}\n")
            return {}

    def _workspace_dir(self) -> Path:
        cfg = self._load_config()
        rel = Path(cfg.get("paths", {}).get("workspace", "workspace")).expanduser()
        return rel if rel.is_absolute() else (ROOT / rel)

    def _output_dir(self) -> Path:
        cfg = self._load_config()
        rel = Path(cfg.get("paths", {}).get("output", "output")).expanduser()
        return rel if rel.is_absolute() else (ROOT / rel)

    def _on_whisper_model_change(self, selected_model: str) -> None:
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            whisper_section = cfg.setdefault("whisper", {})
            if whisper_section.get("model") == selected_model:
                return
            whisper_section["model"] = selected_model
            CONFIG_PATH.write_text(
                json.dumps(cfg, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            self._append_log(f"[gui] Updated config.json -> whisper.model = {selected_model!r}\n")
        except Exception as exc:
            self._append_log(f"[gui] error updating config.json: {exc}\n")
            self._set_status("Error")

    # ------------------------------------------------------------------ UI layout
    def _build_ui(self, model_choices: list[str], default_max_clips: int = 8) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(4, weight=1)

        self._build_header()
        self._build_input_card()
        self._build_settings_card(model_choices, default_max_clips)
        self._build_tiktok_card()
        self._build_actions_and_console()

    def _build_header(self) -> None:
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=16, pady=(12, 4))
        header.grid_columnconfigure(1, weight=1)

        title_wrap = ctk.CTkFrame(header, fg_color="transparent")
        title_wrap.grid(row=0, column=0, sticky="w")

        if self._header_icon is not None:
            ctk.CTkLabel(title_wrap, text="", image=self._header_icon).grid(
                row=0, column=0, rowspan=2, padx=(0, 10), pady=2
            )

        ctk.CTkLabel(
            title_wrap,
            text="Auto-Clipper",
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(size=20, weight="bold"),
        ).grid(row=0, column=1, sticky="w")

        ctk.CTkLabel(
            title_wrap,
            text="16:9 VODs & Local Videos  →  9:16 Subtitled Clips  •  TikTok • YouTube Shorts • Instagram Reels",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11),
        ).grid(row=1, column=1, sticky="w")

        # Live compact status pills + toolbar buttons
        right_wrap = ctk.CTkFrame(header, fg_color="transparent")
        right_wrap.grid(row=0, column=2, sticky="e")

        self._llm_badge = ctk.CTkLabel(
            right_wrap,
            text="  ●  AI: Offline  ",
            corner_radius=12,
            height=28,
            padx=10,
            fg_color=th.STATUS_NEUTRAL_BG,
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11, weight="bold"),
            cursor="hand2",
        )
        self._llm_badge.grid(row=0, column=0, padx=(0, 6))
        self._llm_badge.bind("<Button-1>", lambda _e: self._open_llm_settings())
        attach_tooltip(self._llm_badge, "Active AI / LLM Engine for clip finding & social copy. Click to configure.")

        self._header_platforms_pill = ctk.CTkLabel(
            right_wrap,
            text="  ●  0/3 Platforms  ",
            corner_radius=12,
            height=28,
            padx=10,
            fg_color=th.STATUS_NEUTRAL_BG,
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11, weight="bold"),
            cursor="hand2",
        )
        self._header_platforms_pill.grid(row=0, column=1, padx=(0, 6))
        self._header_platforms_pill.bind("<Button-1>", lambda _e: self._open_publish_manager())
        attach_tooltip(self._header_platforms_pill, "Connected publishing accounts (TikTok, YouTube Shorts, Instagram Reels). Click to manage.")

        self._status_badge = ctk.CTkLabel(
            right_wrap,
            text="  ●  Idle  ",
            corner_radius=12,
            height=28,
            padx=10,
            font=ctk.CTkFont(size=11, weight="bold"),
        )
        self._status_badge.grid(row=0, column=2, padx=(0, 8))

        pub_mgr_btn = ctk.CTkButton(
            right_wrap,
            text="Publish Manager",
            width=124,
            height=30,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._open_publish_manager,
        )
        pub_mgr_btn.grid(row=0, column=3, padx=(0, 6))

        llm_btn = ctk.CTkButton(
            right_wrap,
            text="AI / LLM",
            width=82,
            height=30,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._open_llm_settings,
        )
        llm_btn.grid(row=0, column=4, padx=(0, 6))

        self._clear_cache_btn = ctk.CTkButton(
            right_wrap,
            text="Clear Cache",
            width=96,
            height=30,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=12),
            command=self._clear_cache,
        )
        self._clear_cache_btn.grid(row=0, column=5, padx=(0, 6))
        self._action_buttons.append(self._clear_cache_btn)
        attach_tooltip(self._clear_cache_btn, "Clean cached workspace media while preserving output/, auth tokens, queues, and API keys.")

        ctk.CTkButton(
            right_wrap,
            text="Output Folder",
            width=108,
            height=30,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=12),
            command=self._open_output_folder,
        ).grid(row=0, column=6)

    def _build_input_card(self) -> None:
        card = ctk.CTkFrame(
            self, fg_color=BG_CARD, corner_radius=th.CARD_RADIUS, border_width=1, border_color=BORDER_SUBTLE
        )
        card.grid(row=1, column=0, sticky="ew", padx=16, pady=4)
        card.grid_columnconfigure(0, weight=1)

        top_row = ctk.CTkFrame(card, fg_color="transparent")
        top_row.grid(row=0, column=0, columnspan=2, sticky="ew", padx=14, pady=(8, 4))
        top_row.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            top_row,
            text="SOURCE",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11, weight="bold"),
        ).grid(row=0, column=0, sticky="w")

        ctk.CTkLabel(
            top_row,
            text="  —  Paste one or more YouTube/Twitch URLs or local video paths (one per line)",
            text_color=TEXT_DIM,
            font=ctk.CTkFont(size=11),
        ).grid(row=0, column=1, sticky="w")

        self._source_hint_label = ctk.CTkLabel(
            top_row,
            text="",
            text_color=TEXT_DIM,
            font=ctk.CTkFont(size=11),
        )
        self._source_hint_label.grid(row=0, column=2, sticky="e", padx=(8, 10))

        self._queue_count_badge = ctk.CTkLabel(
            top_row,
            text="  0 videos  ",
            corner_radius=10,
            height=22,
            padx=8,
            fg_color="#232938",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11, weight="bold"),
        )
        self._queue_count_badge.grid(row=0, column=3, sticky="e")

        self._url_textbox = ctk.CTkTextbox(
            card,
            height=68,
            fg_color=BG_INPUT,
            border_width=1,
            border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY,
            corner_radius=th.INPUT_RADIUS,
            wrap="none",
            font=ctk.CTkFont(size=12),
        )
        self._url_textbox.grid(row=1, column=0, sticky="ew", padx=(14, 10), pady=(0, 10))

        inner_tb = getattr(self._url_textbox, "_textbox", self._url_textbox)
        inner_tb.bind("<FocusIn>", self._on_queue_focus_in)
        inner_tb.bind("<FocusOut>", self._on_queue_focus_out)
        inner_tb.bind("<KeyRelease>", self._on_queue_text_changed)
        inner_tb.bind("<ButtonRelease-2>", lambda _e: self.after(20, self._update_queue_counter))
        inner_tb.bind("<<Paste>>", lambda _e: self.after(20, self._update_queue_counter))

        right_col = ctk.CTkFrame(card, fg_color="transparent")
        right_col.grid(row=1, column=1, sticky="ns", padx=(0, 14), pady=(0, 12))

        btn_row = ctk.CTkFrame(right_col, fg_color="transparent")
        btn_row.grid(row=0, column=0, sticky="ew", pady=(0, 10))

        browse_btn = ctk.CTkButton(
            btn_row,
            text="Add Local File(s)",
            width=152,
            height=36,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=13),
            command=self._browse_local_files,
        )
        browse_btn.grid(row=0, column=0, padx=(0, 6))
        self._action_buttons.append(browse_btn)

        clear_btn = ctk.CTkButton(
            btn_row,
            text="Clear",
            width=72,
            height=36,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=13),
            command=self._clear_queue,
        )
        clear_btn.grid(row=0, column=1)
        self._action_buttons.append(clear_btn)

        self._force_checkbox = ctk.CTkCheckBox(
            right_col,
            text="Force (--force)",
            variable=self.force_var,
            checkbox_width=20,
            checkbox_height=20,
            border_color=BORDER_INPUT,
            fg_color=BTN_PRIMARY,
            hover_color=BTN_PRIMARY_HOVER,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(size=13),
        )
        self._force_checkbox.grid(row=1, column=0, sticky="w", padx=2)
        attach_tooltip(
            self._force_checkbox,
            "Re-run cached steps (re-download, re-transcribe, or regenerate clips.json even if files already exist).",
        )

        self._show_queue_placeholder()
        self._update_queue_counter()

    def _show_queue_placeholder(self) -> None:
        self._queue_placeholder_active = True
        self._url_textbox.configure(text_color=TEXT_DIM)
        self._url_textbox.delete("1.0", "end")
        self._url_textbox.insert("1.0", QUEUE_PLACEHOLDER)

    def _hide_queue_placeholder(self) -> None:
        if self._queue_placeholder_active:
            self._queue_placeholder_active = False
            self._url_textbox.delete("1.0", "end")
            self._url_textbox.configure(text_color=TEXT_PRIMARY)

    def _on_queue_focus_in(self, _event: tk.Event | None = None) -> None:
        if self._queue_placeholder_active:
            self._hide_queue_placeholder()

    def _on_queue_focus_out(self, _event: tk.Event | None = None) -> None:
        if not self._queue_placeholder_active:
            raw = self._url_textbox.get("1.0", "end-1c").strip()
            if not raw:
                self._show_queue_placeholder()
        self._update_queue_counter()

    def _on_queue_text_changed(self, _event: tk.Event | None = None) -> None:
        if self._queue_placeholder_active:
            current = self._url_textbox.get("1.0", "end-1c")
            if current != QUEUE_PLACEHOLDER:
                cleaned = current.replace(QUEUE_PLACEHOLDER, "")
                self._queue_placeholder_active = False
                self._url_textbox.configure(text_color=TEXT_PRIMARY)
                self._url_textbox.delete("1.0", "end")
                if cleaned:
                    self._url_textbox.insert("1.0", cleaned)
        self._update_queue_counter()

    def get_queued_sources(self) -> list[str]:
        """Return ordered, deduplicated video URLs/local file paths from the Multi-Video Queue box."""
        if self._queue_placeholder_active:
            return []
        raw_text = self._url_textbox.get("1.0", "end-1c")
        sources: list[str] = []
        seen: set[str] = set()
        for line in raw_text.splitlines():
            entry = line.strip()
            if not entry or entry.startswith("#") or entry == QUEUE_PLACEHOLDER:
                continue
            if entry not in seen:
                seen.add(entry)
                sources.append(entry)
        return sources

    def set_queue_sources(self, sources: list[str]) -> None:
        cleaned = [s.strip() for s in sources if s and s.strip() and not s.strip().startswith("#")]
        if not cleaned:
            self._clear_queue()
            return
        self._hide_queue_placeholder()
        self._url_textbox.delete("1.0", "end")
        self._url_textbox.insert("1.0", "\n".join(cleaned))
        self._update_queue_counter()

    def append_queue_sources(self, new_sources: list[str]) -> int:
        existing = self.get_queued_sources()
        seen = set(existing)
        added = 0
        for item in new_sources:
            clean = item.strip()
            if clean and not clean.startswith("#") and clean not in seen:
                existing.append(clean)
                seen.add(clean)
                added += 1
        if existing:
            self._hide_queue_placeholder()
            self._url_textbox.delete("1.0", "end")
            self._url_textbox.insert("1.0", "\n".join(existing))
        self._update_queue_counter()
        return added

    def _clear_queue(self) -> None:
        self._url_textbox.delete("1.0", "end")
        focus_w = self.focus_get()
        inner_tb = getattr(self._url_textbox, "_textbox", None)
        if focus_w is not None and (focus_w == self._url_textbox or focus_w == inner_tb):
            self._queue_placeholder_active = False
            self._url_textbox.configure(text_color=TEXT_PRIMARY)
        else:
            self._show_queue_placeholder()
        self._update_queue_counter()

    def _update_queue_counter(self) -> None:
        sources = self.get_queued_sources()
        self.url_var.set("\n".join(sources))
        n = len(sources)
        if n == 0:
            self._queue_count_badge.configure(
                text="  0 videos  ", fg_color="#232938", text_color=TEXT_MUTED
            )
        elif n == 1:
            self._queue_count_badge.configure(
                text="  1 video  ", fg_color="#1e3a8a", text_color="#60a5fa"
            )
        else:
            self._queue_count_badge.configure(
                text=f"  {n} videos queued  ", fg_color="#064e3b", text_color="#34d399"
            )

    def _build_settings_card(self, model_choices: list[str], default_max_clips: int = 8) -> None:
        card = ctk.CTkFrame(
            self, fg_color=BG_CARD, corner_radius=th.CARD_RADIUS, border_width=1, border_color=BORDER_SUBTLE
        )
        card.grid(row=2, column=0, sticky="ew", padx=16, pady=4)
        card.grid_columnconfigure(0, weight=1)

        hdr = ctk.CTkFrame(card, fg_color="transparent")
        hdr.grid(row=0, column=0, sticky="ew", padx=14, pady=(8, 4))
        hdr.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            hdr,
            text="PIPELINE & REFRAMING",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11, weight="bold"),
        ).grid(row=0, column=0, sticky="w")

        self._settings_summary_lbl = ctk.CTkLabel(
            hdr,
            text="",
            text_color=TEXT_DIM,
            font=ctk.CTkFont(size=11),
        )
        self._settings_summary_lbl.grid(row=0, column=1, sticky="w", padx=(12, 8))

        prof_wrap = ctk.CTkFrame(hdr, fg_color="transparent")
        prof_wrap.grid(row=0, column=2, sticky="e", padx=(0, 8))
        ctk.CTkLabel(
            prof_wrap,
            text="Creator Profile:",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11),
        ).grid(row=0, column=0, padx=(0, 6))
        self._profile_menu = ctk.CTkOptionMenu(
            prof_wrap,
            variable=self.profile_label_var,
            values=[DEFAULT_PROFILE_LABEL],
            width=180,
            height=24,
            fg_color=BG_INPUT,
            button_color=BTN_SECONDARY,
            button_hover_color=BTN_SECONDARY_HOVER,
            dropdown_fg_color=BG_CARD,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(size=11, weight="bold"),
            command=self._on_profile_dropdown_change,
        )
        self._profile_menu.grid(row=0, column=1, padx=(0, 6))
        attach_tooltip(
            self._profile_menu,
            "Switch saved Creator / Channel Profiles (layout, webcam box, subtitle style, hook banner, watermark, hashtags) without modifying global config.json.",
        )
        self._profiles_btn = ctk.CTkButton(
            prof_wrap,
            text="Profiles",
            width=72,
            height=24,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=11, weight="bold"),
            command=self._open_profile_manager,
        )
        self._profiles_btn.grid(row=0, column=2)

        self._toggle_settings_btn = ctk.CTkButton(
            hdr,
            text="▾ Compact",
            width=84,
            height=24,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=11),
            command=self._toggle_settings_body,
        )
        self._toggle_settings_btn.grid(row=0, column=3, sticky="e")
        attach_tooltip(self._toggle_settings_btn, "Collapse settings to maximize Live Pipeline Output height on smaller screens.")

        body = ctk.CTkFrame(card, fg_color="transparent")
        body.grid(row=1, column=0, sticky="ew", padx=0, pady=0)
        for col in range(4):
            body.grid_columnconfigure(col, weight=1, uniform="settings")
        self._settings_body = body

        # Row 1: Layout | Split Preset | Clip Mode | Whisper Model
        layout_menu = self._make_dropdown(
            body,
            row=0,
            col=0,
            label="Reframing Layout",
            variable=self.layout_var,
            values=LAYOUT_OPTIONS,
        )
        attach_tooltip(
            layout_menu,
            "smart_split: auto-detects fullscreen facecam vs corner webcam + content shots.\nsmart_face: dynamic face tracking.\nsplit/blur_bg/center: fast pure-FFmpeg layouts.",
        )
        self._make_dropdown(
            body,
            row=0,
            col=1,
            label="Split Preset",
            variable=self.split_preset_var,
            values=SPLIT_PRESET_OPTIONS,
        )
        mode_menu = self._make_dropdown(
            body,
            row=0,
            col=2,
            label="Clip Mode",
            variable=self.mode_var,
            values=MODE_OPTIONS,
        )
        attach_tooltip(
            mode_menu,
            "auto: fast local audio+text detector.\nhybrid: auto + AI titles/copy.\nllm: semantic Cloud/Local LLM clip selection (falls back to auto).",
        )
        self._make_dropdown(
            body,
            row=0,
            col=3,
            label="Whisper Model (config.json)",
            variable=self.whisper_model_var,
            values=model_choices,
            command=self._on_whisper_model_change,
        )

        # Row 2: Clip Count Mode | Max/Fixed Clips | Min Quality (colspan=2)
        self._make_dropdown(
            body,
            row=1,
            col=0,
            label="Clip Count Mode",
            variable=self.count_mode_label_var,
            values=COUNT_MODE_OPTIONS,
            command=self._on_count_mode_change,
        )
        self._max_clips_entry, self._max_clips_label = self._make_labeled_entry(
            body,
            row=1,
            col=1,
            label="Max Clips",
            variable=self.max_clips_var,
            placeholder=str(default_max_clips),
        )
        self._build_min_quality_cell(body, row=1, col=2, colspan=2)

        # Row 3: Language | Only Clips (--only)
        self._make_dropdown(
            body,
            row=2,
            col=0,
            label="Language",
            variable=self.lang_var,
            values=LANGUAGE_OPTIONS,
            bottom_pad=4,
        )
        self._make_entry(
            body,
            row=2,
            col=1,
            colspan=3,
            label="Only Clips (--only, optional)",
            variable=self.only_var,
            placeholder="Leave empty for all, or e.g. 1,2 or 2-4",
            bottom_pad=4,
        )

        # Row 4: Broadcast Audio Mastering toggles
        audio_row = ctk.CTkFrame(body, fg_color="transparent")
        audio_row.grid(row=3, column=0, columnspan=4, sticky="ew", padx=14, pady=(2, 8))
        ctk.CTkLabel(
            audio_row,
            text="AUDIO MASTERING:",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11, weight="bold"),
        ).grid(row=0, column=0, sticky="w", padx=(0, 12))
        cb_norm = ctk.CTkCheckBox(
            audio_row,
            text="Normalize Audio (-14 LUFS, 2-pass loudnorm)",
            variable=self.normalize_audio_var,
            checkbox_width=18,
            checkbox_height=18,
            border_color=BORDER_INPUT,
            fg_color=BTN_TEAL,
            hover_color=BTN_TEAL_HOVER,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(size=12),
        )
        cb_norm.grid(row=0, column=1, sticky="w", padx=(0, 20))
        attach_tooltip(cb_norm, "Applies gentle 75 Hz high-pass filter + 2-pass EBU R128 loudness normalization to -14 LUFS (-1.5 dBTP).")
        cb_sil = ctk.CTkCheckBox(
            audio_row,
            text="Cut Dead Silences (frame-accurate jump-cut)",
            variable=self.cut_silences_var,
            checkbox_width=18,
            checkbox_height=18,
            border_color=BORDER_INPUT,
            fg_color=BTN_REVIEW,
            hover_color=BTN_REVIEW_HOVER,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(size=12),
        )
        cb_sil.grid(row=0, column=2, sticky="w")
        attach_tooltip(cb_sil, "Removes awkward internal dead silences while keeping video, audio, and .ass word subtitles strictly synced.")
        self._sync_count_mode_ui()

    def _toggle_settings_body(self) -> None:
        self._settings_collapsed = not self._settings_collapsed
        if self._settings_collapsed:
            self._settings_body.grid_remove()
            self._toggle_settings_btn.configure(text="▸ Expand")
            self._settings_summary_lbl.configure(
                text=f"{self.layout_var.get()}  •  mode={self.mode_var.get()}  •  whisper={self.whisper_model_var.get()}  •  max={self.max_clips_var.get()}"
            )
        else:
            self._settings_body.grid(row=1, column=0, sticky="ew", padx=0, pady=0)
            self._toggle_settings_btn.configure(text="▾ Compact")
            self._settings_summary_lbl.configure(text="")

    def _current_count_mode(self) -> str:
        return COUNT_MODE_BY_LABEL.get(self.count_mode_label_var.get(), "auto")

    def _on_count_mode_change(self, _choice: str) -> None:
        self._sync_count_mode_ui()

    def _on_min_quality_change(self, raw_val: float) -> None:
        snapped = round(min(9.5, max(1.0, float(raw_val))) * 2.0) / 2.0
        self.min_score_var.set(snapped)
        self._min_quality_badge.configure(text=f"{snapped:.1f}")

    def _sync_count_mode_ui(self) -> None:
        is_auto = self._current_count_mode() == "auto"
        self._max_clips_label.configure(text="Max Clips" if is_auto else "Fixed Clips")
        if is_auto:
            self._min_quality_slider.configure(
                state="normal",
                progress_color=BTN_PRIMARY,
                button_color=BTN_PRIMARY,
                button_hover_color=BTN_PRIMARY_HOVER,
            )
            self._min_quality_title_label.configure(text_color=TEXT_MUTED)
            self._min_quality_hint_label.configure(text="higher = stricter", text_color=TEXT_DIM)
            self._min_quality_badge.configure(text_color=TEXT_PRIMARY, border_color=BORDER_INPUT)
        else:
            self._min_quality_slider.configure(
                state="disabled",
                progress_color=BORDER_SUBTLE,
                button_color=TEXT_DIM,
                button_hover_color=TEXT_DIM,
            )
            self._min_quality_title_label.configure(text_color=TEXT_DIM)
            self._min_quality_hint_label.configure(text="ignored in Fixed mode", text_color=TEXT_DIM)
            self._min_quality_badge.configure(text_color=TEXT_DIM, border_color=BORDER_SUBTLE)

    def _build_min_quality_cell(
        self,
        parent: ctk.CTkFrame,
        *,
        row: int,
        col: int,
        colspan: int = 2,
        bottom_pad: int = 8,
    ) -> None:
        cell = ctk.CTkFrame(parent, fg_color="transparent")
        cell.grid(
            row=row, column=col, columnspan=colspan, sticky="ew", padx=12, pady=(2, bottom_pad)
        )
        cell.grid_columnconfigure(0, weight=1)

        hdr = ctk.CTkFrame(cell, fg_color="transparent")
        hdr.grid(row=0, column=0, sticky="ew", pady=(0, 3))
        hdr.grid_columnconfigure(0, weight=1)

        self._min_quality_title_label = ctk.CTkLabel(
            hdr, text="Min Quality (1.0–9.5)", text_color=TEXT_MUTED, font=ctk.CTkFont(size=12)
        )
        self._min_quality_title_label.grid(row=0, column=0, sticky="w")

        self._min_quality_hint_label = ctk.CTkLabel(
            hdr, text="higher = stricter", text_color=TEXT_DIM, font=ctk.CTkFont(size=11)
        )
        self._min_quality_hint_label.grid(row=0, column=1, sticky="e")

        ctrl = ctk.CTkFrame(
            cell,
            height=34,
            fg_color=BG_INPUT,
            corner_radius=6,
            border_width=1,
            border_color=BORDER_INPUT,
        )
        ctrl.grid(row=1, column=0, sticky="ew")
        ctrl.grid_propagate(False)
        ctrl.grid_columnconfigure(0, weight=1)
        ctrl.grid_rowconfigure(0, weight=1)

        self._min_quality_slider = ctk.CTkSlider(
            ctrl,
            from_=1.0,
            to=9.5,
            number_of_steps=17,
            variable=self.min_score_var,
            command=self._on_min_quality_change,
            height=16,
            fg_color=BORDER_SUBTLE,
            progress_color=BTN_PRIMARY,
            button_color=BTN_PRIMARY,
            button_hover_color=BTN_PRIMARY_HOVER,
        )
        self._min_quality_slider.grid(row=0, column=0, sticky="ew", padx=(12, 8))

        self._min_quality_badge = ctk.CTkButton(
            ctrl,
            text=f"{self.min_score_var.get():.1f}",
            width=48,
            height=24,
            corner_radius=5,
            fg_color=BG_CARD,
            hover=False,
            border_width=1,
            border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family="DejaVu Sans Mono", size=12, weight="bold"),
        )
        self._min_quality_badge.grid(row=0, column=1, padx=(0, 8))

    def _make_dropdown(
        self,
        parent: ctk.CTkFrame,
        *,
        row: int,
        col: int,
        label: str,
        variable: tk.StringVar,
        values: list[str],
        command=None,
        bottom_pad: int = 8,
    ) -> ctk.CTkOptionMenu:
        cell = ctk.CTkFrame(parent, fg_color="transparent")
        cell.grid(row=row, column=col, sticky="ew", padx=12, pady=(2, bottom_pad))
        cell.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            cell, text=label, text_color=TEXT_MUTED, font=ctk.CTkFont(size=12)
        ).grid(row=0, column=0, sticky="w", pady=(0, 3))

        menu = ctk.CTkOptionMenu(
            cell,
            variable=variable,
            values=values,
            command=command,
            height=34,
            fg_color=BG_INPUT,
            button_color=BTN_SECONDARY,
            button_hover_color=BTN_SECONDARY_HOVER,
            dropdown_fg_color=BG_CARD,
            dropdown_hover_color=BTN_SECONDARY_HOVER,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(size=13),
        )
        menu.grid(row=1, column=0, sticky="ew")
        return menu

    def _make_labeled_entry(
        self,
        parent: ctk.CTkFrame,
        *,
        row: int,
        col: int,
        label: str,
        variable: tk.StringVar,
        placeholder: str,
        colspan: int = 1,
        bottom_pad: int = 8,
    ) -> tuple[ctk.CTkEntry, ctk.CTkLabel]:
        cell = ctk.CTkFrame(parent, fg_color="transparent")
        cell.grid(
            row=row, column=col, columnspan=colspan, sticky="ew", padx=12, pady=(2, bottom_pad)
        )
        cell.grid_columnconfigure(0, weight=1)

        lbl = ctk.CTkLabel(
            cell, text=label, text_color=TEXT_MUTED, font=ctk.CTkFont(size=12)
        )
        lbl.grid(row=0, column=0, sticky="w", pady=(0, 3))

        entry = ctk.CTkEntry(
            cell,
            textvariable=variable,
            placeholder_text=placeholder,
            height=34,
            fg_color=BG_INPUT,
            border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(size=13),
        )
        entry.grid(row=1, column=0, sticky="ew")
        return entry, lbl

    def _make_entry(
        self,
        parent: ctk.CTkFrame,
        *,
        row: int,
        col: int,
        label: str,
        variable: tk.StringVar,
        placeholder: str,
        colspan: int = 1,
        bottom_pad: int = 8,
    ) -> ctk.CTkEntry:
        entry, _ = self._make_labeled_entry(
            parent,
            row=row,
            col=col,
            label=label,
            variable=variable,
            placeholder=placeholder,
            colspan=colspan,
            bottom_pad=bottom_pad,
        )
        return entry

    def _build_tiktok_card(self) -> None:
        """Multi-Platform Auto-Publish bar (TikTok, YouTube Shorts, Instagram Reels) + Background Scheduler pill."""
        card = ctk.CTkFrame(
            self, fg_color=BG_CARD, corner_radius=th.CARD_RADIUS, border_width=1, border_color=BORDER_SUBTLE
        )
        card.grid(row=3, column=0, sticky="ew", padx=16, pady=4)
        card.grid_columnconfigure(0, weight=1)

        # Header row: micro-header + clickable Background Scheduler / Queue pill
        hdr = ctk.CTkFrame(card, fg_color="transparent")
        hdr.grid(row=0, column=0, sticky="ew", padx=14, pady=(8, 4))
        hdr.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            hdr,
            text="AUTO-PUBLISH",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11, weight="bold"),
        ).grid(row=0, column=0, sticky="w")

        self._scheduler_pill = ctk.CTkButton(
            hdr,
            text="⏱ Queue: 0 pending • Timer: Off",
            height=24,
            corner_radius=10,
            fg_color=th.STATUS_NEUTRAL_BG,
            hover_color=BTN_SECONDARY_HOVER,
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11, weight="bold"),
            command=lambda: self._open_publish_manager(initial_tab="Clips & Queue"),
        )
        self._scheduler_pill.grid(row=0, column=1, sticky="e")
        attach_tooltip(
            self._scheduler_pill,
            "Unified background queue & systemd timer status (TikTok + YouTube + Instagram). Click to inspect/manage queue.",
        )

        # Controls row: Platform toggles + live status dots | Interval + Auto-post | Action buttons
        bar = ctk.CTkFrame(card, fg_color="transparent")
        bar.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 10))
        bar.grid_columnconfigure(1, weight=1)

        plats_wrap = ctk.CTkFrame(bar, fg_color=BG_INPUT, corner_radius=8, border_width=1, border_color=BORDER_SUBTLE)
        plats_wrap.grid(row=0, column=0, sticky="w", padx=(0, 10))

        plat_defs = [
            ("tiktok", "TikTok", self.plat_tiktok_var, COLOR_TIKTOK, COLOR_TIKTOK_HOVER),
            ("youtube", "YouTube Shorts", self.plat_youtube_var, COLOR_YOUTUBE, COLOR_YOUTUBE_HOVER),
            ("instagram", "Instagram Reels", self.plat_instagram_var, COLOR_INSTAGRAM, COLOR_INSTAGRAM_HOVER),
        ]
        for idx, (pkey, plabel, pvar, pfg, phov) in enumerate(plat_defs):
            pcell = ctk.CTkFrame(plats_wrap, fg_color="transparent")
            pcell.grid(row=0, column=idx, padx=(10 if idx == 0 else 6, 10 if idx == 2 else 6), pady=5)
            ctk.CTkCheckBox(
                pcell,
                text=plabel,
                variable=pvar,
                checkbox_width=18,
                checkbox_height=18,
                border_color=BORDER_INPUT,
                fg_color=pfg,
                hover_color=phov,
                text_color=TEXT_PRIMARY,
                font=ctk.CTkFont(size=12, weight="bold"),
            ).grid(row=0, column=0, padx=(0, 4))
            dot = ctk.CTkLabel(
                pcell,
                text="●",
                text_color=TEXT_DIM,
                font=ctk.CTkFont(size=13, weight="bold"),
                cursor="hand2",
            )
            dot.grid(row=0, column=1)
            tab_map = {"tiktok": "TikTok", "youtube": "YouTube Shorts", "instagram": "Instagram Reels"}
            dot.bind("<Button-1>", lambda _e, t=tab_map[pkey]: self._open_publish_manager(initial_tab=t))
            self._plat_dot_labels[pkey] = dot
            self._plat_tooltips[pkey] = attach_tooltip(dot, f"{plabel}: checking status...")

        mid = ctk.CTkFrame(bar, fg_color="transparent")
        mid.grid(row=0, column=1, sticky="w", padx=4)

        ctk.CTkLabel(
            mid,
            text="Every:",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=12),
        ).grid(row=0, column=0, padx=(0, 6))

        self._publish_every_combo = ctk.CTkComboBox(
            mid,
            variable=self.publish_every_var,
            values=PUBLISH_INTERVAL_OPTIONS,
            width=126,
            height=32,
            fg_color=BG_INPUT,
            border_color=BORDER_INPUT,
            button_color=BTN_SECONDARY,
            button_hover_color=BTN_SECONDARY_HOVER,
            dropdown_fg_color=BG_CARD,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(size=12),
        )
        self._publish_every_combo.grid(row=0, column=1, padx=(0, 12))

        cb_auto = ctk.CTkCheckBox(
            mid,
            text="Auto-post after Render",
            variable=self.auto_post_tiktok_var,
            checkbox_width=18,
            checkbox_height=18,
            border_color=BORDER_INPUT,
            fg_color=BTN_PINK,
            hover_color=BTN_PINK_HOVER,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(size=12),
        )
        cb_auto.grid(row=0, column=2)
        attach_tooltip(cb_auto, "Automatically publish/enqueue to the checked platform(s) right after Render finishes.")

        btns = ctk.CTkFrame(bar, fg_color="transparent")
        btns.grid(row=0, column=2, sticky="e")

        ctk.CTkButton(
            btns,
            text="Publish Manager",
            width=128,
            height=32,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._open_publish_manager,
        ).grid(row=0, column=0, padx=(0, 6))

        dry_btn = ctk.CTkButton(
            btns,
            text="Dry-Run Preview",
            width=126,
            height=32,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=12),
            command=self._start_publish_dry_run,
        )
        dry_btn.grid(row=0, column=1, padx=(0, 6))
        self._action_buttons.append(dry_btn)

        pub_btn = ctk.CTkButton(
            btns,
            text="▲  Publish / Enqueue",
            width=162,
            height=32,
            fg_color=BTN_PINK,
            hover_color=BTN_PINK_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=lambda: self._start_step("publish"),
        )
        pub_btn.grid(row=0, column=2)
        self._action_buttons.append(pub_btn)

    def _build_actions_and_console(self) -> None:
        container = ctk.CTkFrame(
            self, fg_color=BG_CARD, corner_radius=th.CARD_RADIUS, border_width=1, border_color=BORDER_SUBTLE
        )
        container.grid(row=4, column=0, sticky="nsew", padx=16, pady=(4, 14))
        container.grid_columnconfigure(0, weight=1)
        container.grid_rowconfigure(5, weight=1)

        # Action buttons bar
        actions = ctk.CTkFrame(container, fg_color="transparent")
        actions.grid(row=0, column=0, sticky="ew", padx=14, pady=(10, 4))
        for col in range(8):
            actions.grid_columnconfigure(col, weight=2 if col in (0, 4) else 1)

        run_all_btn = ctk.CTkButton(
            actions,
            text="▶  Run Full Pipeline",
            height=38,
            fg_color=BTN_PRIMARY,
            hover_color=BTN_PRIMARY_HOVER,
            font=ctk.CTkFont(size=14, weight="bold"),
            command=lambda: self._start_step("all"),
        )
        run_all_btn.grid(row=0, column=0, sticky="ew", padx=(0, 6))
        self._action_buttons.append(run_all_btn)

        pre_review_steps = [
            ("Download", "download"),
            ("Transcribe", "transcribe"),
            ("Find Clips", "find"),
        ]
        for idx, (label, step_name) in enumerate(pre_review_steps, start=1):
            btn = ctk.CTkButton(
                actions,
                text=label,
                height=38,
                fg_color=BTN_SECONDARY,
                hover_color=BTN_SECONDARY_HOVER,
                border_width=1,
                border_color=BORDER_INPUT,
                font=ctk.CTkFont(size=12),
                command=lambda s=step_name: self._start_step(s),
            )
            btn.grid(row=0, column=idx, sticky="ew", padx=3)
            self._action_buttons.append(btn)

        review_btn = ctk.CTkButton(
            actions,
            text="✎  Review & Edit Clips",
            height=38,
            fg_color=BTN_REVIEW,
            hover_color=BTN_REVIEW_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=lambda: self._open_clip_review(continue_pipeline=False),
        )
        review_btn.grid(row=0, column=4, sticky="ew", padx=5)
        self._action_buttons.append(review_btn)

        render_btn = ctk.CTkButton(
            actions,
            text="Render",
            height=38,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=12),
            command=lambda: self._start_step("render"),
        )
        render_btn.grid(row=0, column=5, sticky="ew", padx=3)
        self._action_buttons.append(render_btn)

        preview_btn = ctk.CTkButton(
            actions,
            text="Preview Split",
            height=38,
            fg_color=BTN_TEAL,
            hover_color=BTN_TEAL_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._start_preview_split,
        )
        preview_btn.grid(row=0, column=6, sticky="ew", padx=(5, 4))
        self._action_buttons.append(preview_btn)

        self._stop_btn = ctk.CTkButton(
            actions,
            text="■  Stop",
            height=38,
            fg_color=BTN_DANGER,
            hover_color=BTN_DANGER_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            state="disabled",
            command=self._stop_process,
        )
        self._stop_btn.grid(row=0, column=7, sticky="ew", padx=(4, 0))

        # Review gate option row right below Run Full Pipeline
        review_gate_bar = ctk.CTkFrame(container, fg_color="transparent")
        review_gate_bar.grid(row=1, column=0, sticky="ew", padx=16, pady=(0, 4))
        cb_pause = ctk.CTkCheckBox(
            review_gate_bar,
            text="Pause for Review before Render (runs Download → Transcribe → Find, then opens Review Studio)",
            variable=self.pause_for_review_var,
            checkbox_width=17,
            checkbox_height=17,
            border_color=BORDER_INPUT,
            fg_color=BTN_REVIEW,
            hover_color=BTN_REVIEW_HOVER,
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11),
        )
        cb_pause.grid(row=0, column=0, sticky="w")
        attach_tooltip(
            cb_pause,
            "Stops after Find Clips and opens the Review Studio so you can approve clips and fix Whisper subtitle typos before rendering.",
        )

        # Visual 5-step pipeline tracker
        tracker = ctk.CTkFrame(
            container, fg_color=BG_INPUT, corner_radius=8, border_width=1, border_color=BORDER_SUBTLE
        )
        tracker.grid(row=2, column=0, sticky="ew", padx=14, pady=(2, 6))
        for idx, (skey, slabel) in enumerate(PIPELINE_STEP_SPECS):
            col_pill = idx * 2
            tracker.grid_columnconfigure(col_pill, weight=1)
            pill = ctk.CTkLabel(
                tracker,
                text=slabel,
                height=26,
                corner_radius=6,
                fg_color=th.STATUS_NEUTRAL_BG,
                text_color=TEXT_DIM,
                font=ctk.CTkFont(size=11, weight="bold"),
            )
            pill.grid(row=0, column=col_pill, sticky="ew", padx=5, pady=5)
            self._step_pill_labels[skey] = pill
            if idx < len(PIPELINE_STEP_SPECS) - 1:
                ctk.CTkLabel(
                    tracker, text="→", text_color=TEXT_DIM, font=ctk.CTkFont(size=12, weight="bold")
                ).grid(row=0, column=col_pill + 1, padx=0)

        # Progress bar
        self._progress_bar = ctk.CTkProgressBar(
            container,
            height=6,
            corner_radius=3,
            fg_color=BG_INPUT,
            progress_color=BTN_PRIMARY,
            mode="determinate",
        )
        self._progress_bar.grid(row=3, column=0, sticky="ew", padx=14, pady=(0, 6))
        self._progress_bar.set(0.0)

        # Log console header
        log_bar = ctk.CTkFrame(container, fg_color="transparent")
        log_bar.grid(row=4, column=0, sticky="ew", padx=14, pady=(0, 4))
        log_bar.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            log_bar,
            text="LIVE PIPELINE OUTPUT",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11, weight="bold"),
        ).grid(row=0, column=0, sticky="w")

        ctk.CTkCheckBox(
            log_bar,
            text="Auto-scroll",
            variable=self.autoscroll_var,
            checkbox_width=17,
            checkbox_height=17,
            border_color=BORDER_INPUT,
            fg_color=BTN_PRIMARY,
            hover_color=BTN_PRIMARY_HOVER,
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11),
        ).grid(row=0, column=1, padx=(0, 10))

        self._copy_log_btn = ctk.CTkButton(
            log_bar,
            text="Copy Log",
            width=88,
            height=26,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=11),
            command=self._copy_log,
        )
        self._copy_log_btn.grid(row=0, column=2, padx=(0, 6))

        ctk.CTkButton(
            log_bar,
            text="Clear",
            width=72,
            height=26,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=11),
            command=self._clear_log,
        ).grid(row=0, column=3)

        # Scrollable console textbox with subtle color tagging
        self._log_box = ctk.CTkTextbox(
            container,
            fg_color=BG_CONSOLE,
            border_width=1,
            border_color=BORDER_SUBTLE,
            text_color="#e2e8f0",
            corner_radius=th.INPUT_RADIUS,
            wrap="word",
            font=ctk.CTkFont(family="DejaVu Sans Mono", size=12),
            state="disabled",
        )
        self._log_box.grid(row=5, column=0, sticky="nsew", padx=14, pady=(0, 12))
        self._configure_log_tags()

        self._append_log(
            f"[gui] Auto-Clipper ready  (Python: {sys.executable})\n"
            f"[gui] Paste a video URL or local file and click 'Run Full Pipeline'.\n"
        )

    def _configure_log_tags(self) -> None:
        inner = getattr(self._log_box, "_textbox", None)
        if inner is None:
            return
        try:
            inner.tag_configure("log_err", foreground=th.STATUS_ERROR_FG)
            inner.tag_configure("log_warn", foreground=th.STATUS_WARNING_FG)
            inner.tag_configure("log_ok", foreground=th.STATUS_SUCCESS_FG)
            inner.tag_configure("log_cmd", foreground=th.STATUS_INFO_FG)
            inner.tag_configure("log_hdr", foreground=TEXT_PRIMARY)
        except tk.TclError:
            pass

    @staticmethod
    def _classify_log_tag(line: str) -> str | None:
        low = line.lower()
        if line.startswith("[gui] $ "):
            return "log_cmd"
        if "==========" in line:
            return "log_hdr"
        if "failed" in low or "error:" in low or "traceback" in low or "exited with code" in low:
            return "log_err"
        if "warning:" in low or "skipping" in low or "falling back" in low or "retrying" in low:
            return "log_warn"
        if (
            "completed successfully" in low
            or "published " in low
            or "preflight ok" in low
            or "saved " in low
            or "✓" in line
        ):
            return "log_ok"
        return None

    def _reset_pipeline_tracker(self) -> None:
        self._active_pipeline_step = None
        self._completed_pipeline_steps.clear()
        for skey, slabel in PIPELINE_STEP_SPECS:
            pill = self._step_pill_labels.get(skey)
            if pill is not None:
                pill.configure(text=slabel, fg_color=th.STATUS_NEUTRAL_BG, text_color=TEXT_DIM)

    def _set_pipeline_step(self, step_key: str) -> None:
        order = [k for k, _ in PIPELINE_STEP_SPECS]
        if step_key not in order:
            return
        idx_new = order.index(step_key)
        if self._active_pipeline_step and self._active_pipeline_step in order:
            idx_old = order.index(self._active_pipeline_step)
            if idx_new > idx_old:
                for prev_k in order[:idx_new]:
                    self._completed_pipeline_steps.add(prev_k)
        self._active_pipeline_step = step_key
        for skey, slabel in PIPELINE_STEP_SPECS:
            pill = self._step_pill_labels.get(skey)
            if pill is None:
                continue
            if skey == step_key:
                pill.configure(text=f"● {slabel}", fg_color=th.STATUS_INFO_BG, text_color=th.STATUS_INFO_FG)
            elif skey in self._completed_pipeline_steps:
                pill.configure(text=f"✓ {slabel}", fg_color=th.STATUS_SUCCESS_BG, text_color=th.STATUS_SUCCESS_FG)
            else:
                pill.configure(text=slabel, fg_color=th.STATUS_NEUTRAL_BG, text_color=TEXT_DIM)

    def _complete_pipeline_tracker(self, returncode: int) -> None:
        if self._active_pipeline_step is None:
            return
        cur = self._active_pipeline_step
        if returncode == 0:
            self._completed_pipeline_steps.add(cur)
            for skey, slabel in PIPELINE_STEP_SPECS:
                pill = self._step_pill_labels.get(skey)
                if pill is not None and skey in self._completed_pipeline_steps:
                    pill.configure(text=f"✓ {slabel}", fg_color=th.STATUS_SUCCESS_BG, text_color=th.STATUS_SUCCESS_FG)
        else:
            slabel = dict(PIPELINE_STEP_SPECS).get(cur, cur)
            pill = self._step_pill_labels.get(cur)
            if pill is not None:
                pill.configure(text=f"✕ {slabel}", fg_color=th.STATUS_ERROR_BG, text_color=th.STATUS_ERROR_FG)

    # ------------------------------------------------------------------ UI actions
    def _refresh_source_hint(self) -> None:
        ws = self._workspace_dir()
        source_mp4 = ws / "source.mp4"
        batch_dir = ws / "batch"
        batch_cached = (
            sum(1 for d in batch_dir.iterdir() if d.is_dir() and (d / "source.mp4").exists())
            if batch_dir.is_dir()
            else 0
        )
        batch_note = f"  |  {batch_cached} batch cache(s)" if batch_cached else ""
        if source_mp4.exists():
            size_mb = source_mp4.stat().st_size / (1024 * 1024)
            self._source_hint_label.configure(
                text=f"Cached source.mp4 ({size_mb:.1f} MB){batch_note}"
            )
        elif batch_cached:
            self._source_hint_label.configure(text=f"{batch_cached} cached batch video(s)")
        else:
            self._source_hint_label.configure(text="No cached source.mp4 yet")

    def get_selected_platforms(self) -> list[str]:
        selected: list[str] = []
        if self.plat_tiktok_var.get():
            selected.append("tiktok")
        if self.plat_youtube_var.get():
            selected.append("youtube")
        if self.plat_instagram_var.get():
            selected.append("instagram")
        return selected

    def refresh_platform_statuses(self) -> None:
        """Refresh TikTok / YouTube / Instagram status dots, header pills, and scheduler/queue counter."""
        ws = self._workspace_dir()
        cfg = self._load_config()
        connected_count = 0

        # 1. TikTok
        tt_acc = tiktok.get_account_status(ws, cfg, verify_remote=False)
        if tt_acc is None:
            tt_color, tt_tip = th.TEXT_DIM, "TikTok: Not connected (click dot or Publish Manager to connect)"
        elif tt_acc.refresh_expires_at > 0 and tt_acc.refresh_expires_at <= time.time():
            tt_color, tt_tip = th.STATUS_WARNING, f"TikTok: {tt_acc.label} — refresh token expired (click to reconnect)"
        else:
            tt_color, tt_tip = th.STATUS_SUCCESS, f"TikTok: Connected as {tt_acc.label} ({cfg.get('tiktok', {}).get('post_mode', 'direct')})"
            connected_count += 1
        if "tiktok" in self._plat_dot_labels:
            self._plat_dot_labels["tiktok"].configure(text_color=tt_color)
            self._plat_tooltips["tiktok"].set_text(tt_tip)

        # 2. YouTube Shorts
        yt_acc = youtube_pub.get_account_status(ws, cfg, verify_remote=False)
        if yt_acc is None:
            yt_color, yt_tip = th.TEXT_DIM, "YouTube Shorts: Not connected (click dot or Publish Manager to connect)"
        elif yt_acc.expires_at > 0 and yt_acc.expires_at <= time.time() and not (youtube_pub.load_auth(ws) or {}).get("refresh_token"):
            yt_color, yt_tip = th.STATUS_WARNING, f"YouTube Shorts: {yt_acc.label} — token needs renewal"
        else:
            ycfg = youtube_pub.youtube_cfg(cfg)
            yt_color, yt_tip = th.STATUS_SUCCESS, f"YouTube Shorts: Connected as {yt_acc.label} (privacy={ycfg.get('privacy_status', 'public')})"
            connected_count += 1
        if "youtube" in self._plat_dot_labels:
            self._plat_dot_labels["youtube"].configure(text_color=yt_color)
            self._plat_tooltips["youtube"].set_text(yt_tip)

        # 3. Instagram Reels (amber if connected but hosting_mode=='none')
        ig_acc = instagram_pub.get_account_status(ws, cfg, verify_remote=False)
        if ig_acc is None:
            ig_color, ig_tip = th.TEXT_DIM, "Instagram Reels: Not configured (click dot or Publish Manager to set up)"
        elif ig_acc.hosting_mode == "none":
            ig_color = th.STATUS_WARNING
            ig_tip = f"Instagram Reels: {ig_acc.label} — configure Public HTTPS Hosting Bridge (S3/R2 or Custom URL) to publish"
            connected_count += 1
        else:
            ig_color = th.STATUS_SUCCESS
            ig_tip = f"Instagram Reels: Connected as {ig_acc.label} (hosting={ig_acc.hosting_mode})"
            connected_count += 1
        if "instagram" in self._plat_dot_labels:
            self._plat_dot_labels["instagram"].configure(text_color=ig_color)
            self._plat_tooltips["instagram"].set_text(ig_tip)

        # Header connected platforms pill
        if connected_count > 0:
            self._header_platforms_pill.configure(
                text=f"  ●  {connected_count}/3 Platforms  ",
                fg_color=th.STATUS_SUCCESS_BG,
                text_color=th.STATUS_SUCCESS_FG,
            )
        else:
            self._header_platforms_pill.configure(
                text="  ○  0/3 Platforms  ",
                fg_color=th.STATUS_NEUTRAL_BG,
                text_color=TEXT_MUTED,
            )

        # Background scheduler / unified queue pill
        pend_total = 0
        try:
            q_tt = scheduler.get_queue_snapshot(ws, cfg, output=self._output_dir())
            pend_total += sum(
                1 for e in q_tt.get("schedule", []) if e.get("status") in ("pending", "uploading")
            )
        except Exception:
            pass
        try:
            q_mp = publisher.get_multi_queue_snapshot(ws)
            pend_total += sum(
                1 for e in q_mp.get("schedule", []) if e.get("status") in ("pending", "uploading")
            )
        except Exception:
            pass

        def _apply_sched_pill(timer_active: bool) -> None:
            if not self.winfo_exists():
                return
            t_str = "Timer: Active" if timer_active else "Timer: Off"
            if timer_active or pend_total > 0:
                self._scheduler_pill.configure(
                    text=f"⏱ Queue: {pend_total} pending  •  {t_str}",
                    fg_color=th.STATUS_SUCCESS_BG if timer_active else th.STATUS_INFO_BG,
                    text_color=th.STATUS_SUCCESS_FG if timer_active else th.STATUS_INFO_FG,
                )
            else:
                self._scheduler_pill.configure(
                    text=f"⏱ Queue: 0 pending  •  {t_str}",
                    fg_color=th.STATUS_NEUTRAL_BG,
                    text_color=TEXT_MUTED,
                )

        # Render queue count immediately, then check systemd timer off-thread to avoid any UI stall
        _apply_sched_pill(False)

        def _check_timer_bg() -> None:
            active = False
            try:
                active = bool(scheduler.get_systemd_scheduler_status().get("active", False))
            except Exception:
                active = False
            try:
                self.after(0, lambda: _apply_sched_pill(active))
            except Exception:
                pass

        threading.Thread(target=_check_timer_bg, daemon=True).start()

    def _refresh_tiktok_badge(self) -> None:
        """Backward-compatible alias refreshing all platform status dots and queue counters."""
        self.refresh_platform_statuses()

    def _open_tiktok_manager(self) -> None:
        if self._tiktok_window is not None and self._tiktok_window.winfo_exists():
            self._tiktok_window.refresh_state()
            self._tiktok_window.lift()
            self._tiktok_window.focus_force()
        else:
            self._tiktok_window = TikTokManagerWindow(self)

    def _refresh_llm_badge(self) -> None:
        cfg = self._load_config()
        label, configured = llm_client.summarize_provider_status(
            cfg, self._workspace_dir(), check_ollama=False
        )
        short = label if len(label) <= 28 else f"{label[:25]}..."
        if configured:
            self._llm_badge.configure(
                text=f"  ●  AI: {short}  ",
                fg_color=th.STATUS_SUCCESS_BG,
                text_color=th.STATUS_SUCCESS_FG,
            )
        else:
            self._llm_badge.configure(
                text="  ○  AI: Offline  ",
                fg_color=th.STATUS_NEUTRAL_BG,
                text_color=TEXT_MUTED,
            )

    def _open_publish_manager(self, *, initial_tab: str | None = None) -> None:
        import publish_gui

        if self._publish_window is not None and self._publish_window.winfo_exists():
            if initial_tab:
                self._publish_window.select_tab(initial_tab)
            self._publish_window.refresh_state()
            self._publish_window.lift()
            self._publish_window.focus_force()
        else:
            self._publish_window = publish_gui.PublishManagerWindow(
                self, config_path=CONFIG_PATH, main_script=MAIN_SCRIPT, initial_tab=initial_tab
            )

    def _open_llm_settings(self) -> None:
        if self._llm_window is not None and self._llm_window.winfo_exists():
            self._llm_window.lift()
            self._llm_window.focus_force()
        else:
            self._llm_window = LLMSettingsWindow(self)

    def _effective_config(self) -> dict:
        cfg = self._load_config()
        if self._active_profile_slug:
            prof = profiles.get_profile(self._workspace_dir(), self._active_profile_slug)
            if prof is not None:
                return profiles.apply_profile_to_config(cfg, prof)
        return cfg

    def _open_profile_manager(self) -> None:
        import profile_gui

        if self._profile_window is not None and self._profile_window.winfo_exists():
            self._profile_window.refresh_profiles_list()
            self._profile_window.lift()
            self._profile_window.focus_force()
        else:
            self._profile_window = profile_gui.ProfileManagerWindow(self)

    def refresh_creator_profiles_ui(
        self,
        *,
        apply_slug: str | None = None,
        apply_active: bool = False,
    ) -> None:
        ws = self._workspace_dir()
        saved = profiles.list_profiles(ws)
        active_slug = apply_slug if apply_slug is not None else profiles.get_active_profile_slug(ws)
        self._profile_slug_by_label = {DEFAULT_PROFILE_LABEL: ""}
        labels = [DEFAULT_PROFILE_LABEL]
        chosen_label = DEFAULT_PROFILE_LABEL

        for prof in saved:
            lbl = f"{prof['name']} ({prof['slug']})"
            self._profile_slug_by_label[lbl] = prof["slug"]
            labels.append(lbl)
            if prof["slug"] == active_slug:
                chosen_label = lbl

        if hasattr(self, "_profile_menu"):
            self._profile_menu.configure(values=labels)
        self.profile_label_var.set(chosen_label)
        self._active_profile_slug = self._profile_slug_by_label.get(chosen_label, "")

        if (apply_slug or apply_active) and self._active_profile_slug:
            self._apply_creator_profile_to_vars(self._active_profile_slug, persist_active=False)

    def _on_profile_dropdown_change(self, selected_label: str) -> None:
        slug = self._profile_slug_by_label.get(selected_label, "")
        self._active_profile_slug = slug
        profiles.set_active_profile_slug(self._workspace_dir(), slug)
        if slug:
            self._apply_creator_profile_to_vars(slug, persist_active=False)
            self._append_log(f"[gui] Switched Creator Profile -> {selected_label}\n")
        else:
            self._append_log("[gui] Switched Creator Profile -> Default (config.json)\n")
        if self._preview_window is not None and self._preview_window.winfo_exists():
            self._preview_window._load_active_image()

    def _apply_creator_profile_to_vars(self, slug: str, *, persist_active: bool = True) -> None:
        ws = self._workspace_dir()
        prof = profiles.get_profile(ws, slug)
        if prof is None:
            return
        if persist_active:
            profiles.set_active_profile_slug(ws, prof["slug"])
        self._active_profile_slug = prof["slug"]
        if prof.get("layout") in LAYOUT_OPTIONS:
            self.layout_var.set(prof["layout"])
        if prof.get("split_preset") in SPLIT_PRESET_OPTIONS:
            self.split_preset_var.set(prof["split_preset"])
        if prof.get("lang") in LANGUAGE_OPTIONS:
            self.lang_var.set(prof["lang"])
        if prof.get("mode") in MODE_OPTIONS:
            self.mode_var.set(prof["mode"])
        aud = prof.get("audio", {})
        if "normalize" in aud:
            self.normalize_audio_var.set(bool(aud["normalize"]))
        if "cut_silences" in aud:
            self.cut_silences_var.set(bool(aud["cut_silences"]))
        if self._preview_window is not None and self._preview_window.winfo_exists():
            self._preview_window._load_active_image()

    def _open_clip_review(self, *, continue_pipeline: bool = False) -> None:
        ws = self._workspace_dir()
        queued = self.get_queued_sources()
        targets = review_utils.discover_review_workspaces(ws, queued_urls=queued)
        if not targets:
            msg = (
                "No clips.json found in workspace/ or workspace/batch/.\n\n"
                "Run 'Find Clips' (or 'Run Full Pipeline' with 'Pause for Review before Render') first."
            )
            self._append_log("[gui] Cannot open Review Studio: no clips.json found yet.\n")
            messagebox.showinfo("No Clips Ready for Review", msg, parent=self)
            return

        if self._review_window is not None and self._review_window.winfo_exists():
            self._review_window.reconfigure_mode(targets, continue_pipeline=continue_pipeline)
            self._review_window.lift()
            self._review_window.focus_force()
        else:
            self._review_window = ClipReviewWindow(
                self, targets, continue_pipeline=continue_pipeline
            )

    def start_render_from_review(
        self,
        target: review_utils.WorkspaceTarget | None,
        *,
        continue_pipeline: bool = False,
    ) -> None:
        if self._proc is not None:
            self._append_log("[gui] A process is already running — stop it first.\n")
            return
        queued = self.get_queued_sources()
        if len(queued) >= 2 and (
            continue_pipeline
            or (
                target is not None
                and target.is_batch
                and any(target.source_entry == u for u in queued)
            )
        ):
            cmd = self._build_command(step="render", preview_split=False, force_override=False)
        elif target is not None and target.is_batch:
            cmd = self._build_command(
                step="render",
                preview_split=False,
                force_override=False,
                omit_urls=True,
                workspace_override=target.workspace,
                stem_prefix_override=target.stem_prefix,
            )
        else:
            cmd = self._build_command(
                step="render",
                preview_split=False,
                force_override=False,
                omit_urls=not continue_pipeline,
            )
        if cmd is not None:
            self._launch_subprocess(cmd, is_preview=False)

    def start_tiktok_connect(self) -> None:
        if self._proc is not None:
            self._append_log("[gui] A process is already running — stop it first.\n")
            return
        cmd = [sys.executable, "-u", str(MAIN_SCRIPT), "--tiktok-connect", "--config", str(CONFIG_PATH)]
        self._launch_subprocess(cmd, is_preview=False)

    def start_queue_command(self, extra_flags: list[str]) -> None:
        if self._proc is not None:
            self._append_log("[gui] A process is already running — stop it first.\n")
            return
        cmd = [sys.executable, "-u", str(MAIN_SCRIPT), *extra_flags, "--config", str(CONFIG_PATH)]
        self._launch_subprocess(cmd, is_preview=False)

    def _start_publish_dry_run(self) -> None:
        if self._proc is not None:
            return
        cmd = self._build_command(step="publish", preview_split=False, dry_run_publish=True)
        if cmd is not None:
            self._launch_subprocess(cmd, is_preview=False)

    def _start_tiktok_dry_run(self) -> None:
        """Backward-compatible dry-run entrypoint."""
        self._start_publish_dry_run()

    def _browse_local_files(self) -> None:
        selected = filedialog.askopenfilenames(
            parent=self,
            title="Select Local Video File(s)",
            filetypes=[
                ("Video files", "*.mp4 *.mkv *.mov *.MP4 *.MKV *.MOV"),
                ("All files", "*.*"),
            ],
        )
        if selected:
            self.append_queue_sources(list(selected))

    def _open_output_folder(self) -> None:
        out_dir = self._output_dir()
        out_dir.mkdir(parents=True, exist_ok=True)
        try:
            subprocess.Popen(
                ["xdg-open", str(out_dir)],
                start_new_session=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            self._append_log(f"[gui] could not open output folder: {exc}\n")

    def _clear_cache(self) -> None:
        if self._proc is not None:
            self._append_log("[gui] Cannot clear cache while a process is running — stop it first.\n")
            return
        ws = self._workspace_dir()
        entries, total_bytes = _scan_workspace_cache(ws)
        if not entries:
            self._append_log("[gui] Workspace cache is already empty.\n")
            self._refresh_source_hint()
            return

        size_str = _format_bytes(total_bytes)
        confirmed = messagebox.askyesno(
            "Clear Cache",
            (
                f"Delete cached pipeline files in workspace/ ({len(entries)} item(s), {size_str})?\n\n"
                "This removes cached source video, audio, transcript, clips, subtitles, and previews.\n"
                "Output clips, TikTok/YouTube/Instagram account & queue files, and saved LLM API keys are preserved."
            ),
            parent=self,
        )
        if not confirmed:
            return

        removed, freed_bytes, errors = _clear_workspace_cache(ws)
        self._refresh_source_hint()
        self.refresh_platform_statuses()
        if self._tiktok_window is not None and self._tiktok_window.winfo_exists():
            self._tiktok_window.refresh_state()
        if self._publish_window is not None and self._publish_window.winfo_exists():
            self._publish_window.refresh_state()
        if self._review_window is not None and self._review_window.winfo_exists():
            self._review_window._close_immediately()

        self._append_log(
            f"[gui] Cleared workspace cache: removed {removed} item(s), freed {_format_bytes(freed_bytes)} "
            "(platform auth/queues & LLM keys preserved).\n"
        )
        for err in errors:
            self._append_log(f"[gui] warning: could not remove cache item {err}\n")

    def _copy_log(self) -> None:
        content = self._log_box.get("1.0", "end-1c")
        if self._copy_feedback_after_id is not None:
            self.after_cancel(self._copy_feedback_after_id)
            self._copy_feedback_after_id = None

        if not content:
            self._copy_log_btn.configure(text="Empty")
            self._copy_feedback_after_id = self.after(1500, self._reset_copy_log_button)
            return

        self.clipboard_clear()
        self.clipboard_append(content)
        self.update_idletasks()
        self._copy_log_btn.configure(text="Copied ✓")
        self._copy_feedback_after_id = self.after(1800, self._reset_copy_log_button)

    def _reset_copy_log_button(self) -> None:
        self._copy_feedback_after_id = None
        if self.winfo_exists():
            self._copy_log_btn.configure(text="Copy Log")

    def _clear_log(self) -> None:
        self._at_line_overwrite = False
        self._log_box.configure(state="normal")
        self._log_box.delete("1.0", "end")
        self._log_box.configure(state="disabled")

    def _set_status(self, status: str) -> None:
        style_key = "Running..." if status.startswith("Running") else status
        bg_color, fg_color = BADGE_STYLES.get(style_key, BADGE_STYLES["Idle"])
        self._status_badge.configure(
            text=f"  ●  {status}  ",
            fg_color=bg_color,
            text_color=fg_color,
        )

    def _set_running_ui(self, running: bool) -> None:
        for btn in self._action_buttons:
            btn.configure(state="disabled" if running else "normal")
        self._stop_btn.configure(state="normal" if running else "disabled")

        if running:
            self._set_status("Running...")
            self._progress_bar.configure(mode="indeterminate")
            self._progress_bar.start()
        else:
            self._progress_bar.stop()
            self._progress_bar.configure(mode="determinate")

    # ------------------------------------------------------------------ command builder & runner
    def _build_command(
        self,
        *,
        step: str | None = None,
        preview_split: bool = False,
        dry_run_tiktok: bool = False,
        dry_run_publish: bool = False,
        stop_after_find: bool = False,
        force_override: bool | None = None,
        omit_urls: bool = False,
        workspace_override: Path | None = None,
        stem_prefix_override: str = "",
    ) -> list[str] | None:
        count_mode = self._current_count_mode()
        clips_field_label = "Max Clips" if count_mode == "auto" else "Fixed Clips"
        cfg_default = str(self._load_config().get("clips", {}).get("max_clips", 8))
        max_clips_raw = self.max_clips_var.get().strip() or cfg_default
        try:
            max_clips = int(max_clips_raw)
            if max_clips < 1:
                raise ValueError
        except ValueError:
            self._append_log(
                f"[gui] error: {clips_field_label} must be a positive integer (got {max_clips_raw!r}).\n"
            )
            self._set_status("Error")
            return None

        only_raw = self.only_var.get().strip()
        if only_raw:
            try:
                _parse_only_check(only_raw)
            except ValueError as exc:
                self._append_log(
                    f"[gui] error: invalid 'Only Clips' value {only_raw!r} ({exc}). Use e.g. 1,2 or 2-4.\n"
                )
                self._set_status("Error")
                return None

        is_dry_run = bool(dry_run_tiktok or dry_run_publish)
        want_publish = not stop_after_find and (
            step == "publish"
            or is_dry_run
            or (step in ("all", "render") and self.auto_post_tiktok_var.get())
        )
        selected_platforms = self.get_selected_platforms()
        use_multi_platforms = bool(
            want_publish
            and (
                dry_run_publish
                or any(p != "tiktok" for p in selected_platforms)
                or len(selected_platforms) > 1
            )
        )
        interval_raw = self.publish_every_var.get().strip()
        if want_publish:
            if not selected_platforms:
                self._append_log(
                    "[gui] error: select at least one platform (TikTok, YouTube Shorts, or Instagram Reels) in Auto-Publish.\n"
                )
                self._set_status("Error")
                return None
            try:
                tiktok.parse_interval_minutes(interval_raw or "180")
            except ValueError as exc:
                self._append_log(f"[gui] error: {exc}\n")
                self._set_status("Error")
                return None
            if not is_dry_run and "tiktok" in selected_platforms:
                try:
                    tiktok.preflight_publish(self._workspace_dir(), self._load_config(), refresh=False)
                except RuntimeError as exc:
                    self._append_log(f"[gui] error: {exc}\n")
                    self._set_status("Error")
                    return None

        urls = [] if omit_urls else self.get_queued_sources()
        active_ws = workspace_override if workspace_override is not None else self._workspace_dir()
        source_exists = (active_ws / "source.mp4").exists()
        needs_source = preview_split or step in ("all", "download")
        if needs_source and not urls and not source_exists:
            self._append_log(
                "[gui] error: please paste one or more YouTube/Twitch URLs or add local video file(s) first "
                "(workspace/source.mp4 does not exist yet).\n"
            )
            self._set_status("Error")
            return None

        cmd = [sys.executable, "-u", str(MAIN_SCRIPT)]
        if len(urls) > 32:
            ws = self._workspace_dir()
            ws.mkdir(parents=True, exist_ok=True)
            urls_file = ws / ".gui_batch_urls.txt"
            urls_file.write_text("\n".join(urls) + "\n", encoding="utf-8")
            cmd.extend(["--urls-file", str(urls_file)])
        else:
            for u in urls:
                cmd.extend(["--url", u])

        if workspace_override is not None:
            cmd.extend(["--workspace-dir", str(workspace_override)])
        if stem_prefix_override:
            cmd.extend(["--stem-prefix", stem_prefix_override])
        if self._active_profile_slug:
            cmd.extend(["--profile", self._active_profile_slug])

        cmd.extend(["--lang", self.lang_var.get()])
        cmd.extend(["--mode", self.mode_var.get()])
        cmd.extend(["--count-mode", count_mode])
        cmd.extend(["--max-clips", str(max_clips)])
        if count_mode == "auto":
            min_q = round(min(9.5, max(1.0, float(self.min_score_var.get()))) * 2.0) / 2.0
            cmd.extend(["--min-score", f"{min_q:.1f}"])
        cmd.extend(["--layout", self.layout_var.get()])
        cmd.extend(["--split-preset", self.split_preset_var.get()])

        if preview_split:
            cmd.append("--preview-split")
        elif step is not None:
            cmd.extend(["--step", step])
            if stop_after_find:
                cmd.append("--stop-after-find")

        if want_publish:
            if use_multi_platforms:
                cmd.extend(["--platforms", ",".join(selected_platforms)])
                if is_dry_run:
                    cmd.append("--dry-run-publish")
            else:
                if step in ("all", "render") and self.auto_post_tiktok_var.get():
                    cmd.append("--post-tiktok")
                if is_dry_run:
                    cmd.append("--dry-run-tiktok")
            if interval_raw:
                cmd.extend(["--publish-every", interval_raw.split()[0]])

        if only_raw:
            cmd.extend(["--only", only_raw])
        if not self.normalize_audio_var.get():
            cmd.append("--no-loudnorm")
        if self.cut_silences_var.get():
            cmd.append("--cut-silences")
        else:
            cmd.append("--no-cut-silences")
        use_force = self.force_var.get() if force_override is None else force_override
        if use_force:
            cmd.append("--force")
        cmd.extend(["--config", str(CONFIG_PATH)])
        return cmd

    def _start_step(self, step: str) -> None:
        if self._proc is not None:
            return
        pause_for_review = step == "all" and self.pause_for_review_var.get()
        cmd = self._build_command(
            step=step, preview_split=False, stop_after_find=pause_for_review
        )
        if cmd is not None:
            self._launch_subprocess(
                cmd, is_preview=False, is_review_pause=pause_for_review
            )

    def _start_preview_split(self) -> None:
        if self._proc is not None:
            return
        cmd = self._build_command(preview_split=True)
        if cmd is not None:
            self._launch_subprocess(cmd, is_preview=True)

    def _launch_subprocess(
        self,
        cmd: list[str],
        *,
        is_preview: bool,
        is_review_pause: bool = False,
    ) -> None:
        self._cancelled = False
        self._is_preview_run = is_preview
        self._is_review_pause_run = is_review_pause
        self._at_line_overwrite = False
        self._batch_log_tail = ""
        if not is_preview:
            self._reset_pipeline_tracker()

        pretty_cmd = " ".join(shlex.quote(part) for part in cmd)
        self._append_log(f"\n[gui] $ {pretty_cmd}\n")
        self._set_running_ui(True)

        worker = threading.Thread(
            target=self._subprocess_worker,
            args=(cmd,),
            daemon=True,
        )
        worker.start()

    def _subprocess_worker(self, cmd: list[str]) -> None:
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"

        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(ROOT),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=0,
                env=env,
                start_new_session=True,
            )
            self._proc = proc
        except Exception as exc:
            self._enqueue_log(f"[gui] failed to start process: {exc}\n")
            self._event_queue.put(("done", 1))
            return

        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        try:
            assert proc.stdout is not None
            fd = proc.stdout.fileno()
            while True:
                chunk = os.read(fd, 1024)
                if not chunk:
                    break
                text = decoder.decode(chunk, final=False)
                if text:
                    self._enqueue_log(text)
            tail = decoder.decode(b"", final=True)
            if tail:
                self._enqueue_log(tail)
        except Exception as exc:
            if not self._cancelled:
                self._enqueue_log(f"\n[gui] stream read error: {exc}\n")
        finally:
            if proc.stdout is not None:
                proc.stdout.close()
            rc = proc.wait()
            self._proc = None
            self._event_queue.put(("done", rc))

    def _stop_process(self) -> None:
        proc = self._proc
        if proc is None:
            return
        self._cancelled = True
        self._append_log("\n[gui] Stopping active process...\n")
        try:
            proc.terminate()
        except ProcessLookupError:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except OSError:
            pass

        def _force_kill_if_needed(target: subprocess.Popen[bytes]) -> None:
            try:
                target.wait(timeout=2.5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(target.pid, signal.SIGKILL)
                except OSError:
                    try:
                        target.kill()
                    except OSError:
                        pass

        threading.Thread(target=_force_kill_if_needed, args=(proc,), daemon=True).start()

    # ------------------------------------------------------------------ event queue & log rendering
    def _enqueue_log(self, text: str) -> None:
        self._event_queue.put(("log", text))

    def _poll_events(self) -> None:
        batched_logs: list[str] = []
        done_rc: int | None = None

        try:
            for _ in range(120):
                kind, payload = self._event_queue.get_nowait()
                if kind == "log":
                    batched_logs.append(str(payload))
                elif kind == "done":
                    done_rc = int(payload)  # type: ignore[arg-type]
                    break
        except queue.Empty:
            pass

        if batched_logs:
            self._append_log("".join(batched_logs))

        if done_rc is not None:
            self._on_process_finished(done_rc)

        if self.winfo_exists():
            self.after(45, self._poll_events)

    def _append_log(self, text: str) -> None:
        if not text:
            return
        if self._proc is not None and not self._cancelled:
            combined_scan = self._batch_log_tail + text
            matches = BATCH_PROGRESS_RE.findall(combined_scan)
            if matches:
                cur_idx, tot_idx = matches[-1]
                self._set_status(f"Running ({cur_idx}/{tot_idx})...")
            for m_step in STEP_PREFIX_RE.findall(combined_scan):
                mapped = _PREFIX_TO_STEP.get(m_step.lower())
                if mapped:
                    self._set_pipeline_step(mapped)
            self._batch_log_tail = combined_scan[-96:]

        inner_tb = getattr(self._log_box, "_textbox", None)
        self._log_box.configure(state="normal")
        for token in TOKEN_SPLIT_RE.split(text):
            if not token:
                continue
            if token in ("\r\n", "\n"):
                self._log_box.insert("end", "\n")
                self._at_line_overwrite = False
            elif token == "\r":
                self._at_line_overwrite = True
            else:
                if self._at_line_overwrite:
                    self._log_box.delete("end-1c linestart", "end-1c")
                    self._at_line_overwrite = False
                tag = self._classify_log_tag(token)
                if inner_tb is not None and tag is not None:
                    inner_tb.insert("end", token, (tag,))
                else:
                    self._log_box.insert("end", token)

        # Keep console snappy even on multi-hour VOD downloads
        line_count = int(self._log_box.index("end-1c").split(".")[0])
        if line_count > 5000:
            self._log_box.delete("1.0", f"{line_count - 4000}.0")

        self._log_box.configure(state="disabled")
        if self.autoscroll_var.get():
            self._log_box.see("end")

    def _on_process_finished(self, returncode: int) -> None:
        was_preview = self._is_preview_run
        was_review_pause = self._is_review_pause_run
        was_cancelled = self._cancelled
        self._is_preview_run = False
        self._is_review_pause_run = False
        self._cancelled = False

        self._set_running_ui(False)
        self._refresh_source_hint()
        self.refresh_platform_statuses()
        if self._tiktok_window is not None and self._tiktok_window.winfo_exists():
            self._tiktok_window.refresh_state()
        if self._publish_window is not None and self._publish_window.winfo_exists():
            self._publish_window.refresh_state()

        if was_cancelled:
            self._progress_bar.set(0.0)
            self._set_status("Idle")
            self._append_log("[gui] Process stopped.\n")
            return

        if not was_preview:
            self._complete_pipeline_tracker(returncode)

        if returncode == 0:
            self._progress_bar.set(1.0)
            self._set_status("Done")
            self._append_log("[gui] Completed successfully (exit code 0).\n")
            if was_preview:
                self._show_split_preview()
            elif was_review_pause:
                self._append_log(
                    "[gui] Paused after 'find' step — opening Clip Review & Transcript Correction Studio...\n"
                )
                self._open_clip_review(continue_pipeline=True)
        else:
            self._progress_bar.set(0.0)
            self._set_status("Error")
            self._append_log(f"[gui] Process exited with code {returncode}.\n")

    def _show_split_preview(self) -> None:
        ws = self._workspace_dir()
        preview_png = ws / "split_preview.png"
        source_png = ws / "split_preview_source.png"
        safe_zone_png = ws / "split_preview_safezone.png"
        if not preview_png.exists():
            self._append_log(f"[gui] warning: expected preview not found at {preview_png}\n")
            return
        if self._preview_window is not None and self._preview_window.winfo_exists():
            self._preview_window.refresh_images(preview_png, source_png, safe_zone_path=safe_zone_png)
            self._preview_window.lift()
            self._preview_window.focus_force()
        else:
            self._preview_window = SplitPreviewWindow(
                self,
                preview_png,
                source_png,
                safe_zone_path=safe_zone_png,
                cfg_provider=self._effective_config,
                layout_provider=self.layout_var.get,
            )

    def _on_close(self) -> None:
        if self._review_window is not None and self._review_window.winfo_exists():
            self._review_window._close_immediately()
        if self._llm_window is not None and self._llm_window.winfo_exists():
            self._llm_window.destroy()
        if self._publish_window is not None and self._publish_window.winfo_exists():
            self._publish_window.destroy()
        if self._profile_window is not None and self._profile_window.winfo_exists():
            self._profile_window.destroy()
        if self._proc is not None:
            self._stop_process()
        self.destroy()


def main() -> int:
    app = AutoClipperApp()
    app.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
