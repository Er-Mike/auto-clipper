"""Dark-mode Creator / Channel Profiles Manager dialog (`ProfileManagerWindow`).

Imported lazily by `gui.py` so the main GUI stays lean. Profiles are persisted strictly to
`workspace/creator_profiles.json` (protected from workspace/cache cleanup) and never mutate
`config.json` credentials or global Whisper/publishing defaults.
"""
from __future__ import annotations

import re
import tkinter as tk
from tkinter import messagebox

import customtkinter as ctk

import profiles
import ui_theme as th

LAYOUT_CHOICES = ["smart_split", "smart_face", "split", "blur_bg", "center"]
SPLIT_PRESET_CHOICES = [
    "cam_bottom_left",
    "cam_bottom_right",
    "cam_top_left",
    "cam_top_right",
    "cam_bottom_left_large",
    "cam_bottom_right_large",
    "custom",
]
MODE_CHOICES = ["auto", "hybrid", "llm", "ollama", "manual"]
LANG_CHOICES = ["en", "it"]


class ProfileManagerWindow(ctk.CTkToplevel):
    """Manage reusable Creator / Channel Profiles with live 9:16 Safe-Zone & styling preview."""

    def __init__(self, app) -> None:
        super().__init__(app, fg_color=th.BG_ROOT)
        self._app = app
        self.title("Auto-Clipper — Creator / Channel Profiles")
        self.geometry("1120x820")
        self.minsize(940, 680)
        self.transient(app)

        self._selected_slug: str = ""
        self._loading_form = False
        self._preview_ctk_img = None
        self._preview_after_id: str | None = None
        self._profile_buttons: dict[str, ctk.CTkButton] = {}
        self._color_swatches: dict[str, tuple[ctk.CTkFrame, ctk.CTkLabel, tk.StringVar]] = {}

        # Form variables (color fields display standard RGB '#RRGGBB' and convert to ASS BGR on save)
        self.name_var = tk.StringVar(value="")
        self.slug_var = tk.StringVar(value="")
        self.desc_var = tk.StringVar(value="")
        self.layout_var = tk.StringVar(value="smart_split")
        self.split_preset_var = tk.StringVar(value="cam_bottom_left")
        self.lang_var = tk.StringVar(value="en")
        self.mode_var = tk.StringVar(value="auto")
        self.audio_norm_var = tk.BooleanVar(value=True)
        self.audio_cut_var = tk.BooleanVar(value=False)
        self.audio_lufs_var = tk.StringVar(value="-14.0")

        # Subtitle styling vars
        self.sub_font_var = tk.StringVar(value="Montserrat ExtraBold")
        self.sub_size_var = tk.StringVar(value="84")
        self.sub_upper_var = tk.BooleanVar(value=True)
        self.sub_text_rgb_var = tk.StringVar(value="#FFFFFF")
        self.sub_hl_rgb_var = tk.StringVar(value="#FFFF00")
        self.sub_out_rgb_var = tk.StringVar(value="#000000")
        self.sub_margin_v_var = tk.StringVar(value="560")
        self.sub_split_off_var = tk.StringVar(value="90")

        # Opening hook banner vars
        self.hook_enabled_var = tk.BooleanVar(value=True)
        self.hook_dur_var = tk.StringVar(value="3.0")
        self.hook_source_var = tk.StringVar(value="auto")
        self.hook_custom_var = tk.StringVar(value="")
        self.hook_pos_var = tk.StringVar(value="top_safe")
        self.hook_font_var = tk.StringVar(value="Montserrat ExtraBold")
        self.hook_size_var = tk.StringVar(value="58")
        self.hook_upper_var = tk.BooleanVar(value=True)
        self.hook_text_rgb_var = tk.StringVar(value="#FFFFFF")
        self.hook_accent_rgb_var = tk.StringVar(value="#FFFF00")
        self.hook_box_rgb_var = tk.StringVar(value="#101418")
        self.hook_box_alpha_var = tk.StringVar(value="38")
        self.hook_max_chars_var = tk.StringVar(value="22")
        self.hook_max_lines_var = tk.StringVar(value="2")

        # Channel branding & social defaults vars
        self.wm_text_var = tk.StringVar(value="")
        self.wm_pos_var = tk.StringVar(value="top_left_safe")
        self.wm_size_var = tk.StringVar(value="34")
        self.wm_alpha_var = tk.StringVar(value="90")
        self.extra_tags_var = tk.StringVar(value="")
        self.caption_footer_var = tk.StringVar(value="")

        self._build_ui()
        self._bind_live_preview_traces()
        self.refresh_profiles_list()

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(80, self._bring_to_front)

    def _bring_to_front(self) -> None:
        if self.winfo_exists():
            self.lift()
            self.focus_force()

    def _on_close(self) -> None:
        if self._preview_after_id is not None:
            try:
                self.after_cancel(self._preview_after_id)
            except Exception:
                pass
        try:
            self._app.refresh_creator_profiles_ui()
        except Exception:
            pass
        self.destroy()

    def _workspace(self):
        return self._app._workspace_dir()

    def _base_cfg(self) -> dict:
        return self._app._load_config()

    def _set_feedback(self, text: str, color: str = th.TEXT_MUTED) -> None:
        if self.winfo_exists():
            self._feedback_lbl.configure(text=text, text_color=color)

    # ------------------------------------------------------------------ UI construction
    def _build_ui(self) -> None:
        self.grid_columnconfigure(0, weight=0)
        self.grid_columnconfigure(1, weight=1)
        self.grid_columnconfigure(2, weight=0)
        self.grid_rowconfigure(1, weight=1)

        # Header
        hdr = ctk.CTkFrame(
            self, fg_color=th.BG_CARD, corner_radius=th.CARD_RADIUS, border_width=1, border_color=th.BORDER_SUBTLE
        )
        hdr.grid(row=0, column=0, columnspan=3, sticky="ew", padx=14, pady=(12, 8))
        hdr.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            hdr,
            text="Creator / Channel Profiles",
            text_color=th.TEXT_PRIMARY,
            font=ctk.CTkFont(size=16, weight="bold"),
        ).grid(row=0, column=0, sticky="w", padx=14, pady=(10, 2))
        ctk.CTkLabel(
            hdr,
            text=(
                "Save per-creator presets (layout, webcam box, subtitles, opening hook banner, discreet watermark, "
                "fixed hashtags & audio). Stored privately in workspace/creator_profiles.json — never modifies global config.json credentials."
            ),
            text_color=th.TEXT_MUTED,
            wraplength=1040,
            justify="left",
            font=ctk.CTkFont(size=11),
        ).grid(row=1, column=0, sticky="w", padx=14, pady=(0, 10))

        # Left column: Profiles List
        left = ctk.CTkFrame(
            self, width=230, fg_color=th.BG_CARD, corner_radius=th.CARD_RADIUS, border_width=1, border_color=th.BORDER_SUBTLE
        )
        left.grid(row=1, column=0, sticky="nsew", padx=(14, 6), pady=0)
        left.grid_propagate(False)
        left.grid_columnconfigure(0, weight=1)
        left.grid_rowconfigure(1, weight=1)

        ctk.CTkLabel(
            left,
            text="SAVED PROFILES",
            text_color=th.TEXT_MUTED,
            font=ctk.CTkFont(size=11, weight="bold"),
        ).grid(row=0, column=0, sticky="w", padx=12, pady=(10, 4))

        self._list_scroll = ctk.CTkScrollableFrame(left, fg_color=th.BG_CONSOLE, corner_radius=8)
        self._list_scroll.grid(row=1, column=0, sticky="nsew", padx=8, pady=(0, 8))
        self._list_scroll.grid_columnconfigure(0, weight=1)

        l_btns = ctk.CTkFrame(left, fg_color="transparent")
        l_btns.grid(row=2, column=0, sticky="ew", padx=8, pady=(0, 10))
        l_btns.grid_columnconfigure(0, weight=1)
        l_btns.grid_columnconfigure(1, weight=1)

        ctk.CTkButton(
            l_btns,
            text="+ New",
            height=30,
            fg_color=th.BTN_PRIMARY,
            hover_color=th.BTN_PRIMARY_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_new_profile,
        ).grid(row=0, column=0, sticky="ew", padx=(0, 4), pady=(0, 6))
        ctk.CTkButton(
            l_btns,
            text="Duplicate",
            height=30,
            fg_color=th.BTN_SECONDARY,
            hover_color=th.BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=th.BORDER_INPUT,
            font=ctk.CTkFont(size=12),
            command=self._on_duplicate_profile,
        ).grid(row=0, column=1, sticky="ew", padx=(4, 0), pady=(0, 6))
        ctk.CTkButton(
            l_btns,
            text="Delete Selected",
            height=28,
            fg_color="#3b1820",
            hover_color=th.BTN_DANGER_HOVER,
            border_width=1,
            border_color="#7f1d1d",
            text_color="#fca5a5",
            font=ctk.CTkFont(size=11),
            command=self._on_delete_profile,
        ).grid(row=1, column=0, columnspan=2, sticky="ew")

        # Center column: Scrollable Editor Form
        center = ctk.CTkScrollableFrame(
            self, fg_color=th.BG_CARD, corner_radius=th.CARD_RADIUS, border_width=1, border_color=th.BORDER_SUBTLE
        )
        center.grid(row=1, column=1, sticky="nsew", padx=4, pady=0)
        center.grid_columnconfigure(0, weight=1)

        self._build_identity_card(center, row=0)
        self._build_subtitles_card(center, row=1)
        self._build_hook_banner_card(center, row=2)
        self._build_branding_card(center, row=3)

        # Right column: Live 9:16 Safe-Zone & Branding Preview
        right = ctk.CTkFrame(
            self, width=296, fg_color=th.BG_CARD, corner_radius=th.CARD_RADIUS, border_width=1, border_color=th.BORDER_SUBTLE
        )
        right.grid(row=1, column=2, sticky="nsew", padx=(6, 14), pady=0)
        right.grid_propagate(False)
        right.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            right,
            text="LIVE 9:16 SAFE-ZONE PREVIEW",
            text_color=th.TEXT_MUTED,
            font=ctk.CTkFont(size=11, weight="bold"),
        ).grid(row=0, column=0, sticky="w", padx=12, pady=(10, 4))

        self._preview_lbl = ctk.CTkLabel(
            right,
            text="",
            width=266,
            height=472,
            fg_color=th.BG_CONSOLE,
            corner_radius=8,
        )
        self._preview_lbl.grid(row=1, column=0, padx=14, pady=(2, 8))

        legend = (
            "■ Red/Orange: TikTok / Reels / Shorts UI\n"
            "■ Cyan Box: Opening Hook Banner (Layer 1)\n"
            "■ Green Box: Spoken Subtitles (Layer 0)\n"
            "■ Purple Box: Discreet Watermark (Layer 2)"
        )
        ctk.CTkLabel(
            right,
            text=legend,
            text_color=th.TEXT_DIM,
            justify="left",
            font=ctk.CTkFont(size=11),
        ).grid(row=2, column=0, sticky="w", padx=14, pady=(0, 8))

        # Footer action bar
        foot = ctk.CTkFrame(
            self, fg_color=th.BG_CARD, corner_radius=th.CARD_RADIUS, border_width=1, border_color=th.BORDER_SUBTLE
        )
        foot.grid(row=2, column=0, columnspan=3, sticky="ew", padx=14, pady=(8, 12))
        foot.grid_columnconfigure(0, weight=1)

        self._feedback_lbl = ctk.CTkLabel(
            foot,
            text="Edit settings and click 'Save & Activate' to apply immediately to the main window.",
            text_color=th.TEXT_MUTED,
            font=ctk.CTkFont(size=11),
        )
        self._feedback_lbl.grid(row=0, column=0, sticky="w", padx=14, pady=10)

        f_btns = ctk.CTkFrame(foot, fg_color="transparent")
        f_btns.grid(row=0, column=1, sticky="e", padx=14, pady=8)
        ctk.CTkButton(
            f_btns,
            text="Save Profile",
            width=116,
            height=32,
            fg_color=th.BTN_SECONDARY,
            hover_color=th.BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=th.BORDER_INPUT,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=lambda: self._on_save_profile(activate=False),
        ).grid(row=0, column=0, padx=(0, 6))
        ctk.CTkButton(
            f_btns,
            text="Save & Activate",
            width=142,
            height=32,
            fg_color=th.BTN_PRIMARY,
            hover_color=th.BTN_PRIMARY_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=lambda: self._on_save_profile(activate=True),
        ).grid(row=0, column=1, padx=(0, 6))
        ctk.CTkButton(
            f_btns,
            text="Close",
            width=82,
            height=32,
            fg_color=th.BTN_SECONDARY,
            hover_color=th.BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=th.BORDER_INPUT,
            command=self._on_close,
        ).grid(row=0, column=2)

    def _make_section(self, parent, row: int, title: str) -> ctk.CTkFrame:
        sec = ctk.CTkFrame(
            parent, fg_color=th.BG_CONSOLE, corner_radius=8, border_width=1, border_color=th.BORDER_SUBTLE
        )
        sec.grid(row=row, column=0, sticky="ew", padx=6, pady=5)
        sec.grid_columnconfigure(0, weight=1)
        sec.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(
            sec, text=title, text_color=th.TEXT_MUTED, font=ctk.CTkFont(size=11, weight="bold")
        ).grid(row=0, column=0, columnspan=2, sticky="w", padx=10, pady=(8, 4))
        return sec

    def _add_entry(self, sec, row: int, col: int, label: str, var: tk.StringVar, *, colspan: int = 1, placeholder: str = ""):
        cell = ctk.CTkFrame(sec, fg_color="transparent")
        cell.grid(row=row, column=col, columnspan=colspan, sticky="ew", padx=10, pady=3)
        cell.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(cell, text=label, text_color=th.TEXT_MUTED, font=ctk.CTkFont(size=11)).grid(row=0, column=0, sticky="w")
        ent = ctk.CTkEntry(
            cell,
            textvariable=var,
            placeholder_text=placeholder,
            height=28,
            fg_color=th.BG_INPUT,
            border_color=th.BORDER_INPUT,
            text_color=th.TEXT_PRIMARY,
            font=ctk.CTkFont(size=12),
        )
        ent.grid(row=1, column=0, sticky="ew", pady=(1, 2))
        return ent

    def _add_menu(self, sec, row: int, col: int, label: str, var: tk.StringVar, values: list[str]):
        cell = ctk.CTkFrame(sec, fg_color="transparent")
        cell.grid(row=row, column=col, sticky="ew", padx=10, pady=3)
        cell.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(cell, text=label, text_color=th.TEXT_MUTED, font=ctk.CTkFont(size=11)).grid(row=0, column=0, sticky="w")
        menu = ctk.CTkOptionMenu(
            cell,
            variable=var,
            values=values,
            height=28,
            fg_color=th.BG_INPUT,
            button_color=th.BTN_SECONDARY,
            button_hover_color=th.BTN_SECONDARY_HOVER,
            dropdown_fg_color=th.BG_CARD,
            text_color=th.TEXT_PRIMARY,
            font=ctk.CTkFont(size=12),
        )
        menu.grid(row=1, column=0, sticky="ew", pady=(1, 2))
        return menu

    def _add_color_rgb(self, sec, row: int, col: int, key: str, label: str, rgb_var: tk.StringVar) -> None:
        cell = ctk.CTkFrame(sec, fg_color="transparent")
        cell.grid(row=row, column=col, sticky="ew", padx=10, pady=3)
        cell.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(cell, text=label, text_color=th.TEXT_MUTED, font=ctk.CTkFont(size=11)).grid(
            row=0, column=0, columnspan=3, sticky="w"
        )
        swatch = ctk.CTkFrame(
            cell, width=26, height=26, corner_radius=5, fg_color="#FFFFFF", border_width=1, border_color=th.BORDER_INPUT
        )
        swatch.grid(row=1, column=0, padx=(0, 6), pady=(1, 2))
        ctk.CTkEntry(
            cell,
            textvariable=rgb_var,
            height=28,
            fg_color=th.BG_INPUT,
            border_color=th.BORDER_INPUT,
            text_color=th.TEXT_PRIMARY,
            font=ctk.CTkFont(family="DejaVu Sans Mono", size=11),
        ).grid(row=1, column=1, sticky="ew", pady=(1, 2))
        bgr_lbl = ctk.CTkLabel(
            cell, text="BGR", text_color=th.TEXT_DIM, font=ctk.CTkFont(family="DejaVu Sans Mono", size=10), width=74
        )
        bgr_lbl.grid(row=1, column=2, padx=(6, 0), pady=(1, 2))
        self._color_swatches[key] = (swatch, bgr_lbl, rgb_var)

    def _build_identity_card(self, parent, row: int) -> None:
        sec = self._make_section(parent, row, "IDENTITY & PIPELINE DEFAULTS")
        self._add_entry(sec, 1, 0, "Profile Name", self.name_var, placeholder="e.g. Gaming Main Channel")
        self._add_entry(sec, 1, 1, "CLI Slug (--profile <slug>)", self.slug_var, placeholder="auto from name")
        self._add_entry(sec, 2, 0, "Notes (optional)", self.desc_var, colspan=2, placeholder="Webcam bottom-left, yellow highlights...")
        self._add_menu(sec, 3, 0, "Default Layout", self.layout_var, LAYOUT_CHOICES)
        self._add_menu(sec, 3, 1, "Split Preset", self.split_preset_var, SPLIT_PRESET_CHOICES)
        self._add_menu(sec, 4, 0, "Language", self.lang_var, LANG_CHOICES)
        self._add_menu(sec, 4, 1, "Clip Mode", self.mode_var, MODE_CHOICES)

        aud = ctk.CTkFrame(sec, fg_color="transparent")
        aud.grid(row=5, column=0, columnspan=2, sticky="ew", padx=10, pady=(4, 8))
        ctk.CTkCheckBox(
            aud, text="Normalize Audio (-14 LUFS)", variable=self.audio_norm_var,
            checkbox_width=17, checkbox_height=17, fg_color=th.BTN_TEAL, border_color=th.BORDER_INPUT,
            text_color=th.TEXT_PRIMARY, font=ctk.CTkFont(size=12),
        ).grid(row=0, column=0, padx=(0, 14))
        ctk.CTkCheckBox(
            aud, text="Cut Dead Silences", variable=self.audio_cut_var,
            checkbox_width=17, checkbox_height=17, fg_color=th.BTN_REVIEW, border_color=th.BORDER_INPUT,
            text_color=th.TEXT_PRIMARY, font=ctk.CTkFont(size=12),
        ).grid(row=0, column=1, padx=(0, 14))
        ctk.CTkLabel(aud, text="Target LUFS:", text_color=th.TEXT_MUTED, font=ctk.CTkFont(size=11)).grid(row=0, column=2, padx=(0, 4))
        ctk.CTkEntry(
            aud, textvariable=self.audio_lufs_var, width=64, height=26, fg_color=th.BG_INPUT, border_color=th.BORDER_INPUT
        ).grid(row=0, column=3)

    def _build_subtitles_card(self, parent, row: int) -> None:
        sec = self._make_section(parent, row, "SUBTITLE STYLE (RGB inputs auto-converted to ASS BGR hex)")
        self._add_entry(sec, 1, 0, "Subtitle Font", self.sub_font_var)
        self._add_entry(sec, 1, 1, "Font Size (px)", self.sub_size_var)
        self._add_color_rgb(sec, 2, 0, "sub_text", "Base Text Color (RGB)", self.sub_text_rgb_var)
        self._add_color_rgb(sec, 2, 1, "sub_hl", "Active Word Highlight (RGB)", self.sub_hl_rgb_var)
        self._add_color_rgb(sec, 3, 0, "sub_out", "Outline Color (RGB)", self.sub_out_rgb_var)
        ctk.CTkCheckBox(
            sec, text="Uppercase Subtitles", variable=self.sub_upper_var,
            checkbox_width=17, checkbox_height=17, fg_color=th.BTN_PRIMARY, border_color=th.BORDER_INPUT,
            text_color=th.TEXT_PRIMARY, font=ctk.CTkFont(size=12),
        ).grid(row=3, column=1, sticky="w", padx=10, pady=(16, 4))
        self._add_entry(sec, 4, 0, "Default Bottom MarginV (non-split)", self.sub_margin_v_var)
        self._add_entry(sec, 4, 1, "Split Offset Below Seam (split)", self.sub_split_off_var)
        ctk.CTkFrame(sec, height=4, fg_color="transparent").grid(row=5, column=0)

    def _build_hook_banner_card(self, parent, row: int) -> None:
        sec = self._make_section(parent, row, "OPENING VISUAL HOOK BANNER (first ~3s, ASS Layer 1)")
        top = ctk.CTkFrame(sec, fg_color="transparent")
        top.grid(row=1, column=0, columnspan=2, sticky="w", padx=10, pady=(2, 4))
        ctk.CTkCheckBox(
            top, text="Enable Opening Hook Banner", variable=self.hook_enabled_var,
            checkbox_width=18, checkbox_height=18, fg_color=th.BTN_TEAL, border_color=th.BORDER_INPUT,
            text_color=th.TEXT_PRIMARY, font=ctk.CTkFont(size=12, weight="bold"),
        ).grid(row=0, column=0, padx=(0, 18))
        ctk.CTkCheckBox(
            top, text="Uppercase Banner Text", variable=self.hook_upper_var,
            checkbox_width=17, checkbox_height=17, fg_color=th.BTN_PRIMARY, border_color=th.BORDER_INPUT,
            text_color=th.TEXT_PRIMARY, font=ctk.CTkFont(size=12),
        ).grid(row=0, column=1)

        self._add_menu(sec, 2, 0, "Text Source", self.hook_source_var, list(profiles.HOOK_SOURCES))
        self._add_menu(sec, 2, 1, "Placement Position", self.hook_pos_var, list(profiles.HOOK_POSITIONS))
        self._add_entry(sec, 3, 0, "Custom Hook Text (only if source='custom')", self.hook_custom_var, colspan=2, placeholder="Leave empty for automatic clip cover/hook text")
        self._add_entry(sec, 4, 0, "Duration (seconds)", self.hook_dur_var)
        self._add_entry(sec, 4, 1, "Font Size (px)", self.hook_size_var)
        self._add_entry(sec, 5, 0, "Banner Font", self.hook_font_var)
        self._add_entry(sec, 5, 1, "Box Alpha Hex (00=solid, 38=78%, 80=50%)", self.hook_box_alpha_var)
        self._add_color_rgb(sec, 6, 0, "hk_text", "Banner Text Color (RGB)", self.hook_text_rgb_var)
        self._add_color_rgb(sec, 6, 1, "hk_acc", "Power-Word Accent (RGB)", self.hook_accent_rgb_var)
        self._add_color_rgb(sec, 7, 0, "hk_box", "Box Background Color (RGB)", self.hook_box_rgb_var)

        wrap_cell = ctk.CTkFrame(sec, fg_color="transparent")
        wrap_cell.grid(row=7, column=1, sticky="ew", padx=10, pady=3)
        wrap_cell.grid_columnconfigure(0, weight=1)
        wrap_cell.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(wrap_cell, text="Max Chars / Line", text_color=th.TEXT_MUTED, font=ctk.CTkFont(size=11)).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(wrap_cell, text="Max Lines", text_color=th.TEXT_MUTED, font=ctk.CTkFont(size=11)).grid(row=0, column=1, sticky="w", padx=(6, 0))
        ctk.CTkEntry(wrap_cell, textvariable=self.hook_max_chars_var, height=28, fg_color=th.BG_INPUT, border_color=th.BORDER_INPUT).grid(row=1, column=0, sticky="ew", pady=(1, 2))
        ctk.CTkEntry(wrap_cell, textvariable=self.hook_max_lines_var, height=28, fg_color=th.BG_INPUT, border_color=th.BORDER_INPUT).grid(row=1, column=1, sticky="ew", padx=(6, 0), pady=(1, 2))
        ctk.CTkFrame(sec, height=4, fg_color="transparent").grid(row=8, column=0)

    def _build_branding_card(self, parent, row: int) -> None:
        sec = self._make_section(parent, row, "CHANNEL WATERMARK & FIXED SOCIAL METADATA")
        self._add_entry(sec, 1, 0, "Discreet Watermark (empty = watermark-free)", self.wm_text_var, placeholder="@mychannel (leave blank to disable)")
        self._add_menu(sec, 1, 1, "Watermark Safe Corner", self.wm_pos_var, list(profiles.WATERMARK_POSITIONS))
        self._add_entry(sec, 2, 0, "Watermark Font Size (px)", self.wm_size_var)
        self._add_entry(sec, 2, 1, "Watermark Alpha Hex (90=discreet, 50=stronger)", self.wm_alpha_var)
        self._add_entry(sec, 3, 0, "Fixed Extra Hashtags (appended to .post.json)", self.extra_tags_var, colspan=2, placeholder="#mychannel #gaming #highlights")
        self._add_entry(sec, 4, 0, "Caption Footer (optional line appended to description)", self.caption_footer_var, colspan=2, placeholder="Follow for daily clips!")
        ctk.CTkFrame(sec, height=6, fg_color="transparent").grid(row=5, column=0)

    # ------------------------------------------------------------------ live preview & swatch sync
    def _bind_live_preview_traces(self) -> None:
        watched = (
            self.layout_var, self.split_preset_var,
            self.sub_size_var, self.sub_upper_var, self.sub_text_rgb_var, self.sub_hl_rgb_var,
            self.sub_out_rgb_var, self.sub_margin_v_var, self.sub_split_off_var,
            self.hook_enabled_var, self.hook_dur_var, self.hook_pos_var, self.hook_size_var,
            self.hook_upper_var, self.hook_text_rgb_var, self.hook_accent_rgb_var,
            self.hook_box_rgb_var, self.hook_box_alpha_var, self.hook_max_lines_var,
            self.wm_text_var, self.wm_pos_var, self.wm_size_var, self.wm_alpha_var,
        )
        for v in watched:
            v.trace_add("write", lambda *_a: self._schedule_preview_refresh())

    def _schedule_preview_refresh(self) -> None:
        if self._loading_form or not self.winfo_exists():
            return
        if self._preview_after_id is not None:
            try:
                self.after_cancel(self._preview_after_id)
            except Exception:
                pass
        self._preview_after_id = self.after(120, self._refresh_preview_now)

    def _sync_color_swatches(self) -> None:
        for swatch, bgr_lbl, rgb_var in self._color_swatches.values():
            raw = rgb_var.get().strip().lstrip("#")
            if profiles.HEX6_RE.fullmatch(raw):
                swatch.configure(fg_color=f"#{raw.upper()}")
                bgr_lbl.configure(text=f"BGR:{profiles.rgb_to_bgr(raw)}", text_color=th.TEXT_DIM)
            else:
                bgr_lbl.configure(text="invalid", text_color=th.STATUS_ERROR_FG)

    def _refresh_preview_now(self) -> None:
        self._preview_after_id = None
        if not self.winfo_exists():
            return
        self._sync_color_swatches()
        try:
            draft = self._collect_profile_from_form()
            pil_img = profiles.render_profile_mock_preview_pil(draft, self._base_cfg(), size=(266, 472))
            self._preview_ctk_img = ctk.CTkImage(light_image=pil_img, dark_image=pil_img, size=(266, 472))
            self._preview_lbl.configure(image=self._preview_ctk_img, text="")
        except Exception:
            pass

    # ------------------------------------------------------------------ store & form actions
    def refresh_profiles_list(self, select_slug: str | None = None) -> None:
        for child in self._list_scroll.winfo_children():
            child.destroy()
        self._profile_buttons.clear()

        ws = self._workspace()
        items = profiles.list_profiles(ws)
        active_slug = profiles.get_active_profile_slug(ws)

        if not items:
            ctk.CTkLabel(
                self._list_scroll,
                text="No profiles yet.\nClick '+ New' or fill the form and click 'Save & Activate'.",
                text_color=th.TEXT_DIM,
                wraplength=180,
                justify="left",
                font=ctk.CTkFont(size=11),
            ).grid(row=0, column=0, padx=8, pady=16, sticky="w")
            starter = profiles.profile_from_config(
                self._base_cfg(),
                name="My Channel",
                layout=self._app.layout_var.get(),
                split_preset=self._app.split_preset_var.get(),
                lang=self._app.lang_var.get(),
                mode=self._app.mode_var.get(),
            )
            self._selected_slug = ""
            self._load_profile_into_form(starter)
            return

        target = select_slug or self._selected_slug or active_slug or items[0]["slug"]
        slugs = [p["slug"] for p in items]
        if target not in slugs:
            target = items[0]["slug"]

        for idx, prof in enumerate(items):
            slug = prof["slug"]
            is_active = slug == active_slug
            is_sel = slug == target
            prefix = "★ " if is_active else ""
            btn = ctk.CTkButton(
                self._list_scroll,
                text=f"{prefix}{prof['name']}\n({prof['layout']} • {slug})",
                anchor="w",
                height=44,
                fg_color=th.BTN_PRIMARY if is_sel else th.BG_CARD,
                hover_color=th.BTN_PRIMARY_HOVER if is_sel else th.BTN_SECONDARY_HOVER,
                border_width=1,
                border_color=th.BTN_PRIMARY if is_sel else th.BORDER_SUBTLE,
                text_color=th.TEXT_PRIMARY,
                font=ctk.CTkFont(size=11, weight="bold" if is_sel else "normal"),
                command=lambda s=slug: self._select_profile(s),
            )
            btn.grid(row=idx, column=0, sticky="ew", padx=2, pady=3)
            self._profile_buttons[slug] = btn

        self._select_profile(target, redraw_list=False)

    def _select_profile(self, slug: str, *, redraw_list: bool = True) -> None:
        prof = profiles.get_profile(self._workspace(), slug)
        if prof is None:
            return
        self._selected_slug = prof["slug"]
        self._load_profile_into_form(prof)
        if redraw_list:
            self.refresh_profiles_list(select_slug=self._selected_slug)

    def _load_profile_into_form(self, prof: dict) -> None:
        self._loading_form = True
        try:
            self.name_var.set(str(prof.get("name") or ""))
            self.slug_var.set(str(prof.get("slug") or ""))
            self.desc_var.set(str(prof.get("description") or ""))
            self.layout_var.set(str(prof.get("layout") or "smart_split"))
            self.split_preset_var.set(str(prof.get("split_preset") or "cam_bottom_left"))
            self.lang_var.set(str(prof.get("lang") or "en"))
            self.mode_var.set(str(prof.get("mode") or "auto"))

            aud = prof.get("audio", {})
            self.audio_norm_var.set(bool(aud.get("normalize", True)))
            self.audio_cut_var.set(bool(aud.get("cut_silences", False)))
            self.audio_lufs_var.set(f"{float(aud.get('target_lufs', -14.0)):.1f}")

            sub = prof.get("subtitles", {})
            self.sub_font_var.set(str(sub.get("font") or "Montserrat ExtraBold"))
            self.sub_size_var.set(str(sub.get("font_size", 84)))
            self.sub_upper_var.set(bool(sub.get("uppercase", True)))
            self.sub_text_rgb_var.set(profiles.bgr_to_rgb(sub.get("text_color", "FFFFFF")))
            self.sub_hl_rgb_var.set(profiles.bgr_to_rgb(sub.get("highlight_color", "00FFFF")))
            self.sub_out_rgb_var.set(profiles.bgr_to_rgb(sub.get("outline_color", "000000")))
            self.sub_margin_v_var.set(str(sub.get("margin_v_default", 560)))
            self.sub_split_off_var.set(str(sub.get("split_offset_below_seam", 90)))

            hk = profiles.hook_banner_cfg({"hook_banner": prof.get("hook_banner", {})})
            self.hook_enabled_var.set(bool(hk["enabled"]))
            self.hook_dur_var.set(f"{float(hk['duration_seconds']):g}")
            self.hook_source_var.set(str(hk["source"]))
            self.hook_custom_var.set(str(hk.get("custom_text") or ""))
            self.hook_pos_var.set(str(hk["position"]))
            self.hook_font_var.set(str(hk["font"]))
            self.hook_size_var.set(str(hk["font_size"]))
            self.hook_upper_var.set(bool(hk["uppercase"]))
            self.hook_text_rgb_var.set(profiles.bgr_to_rgb(hk["text_color"]))
            self.hook_accent_rgb_var.set(profiles.bgr_to_rgb(hk["accent_color"]))
            self.hook_box_rgb_var.set(profiles.bgr_to_rgb(hk["box_color"]))
            self.hook_box_alpha_var.set(str(hk["box_alpha"]))
            self.hook_max_chars_var.set(str(hk["max_chars_per_line"]))
            self.hook_max_lines_var.set(str(hk["max_lines"]))

            br = profiles.branding_cfg({"branding": prof.get("branding", {})})
            self.wm_text_var.set(str(br["watermark"]))
            self.wm_pos_var.set(str(br["watermark_position"]))
            self.wm_size_var.set(str(br["watermark_font_size"]))
            self.wm_alpha_var.set(str(br["watermark_alpha"]))
            self.extra_tags_var.set(" ".join(br["extra_hashtags"]))
            self.caption_footer_var.set(str(br["caption_footer"]))
        finally:
            self._loading_form = False
        self._refresh_preview_now()

    def _collect_profile_from_form(self) -> dict:
        name = " ".join(self.name_var.get().split()).strip() or "New Creator"
        slug = profiles.slugify_profile(self.slug_var.get().strip() or name)
        extra_tags = [t.strip() for t in re.split(r"[\s,;]+", self.extra_tags_var.get()) if t.strip()]
        return profiles.normalize_profile(
            {
                "slug": slug,
                "name": name,
                "description": self.desc_var.get().strip(),
                "layout": self.layout_var.get(),
                "split_preset": self.split_preset_var.get(),
                "lang": self.lang_var.get(),
                "mode": self.mode_var.get(),
                "audio": {
                    "normalize": bool(self.audio_norm_var.get()),
                    "cut_silences": bool(self.audio_cut_var.get()),
                    "target_lufs": self.audio_lufs_var.get().strip() or "-14.0",
                },
                "subtitles": {
                    "font": self.sub_font_var.get().strip() or "Montserrat ExtraBold",
                    "font_size": self.sub_size_var.get().strip() or "84",
                    "uppercase": bool(self.sub_upper_var.get()),
                    "text_color": profiles.rgb_to_bgr(self.sub_text_rgb_var.get()),
                    "highlight_color": profiles.rgb_to_bgr(self.sub_hl_rgb_var.get()),
                    "outline_color": profiles.rgb_to_bgr(self.sub_out_rgb_var.get()),
                    "margin_v_default": self.sub_margin_v_var.get().strip() or "560",
                    "split_offset_below_seam": self.sub_split_off_var.get().strip() or "90",
                },
                "hook_banner": {
                    "enabled": bool(self.hook_enabled_var.get()),
                    "duration_seconds": self.hook_dur_var.get().strip() or "3.0",
                    "source": self.hook_source_var.get(),
                    "custom_text": self.hook_custom_var.get().strip(),
                    "position": self.hook_pos_var.get(),
                    "font": self.hook_font_var.get().strip() or "Montserrat ExtraBold",
                    "font_size": self.hook_size_var.get().strip() or "58",
                    "uppercase": bool(self.hook_upper_var.get()),
                    "text_color": profiles.rgb_to_bgr(self.hook_text_rgb_var.get()),
                    "accent_color": profiles.rgb_to_bgr(self.hook_accent_rgb_var.get()),
                    "box_color": profiles.rgb_to_bgr(self.hook_box_rgb_var.get()),
                    "box_alpha": profiles.validate_hex2(self.hook_box_alpha_var.get(), "38"),
                    "max_chars_per_line": self.hook_max_chars_var.get().strip() or "22",
                    "max_lines": self.hook_max_lines_var.get().strip() or "2",
                },
                "branding": {
                    "watermark": self.wm_text_var.get().strip(),
                    "watermark_position": self.wm_pos_var.get(),
                    "watermark_font_size": self.wm_size_var.get().strip() or "34",
                    "watermark_alpha": profiles.validate_hex2(self.wm_alpha_var.get(), "90"),
                    "extra_hashtags": extra_tags,
                    "caption_footer": self.caption_footer_var.get().strip(),
                },
            }
        )

    def _on_new_profile(self) -> None:
        existing = {p["slug"] for p in profiles.list_profiles(self._workspace())}
        n = 1
        while f"creator_{n}" in existing:
            n += 1
        fresh = profiles.profile_from_config(
            self._base_cfg(),
            name=f"Creator {n}",
            slug=f"creator_{n}",
            layout=self._app.layout_var.get(),
            split_preset=self._app.split_preset_var.get(),
            lang=self._app.lang_var.get(),
            mode=self._app.mode_var.get(),
        )
        self._selected_slug = ""
        self._load_profile_into_form(fresh)
        self._set_feedback("Drafted new profile from current settings — click 'Save Profile' or 'Save & Activate'.", th.STATUS_INFO_FG)

    def _on_duplicate_profile(self) -> None:
        draft = self._collect_profile_from_form()
        draft["name"] = f"{draft['name']} Copy"
        draft["slug"] = profiles.slugify_profile(f"{draft['slug']}_copy")
        self._selected_slug = ""
        self._load_profile_into_form(draft)
        self._set_feedback("Duplicated profile into editor — adjust and click 'Save Profile'.", th.STATUS_INFO_FG)

    def _on_delete_profile(self) -> None:
        slug = self._selected_slug or self.slug_var.get().strip()
        if not slug or profiles.get_profile(self._workspace(), slug) is None:
            self._set_feedback("Select a saved profile to delete.", th.STATUS_WARNING_FG)
            return
        if not messagebox.askyesno("Delete Profile", f"Delete creator profile '{slug}'?", parent=self):
            return
        profiles.delete_profile(self._workspace(), slug)
        self._selected_slug = ""
        self.refresh_profiles_list()
        self._app.refresh_creator_profiles_ui()
        self._set_feedback(f"Deleted creator profile '{slug}'.", th.TEXT_MUTED)

    def _on_save_profile(self, *, activate: bool) -> None:
        try:
            draft = self._collect_profile_from_form()
            saved = profiles.save_profile(self._workspace(), draft, set_active=activate)
            self._selected_slug = saved["slug"]
            self.refresh_profiles_list(select_slug=saved["slug"])
            self._app.refresh_creator_profiles_ui(apply_slug=saved["slug"] if activate else None)
            if activate:
                self._set_feedback(f"Saved & activated profile '{saved['name']}' (--profile {saved['slug']}) ✓", th.STATUS_SUCCESS_FG)
            else:
                self._set_feedback(f"Saved profile '{saved['name']}' ({saved['slug']}) ✓", th.STATUS_SUCCESS_FG)
        except Exception as exc:
            self._set_feedback(f"Save failed: {exc}", th.STATUS_ERROR_FG)
