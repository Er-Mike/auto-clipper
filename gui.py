#!/usr/bin/env python3
"""Modern dark-mode CustomTkinter Desktop GUI for auto-clipper."""
from __future__ import annotations

import codecs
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
import renderer
import scheduler
import tiktok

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
MODE_OPTIONS = ["auto", "hybrid", "ollama", "manual"]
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
QUEUE_PLACEHOLDER = "Paste one or more YouTube/Twitch URLs or local video paths (one per line)"
PROTECTED_WORKSPACE_FILES = frozenset(
    {
        tiktok.AUTH_FILENAME,
        tiktok.QUEUE_FILENAME,
        tiktok.QUEUE_LOCK_FILENAME,
        scheduler.TICK_LOCK_FILENAME,
        scheduler.SCHEDULER_LOG_FILENAME,
    }
)

# Color palette (obsidian dark theme)
BG_ROOT = "#0f1117"
BG_CARD = "#171b24"
BG_INPUT = "#10131a"
BG_CONSOLE = "#0b0d12"
BORDER_SUBTLE = "#262c3a"
BORDER_INPUT = "#2f374a"

TEXT_PRIMARY = "#f1f5f9"
TEXT_MUTED = "#94a3b8"
TEXT_DIM = "#64748b"

BTN_PRIMARY = "#2563eb"
BTN_PRIMARY_HOVER = "#1d4ed8"
BTN_SECONDARY = "#232938"
BTN_SECONDARY_HOVER = "#2f374c"
BTN_TEAL = "#0d9488"
BTN_TEAL_HOVER = "#0f766e"
BTN_PINK = "#db2777"
BTN_PINK_HOVER = "#be185d"
BTN_DANGER = "#dc2626"
BTN_DANGER_HOVER = "#b91c1c"

