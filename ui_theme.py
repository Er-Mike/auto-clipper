"""Shared Obsidian Dark design system, semantic accents, and lightweight Tk tooltips for auto-clipper GUI."""
from __future__ import annotations

import tkinter as tk

# Surface hierarchy (Obsidian Dark)
BG_ROOT = "#0f1117"
BG_CARD = "#171b24"
BG_ELEVATED = "#1c2230"
BG_INPUT = "#111520"
BG_CONSOLE = "#0b0e14"

BORDER_SUBTLE = "#262c3a"
BORDER_INPUT = "#2f374a"

# Typography colors
TEXT_PRIMARY = "#f1f5f9"
TEXT_MUTED = "#94a3b8"
TEXT_DIM = "#64748b"

# Semantic & platform accents
BTN_PRIMARY = "#2563eb"
BTN_PRIMARY_HOVER = "#1d4ed8"
BTN_SECONDARY = "#232938"
BTN_SECONDARY_HOVER = "#2f374c"
BTN_TEAL = "#0d9488"
BTN_TEAL_HOVER = "#0f766e"
BTN_REVIEW = "#7c3aed"
BTN_REVIEW_HOVER = "#6d28d9"
BTN_DANGER = "#ef4444"
BTN_DANGER_HOVER = "#dc2626"

# Platform brand accents
COLOR_TIKTOK = "#db2777"
COLOR_TIKTOK_HOVER = "#be185d"
COLOR_YOUTUBE = "#dc2626"
COLOR_YOUTUBE_HOVER = "#b91c1c"
COLOR_INSTAGRAM = "#c026d3"
COLOR_INSTAGRAM_HOVER = "#a21caf"

# Backward-compatible aliases used in gui.py
BTN_PINK = COLOR_TIKTOK
BTN_PINK_HOVER = COLOR_TIKTOK_HOVER

# Status tones
STATUS_SUCCESS = "#10b981"
STATUS_SUCCESS_FG = "#34d399"
STATUS_SUCCESS_BG = "#064e3b"

STATUS_WARNING = "#f59e0b"
STATUS_WARNING_FG = "#fbbf24"
STATUS_WARNING_BG = "#78350f"

STATUS_ERROR = "#ef4444"
STATUS_ERROR_FG = "#f87171"
STATUS_ERROR_BG = "#7f1d1d"

STATUS_INFO_FG = "#60a5fa"
STATUS_INFO_BG = "#1e3a8a"

STATUS_NEUTRAL_FG = "#94a3b8"
STATUS_NEUTRAL_BG = "#232938"

# Geometry
CARD_RADIUS = 10
INPUT_RADIUS = 8

# Human-readable YouTube Data API v3 categories
YOUTUBE_CATEGORY_OPTIONS: list[tuple[str, str]] = [
    ("24", "24 — Entertainment"),
    ("20", "20 — Gaming"),
    ("22", "22 — People & Blogs"),
    ("23", "23 — Comedy"),
    ("27", "27 — Education"),
    ("28", "28 — Science & Technology"),
    ("17", "17 — Sports"),
    ("10", "10 — Music"),
    ("25", "25 — News & Politics"),
    ("26", "26 — Howto & Style"),
    ("1", "1 — Film & Animation"),
]
YOUTUBE_CATEGORY_LABEL_BY_ID: dict[str, str] = dict(YOUTUBE_CATEGORY_OPTIONS)
YOUTUBE_CATEGORY_ID_BY_LABEL: dict[str, str] = {lbl: cid for cid, lbl in YOUTUBE_CATEGORY_OPTIONS}

# Instagram hosting mode dropdown labels <-> config values
IG_HOSTING_OPTIONS: list[tuple[str, str]] = [
    ("none", "none — Disabled (Setup Required)"),
    ("s3_r2", "s3 — S3 / Cloudflare R2 (Recommended)"),
    ("public_url", "custom_url — Existing Public HTTPS URL"),
]
IG_HOSTING_LABEL_BY_CANON: dict[str, str] = dict(IG_HOSTING_OPTIONS)
IG_HOSTING_CANON_BY_LABEL: dict[str, str] = {lbl: key for key, lbl in IG_HOSTING_OPTIONS}


class ToolTip:
    """Lightweight non-blocking hover tooltip for any Tk / CustomTkinter widget."""

    def __init__(self, widget: tk.Misc, text: str, *, delay_ms: int = 420, wraplength: int = 320) -> None:
        self._widget = widget
        self._text = text
        self._delay_ms = delay_ms
        self._wraplength = wraplength
        self._after_id: str | None = None
        self._tip_win: tk.Toplevel | None = None

        widget.bind("<Enter>", self._on_enter, add="+")
        widget.bind("<Leave>", self._on_leave, add="+")
        widget.bind("<ButtonPress>", self._on_leave, add="+")
        widget.bind("<Destroy>", self._on_leave, add="+")

    def set_text(self, text: str) -> None:
        self._text = text

    def _on_enter(self, _event=None) -> None:
        self._cancel()
        if not self._text:
            return
        try:
            self._after_id = self._widget.after(self._delay_ms, self._show)
        except tk.TclError:
            pass

    def _on_leave(self, _event=None) -> None:
        self._cancel()
        self._hide()

    def _cancel(self) -> None:
        if self._after_id is not None:
            try:
                self._widget.after_cancel(self._after_id)
            except tk.TclError:
                pass
            self._after_id = None

    def _show(self) -> None:
        self._after_id = None
        if self._tip_win is not None or not self._text:
            return
        try:
            if not self._widget.winfo_exists():
                return
            x = self._widget.winfo_rootx() + 12
            y = self._widget.winfo_rooty() + self._widget.winfo_height() + 6
            win = tk.Toplevel(self._widget)
            win.wm_overrideredirect(True)
            win.wm_geometry(f"+{x}+{y}")
            try:
                win.attributes("-topmost", True)
            except tk.TclError:
                pass
            frame = tk.Frame(
                win,
                background="#0b0e14",
                highlightbackground=BORDER_INPUT,
                highlightthickness=1,
            )
            frame.pack()
            lbl = tk.Label(
                frame,
                text=self._text,
                justify="left",
                wraplength=self._wraplength,
                background="#0b0e14",
                foreground=TEXT_PRIMARY,
                font=("DejaVu Sans", 9),
                padx=9,
                pady=5,
            )
            lbl.pack()
            self._tip_win = win
        except tk.TclError:
            self._hide()

    def _hide(self) -> None:
        if self._tip_win is not None:
            try:
                self._tip_win.destroy()
            except tk.TclError:
                pass
            self._tip_win = None


def attach_tooltip(widget: tk.Misc, text: str, *, delay_ms: int = 420) -> ToolTip:
    """Attach a hover tooltip to `widget` and return the ToolTip handle (allows updating text)."""
    return ToolTip(widget, text, delay_ms=delay_ms)