BADGE_STYLES: dict[str, tuple[str, str]] = {
    "Idle": ("#232938", "#94a3b8"),
    "Running...": ("#1e3a8a", "#60a5fa"),
    "Done": ("#064e3b", "#34d399"),
    "Error": ("#7f1d1d", "#f87171"),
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
    """Resizable dark-mode window displaying workspace/split_preview.png (and source grid)."""

    def __init__(self, master: ctk.CTk, preview_path: Path, source_grid_path: Path) -> None:
        super().__init__(master, fg_color=BG_ROOT)
        self.title("Auto-Clipper — Split Preview")
        self.geometry("980x820")
        self.minsize(640, 520)

        self._preview_path = preview_path
        self._source_grid_path = source_grid_path
        self._active_path = preview_path
        self._pil_image: Image.Image | None = None
        self._ctk_image: ctk.CTkImage | None = None
        self._resize_after_id: str | None = None

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        # Header toolbar
        bar = ctk.CTkFrame(
            self, fg_color=BG_CARD, corner_radius=10, border_width=1, border_color=BORDER_SUBTLE
        )
        bar.grid(row=0, column=0, sticky="ew", padx=14, pady=(14, 8))
        bar.grid_columnconfigure(1, weight=1)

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
        self._view_selector.grid(row=0, column=0, padx=12, pady=10, sticky="w")
        self._view_selector.set("Split Preview")

        self._meta_label = ctk.CTkLabel(
            bar, text="", text_color=TEXT_MUTED, font=ctk.CTkFont(size=12)
        )
        self._meta_label.grid(row=0, column=1, padx=10, pady=10, sticky="w")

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
        ).grid(row=0, column=2, padx=(6, 12), pady=10)

        # Image canvas frame
        self._canvas_frame = ctk.CTkFrame(
            self, fg_color=BG_CONSOLE, corner_radius=10, border_width=1, border_color=BORDER_SUBTLE
        )
        self._canvas_frame.grid(row=1, column=0, sticky="nsew", padx=14, pady=(0, 14))
        self._canvas_frame.grid_columnconfigure(0, weight=1)
        self._canvas_frame.grid_rowconfigure(0, weight=1)

        self._image_label = ctk.CTkLabel(self._canvas_frame, text="", fg_color="transparent")
        self._image_label.grid(row=0, column=0, sticky="nsew", padx=12, pady=12)
        self._canvas_frame.bind("<Configure>", self._on_canvas_configure)

        self.refresh_images(preview_path, source_grid_path)
        self.after(80, self._bring_to_front)

    def _bring_to_front(self) -> None:
        if self.winfo_exists():
            self.lift()
            self.focus_force()

    def refresh_images(self, preview_path: Path, source_grid_path: Path) -> None:
        self._preview_path = preview_path
        self._source_grid_path = source_grid_path
        if self._view_selector.get().startswith("Source") and source_grid_path.exists():
            self._active_path = source_grid_path
        else:
            self._view_selector.set("Split Preview")
            self._active_path = preview_path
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
        self._load_active_image()

    def _load_active_image(self) -> None:
        if not self._active_path.exists():
            self._pil_image = None
            self._image_label.configure(
                image=None, text=f"Preview file not found:\n{self._active_path}"
            )
            self._meta_label.configure(text="")
            return
        with Image.open(self._active_path) as img:
            self._pil_image = img.convert("RGB")
        w, h = self._pil_image.size
        self._meta_label.configure(text=f"{self._active_path.name}  ({w} × {h} px)")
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
        if self._active_path.exists():
            subprocess.Popen(
                ["xdg-open", str(self._active_path)],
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


class AutoClipperApp(ctk.CTk):
    """Main desktop GUI window for auto-clipper."""

    def __init__(self) -> None:
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")
        super().__init__(fg_color=BG_ROOT, className="auto-clipper")

        self.title("Auto-Clipper")
        self.geometry("1140x950")
        self.minsize(940, 790)

        self._icon_photo: tk.PhotoImage | None = None
        self._header_icon: ctk.CTkImage | None = None
        self._apply_window_icon()

        # Runtime state
        self._proc: subprocess.Popen[bytes] | None = None
        self._cancelled = False
        self._is_preview_run = False
        self._event_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self._at_line_overwrite = False
        self._batch_log_tail = ""
        self._queue_placeholder_active = False
        self._preview_window: SplitPreviewWindow | None = None
        self._tiktok_window: TikTokManagerWindow | None = None
        self._copy_feedback_after_id: str | None = None
        self._action_buttons: list[ctk.CTkButton] = []

        # Read current config.json values without altering config.json
        cfg = self._load_config()
        whisper_cfg = cfg.get("whisper", {})
        clips_cfg = cfg.get("clips", {})
        tiktok_cfg = cfg.get("tiktok", {})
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

        self._build_ui(model_choices, default_max_clips)
        self._refresh_source_hint()
        self._refresh_tiktok_badge()
        self._set_status("Idle")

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
        header.grid(row=0, column=0, sticky="ew", padx=18, pady=(14, 6))
        header.grid_columnconfigure(1, weight=1)

        title_wrap = ctk.CTkFrame(header, fg_color="transparent")
        title_wrap.grid(row=0, column=0, sticky="w")

        if self._header_icon is not None:
            ctk.CTkLabel(title_wrap, text="", image=self._header_icon).grid(
                row=0, column=0, rowspan=2, padx=(0, 12), pady=2
            )

        ctk.CTkLabel(
            title_wrap,
            text="Auto-Clipper",
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(size=22, weight="bold"),
        ).grid(row=0, column=1, sticky="w")

        ctk.CTkLabel(
            title_wrap,
            text="16:9 YouTube / Twitch / Local Video  →  9:16 Subtitled Vertical Clips",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=12),
        ).grid(row=1, column=1, sticky="w")

        right_wrap = ctk.CTkFrame(header, fg_color="transparent")
        right_wrap.grid(row=0, column=2, sticky="e")

        self._status_badge = ctk.CTkLabel(
            right_wrap,
            text="  ●  Idle  ",
            corner_radius=14,
            height=30,
            padx=12,
            font=ctk.CTkFont(size=12, weight="bold"),
        )
        self._status_badge.grid(row=0, column=0, padx=(0, 10))

        self._clear_cache_btn = ctk.CTkButton(
            right_wrap,
            text="Clear Cache",
            width=118,
            height=34,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=13, weight="bold"),
            command=self._clear_cache,
        )
        self._clear_cache_btn.grid(row=0, column=1, padx=(0, 8))
        self._action_buttons.append(self._clear_cache_btn)

        ctk.CTkButton(
            right_wrap,
            text="Open Output Folder",
            width=158,
            height=34,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=13, weight="bold"),
            command=self._open_output_folder,
        ).grid(row=0, column=2)

    def _build_input_card(self) -> None:
        card = ctk.CTkFrame(
            self, fg_color=BG_CARD, corner_radius=12, border_width=1, border_color=BORDER_SUBTLE
        )
        card.grid(row=1, column=0, sticky="ew", padx=18, pady=6)
        card.grid_columnconfigure(0, weight=1)

        top_row = ctk.CTkFrame(card, fg_color="transparent")
        top_row.grid(row=0, column=0, columnspan=2, sticky="ew", padx=14, pady=(10, 4))
        top_row.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            top_row,
            text="VIDEO SOURCE QUEUE",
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
            height=86,
            fg_color=BG_INPUT,
            border_width=1,
            border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY,
            corner_radius=8,
            wrap="none",
            font=ctk.CTkFont(size=13),
        )
        self._url_textbox.grid(row=1, column=0, sticky="ew", padx=(14, 10), pady=(0, 12))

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
            self, fg_color=BG_CARD, corner_radius=12, border_width=1, border_color=BORDER_SUBTLE
        )
        card.grid(row=2, column=0, sticky="ew", padx=18, pady=6)
        for col in range(4):
            card.grid_columnconfigure(col, weight=1, uniform="settings")

        ctk.CTkLabel(
            card,
            text="PIPELINE & REFRAMING SETTINGS",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11, weight="bold"),
        ).grid(row=0, column=0, columnspan=4, sticky="w", padx=14, pady=(10, 4))

        # Row 1: Layout | Split Preset | Clip Mode | Whisper Model
        self._make_dropdown(
            card,
            row=1,
            col=0,
            label="Reframing Layout",
            variable=self.layout_var,
            values=LAYOUT_OPTIONS,
        )
        self._make_dropdown(
            card,
            row=1,
            col=1,
            label="Split Preset",
            variable=self.split_preset_var,
            values=SPLIT_PRESET_OPTIONS,
        )
        self._make_dropdown(
            card,
            row=1,
            col=2,
            label="Clip Mode",
            variable=self.mode_var,
            values=MODE_OPTIONS,
        )
        self._make_dropdown(
            card,
            row=1,
            col=3,
            label="Whisper Model (config.json)",
            variable=self.whisper_model_var,
            values=model_choices,
            command=self._on_whisper_model_change,
        )

        # Row 2: Clip Count Mode | Max/Fixed Clips | Min Quality (colspan=2)
        self._make_dropdown(
            card,
            row=2,
            col=0,
            label="Clip Count Mode",
            variable=self.count_mode_label_var,
            values=COUNT_MODE_OPTIONS,
            command=self._on_count_mode_change,
        )
        self._max_clips_entry, self._max_clips_label = self._make_labeled_entry(
            card,
            row=2,
            col=1,
            label="Max Clips",
            variable=self.max_clips_var,
            placeholder=str(default_max_clips),
        )
        self._build_min_quality_cell(card, row=2, col=2, colspan=2)

        # Row 3: Language | Only Clips (--only)
        self._make_dropdown(
            card,
            row=3,
            col=0,
            label="Language",
            variable=self.lang_var,
            values=LANGUAGE_OPTIONS,
            bottom_pad=12,
        )
        self._make_entry(
            card,
            row=3,
            col=1,
            colspan=3,
            label="Only Clips (--only, optional)",
            variable=self.only_var,
            placeholder="Leave empty for all, or e.g. 1,2 or 2-4",
            bottom_pad=12,
        )
        self._sync_count_mode_ui()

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
        card = ctk.CTkFrame(
            self, fg_color=BG_CARD, corner_radius=12, border_width=1, border_color=BORDER_SUBTLE
        )
        card.grid(row=3, column=0, sticky="ew", padx=18, pady=6)
        card.grid_columnconfigure(2, weight=1)

        left = ctk.CTkFrame(card, fg_color="transparent")
        left.grid(row=0, column=0, sticky="w", padx=(14, 10), pady=10)

        ctk.CTkLabel(
            left,
            text="TIKTOK AUTO-POST",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11, weight="bold"),
        ).grid(row=0, column=0, sticky="w", padx=(0, 10))

        self._tiktok_badge = ctk.CTkLabel(
            left,
            text="  ●  Not connected  ",
            corner_radius=12,
            height=26,
            padx=10,
            font=ctk.CTkFont(size=12, weight="bold"),
        )
        self._tiktok_badge.grid(row=0, column=1, sticky="w")

        self._connect_tiktok_btn = ctk.CTkButton(
            left,
            text="Connect TikTok",
            width=126,
            height=30,
            fg_color=BTN_PINK,
            hover_color=BTN_PINK_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self.start_tiktok_connect,
        )
        self._connect_tiktok_btn.grid(row=0, column=2, padx=(10, 0))
        self._action_buttons.append(self._connect_tiktok_btn)

        self._tiktok_setup_btn = ctk.CTkButton(
            card,
            text="TikTok Queue & Setup",
            width=182,
            height=34,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=13),
            command=self._open_tiktok_manager,
        )
        self._tiktok_setup_btn.grid(row=0, column=1, padx=6, pady=10)

        mid = ctk.CTkFrame(card, fg_color="transparent")
        mid.grid(row=0, column=2, sticky="w", padx=10, pady=10)

        ctk.CTkLabel(
            mid,
            text="Publish Every:",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=12),
        ).grid(row=0, column=0, padx=(0, 6))

        self._publish_every_combo = ctk.CTkComboBox(
            mid,
            variable=self.publish_every_var,
            values=PUBLISH_INTERVAL_OPTIONS,
            width=148,
            height=34,
            fg_color=BG_INPUT,
            border_color=BORDER_INPUT,
            button_color=BTN_SECONDARY,
            button_hover_color=BTN_SECONDARY_HOVER,
            dropdown_fg_color=BG_CARD,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(size=13),
        )
        self._publish_every_combo.grid(row=0, column=1, padx=(0, 14))

        ctk.CTkCheckBox(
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
        ).grid(row=0, column=2)

        dry_btn = ctk.CTkButton(
            card,
            text="Preview Schedule",
            width=136,
            height=34,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=12),
            command=self._start_tiktok_dry_run,
        )
        dry_btn.grid(row=0, column=3, padx=6, pady=10)
        self._action_buttons.append(dry_btn)

        pub_btn = ctk.CTkButton(
            card,
            text="▲  Publish to TikTok",
            width=172,
            height=34,
            fg_color=BTN_PINK,
            hover_color=BTN_PINK_HOVER,
            font=ctk.CTkFont(size=13, weight="bold"),
            command=lambda: self._start_step("publish"),
        )
        pub_btn.grid(row=0, column=4, padx=(6, 14), pady=10)
        self._action_buttons.append(pub_btn)

    def _build_actions_and_console(self) -> None:
        container = ctk.CTkFrame(
            self, fg_color=BG_CARD, corner_radius=12, border_width=1, border_color=BORDER_SUBTLE
        )
        container.grid(row=4, column=0, sticky="nsew", padx=18, pady=(6, 16))
        container.grid_columnconfigure(0, weight=1)
        container.grid_rowconfigure(3, weight=1)

        # Action buttons bar
        actions = ctk.CTkFrame(container, fg_color="transparent")
        actions.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 8))
        for col in range(7):
            actions.grid_columnconfigure(col, weight=1 if col != 0 else 2)

        run_all_btn = ctk.CTkButton(
            actions,
            text="▶  Run Full Pipeline",
            height=40,
            fg_color=BTN_PRIMARY,
            hover_color=BTN_PRIMARY_HOVER,
            font=ctk.CTkFont(size=14, weight="bold"),
            command=lambda: self._start_step("all"),
        )
        run_all_btn.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        self._action_buttons.append(run_all_btn)

        step_specs = [
            ("Download", "download"),
            ("Transcribe", "transcribe"),
            ("Find Clips", "find"),
            ("Render", "render"),
        ]
        for idx, (label, step_name) in enumerate(step_specs, start=1):
            btn = ctk.CTkButton(
                actions,
                text=label,
                height=40,
                fg_color=BTN_SECONDARY,
                hover_color=BTN_SECONDARY_HOVER,
                border_width=1,
                border_color=BORDER_INPUT,
                font=ctk.CTkFont(size=13),
                command=lambda s=step_name: self._start_step(s),
            )
            btn.grid(row=0, column=idx, sticky="ew", padx=4)
            self._action_buttons.append(btn)

        preview_btn = ctk.CTkButton(
            actions,
            text="Preview Split",
            height=40,
            fg_color=BTN_TEAL,
            hover_color=BTN_TEAL_HOVER,
            font=ctk.CTkFont(size=13, weight="bold"),
            command=self._start_preview_split,
        )
        preview_btn.grid(row=0, column=5, sticky="ew", padx=(8, 4))
        self._action_buttons.append(preview_btn)

        self._stop_btn = ctk.CTkButton(
            actions,
            text="■  Stop / Cancel",
            height=40,
            fg_color=BTN_DANGER,
            hover_color=BTN_DANGER_HOVER,
            font=ctk.CTkFont(size=13, weight="bold"),
            state="disabled",
            command=self._stop_process,
        )
        self._stop_btn.grid(row=0, column=6, sticky="ew", padx=(4, 0))

        # Indeterminate progress bar
        self._progress_bar = ctk.CTkProgressBar(
            container,
            height=8,
            corner_radius=4,
            fg_color=BG_INPUT,
            progress_color=BTN_PRIMARY,
            mode="determinate",
        )
        self._progress_bar.grid(row=1, column=0, sticky="ew", padx=14, pady=(2, 8))
        self._progress_bar.set(0.0)

        # Log console header
        log_bar = ctk.CTkFrame(container, fg_color="transparent")
        log_bar.grid(row=2, column=0, sticky="ew", padx=14, pady=(2, 4))
        log_bar.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            log_bar,
            text="LIVE LOG CONSOLE",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11, weight="bold"),
        ).grid(row=0, column=0, sticky="w")

        ctk.CTkCheckBox(
            log_bar,
            text="Auto-scroll",
            variable=self.autoscroll_var,
            checkbox_width=18,
            checkbox_height=18,
            border_color=BORDER_INPUT,
            fg_color=BTN_PRIMARY,
            hover_color=BTN_PRIMARY_HOVER,
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=12),
        ).grid(row=0, column=1, padx=(0, 12))

        self._copy_log_btn = ctk.CTkButton(
            log_bar,
            text="Copy Log",
            width=96,
            height=28,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=12),
            command=self._copy_log,
        )
        self._copy_log_btn.grid(row=0, column=2, padx=(0, 8))

        ctk.CTkButton(
            log_bar,
            text="Clear Log",
            width=96,
            height=28,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=12),
            command=self._clear_log,
        ).grid(row=0, column=3)

        # Scrollable console textbox
        self._log_box = ctk.CTkTextbox(
            container,
            fg_color=BG_CONSOLE,
            border_width=1,
            border_color=BORDER_SUBTLE,
            text_color="#e2e8f0",
            corner_radius=8,
            wrap="word",
            font=ctk.CTkFont(family="DejaVu Sans Mono", size=12),
            state="disabled",
        )
        self._log_box.grid(row=3, column=0, sticky="nsew", padx=14, pady=(0, 14))

        self._append_log(
            f"[gui] Auto-Clipper ready  (Python: {sys.executable})\n"
            f"[gui] Select a video URL or local file and click 'Run Full Pipeline'.\n"
        )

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

    def _refresh_tiktok_badge(self) -> None:
        ws = self._workspace_dir()
        cfg = self._load_config()
        acc = tiktok.get_account_status(ws, cfg, verify_remote=False)
        if acc is None:
            self._tiktok_badge.configure(
                text="  ●  Not connected  ", fg_color="#232938", text_color="#94a3b8"
            )
            self._connect_tiktok_btn.configure(text="Connect TikTok")
        elif acc.refresh_expires_at > 0 and acc.refresh_expires_at <= time.time():
            self._tiktok_badge.configure(
                text=f"  ●  Expired: {acc.label}  ", fg_color="#78350f", text_color="#fbbf24"
            )
            self._connect_tiktok_btn.configure(text="Reconnect TikTok")
        else:
            self._tiktok_badge.configure(
                text=f"  ●  Connected: {acc.label}  ", fg_color="#064e3b", text_color="#34d399"
            )
            self._connect_tiktok_btn.configure(text="Reconnect TikTok")

        try:
            qdata = scheduler.get_queue_snapshot(ws, cfg, output=self._output_dir())
            pend_n = sum(
                1 for e in qdata.get("schedule", []) if e.get("status") in ("pending", "uploading")
            )
            if pend_n > 0:
                self._tiktok_setup_btn.configure(text=f"TikTok Queue ({pend_n}) & Setup")
            else:
                self._tiktok_setup_btn.configure(text="TikTok Queue & Setup")
        except Exception:
            self._tiktok_setup_btn.configure(text="TikTok Queue & Setup")

    def _open_tiktok_manager(self) -> None:
        if self._tiktok_window is not None and self._tiktok_window.winfo_exists():
            self._tiktok_window.refresh_state()
            self._tiktok_window.lift()
            self._tiktok_window.focus_force()
        else:
            self._tiktok_window = TikTokManagerWindow(self)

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

    def _start_tiktok_dry_run(self) -> None:
        if self._proc is not None:
            return
        cmd = self._build_command(step="publish", preview_split=False, dry_run_tiktok=True)
        if cmd is not None:
            self._launch_subprocess(cmd, is_preview=False)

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
                "Output clips and TikTok account/queue files are preserved."
            ),
            parent=self,
        )
        if not confirmed:
            return

        removed, freed_bytes, errors = _clear_workspace_cache(ws)
        self._refresh_source_hint()
        self._refresh_tiktok_badge()
        if self._tiktok_window is not None and self._tiktok_window.winfo_exists():
            self._tiktok_window.refresh_state()

        self._append_log(
            f"[gui] Cleared workspace cache: removed {removed} item(s), freed {_format_bytes(freed_bytes)} "
            "(TikTok auth/queue preserved).\n"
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

        want_tiktok = (
            step == "publish"
            or dry_run_tiktok
            or (step in ("all", "render") and self.auto_post_tiktok_var.get())
        )
        interval_raw = self.publish_every_var.get().strip()
        if want_tiktok:
            try:
                tiktok.parse_interval_minutes(interval_raw or "180")
            except ValueError as exc:
                self._append_log(f"[gui] error: {exc}\n")
                self._set_status("Error")
                return None
            if not dry_run_tiktok:
                try:
                    tiktok.preflight_publish(self._workspace_dir(), self._load_config(), refresh=False)
                except RuntimeError as exc:
                    self._append_log(f"[gui] error: {exc}\n")
                    self._set_status("Error")
                    return None

        urls = self.get_queued_sources()
        source_exists = (self._workspace_dir() / "source.mp4").exists()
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

        if want_tiktok:
            if step in ("all", "render") and self.auto_post_tiktok_var.get():
                cmd.append("--post-tiktok")
            if interval_raw:
                cmd.extend(["--publish-every", interval_raw.split()[0]])
            if dry_run_tiktok:
                cmd.append("--dry-run-tiktok")

        if only_raw:
            cmd.extend(["--only", only_raw])
        if self.force_var.get():
            cmd.append("--force")
        cmd.extend(["--config", str(CONFIG_PATH)])
        return cmd

    def _start_step(self, step: str) -> None:
        if self._proc is not None:
            return
        cmd = self._build_command(step=step, preview_split=False)
        if cmd is not None:
            self._launch_subprocess(cmd, is_preview=False)

    def _start_preview_split(self) -> None:
        if self._proc is not None:
            return
        cmd = self._build_command(preview_split=True)
        if cmd is not None:
            self._launch_subprocess(cmd, is_preview=True)

    def _launch_subprocess(self, cmd: list[str], *, is_preview: bool) -> None:
        self._cancelled = False
        self._is_preview_run = is_preview
        self._at_line_overwrite = False
        self._batch_log_tail = ""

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
            self._batch_log_tail = combined_scan[-96:]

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
        was_cancelled = self._cancelled
        self._is_preview_run = False
        self._cancelled = False

        self._set_running_ui(False)
        self._refresh_source_hint()
        self._refresh_tiktok_badge()
        if self._tiktok_window is not None and self._tiktok_window.winfo_exists():
            self._tiktok_window.refresh_state()

        if was_cancelled:
            self._progress_bar.set(0.0)
            self._set_status("Idle")
            self._append_log("[gui] Process stopped.\n")
            return

        if returncode == 0:
            self._progress_bar.set(1.0)
            self._set_status("Done")
            self._append_log("[gui] Completed successfully (exit code 0).\n")
            if was_preview:
                self._show_split_preview()
        else:
            self._progress_bar.set(0.0)
            self._set_status("Error")
            self._append_log(f"[gui] Process exited with code {returncode}.\n")

    def _show_split_preview(self) -> None:
        ws = self._workspace_dir()
        preview_png = ws / "split_preview.png"
        source_png = ws / "split_preview_source.png"
        if not preview_png.exists():
            self._append_log(f"[gui] warning: expected preview not found at {preview_png}\n")
            return
        if self._preview_window is not None and self._preview_window.winfo_exists():
            self._preview_window.refresh_images(preview_png, source_png)
            self._preview_window.lift()
            self._preview_window.focus_force()
        else:
            self._preview_window = SplitPreviewWindow(self, preview_png, source_png)

    def _on_close(self) -> None:
        if self._proc is not None:
            self._stop_process()
        self.destroy()


def main() -> int:
    app = AutoClipperApp()
    app.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
