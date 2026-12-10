"""Tabbed Multi-Platform Publish Manager GUI (TikTok, YouTube Shorts, Instagram Reels, Clips & Queue).

Uses the shared Obsidian Dark design tokens from `ui_theme.py` and is imported lazily by `gui.py`.
- All `config.json` writes are surgical read-modify-write preserving unrelated sections verbatim.
- YouTube tokens live strictly in `workspace/youtube_auth.json` (0600).
- Instagram & S3/R2 secrets live strictly in `workspace/instagram_auth.json` (0600).
- TikTok tokens & queue continue using the untouched `tiktok.py` / `workspace/tiktok_auth.json` / `tiktok_queue.json`.
"""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import re
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox

import customtkinter as ctk

import clip_finder
import instagram_pub
import publisher
import renderer
import scheduler
import tiktok
import ui_theme as th
import youtube_pub

INTERVAL_PRESETS = [
    "0m (Immediate)",
    "30m",
    "1h",
    "2h",
    "3h",
    "6h",
    "12h",
    "24h",
]


class PublishManagerWindow(ctk.CTkToplevel):
    """4-tab Multi-Platform Publish Manager: TikTok | YouTube Shorts | Instagram Reels | Clips & Queue."""

    def __init__(
        self,
        app,
        config_path: Path,
        main_script: Path,
        *,
        initial_tab: str | None = None,
    ) -> None:
        super().__init__(app, fg_color=th.BG_ROOT)
        self._app = app
        self._config_path = Path(config_path)
        self._main_script = Path(main_script)

        self.title("Auto-Clipper — Publish Manager (TikTok • YouTube Shorts • Instagram Reels)")
        self.geometry("1020x840")
        self.minsize(860, 700)
        self.transient(app)

        cfg = self._load_cfg()
        tcfg = cfg.get("tiktok", {})
        ycfg = youtube_pub.youtube_cfg(cfg)
        icfg = instagram_pub.instagram_cfg(cfg)
        ig_auth = instagram_pub.load_auth(self._workspace()) or {}

        # Tab 1: TikTok vars
        self.tt_client_key_var = tk.StringVar(value=str(tcfg.get("client_key", "")))
        self.tt_client_secret_var = tk.StringVar(value=str(tcfg.get("client_secret", "")))
        self.tt_show_secret_var = tk.BooleanVar(value=False)
        self.tt_redirect_var = tk.StringVar(
            value=str(tcfg.get("redirect_uri", "http://127.0.0.1:8765/callback/"))
        )
        self.tt_post_mode_var = tk.StringVar(value=str(tcfg.get("post_mode", "direct")))
        self.tt_privacy_var = tk.StringVar(value=str(tcfg.get("privacy_level", "PUBLIC_TO_EVERYONE")))
        default_tags = tcfg.get("default_hashtags") or ["fyp", "viral", "foryou", "clips"]
        self.tt_default_tags_var = tk.StringVar(value=", ".join(str(t).lstrip("#") for t in default_tags))
        self.tt_fallback_self_var = tk.BooleanVar(value=bool(tcfg.get("auto_fallback_self_only", True)))
        self.tt_censor_var = tk.BooleanVar(value=bool(tcfg.get("censor_profanity_in_caption", True)))
        self.tt_auto_post_var = tk.BooleanVar(value=bool(tcfg.get("auto_post_after_render", False)))

        # Tab 2: YouTube Shorts vars
        self.yt_client_id_var = tk.StringVar(value=str(ycfg.get("client_id") or ""))
        self.yt_client_secret_var = tk.StringVar(value=str(ycfg.get("client_secret") or ""))
        self.yt_show_secret_var = tk.BooleanVar(value=False)
        self.yt_redirect_var = tk.StringVar(
            value=str(ycfg.get("redirect_uri") or youtube_pub.DEFAULT_REDIRECT_URI)
        )
        self.yt_privacy_var = tk.StringVar(value=str(ycfg.get("privacy_status") or "public"))
        cat_id = str(ycfg.get("category_id") or "24")
        self.yt_category_label_var = tk.StringVar(
            value=th.YOUTUBE_CATEGORY_LABEL_BY_ID.get(cat_id, f"{cat_id} — Custom")
        )
        self.yt_kids_var = tk.BooleanVar(value=bool(ycfg.get("made_for_kids", False)))
        self.yt_shorts_tag_var = tk.BooleanVar(value=bool(ycfg.get("append_shorts_tag", True)))
        self.yt_native_sched_var = tk.BooleanVar(value=bool(ycfg.get("use_native_schedule", True)))
        self.yt_interval_var = tk.StringVar(value=str(int(float(ycfg.get("publish_interval_minutes", 180)))))

        # Tab 3: Instagram Reels vars (secrets live strictly in workspace/instagram_auth.json 0600)
        self.ig_user_id_var = tk.StringVar(value=str(ig_auth.get("ig_user_id") or ""))
        self.ig_token_var = tk.StringVar(value="")
        self.ig_show_token_var = tk.BooleanVar(value=False)
        self.ig_app_id_var = tk.StringVar(value=str(ig_auth.get("app_id") or ""))
        self.ig_app_secret_var = tk.StringVar(value="")
        self.ig_api_ver_var = tk.StringVar(
            value=str(icfg.get("api_version") or instagram_pub.DEFAULT_API_VERSION)
        )
        self.ig_share_feed_var = tk.BooleanVar(value=bool(icfg.get("share_to_feed", True)))
        canon_host = instagram_pub.normalize_hosting_mode(icfg.get("hosting_mode"))
        self.ig_hosting_label_var = tk.StringVar(
            value=th.IG_HOSTING_LABEL_BY_CANON.get(canon_host, th.IG_HOSTING_LABEL_BY_CANON["none"])
        )
        self.ig_s3_endpoint_var = tk.StringVar(value=str(icfg.get("s3_endpoint") or ""))
        self.ig_s3_region_var = tk.StringVar(value=str(icfg.get("s3_region") or "auto"))
        self.ig_s3_bucket_var = tk.StringVar(value=str(icfg.get("s3_bucket") or ""))
        self.ig_public_url_var = tk.StringVar(value=str(icfg.get("public_base_url") or ""))
        self.ig_cleanup_var = tk.BooleanVar(value=bool(icfg.get("cleanup_after_publish", True)))
        self.ig_interval_var = tk.StringVar(value=str(int(float(icfg.get("publish_interval_minutes", 180)))))
        self.ig_s3_key_id_var = tk.StringVar(value="")
        self.ig_s3_secret_var = tk.StringVar(value="")

        # Tab 4: Clips & Queue vars
        self.clip_selector_var = tk.StringVar(value="")
        self.clip_post_title_var = tk.StringVar(value="")
        self.clip_hashtags_var = tk.StringVar(value="")
        self.preview_platform_var = tk.StringVar(value="TikTok")
        self.q_use_tt_var = tk.BooleanVar(value=bool(getattr(app, "plat_tiktok_var", tk.BooleanVar(value=True)).get()))
        self.q_use_yt_var = tk.BooleanVar(value=bool(getattr(app, "plat_youtube_var", tk.BooleanVar(value=False)).get()))
        self.q_use_ig_var = tk.BooleanVar(value=bool(getattr(app, "plat_instagram_var", tk.BooleanVar(value=False)).get()))
        self.q_interval_var = tk.StringVar(
            value=str(getattr(app, "publish_every_var", tk.StringVar(value="3h")).get() or "3h")
        )
        self._clip_items_by_label: dict[str, dict] = {}
        self._loading_clip_editor = False

        self._build_ui()
        if initial_tab in ("TikTok", "YouTube Shorts", "Instagram Reels", "Clips & Queue"):
            self._tabs.set(initial_tab)
        self._sync_ig_hosting_visibility()
        self.refresh_state()

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(80, self._bring_to_front)

    def _bring_to_front(self) -> None:
        if self.winfo_exists():
            self.lift()
            self.focus_force()

    def select_tab(self, tab_name: str) -> None:
        if tab_name in ("TikTok", "YouTube Shorts", "Instagram Reels", "Clips & Queue"):
            self._tabs.set(tab_name)

    def _on_close(self) -> None:
        try:
            self._app.refresh_platform_statuses()
        except Exception:
            pass
        self.destroy()

    def _workspace(self) -> Path:
        return self._app._workspace_dir()

    def _output(self) -> Path:
        return self._app._output_dir()

    def _load_cfg(self) -> dict:
        return self._app._load_config()

    def _set_feedback(self, text: str, color: str = th.TEXT_MUTED) -> None:
        if self.winfo_exists():
            self._feedback_lbl.configure(text=text, text_color=color)

    # ------------------------------------------------------------------ layout shell
    def _build_ui(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        # Header
        hdr = ctk.CTkFrame(
            self, fg_color=th.BG_CARD, corner_radius=th.CARD_RADIUS, border_width=1, border_color=th.BORDER_SUBTLE
        )
        hdr.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 8))
        hdr.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            hdr,
            text="Multi-Platform Publish Manager",
            text_color=th.TEXT_PRIMARY,
            font=ctk.CTkFont(size=16, weight="bold"),
        ).grid(row=0, column=0, sticky="w", padx=14, pady=(10, 2))
        ctk.CTkLabel(
            hdr,
            text=(
                "Configure TikTok, YouTube Shorts, and Instagram Reels, preview platform-formatted captions, "
                "and manage your unified publish queue. Tokens & API keys are stored strictly in workspace/*_auth.json (0600)."
            ),
            text_color=th.TEXT_MUTED,
            wraplength=920,
            justify="left",
            font=ctk.CTkFont(size=11),
        ).grid(row=1, column=0, sticky="w", padx=14, pady=(0, 10))

        # 4 Tabs
        self._tabs = ctk.CTkTabview(
            self,
            fg_color=th.BG_CARD,
            segmented_button_fg_color=th.BG_INPUT,
            segmented_button_selected_color=th.BTN_PRIMARY,
            segmented_button_selected_hover_color=th.BTN_PRIMARY_HOVER,
            segmented_button_unselected_color=th.BTN_SECONDARY,
            segmented_button_unselected_hover_color=th.BTN_SECONDARY_HOVER,
            text_color=th.TEXT_PRIMARY,
            border_width=1,
            border_color=th.BORDER_SUBTLE,
            corner_radius=th.CARD_RADIUS,
        )
        self._tabs.grid(row=1, column=0, sticky="nsew", padx=14, pady=0)

        t_tt = self._tabs.add("TikTok")
        t_yt = self._tabs.add("YouTube Shorts")
        t_ig = self._tabs.add("Instagram Reels")
        t_cq = self._tabs.add("Clips & Queue")

        self._build_tiktok_tab(t_tt)
        self._build_youtube_tab(t_yt)
        self._build_instagram_tab(t_ig)
        self._build_clips_queue_tab(t_cq)

        # Footer
        foot = ctk.CTkFrame(
            self, fg_color=th.BG_CARD, corner_radius=th.CARD_RADIUS, border_width=1, border_color=th.BORDER_SUBTLE
        )
        foot.grid(row=2, column=0, sticky="ew", padx=14, pady=(8, 12))
        foot.grid_columnconfigure(0, weight=1)

        self._feedback_lbl = ctk.CTkLabel(
            foot,
            text="All config.json edits are surgical and preserve unrelated settings.",
            text_color=th.TEXT_MUTED,
            font=ctk.CTkFont(size=11),
        )
        self._feedback_lbl.grid(row=0, column=0, sticky="w", padx=14, pady=10)

        ctk.CTkButton(
            foot,
            text="Close",
            width=88,
            height=32,
            fg_color=th.BTN_SECONDARY,
            hover_color=th.BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=th.BORDER_INPUT,
            command=self._on_close,
        ).grid(row=0, column=1, sticky="e", padx=14, pady=10)

    # ------------------------------------------------------------------ Tab 1: TikTok
    def _build_tiktok_tab(self, parent) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(0, weight=1)
        scroll = ctk.CTkScrollableFrame(parent, fg_color="transparent")
        scroll.grid(row=0, column=0, sticky="nsew", padx=4, pady=4)
        scroll.grid_columnconfigure(0, weight=1)

        # Account status card
        acc_card = ctk.CTkFrame(
            scroll, fg_color=th.BG_CONSOLE, corner_radius=8, border_width=1, border_color=th.BORDER_SUBTLE
        )
        acc_card.grid(row=0, column=0, sticky="ew", padx=4, pady=(4, 8))
        acc_card.grid_columnconfigure(0, weight=1)

        left_acc = ctk.CTkFrame(acc_card, fg_color="transparent")
        left_acc.grid(row=0, column=0, sticky="w", padx=12, pady=10)
        self._tt_badge = ctk.CTkLabel(
            left_acc,
            text="  ●  Not connected  ",
            fg_color=th.STATUS_NEUTRAL_BG,
            text_color=th.STATUS_NEUTRAL_FG,
            corner_radius=12,
            height=26,
            padx=10,
            font=ctk.CTkFont(size=12, weight="bold"),
        )
        self._tt_badge.grid(row=0, column=0, sticky="w")
        self._tt_detail_lbl = ctk.CTkLabel(
            left_acc, text="", text_color=th.TEXT_MUTED, font=ctk.CTkFont(size=11)
        )
        self._tt_detail_lbl.grid(row=1, column=0, sticky="w", pady=(3, 0))

        tt_btns = ctk.CTkFrame(acc_card, fg_color="transparent")
        tt_btns.grid(row=0, column=1, sticky="e", padx=12, pady=10)
        ctk.CTkButton(
            tt_btns,
            text="Connect via Browser (OAuth)",
            width=196,
            height=32,
            fg_color=th.COLOR_TIKTOK,
            hover_color=th.COLOR_TIKTOK_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_tiktok_connect,
        ).grid(row=0, column=0, padx=(0, 8))
        ctk.CTkButton(
            tt_btns,
            text="Disconnect",
            width=96,
            height=32,
            fg_color=th.BTN_SECONDARY,
            hover_color=th.BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=th.BORDER_INPUT,
            command=self._on_tiktok_disconnect,
        ).grid(row=0, column=1)

        # Credentials & Publish Settings
        form = ctk.CTkFrame(
            scroll, fg_color=th.BG_CONSOLE, corner_radius=8, border_width=1, border_color=th.BORDER_SUBTLE
        )
        form.grid(row=1, column=0, sticky="ew", padx=4, pady=(0, 8))
        form.grid_columnconfigure(0, weight=1)
        form.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            form,
            text=(
                "TikTok Content Posting API v2 (scopes: user.info.basic, video.publish, video.upload). "
                "OAuth tokens are saved privately in workspace/tiktok_auth.json (0600)."
            ),
            text_color=th.TEXT_MUTED,
            wraplength=880,
            justify="left",
            font=ctk.CTkFont(size=11),
        ).grid(row=0, column=0, columnspan=2, sticky="w", padx=12, pady=(10, 8))

        self._make_field(form, 1, 0, "TikTok Client Key", self.tt_client_key_var)
        self._tt_secret_entry = self._make_field(
            form, 1, 1, "TikTok Client Secret", self.tt_client_secret_var, show="•"
        )
        ctk.CTkCheckBox(
            form,
            text="Show Client Secret",
            variable=self.tt_show_secret_var,
            command=lambda: self._tt_secret_entry.configure(show="" if self.tt_show_secret_var.get() else "•"),
            checkbox_width=16,
            checkbox_height=16,
            text_color=th.TEXT_MUTED,
            font=ctk.CTkFont(size=11),
        ).grid(row=2, column=1, sticky="w", padx=12, pady=(0, 6))

        self._make_field(form, 3, 0, "OAuth Redirect URI", self.tt_redirect_var, colspan=2)

        # Publish mode & Privacy
        m_cell = ctk.CTkFrame(form, fg_color="transparent")
        m_cell.grid(row=4, column=0, sticky="ew", padx=12, pady=4)
        m_cell.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(m_cell, text="Publish Mode (Direct Post vs. Inbox Draft)", text_color=th.TEXT_MUTED, font=ctk.CTkFont(size=11)).grid(
            row=0, column=0, sticky="w", pady=(0, 3)
        )
        ctk.CTkOptionMenu(
            m_cell,
            variable=self.tt_post_mode_var,
            values=list(tiktok.POST_MODES),
            height=32,
            fg_color=th.BG_INPUT,
            button_color=th.BTN_SECONDARY,
            button_hover_color=th.BTN_SECONDARY_HOVER,
            dropdown_fg_color=th.BG_CARD,
            text_color=th.TEXT_PRIMARY,
        ).grid(row=1, column=0, sticky="ew")

        p_cell = ctk.CTkFrame(form, fg_color="transparent")
        p_cell.grid(row=4, column=1, sticky="ew", padx=12, pady=4)
        p_cell.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(p_cell, text="Default Privacy Level", text_color=th.TEXT_MUTED, font=ctk.CTkFont(size=11)).grid(
            row=0, column=0, sticky="w", pady=(0, 3)
        )
        ctk.CTkOptionMenu(
            p_cell,
            variable=self.tt_privacy_var,
            values=list(tiktok.PRIVACY_LEVELS),
            height=32,
            fg_color=th.BG_INPUT,
            button_color=th.BTN_SECONDARY,
            button_hover_color=th.BTN_SECONDARY_HOVER,
            dropdown_fg_color=th.BG_CARD,
            text_color=th.TEXT_PRIMARY,
        ).grid(row=1, column=0, sticky="ew")

        self._make_field(form, 5, 0, "Default Hashtags (comma separated)", self.tt_default_tags_var, colspan=2)

        opts = ctk.CTkFrame(form, fg_color="transparent")
        opts.grid(row=6, column=0, columnspan=2, sticky="w", padx=12, pady=(6, 6))
        ctk.CTkCheckBox(
            opts,
            text="Auto-post after Render",
            variable=self.tt_auto_post_var,
            checkbox_width=18,
            checkbox_height=18,
            fg_color=th.COLOR_TIKTOK,
            hover_color=th.COLOR_TIKTOK_HOVER,
            border_color=th.BORDER_INPUT,
            text_color=th.TEXT_PRIMARY,
            font=ctk.CTkFont(size=12),
        ).grid(row=0, column=0, sticky="w", padx=(0, 18), pady=3)
        ctk.CTkCheckBox(
            opts,
            text="Auto-fallback to SELF_ONLY (unaudited apps)",
            variable=self.tt_fallback_self_var,
            checkbox_width=18,
            checkbox_height=18,
            fg_color=th.BTN_PRIMARY,
            border_color=th.BORDER_INPUT,
            text_color=th.TEXT_PRIMARY,
            font=ctk.CTkFont(size=12),
        ).grid(row=0, column=1, sticky="w", padx=(0, 18), pady=3)
        ctk.CTkCheckBox(
            opts,
            text="Mask profanity in captions",
            variable=self.tt_censor_var,
            checkbox_width=18,
            checkbox_height=18,
            fg_color=th.BTN_PRIMARY,
            border_color=th.BORDER_INPUT,
            text_color=th.TEXT_PRIMARY,
            font=ctk.CTkFont(size=12),
        ).grid(row=0, column=2, sticky="w", pady=3)

        act = ctk.CTkFrame(form, fg_color="transparent")
        act.grid(row=7, column=0, columnspan=2, sticky="ew", padx=12, pady=(6, 12))
        act.grid_columnconfigure(1, weight=1)
        ctk.CTkButton(
            act,
            text="Save TikTok Settings",
            width=180,
            height=34,
            fg_color=th.BTN_PRIMARY,
            hover_color=th.BTN_PRIMARY_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_save_tiktok,
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkButton(
            act,
            text="Open Classic TikTok Scheduler Window",
            width=244,
            height=32,
            fg_color=th.BTN_SECONDARY,
            hover_color=th.BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=th.BORDER_INPUT,
            font=ctk.CTkFont(size=11),
            command=self._app._open_tiktok_manager,
        ).grid(row=0, column=2, sticky="e")

    # ------------------------------------------------------------------ Tab 2: YouTube Shorts
    def _build_youtube_tab(self, parent) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(0, weight=1)
        scroll = ctk.CTkScrollableFrame(parent, fg_color="transparent")
        scroll.grid(row=0, column=0, sticky="nsew", padx=4, pady=4)
        scroll.grid_columnconfigure(0, weight=1)

        # Account header card
        acc_card = ctk.CTkFrame(
            scroll, fg_color=th.BG_CONSOLE, corner_radius=8, border_width=1, border_color=th.BORDER_SUBTLE
        )
        acc_card.grid(row=0, column=0, sticky="ew", padx=4, pady=(4, 8))
        acc_card.grid_columnconfigure(0, weight=1)

        left_yt = ctk.CTkFrame(acc_card, fg_color="transparent")
        left_yt.grid(row=0, column=0, sticky="w", padx=12, pady=10)
        self._yt_badge = ctk.CTkLabel(
            left_yt,
            text="  ●  Not connected  ",
            fg_color=th.STATUS_NEUTRAL_BG,
            text_color=th.STATUS_NEUTRAL_FG,
            corner_radius=12,
            height=26,
            padx=10,
            font=ctk.CTkFont(size=12, weight="bold"),
        )
        self._yt_badge.grid(row=0, column=0, sticky="w")
        self._yt_detail_lbl = ctk.CTkLabel(
            left_yt, text="", text_color=th.TEXT_MUTED, font=ctk.CTkFont(size=11)
        )
        self._yt_detail_lbl.grid(row=1, column=0, sticky="w", pady=(3, 0))

        yt_btns = ctk.CTkFrame(acc_card, fg_color="transparent")
        yt_btns.grid(row=0, column=1, sticky="e", padx=12, pady=10)
        ctk.CTkButton(
            yt_btns,
            text="Connect via Browser (OAuth 2.0 + PKCE)",
            width=242,
            height=32,
            fg_color=th.COLOR_YOUTUBE,
            hover_color=th.COLOR_YOUTUBE_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_youtube_connect,
        ).grid(row=0, column=0, padx=(0, 6))
        self._yt_check_btn = ctk.CTkButton(
            yt_btns,
            text="Check Status",
            width=102,
            height=32,
            fg_color=th.BTN_TEAL,
            hover_color=th.BTN_TEAL_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_youtube_check_status,
        )
        self._yt_check_btn.grid(row=0, column=1, padx=(0, 6))
        ctk.CTkButton(
            yt_btns,
            text="Disconnect",
            width=88,
            height=32,
            fg_color=th.BTN_SECONDARY,
            hover_color=th.BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=th.BORDER_INPUT,
            command=self._on_youtube_disconnect,
        ).grid(row=0, column=2)

        # Credentials & Upload Settings form
        form = ctk.CTkFrame(
            scroll, fg_color=th.BG_CONSOLE, corner_radius=8, border_width=1, border_color=th.BORDER_SUBTLE
        )
        form.grid(row=1, column=0, sticky="ew", padx=4, pady=(0, 8))
        form.grid_columnconfigure(0, weight=1)
        form.grid_columnconfigure(1, weight=1)

        self._make_field(form, 0, 0, "Google OAuth Client ID", self.yt_client_id_var, placeholder="xxxxx.apps.googleusercontent.com")
        self._yt_secret_entry = self._make_field(
            form, 0, 1, "Google OAuth Client Secret (optional for Desktop PKCE)", self.yt_client_secret_var, show="•"
        )
        ctk.CTkCheckBox(
            form,
            text="Show Client Secret",
            variable=self.yt_show_secret_var,
            command=lambda: self._yt_secret_entry.configure(show="" if self.yt_show_secret_var.get() else "•"),
            checkbox_width=16,
            checkbox_height=16,
            text_color=th.TEXT_MUTED,
            font=ctk.CTkFont(size=11),
        ).grid(row=1, column=1, sticky="w", padx=12, pady=(0, 4))

        # Redirect URI + Copy / Default helpers
        redir_cell = ctk.CTkFrame(form, fg_color="transparent")
        redir_cell.grid(row=2, column=0, columnspan=2, sticky="ew", padx=12, pady=4)
        redir_cell.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            redir_cell, text="OAuth Redirect URI (add this exact URL in Google Cloud Console)", text_color=th.TEXT_MUTED, font=ctk.CTkFont(size=11)
        ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 3))
        ctk.CTkEntry(
            redir_cell,
            textvariable=self.yt_redirect_var,
            height=32,
            fg_color=th.BG_INPUT,
            border_color=th.BORDER_INPUT,
            text_color=th.TEXT_PRIMARY,
        ).grid(row=1, column=0, sticky="ew", padx=(0, 6))
        ctk.CTkButton(
            redir_cell,
            text="Copy URI",
            width=78,
            height=30,
            fg_color=th.BTN_SECONDARY,
            hover_color=th.BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=th.BORDER_INPUT,
            font=ctk.CTkFont(size=11),
            command=self._on_copy_yt_redirect,
        ).grid(row=1, column=1, padx=(0, 6))
        ctk.CTkButton(
            redir_cell,
            text="Default",
            width=70,
            height=30,
            fg_color=th.BTN_SECONDARY,
            hover_color=th.BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=th.BORDER_INPUT,
            font=ctk.CTkFont(size=11),
            command=lambda: self.yt_redirect_var.set(youtube_pub.DEFAULT_REDIRECT_URI),
        ).grid(row=1, column=2)

        # Privacy & Category dropdowns
        pr_cell = ctk.CTkFrame(form, fg_color="transparent")
        pr_cell.grid(row=3, column=0, sticky="ew", padx=12, pady=6)
        pr_cell.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(pr_cell, text="Privacy Status", text_color=th.TEXT_MUTED, font=ctk.CTkFont(size=11)).grid(
            row=0, column=0, sticky="w", pady=(0, 3)
        )
        ctk.CTkOptionMenu(
            pr_cell,
            variable=self.yt_privacy_var,
            values=list(youtube_pub.PRIVACY_STATUSES),
            height=32,
            fg_color=th.BG_INPUT,
            button_color=th.BTN_SECONDARY,
            button_hover_color=th.BTN_SECONDARY_HOVER,
            dropdown_fg_color=th.BG_CARD,
            text_color=th.TEXT_PRIMARY,
        ).grid(row=1, column=0, sticky="ew")

        cat_cell = ctk.CTkFrame(form, fg_color="transparent")
        cat_cell.grid(row=3, column=1, sticky="ew", padx=12, pady=6)
        cat_cell.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(cat_cell, text="YouTube Category", text_color=th.TEXT_MUTED, font=ctk.CTkFont(size=11)).grid(
            row=0, column=0, sticky="w", pady=(0, 3)
        )
        cat_values = [lbl for _, lbl in th.YOUTUBE_CATEGORY_OPTIONS]
        if self.yt_category_label_var.get() not in cat_values:
            cat_values.insert(0, self.yt_category_label_var.get())
        ctk.CTkOptionMenu(
            cat_cell,
            variable=self.yt_category_label_var,
            values=cat_values,
            height=32,
            fg_color=th.BG_INPUT,
            button_color=th.BTN_SECONDARY,
            button_hover_color=th.BTN_SECONDARY_HOVER,
            dropdown_fg_color=th.BG_CARD,
            text_color=th.TEXT_PRIMARY,
        ).grid(row=1, column=0, sticky="ew")

        self._make_field(form, 4, 0, "Default Publish Interval (minutes)", self.yt_interval_var, placeholder="180")

        opts = ctk.CTkFrame(form, fg_color="transparent")
        opts.grid(row=5, column=0, columnspan=2, sticky="w", padx=12, pady=(8, 6))
        ctk.CTkCheckBox(
            opts,
            text="Auto-append #Shorts",
            variable=self.yt_shorts_tag_var,
            checkbox_width=18,
            checkbox_height=18,
            fg_color=th.COLOR_YOUTUBE,
            hover_color=th.COLOR_YOUTUBE_HOVER,
            border_color=th.BORDER_INPUT,
            text_color=th.TEXT_PRIMARY,
            font=ctk.CTkFont(size=12),
        ).grid(row=0, column=0, padx=(0, 18))
        cb_native = ctk.CTkCheckBox(
            opts,
            text="Use Native YouTube Scheduled Publish (publishAt)",
            variable=self.yt_native_sched_var,
            checkbox_width=18,
            checkbox_height=18,
            fg_color=th.BTN_PRIMARY,
            border_color=th.BORDER_INPUT,
            text_color=th.TEXT_PRIMARY,
            font=ctk.CTkFont(size=12),
        )
        cb_native.grid(row=0, column=1, padx=(0, 18))
        th.attach_tooltip(
            cb_native,
            "Uploads future clips immediately as private with YouTube's native publishAt timestamp so YouTube publishes them automatically even when your PC is off.",
        )
        ctk.CTkCheckBox(
            opts,
            text="Made for Kids",
            variable=self.yt_kids_var,
            checkbox_width=18,
            checkbox_height=18,
            fg_color=th.BTN_PRIMARY,
            border_color=th.BORDER_INPUT,
            text_color=th.TEXT_PRIMARY,
            font=ctk.CTkFont(size=12),
        ).grid(row=0, column=2)

        ctk.CTkButton(
            form,
            text="Save YouTube Settings",
            width=186,
            height=34,
            fg_color=th.BTN_PRIMARY,
            hover_color=th.BTN_PRIMARY_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_save_youtube,
        ).grid(row=6, column=1, sticky="e", padx=12, pady=(6, 12))

        ctk.CTkLabel(
            scroll,
            text=(
                "Setup: Enable 'YouTube Data API v3' in Google Cloud Console, create an OAuth 2.0 Client ID with "
                f"redirect URI {youtube_pub.DEFAULT_REDIRECT_URI}, paste credentials above, save, and click Connect. "
                "OAuth tokens are stored strictly in workspace/youtube_auth.json (0600)."
            ),
            text_color=th.TEXT_DIM,
            wraplength=920,
            justify="left",
            font=ctk.CTkFont(size=11),
        ).grid(row=2, column=0, sticky="w", padx=8, pady=(0, 6))

    # ------------------------------------------------------------------ Tab 3: Instagram Reels
    def _build_instagram_tab(self, parent) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(0, weight=1)
        scroll = ctk.CTkScrollableFrame(parent, fg_color="transparent")
        scroll.grid(row=0, column=0, sticky="nsew", padx=4, pady=4)
        scroll.grid_columnconfigure(0, weight=1)

        # Account header card
        acc_card = ctk.CTkFrame(
            scroll, fg_color=th.BG_CONSOLE, corner_radius=8, border_width=1, border_color=th.BORDER_SUBTLE
        )
        acc_card.grid(row=0, column=0, sticky="ew", padx=4, pady=(4, 8))
        acc_card.grid_columnconfigure(0, weight=1)

        left_ig = ctk.CTkFrame(acc_card, fg_color="transparent")
        left_ig.grid(row=0, column=0, sticky="w", padx=12, pady=10)
        self._ig_badge = ctk.CTkLabel(
            left_ig,
            text="  ●  Not configured  ",
            fg_color=th.STATUS_NEUTRAL_BG,
            text_color=th.STATUS_NEUTRAL_FG,
            corner_radius=12,
            height=26,
            padx=10,
            font=ctk.CTkFont(size=12, weight="bold"),
        )
        self._ig_badge.grid(row=0, column=0, sticky="w")
        self._ig_expiry_lbl = ctk.CTkLabel(
            left_ig, text="", text_color=th.TEXT_MUTED, font=ctk.CTkFont(size=11)
        )
        self._ig_expiry_lbl.grid(row=1, column=0, sticky="w", pady=(3, 0))

        ig_btns = ctk.CTkFrame(acc_card, fg_color="transparent")
        ig_btns.grid(row=0, column=1, sticky="e", padx=12, pady=10)
        self._ig_test_btn = ctk.CTkButton(
            ig_btns,
            text="Test Connection",
            width=128,
            height=30,
            fg_color=th.BTN_TEAL,
            hover_color=th.BTN_TEAL_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_instagram_test,
        )
        self._ig_test_btn.grid(row=0, column=0, padx=(0, 6))
        self._ig_exchange_btn = ctk.CTkButton(
            ig_btns,
            text="Exchange 60d Token",
            width=142,
            height=30,
            fg_color=th.BTN_SECONDARY,
            hover_color=th.BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=th.BORDER_INPUT,
            font=ctk.CTkFont(size=11),
            command=self._on_instagram_exchange_token,
        )
        self._ig_exchange_btn.grid(row=0, column=1, padx=(0, 6))
        ctk.CTkButton(
            ig_btns,
            text="Disconnect",
            width=88,
            height=30,
            fg_color="#3b1820",
            hover_color=th.BTN_DANGER_HOVER,
            border_width=1,
            border_color="#7f1d1d",
            text_color="#fca5a5",
            command=self._on_instagram_disconnect,
        ).grid(row=0, column=2)

        # Credentials card (0600)
        cred_card = ctk.CTkFrame(
            scroll, fg_color=th.BG_CONSOLE, corner_radius=8, border_width=1, border_color=th.BORDER_SUBTLE
        )
        cred_card.grid(row=1, column=0, sticky="ew", padx=4, pady=(0, 8))
        cred_card.grid_columnconfigure(0, weight=1)
        cred_card.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            cred_card,
            text="ACCOUNT CREDENTIALS (stored strictly in workspace/instagram_auth.json with 0600 permissions)",
            text_color=th.TEXT_MUTED,
            font=ctk.CTkFont(size=11, weight="bold"),
        ).grid(row=0, column=0, columnspan=2, sticky="w", padx=12, pady=(8, 4))

        self._make_field(cred_card, 1, 0, "Instagram User ID (ig_user_id)", self.ig_user_id_var, placeholder="e.g. 17841400000000000")
        self._ig_token_entry = self._make_field(
            cred_card, 1, 1, "Access Token (leave blank to keep saved)", self.ig_token_var, show="•", placeholder="EAAG..."
        )
        ctk.CTkCheckBox(
            cred_card,
            text="Show Access Token",
            variable=self.ig_show_token_var,
            command=lambda: self._ig_token_entry.configure(show="" if self.ig_show_token_var.get() else "•"),
            checkbox_width=16,
            checkbox_height=16,
            text_color=th.TEXT_MUTED,
            font=ctk.CTkFont(size=11),
        ).grid(row=2, column=1, sticky="w", padx=12, pady=(0, 4))

        self._make_field(cred_card, 3, 0, "Meta App ID (optional, for 60d exchange)", self.ig_app_id_var, placeholder="Optional")
        self._make_field(
            cred_card, 3, 1, "Meta App Secret (optional, leave blank to keep)", self.ig_app_secret_var, show="•", placeholder="Optional"
        )

        # Reels Options & Dynamic Public HTTPS Hosting Bridge
        host_card = ctk.CTkFrame(
            scroll, fg_color=th.BG_CONSOLE, corner_radius=8, border_width=1, border_color=th.BORDER_SUBTLE
        )
        host_card.grid(row=2, column=0, sticky="ew", padx=4, pady=(0, 8))
        host_card.grid_columnconfigure(0, weight=1)
        host_card.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            host_card,
            text="REELS SETTINGS & TEMPORARY PUBLIC HTTPS HOSTING BRIDGE",
            text_color=th.TEXT_MUTED,
            font=ctk.CTkFont(size=11, weight="bold"),
        ).grid(row=0, column=0, columnspan=2, sticky="w", padx=12, pady=(8, 4))

        hm_cell = ctk.CTkFrame(host_card, fg_color="transparent")
        hm_cell.grid(row=1, column=0, sticky="ew", padx=12, pady=4)
        hm_cell.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(hm_cell, text="Hosting Mode", text_color=th.TEXT_MUTED, font=ctk.CTkFont(size=11)).grid(
            row=0, column=0, sticky="w", pady=(0, 3)
        )
        hm_menu = ctk.CTkOptionMenu(
            hm_cell,
            variable=self.ig_hosting_label_var,
            values=[lbl for _, lbl in th.IG_HOSTING_OPTIONS],
            height=32,
            fg_color=th.BG_INPUT,
            button_color=th.BTN_SECONDARY,
            button_hover_color=th.BTN_SECONDARY_HOVER,
            dropdown_fg_color=th.BG_CARD,
            text_color=th.TEXT_PRIMARY,
            command=lambda _v: self._sync_ig_hosting_visibility(),
        )
        hm_menu.grid(row=1, column=0, sticky="ew")
        th.attach_tooltip(
            hm_menu,
            "Meta's Instagram Graph API fetches Reels from a public HTTPS URL. Choose S3 / Cloudflare R2 for automatic temporary staging & cleanup.",
        )

        misc_cell = ctk.CTkFrame(host_card, fg_color="transparent")
        misc_cell.grid(row=1, column=1, sticky="ew", padx=12, pady=4)
        misc_cell.grid_columnconfigure(0, weight=1)
        misc_cell.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(misc_cell, text="Graph API Version", text_color=th.TEXT_MUTED, font=ctk.CTkFont(size=11)).grid(
            row=0, column=0, sticky="w", pady=(0, 3)
        )
        ctk.CTkEntry(
            misc_cell, textvariable=self.ig_api_ver_var, height=32, fg_color=th.BG_INPUT, border_color=th.BORDER_INPUT
        ).grid(row=1, column=0, sticky="ew", padx=(0, 8))
        ctk.CTkLabel(misc_cell, text="Interval (min)", text_color=th.TEXT_MUTED, font=ctk.CTkFont(size=11)).grid(
            row=0, column=1, sticky="w", pady=(0, 3)
        )
        ctk.CTkEntry(
            misc_cell, textvariable=self.ig_interval_var, height=32, fg_color=th.BG_INPUT, border_color=th.BORDER_INPUT
        ).grid(row=1, column=1, sticky="ew")

        ctk.CTkCheckBox(
            host_card,
            text="Share Reel to Main Instagram Feed",
            variable=self.ig_share_feed_var,
            checkbox_width=18,
            checkbox_height=18,
            fg_color=th.COLOR_INSTAGRAM,
            hover_color=th.COLOR_INSTAGRAM_HOVER,
            border_color=th.BORDER_INPUT,
            text_color=th.TEXT_PRIMARY,
            font=ctk.CTkFont(size=12),
        ).grid(row=2, column=0, columnspan=2, sticky="w", padx=12, pady=(6, 4))

        # Dynamic sub-container A: S3 / Cloudflare R2 fields
        self._ig_s3_frame = ctk.CTkFrame(
            host_card, fg_color=th.BG_CARD, corner_radius=8, border_width=1, border_color=th.BORDER_SUBTLE
        )
        self._ig_s3_frame.grid_columnconfigure(0, weight=1)
        self._ig_s3_frame.grid_columnconfigure(1, weight=1)
        self._make_field(
            self._ig_s3_frame, 0, 0, "S3 / R2 Endpoint URL", self.ig_s3_endpoint_var,
            placeholder="https://<account_id>.r2.cloudflarestorage.com",
        )
        self._make_field(
            self._ig_s3_frame, 0, 1, "Region ('auto' for Cloudflare R2)", self.ig_s3_region_var, placeholder="auto"
        )
        self._make_field(self._ig_s3_frame, 1, 0, "Bucket Name", self.ig_s3_bucket_var, placeholder="my-reels-staging")
        self._make_field(
            self._ig_s3_frame, 1, 1, "Public HTTPS Base URL", self.ig_public_url_var, placeholder="https://pub-xxxx.r2.dev"
        )
        self._make_field(
            self._ig_s3_frame, 2, 0, "S3/R2 Access Key ID (0600, blank=keep)", self.ig_s3_key_id_var, show="•"
        )
        self._make_field(
            self._ig_s3_frame, 2, 1, "S3/R2 Secret Access Key (0600, blank=keep)", self.ig_s3_secret_var, show="•"
        )
        ctk.CTkCheckBox(
            self._ig_s3_frame,
            text="Auto-delete temporary MP4 from S3/R2 after Instagram publishes",
            variable=self.ig_cleanup_var,
            checkbox_width=18,
            checkbox_height=18,
            fg_color=th.BTN_TEAL,
            hover_color=th.BTN_TEAL_HOVER,
            border_color=th.BORDER_INPUT,
            text_color=th.TEXT_PRIMARY,
            font=ctk.CTkFont(size=12),
        ).grid(row=3, column=0, columnspan=2, sticky="w", padx=12, pady=(4, 10))

        # Dynamic sub-container B: custom_url / public_url field only
        self._ig_custom_frame = ctk.CTkFrame(
            host_card, fg_color=th.BG_CARD, corner_radius=8, border_width=1, border_color=th.BORDER_SUBTLE
        )
        self._ig_custom_frame.grid_columnconfigure(0, weight=1)
        self._make_field(
            self._ig_custom_frame, 0, 0, "Public HTTPS Base URL serving output/", self.ig_public_url_var,
            placeholder="https://clips.example.com/output",
        )
        ctk.CTkLabel(
            self._ig_custom_frame,
            text="Each clip is passed to Meta as <Public Base URL>/<clip_filename>.mp4 over HTTPS.",
            text_color=th.TEXT_DIM,
            font=ctk.CTkFont(size=11),
        ).grid(row=1, column=0, sticky="w", padx=12, pady=(0, 8))

        # Dynamic sub-container C: concise 2-line setup hint when 'none'
        self._ig_none_frame = ctk.CTkFrame(
            host_card, fg_color=th.BG_CARD, corner_radius=8, border_width=1, border_color=th.BORDER_SUBTLE
        )
        ctk.CTkLabel(
            self._ig_none_frame,
            text=(
                "Meta's Instagram Graph API cannot upload local MP4 bytes directly — it requires a public HTTPS video_url.\n"
                "Select 's3 — S3 / Cloudflare R2' (free tier supported, zero extra dependencies) or 'custom_url' to enable live Reels publishing."
            ),
            text_color=th.STATUS_WARNING_FG,
            wraplength=880,
            justify="left",
            font=ctk.CTkFont(size=11),
        ).grid(row=0, column=0, sticky="w", padx=12, pady=10)

        ctk.CTkButton(
            host_card,
            text="Save Credentials & Config",
            width=204,
            height=34,
            fg_color=th.BTN_PRIMARY,
            hover_color=th.BTN_PRIMARY_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_save_instagram,
        ).grid(row=4, column=1, sticky="e", padx=12, pady=(8, 12))

    def _sync_ig_hosting_visibility(self) -> None:
        canon = th.IG_HOSTING_CANON_BY_LABEL.get(self.ig_hosting_label_var.get(), "none")
        for f in (self._ig_s3_frame, self._ig_custom_frame, self._ig_none_frame):
            f.grid_forget()
        if canon == "s3_r2":
            self._ig_s3_frame.grid(row=3, column=0, columnspan=2, sticky="ew", padx=12, pady=6)
        elif canon == "public_url":
            self._ig_custom_frame.grid(row=3, column=0, columnspan=2, sticky="ew", padx=12, pady=6)
        else:
            self._ig_none_frame.grid(row=3, column=0, columnspan=2, sticky="ew", padx=12, pady=6)

    # ------------------------------------------------------------------ Tab 4: Clips & Queue
    def _build_clips_queue_tab(self, parent) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(1, weight=1)

        # Top Split: Shared Clip Metadata Editor (left) + Per-Platform Live Preview (right)
        top = ctk.CTkFrame(
            parent, fg_color=th.BG_CONSOLE, corner_radius=8, border_width=1, border_color=th.BORDER_SUBTLE
        )
        top.grid(row=0, column=0, sticky="ew", padx=6, pady=(6, 6))
        top.grid_columnconfigure(0, weight=1, uniform="cq")
        top.grid_columnconfigure(1, weight=1, uniform="cq")

        # Left column: Clip selector + shared fields
        left = ctk.CTkFrame(top, fg_color="transparent")
        left.grid(row=0, column=0, sticky="nsew", padx=(10, 6), pady=8)
        left.grid_columnconfigure(0, weight=1)

        sel_row = ctk.CTkFrame(left, fg_color="transparent")
        sel_row.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        sel_row.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            sel_row, text="RENDERED CLIP METADATA (output/)", text_color=th.TEXT_MUTED, font=ctk.CTkFont(size=11, weight="bold")
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkButton(
            sel_row,
            text="↻ Reload",
            width=72,
            height=24,
            fg_color=th.BTN_SECONDARY,
            hover_color=th.BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=th.BORDER_INPUT,
            font=ctk.CTkFont(size=11),
            command=self._reload_output_clips,
        ).grid(row=0, column=1, sticky="e")

        self._clip_menu = ctk.CTkOptionMenu(
            left,
            variable=self.clip_selector_var,
            values=["No rendered clips in output/"],
            height=30,
            fg_color=th.BG_INPUT,
            button_color=th.BTN_SECONDARY,
            button_hover_color=th.BTN_SECONDARY_HOVER,
            dropdown_fg_color=th.BG_CARD,
            text_color=th.TEXT_PRIMARY,
            command=self._on_select_output_clip,
        )
        self._clip_menu.grid(row=1, column=0, sticky="ew", pady=(0, 6))

        ctk.CTkLabel(left, text="Post Title", text_color=th.TEXT_MUTED, font=ctk.CTkFont(size=11)).grid(
            row=2, column=0, sticky="w"
        )
        pt_entry = ctk.CTkEntry(
            left, textvariable=self.clip_post_title_var, height=28, fg_color=th.BG_INPUT, border_color=th.BORDER_INPUT
        )
        pt_entry.grid(row=3, column=0, sticky="ew", pady=(1, 5))
        pt_entry.bind("<KeyRelease>", lambda _e: self._refresh_platform_preview())

        ctk.CTkLabel(left, text="Description", text_color=th.TEXT_MUTED, font=ctk.CTkFont(size=11)).grid(
            row=4, column=0, sticky="w"
        )
        self._clip_desc_box = ctk.CTkTextbox(
            left,
            height=58,
            fg_color=th.BG_INPUT,
            border_width=1,
            border_color=th.BORDER_INPUT,
            text_color=th.TEXT_PRIMARY,
            wrap="word",
            font=ctk.CTkFont(size=12),
        )
        self._clip_desc_box.grid(row=5, column=0, sticky="ew", pady=(1, 5))
        self._clip_desc_box.bind("<KeyRelease>", lambda _e: self._refresh_platform_preview())

        ctk.CTkLabel(left, text="Hashtags", text_color=th.TEXT_MUTED, font=ctk.CTkFont(size=11)).grid(
            row=6, column=0, sticky="w"
        )
        ht_entry = ctk.CTkEntry(
            left, textvariable=self.clip_hashtags_var, height=28, fg_color=th.BG_INPUT, border_color=th.BORDER_INPUT
        )
        ht_entry.grid(row=7, column=0, sticky="ew", pady=(1, 6))
        ht_entry.bind("<KeyRelease>", lambda _e: self._refresh_platform_preview())

        ctk.CTkButton(
            left,
            text="Save Clip Metadata (.post.json + .txt)",
            height=30,
            fg_color=th.BTN_TEAL,
            hover_color=th.BTN_TEAL_HOVER,
            font=ctk.CTkFont(size=11, weight="bold"),
            command=self._on_save_clip_metadata,
        ).grid(row=8, column=0, sticky="w")

        # Right column: Per-Platform Live Preview Switcher
        right = ctk.CTkFrame(top, fg_color=th.BG_CARD, corner_radius=8, border_width=1, border_color=th.BORDER_SUBTLE)
        right.grid(row=0, column=1, sticky="nsew", padx=(6, 10), pady=8)
        right.grid_columnconfigure(0, weight=1)
        right.grid_rowconfigure(2, weight=1)

        p_hdr = ctk.CTkFrame(right, fg_color="transparent")
        p_hdr.grid(row=0, column=0, sticky="ew", padx=10, pady=(8, 4))
        p_hdr.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            p_hdr, text="PER-PLATFORM LIVE PREVIEW", text_color=th.TEXT_MUTED, font=ctk.CTkFont(size=11, weight="bold")
        ).grid(row=0, column=0, sticky="w")
        self._preview_limits_lbl = ctk.CTkLabel(
            p_hdr, text="0 chars", text_color=th.STATUS_INFO_FG, font=ctk.CTkFont(family="DejaVu Sans Mono", size=11)
        )
        self._preview_limits_lbl.grid(row=0, column=1, sticky="e")

        self._preview_seg = ctk.CTkSegmentedButton(
            right,
            values=["TikTok", "YouTube Shorts", "Instagram Reels"],
            variable=self.preview_platform_var,
            selected_color=th.BTN_PRIMARY,
            selected_hover_color=th.BTN_PRIMARY_HOVER,
            unselected_color=th.BTN_SECONDARY,
            unselected_hover_color=th.BTN_SECONDARY_HOVER,
            command=lambda _v: self._refresh_platform_preview(),
        )
        self._preview_seg.grid(row=1, column=0, sticky="ew", padx=10, pady=(0, 6))

        self._preview_box = ctk.CTkTextbox(
            right,
            height=168,
            fg_color=th.BG_INPUT,
            border_width=1,
            border_color=th.BORDER_SUBTLE,
            text_color=th.TEXT_PRIMARY,
            wrap="word",
            font=ctk.CTkFont(family="DejaVu Sans Mono", size=11),
            state="disabled",
        )
        self._preview_box.grid(row=2, column=0, sticky="nsew", padx=10, pady=(0, 10))

        # Bottom: Unified Multi-Platform Queue + Actions
        q_card = ctk.CTkFrame(
            parent, fg_color=th.BG_CONSOLE, corner_radius=8, border_width=1, border_color=th.BORDER_SUBTLE
        )
        q_card.grid(row=1, column=0, sticky="nsew", padx=6, pady=(0, 6))
        q_card.grid_columnconfigure(0, weight=1)
        q_card.grid_rowconfigure(2, weight=1)

        # Publish bar inside Queue tab
        pub_bar = ctk.CTkFrame(q_card, fg_color="transparent")
        pub_bar.grid(row=0, column=0, sticky="ew", padx=10, pady=(8, 4))
        pub_bar.grid_columnconfigure(4, weight=1)

        ctk.CTkCheckBox(
            pub_bar, text="TikTok", variable=self.q_use_tt_var, checkbox_width=16, checkbox_height=16,
            fg_color=th.COLOR_TIKTOK, hover_color=th.COLOR_TIKTOK_HOVER, border_color=th.BORDER_INPUT,
            text_color=th.TEXT_PRIMARY, font=ctk.CTkFont(size=12, weight="bold"),
        ).grid(row=0, column=0, padx=(0, 10))
        ctk.CTkCheckBox(
            pub_bar, text="YouTube", variable=self.q_use_yt_var, checkbox_width=16, checkbox_height=16,
            fg_color=th.COLOR_YOUTUBE, hover_color=th.COLOR_YOUTUBE_HOVER, border_color=th.BORDER_INPUT,
            text_color=th.TEXT_PRIMARY, font=ctk.CTkFont(size=12, weight="bold"),
        ).grid(row=0, column=1, padx=(0, 10))
        ctk.CTkCheckBox(
            pub_bar, text="Instagram", variable=self.q_use_ig_var, checkbox_width=16, checkbox_height=16,
            fg_color=th.COLOR_INSTAGRAM, hover_color=th.COLOR_INSTAGRAM_HOVER, border_color=th.BORDER_INPUT,
            text_color=th.TEXT_PRIMARY, font=ctk.CTkFont(size=12, weight="bold"),
        ).grid(row=0, column=2, padx=(0, 12))

        ctk.CTkComboBox(
            pub_bar,
            variable=self.q_interval_var,
            values=INTERVAL_PRESETS,
            width=128,
            height=28,
            fg_color=th.BG_INPUT,
            border_color=th.BORDER_INPUT,
            button_color=th.BTN_SECONDARY,
            dropdown_fg_color=th.BG_CARD,
            text_color=th.TEXT_PRIMARY,
            font=ctk.CTkFont(size=11),
        ).grid(row=0, column=3, padx=(0, 10))

        ctk.CTkButton(
            pub_bar,
            text="Dry-Run Preview",
            width=126,
            height=28,
            fg_color=th.BTN_SECONDARY,
            hover_color=th.BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=th.BORDER_INPUT,
            font=ctk.CTkFont(size=11, weight="bold"),
            command=lambda: self._run_multi_publish(dry_run=True),
        ).grid(row=0, column=5, padx=(0, 6))
        ctk.CTkButton(
            pub_bar,
            text="▲  Publish / Enqueue Selected",
            width=196,
            height=28,
            fg_color=th.BTN_PRIMARY,
            hover_color=th.BTN_PRIMARY_HOVER,
            font=ctk.CTkFont(size=11, weight="bold"),
            command=lambda: self._run_multi_publish(dry_run=False),
        ).grid(row=0, column=6)

        # Queue status + timer row
        q_hdr = ctk.CTkFrame(q_card, fg_color="transparent")
        q_hdr.grid(row=1, column=0, sticky="ew", padx=10, pady=(2, 4))
        q_hdr.grid_columnconfigure(0, weight=1)
        self._queue_hdr_lbl = ctk.CTkLabel(
            q_hdr,
            text="UNIFIED QUEUE & HISTORY (TikTok + YouTube + Instagram)",
            text_color=th.TEXT_MUTED,
            font=ctk.CTkFont(size=11, weight="bold"),
        )
        self._queue_hdr_lbl.grid(row=0, column=0, sticky="w")
        self._timer_pill = ctk.CTkLabel(
            q_hdr,
            text="Timer: checking...",
            fg_color=th.STATUS_NEUTRAL_BG,
            text_color=th.STATUS_NEUTRAL_FG,
            corner_radius=8,
            padx=8,
            pady=2,
            font=ctk.CTkFont(size=10, weight="bold"),
        )
        self._timer_pill.grid(row=0, column=1, padx=(0, 6))
        self._timer_toggle_btn = ctk.CTkButton(
            q_hdr,
            text="Toggle Timer",
            width=96,
            height=24,
            fg_color=th.BTN_SECONDARY,
            hover_color=th.BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=th.BORDER_INPUT,
            font=ctk.CTkFont(size=10),
            command=self._on_toggle_systemd_timer,
        )
        self._timer_toggle_btn.grid(row=0, column=2, padx=(0, 6))
        ctk.CTkButton(
            q_hdr,
            text="↻ Refresh Queue",
            width=102,
            height=24,
            fg_color=th.BTN_SECONDARY,
            hover_color=th.BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=th.BORDER_INPUT,
            font=ctk.CTkFont(size=10),
            command=self.refresh_state,
        ).grid(row=0, column=3, padx=(0, 6))
        ctk.CTkButton(
            q_hdr,
            text="Clear Failed",
            width=82,
            height=24,
            fg_color="#3b1820",
            hover_color=th.BTN_DANGER_HOVER,
            border_width=1,
            border_color="#7f1d1d",
            text_color="#fca5a5",
            font=ctk.CTkFont(size=10),
            command=self._on_clear_failed,
        ).grid(row=0, column=4)

        self._queue_scroll = ctk.CTkScrollableFrame(q_card, fg_color="transparent")
        self._queue_scroll.grid(row=2, column=0, sticky="nsew", padx=8, pady=(0, 8))
        self._queue_scroll.grid_columnconfigure(0, weight=1)

    # ------------------------------------------------------------------ helper field factory
    def _make_field(
        self,
        parent: ctk.CTkFrame,
        row: int,
        col: int,
        label: str,
        var: tk.StringVar,
        *,
        colspan: int = 1,
        show: str = "",
        placeholder: str = "",
    ) -> ctk.CTkEntry:
        cell = ctk.CTkFrame(parent, fg_color="transparent")
        cell.grid(row=row, column=col, columnspan=colspan, sticky="ew", padx=12, pady=4)
        cell.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(cell, text=label, text_color=th.TEXT_MUTED, font=ctk.CTkFont(size=11)).grid(
            row=0, column=0, sticky="w", pady=(0, 2)
        )
        entry = ctk.CTkEntry(
            cell,
            textvariable=var,
            show=show,
            placeholder_text=placeholder,
            height=30,
            fg_color=th.BG_INPUT,
            border_color=th.BORDER_INPUT,
            text_color=th.TEXT_PRIMARY,
        )
        entry.grid(row=1, column=0, sticky="ew")
        return entry

    # ------------------------------------------------------------------ state refresh
    def refresh_state(self) -> None:
        cfg = self._load_cfg()
        ws = self._workspace()

        # TikTok badge
        tt_acc = tiktok.get_account_status(ws, cfg, verify_remote=False)
        if tt_acc is None:
            self._tt_badge.configure(
                text="  ●  Not connected  ", fg_color=th.STATUS_NEUTRAL_BG, text_color=th.STATUS_NEUTRAL_FG
            )
            self._tt_detail_lbl.configure(text="Link your TikTok account via OAuth 2.0 to enable posting.")
        elif tt_acc.refresh_expires_at > 0 and tt_acc.refresh_expires_at <= time.time():
            self._tt_badge.configure(
                text=f"  ●  Expired: {tt_acc.label}  ", fg_color=th.STATUS_WARNING_BG, text_color=th.STATUS_WARNING_FG
            )
            self._tt_detail_lbl.configure(text="Refresh token expired — click Connect via Browser to renew.")
        else:
            self._tt_badge.configure(
                text=f"  ●  Connected: {tt_acc.label}  ", fg_color=th.STATUS_SUCCESS_BG, text_color=th.STATUS_SUCCESS_FG
            )
            priv = ", ".join(tt_acc.privacy_options) if tt_acc.privacy_options else str(cfg.get("tiktok", {}).get("privacy_level", "default"))
            self._tt_detail_lbl.configure(text=f"Mode: {cfg.get('tiktok', {}).get('post_mode', 'direct')}  |  Privacy: {priv}")

        # YouTube badge
        yt_acc = youtube_pub.get_account_status(ws, cfg, verify_remote=False)
        ycfg = youtube_pub.youtube_cfg(cfg)
        if yt_acc is None:
            self._yt_badge.configure(
                text="  ●  Not connected  ", fg_color=th.STATUS_NEUTRAL_BG, text_color=th.STATUS_NEUTRAL_FG
            )
            self._yt_detail_lbl.configure(text="Save Google OAuth Client ID and click Connect via Browser.")
        else:
            self._yt_badge.configure(
                text=f"  ●  Connected: {yt_acc.label}  ", fg_color=th.STATUS_SUCCESS_BG, text_color=th.STATUS_SUCCESS_FG
            )
            sched_str = "native publishAt" if ycfg.get("use_native_schedule", True) else "background queue"
            self._yt_detail_lbl.configure(
                text=f"Privacy: {ycfg.get('privacy_status', 'public')}  |  Scheduling: {sched_str}"
            )

        # Instagram badge + token expiry
        ig_acc = instagram_pub.get_account_status(ws, cfg, verify_remote=False)
        if ig_acc is None:
            self._ig_badge.configure(
                text="  ●  Not configured  ", fg_color=th.STATUS_NEUTRAL_BG, text_color=th.STATUS_NEUTRAL_FG
            )
            self._ig_expiry_lbl.configure(text="Enter IG Business/Creator User ID and Access Token below.")
        else:
            if ig_acc.hosting_mode == "none":
                self._ig_badge.configure(
                    text=f"  ●  {ig_acc.label} (needs hosting)  ",
                    fg_color=th.STATUS_WARNING_BG,
                    text_color=th.STATUS_WARNING_FG,
                )
            else:
                self._ig_badge.configure(
                    text=f"  ●  Connected: {ig_acc.label}  ",
                    fg_color=th.STATUS_SUCCESS_BG,
                    text_color=th.STATUS_SUCCESS_FG,
                )
            exp_note = ""
            if ig_acc.token_expires_at > 0:
                days_left = (ig_acc.token_expires_at - time.time()) / 86400.0
                if days_left <= 0:
                    exp_note = "  |  Token expired!"
                else:
                    exp_note = f"  |  Token expires in ~{days_left:.0f}d"
            self._ig_expiry_lbl.configure(text=f"Hosting: {ig_acc.hosting_mode}{exp_note}")

        # Background timer pill (off-thread so systemctl never blocks the UI)
        def _refresh_timer_bg() -> None:
            active: bool | None = None
            try:
                sys_st = scheduler.get_systemd_scheduler_status()
                active = bool(sys_st.get("active", False))
            except Exception:
                active = None

            def _apply() -> None:
                if not self.winfo_exists():
                    return
                if active is True:
                    self._timer_pill.configure(
                        text="⏱ Timer: Active", fg_color=th.STATUS_SUCCESS_BG, text_color=th.STATUS_SUCCESS_FG
                    )
                    self._timer_toggle_btn.configure(text="Disable Timer")
                elif active is False:
                    self._timer_pill.configure(
                        text="⏱ Timer: Inactive", fg_color=th.STATUS_NEUTRAL_BG, text_color=th.STATUS_NEUTRAL_FG
                    )
                    self._timer_toggle_btn.configure(text="Enable Timer")
                else:
                    self._timer_pill.configure(text="⏱ Timer: N/A")

            try:
                self.after(0, _apply)
            except Exception:
                pass

        threading.Thread(target=_refresh_timer_bg, daemon=True).start()

        self._reload_output_clips()
        self._rebuild_unified_queue()

    # ------------------------------------------------------------------ Tab 4: Clips & Live Preview
    def _reload_output_clips(self) -> None:
        out_dir = self._output()
        self._clip_items_by_label.clear()
        mp4s = sorted(out_dir.glob("*.mp4")) if out_dir.is_dir() else []
        labels: list[str] = []
        for mp4 in mp4s:
            stem = mp4.stem
            post_json = out_dir / f"{stem}.post.json"
            rec = {
                "stem": stem,
                "mp4_path": mp4,
                "title": stem,
                "hook": "",
                "post_title": stem.replace("_", " "),
                "description": "",
                "hashtags": [],
            }
            if post_json.is_file():
                try:
                    data = json.loads(post_json.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        rec.update(data)
                except (OSError, ValueError):
                    pass
            lbl = mp4.name
            self._clip_items_by_label[lbl] = rec
            labels.append(lbl)

        if not labels:
            self._clip_menu.configure(values=["No rendered clips in output/"])
            self.clip_selector_var.set("No rendered clips in output/")
            self._loading_clip_editor = True
            self.clip_post_title_var.set("")
            self.clip_hashtags_var.set("")
            self._clip_desc_box.delete("1.0", "end")
            self._loading_clip_editor = False
            self._refresh_platform_preview()
            return

        self._clip_menu.configure(values=labels)
        cur = self.clip_selector_var.get()
        chosen = cur if cur in self._clip_items_by_label else labels[0]
        self.clip_selector_var.set(chosen)
        self._on_select_output_clip(chosen)

    def _on_select_output_clip(self, label: str) -> None:
        rec = self._clip_items_by_label.get(label)
        if rec is None:
            return
        self._loading_clip_editor = True
        try:
            self.clip_post_title_var.set(str(rec.get("post_title") or ""))
            self._clip_desc_box.delete("1.0", "end")
            if rec.get("description"):
                self._clip_desc_box.insert("1.0", str(rec["description"]))
            tags = clip_finder.normalize_hashtags(rec.get("hashtags"), max_tags=12)
            self.clip_hashtags_var.set(" ".join(tags))
        finally:
            self._loading_clip_editor = False
        self._refresh_platform_preview()

    def _current_draft_post_item(self) -> tiktok.PostItem:
        label = self.clip_selector_var.get()
        rec = self._clip_items_by_label.get(label) or {}
        mp4 = rec.get("mp4_path") or (self._output() / "clip.mp4")
        pt = " ".join(self.clip_post_title_var.get().split()).strip()
        desc = " ".join(self._clip_desc_box.get("1.0", "end-1c").split()).strip()
        tags = clip_finder.normalize_hashtags(self.clip_hashtags_var.get(), max_tags=15)
        cap = clip_finder.compose_tiktok_caption({"post_title": pt, "description": desc, "hashtags": tags})
        return tiktok.PostItem(
            index=1,
            stem=str(rec.get("stem") or Path(mp4).stem),
            mp4_path=Path(mp4),
            post_title=pt,
            description=desc,
            hashtags=tags,
            caption=cap,
        )

    def _refresh_platform_preview(self) -> None:
        if self._loading_clip_editor:
            return
        item = self._current_draft_post_item()
        cfg = self._load_cfg()
        plat_lbl = self.preview_platform_var.get()

        if plat_lbl == "YouTube Shorts":
            ycfg = youtube_pub.youtube_cfg(cfg)
            title, desc, tags = youtube_pub.format_shorts_metadata(item, ycfg)
            t_len, d_len = len(title), len(desc)
            over = t_len > youtube_pub.MAX_TITLE_CHARS or d_len > youtube_pub.MAX_DESCRIPTION_CHARS
            self._preview_limits_lbl.configure(
                text=f"Title {t_len}/100  •  Desc {d_len}/5000  •  {len(tags)} tags",
                text_color=th.STATUS_ERROR_FG if over else th.STATUS_SUCCESS_FG,
            )
            body = f"TITLE:\n{title}\n\nDESCRIPTION:\n{desc}\n\nTAGS:\n{', '.join(tags)}"
        elif plat_lbl == "Instagram Reels":
            cap = instagram_pub.format_reels_caption(item)
            n_chars = len(cap)
            n_tags = len(re.findall(r"#\w+", cap))
            over = n_chars > instagram_pub.MAX_CAPTION_CHARS or n_tags > 30
            self._preview_limits_lbl.configure(
                text=f"Caption {n_chars}/2200 chars  •  {n_tags}/30 hashtags",
                text_color=th.STATUS_ERROR_FG if over else th.STATUS_SUCCESS_FG,
            )
            body = f"REELS CAPTION:\n{cap}"
        else:
            cap = item.caption
            u16_len = len(cap.encode("utf-16-le")) // 2
            over = u16_len > 2200
            self._preview_limits_lbl.configure(
                text=f"Caption {u16_len}/2200 UTF-16 chars",
                text_color=th.STATUS_ERROR_FG if over else th.STATUS_SUCCESS_FG,
            )
            body = f"TIKTOK CAPTION:\n{cap}"

        self._preview_box.configure(state="normal")
        self._preview_box.delete("1.0", "end")
        self._preview_box.insert("1.0", body)
        self._preview_box.configure(state="disabled")

    def _on_save_clip_metadata(self) -> None:
        label = self.clip_selector_var.get()
        rec = self._clip_items_by_label.get(label)
        if rec is None:
            self._set_feedback("No rendered clip selected.", th.STATUS_WARNING_FG)
            return
        item = self._current_draft_post_item()
        clip_dict = {
            "title": str(rec.get("title") or rec["stem"]),
            "hook": str(rec.get("hook") or item.post_title),
            "post_title": item.post_title,
            "description": item.description,
            "hashtags": item.hashtags,
        }
        try:
            renderer.write_post_files(self._output(), rec["stem"], clip_dict)
            rec.update(clip_dict)
            self._set_feedback(f"Updated {rec['stem']}.post.json & .txt ✓", th.STATUS_SUCCESS_FG)
        except Exception as exc:
            self._set_feedback(f"Save clip metadata failed: {exc}", th.STATUS_ERROR_FG)

    # ------------------------------------------------------------------ Tab 4: Unified Queue
    def _rebuild_unified_queue(self) -> None:
        for child in self._queue_scroll.winfo_children():
            child.destroy()

        ws = self._workspace()
        cfg = self._load_cfg()
        combined: list[dict] = []

        seen_sigs: set[tuple[str, str]] = set()

        try:
            tt_snap = scheduler.get_queue_snapshot(ws, cfg, output=self._output())
            for e in tt_snap.get("schedule", []):
                row = dict(e)
                row["_src"] = "tiktok"
                row["platform"] = "tiktok"
                combined.append(row)
                sig = str(e.get("signature") or "")
                if sig:
                    seen_sigs.add(("tiktok", sig))
            for sig, h in (tt_snap.get("history") or {}).items():
                if not isinstance(h, dict) or ("tiktok", sig) in seen_sigs:
                    continue
                pub_at = str(h.get("published_at") or h.get("updated_at") or "")
                try:
                    ep = float(h.get("published_epoch") or 0.0)
                except (TypeError, ValueError):
                    ep = 0.0
                combined.append({
                    "id": "",
                    "_src": "history",
                    "platform": "tiktok",
                    "status": str(h.get("status") or "PUBLISHED"),
                    "file": str(h.get("file") or sig.split(":")[0]),
                    "scheduled_at": pub_at or "published",
                    "scheduled_epoch": ep,
                    "last_error": "",
                })
        except Exception:
            pass

        try:
            mp_snap = publisher.get_multi_queue_snapshot(ws)
            for e in mp_snap.get("schedule", []):
                row = dict(e)
                row["_src"] = "multi"
                combined.append(row)
                plat_k = str(e.get("platform") or "").lower()
                sig = str(e.get("signature") or "")
                if plat_k and sig:
                    seen_sigs.add((plat_k, sig))
            hist_root = mp_snap.get("history") or {}
            if isinstance(hist_root, dict):
                for plat_k, plat_hist in hist_root.items():
                    if not isinstance(plat_hist, dict):
                        continue
                    for sig, h in plat_hist.items():
                        if not isinstance(h, dict) or (plat_k, sig) in seen_sigs:
                            continue
                        pub_at = str(h.get("published_at") or h.get("publish_at") or "")
                        try:
                            ep = float(h.get("published_epoch") or 0.0)
                        except (TypeError, ValueError):
                            ep = 0.0
                        combined.append({
                            "id": "",
                            "_src": "history",
                            "platform": plat_k,
                            "status": str(h.get("status") or "PUBLISHED"),
                            "file": str(h.get("file") or sig.split(":")[0]),
                            "scheduled_at": pub_at or "published",
                            "scheduled_epoch": ep,
                            "last_error": "",
                        })
        except Exception:
            pass

        combined.sort(key=lambda r: float(r.get("scheduled_epoch") or 0.0), reverse=True)
        n_pend = sum(1 for r in combined if r.get("status") in ("pending", "uploading"))
        n_fail = sum(1 for r in combined if r.get("status") == "failed")
        self._queue_hdr_lbl.configure(
            text=f"UNIFIED QUEUE & HISTORY ({len(combined)} total  •  {n_pend} pending  •  {n_fail} failed)"
        )

        if not combined:
            ctk.CTkLabel(
                self._queue_scroll,
                text="Unified publish queue is empty across TikTok, YouTube Shorts, and Instagram Reels.",
                text_color=th.TEXT_DIM,
                font=ctk.CTkFont(size=12),
            ).grid(row=0, column=0, pady=22)
            return

        plat_styles = {
            "tiktok": ("TikTok", "#4a1230", th.COLOR_TIKTOK),
            "youtube": ("YouTube", "#451212", "#f87171"),
            "instagram": ("Instagram", "#3b1249", "#e879f9"),
        }

        for idx, entry in enumerate(combined):
            eid = str(entry.get("id") or "")
            plat = str(entry.get("platform") or "tiktok").lower()
            src = str(entry.get("_src") or "multi")
            raw_st = str(entry.get("status") or "pending")
            fname = str(entry.get("file") or "")
            when = str(entry.get("scheduled_at") or "")
            err = str(entry.get("last_error") or "")

            row_card = ctk.CTkFrame(
                self._queue_scroll, fg_color=th.BG_CARD, corner_radius=6, border_width=1, border_color=th.BORDER_SUBTLE
            )
            row_card.grid(row=idx, column=0, sticky="ew", padx=2, pady=3)
            row_card.grid_columnconfigure(2, weight=1)

            p_name, p_bg, p_fg = plat_styles.get(plat, (plat.title(), th.STATUS_NEUTRAL_BG, th.TEXT_PRIMARY))
            ctk.CTkLabel(
                row_card,
                text=p_name,
                fg_color=p_bg,
                text_color=p_fg,
                corner_radius=5,
                width=78,
                height=22,
                font=ctk.CTkFont(size=10, weight="bold"),
            ).grid(row=0, column=0, padx=(8, 6), pady=6, sticky="w")

            is_pub = raw_st in tiktok.TERMINAL_PUBLISHED_STATUSES or raw_st in publisher.TERMINAL_PUBLISHED_STATUSES
            if raw_st == "SCHEDULED_YOUTUBE":
                st_lbl, st_bg, st_fg = "Scheduled", th.STATUS_INFO_BG, th.STATUS_INFO_FG
            elif is_pub:
                st_lbl, st_bg, st_fg = "Published", th.STATUS_SUCCESS_BG, th.STATUS_SUCCESS_FG
            elif raw_st == "failed":
                st_lbl, st_bg, st_fg = "Failed", th.STATUS_ERROR_BG, th.STATUS_ERROR_FG
            elif raw_st == "uploading":
                st_lbl, st_bg, st_fg = "Uploading", th.STATUS_WARNING_BG, th.STATUS_WARNING_FG
            else:
                st_lbl, st_bg, st_fg = "Pending", th.STATUS_INFO_BG, th.STATUS_INFO_FG

            ctk.CTkLabel(
                row_card,
                text=st_lbl,
                fg_color=st_bg,
                text_color=st_fg,
                corner_radius=5,
                width=78,
                height=22,
                font=ctk.CTkFont(size=10, weight="bold"),
            ).grid(row=0, column=1, padx=(0, 8), pady=6, sticky="w")

            detail = f"{fname}  •  {when}"
            if err:
                detail += f"\nError: {err[:88]}"
            ctk.CTkLabel(
                row_card,
                text=detail,
                text_color=th.TEXT_PRIMARY if not err else "#fca5a5",
                anchor="w",
                justify="left",
                font=ctk.CTkFont(size=11),
            ).grid(row=0, column=2, sticky="ew", padx=4, pady=6)

            acts = ctk.CTkFrame(row_card, fg_color="transparent")
            acts.grid(row=0, column=3, sticky="e", padx=8, pady=6)
            if eid and src != "history":
                if raw_st in ("pending", "failed"):
                    ctk.CTkButton(
                        acts,
                        text="Publish Now" if raw_st == "pending" else "Retry",
                        width=82,
                        height=24,
                        fg_color=th.BTN_TEAL if raw_st == "pending" else th.BTN_PRIMARY,
                        hover_color=th.BTN_TEAL_HOVER if raw_st == "pending" else th.BTN_PRIMARY_HOVER,
                        font=ctk.CTkFont(size=10, weight="bold"),
                        command=lambda i=eid, s=src, st=raw_st: self._on_queue_entry_action(i, s, st),
                    ).grid(row=0, column=0, padx=(0, 4))
                ctk.CTkButton(
                    acts,
                    text="Remove",
                    width=62,
                    height=24,
                    fg_color=th.BTN_SECONDARY,
                    hover_color=th.BTN_SECONDARY_HOVER,
                    border_width=1,
                    border_color=th.BORDER_INPUT,
                    font=ctk.CTkFont(size=10),
                    command=lambda i=eid, s=src: self._on_remove_queue_entry(i, s),
                ).grid(row=0, column=1)

    # ------------------------------------------------------------------ Save / Auth / Queue Handlers
    def _on_save_tiktok(self) -> bool:
        try:
            raw = json.loads(self._config_path.read_text(encoding="utf-8"))
            tcfg = raw.setdefault("tiktok", {})
            tcfg["client_key"] = self.tt_client_key_var.get().strip()
            tcfg["client_secret"] = self.tt_client_secret_var.get().strip()
            tcfg["redirect_uri"] = self.tt_redirect_var.get().strip() or "http://127.0.0.1:8765/callback/"
            tcfg["post_mode"] = self.tt_post_mode_var.get().strip() or "direct"
            tcfg["privacy_level"] = self.tt_privacy_var.get().strip() or "PUBLIC_TO_EVERYONE"
            tcfg["auto_fallback_self_only"] = bool(self.tt_fallback_self_var.get())
            tcfg["censor_profanity_in_caption"] = bool(self.tt_censor_var.get())
            tcfg["auto_post_after_render"] = bool(self.tt_auto_post_var.get())
            raw_tags = [
                t.strip().lstrip("#")
                for t in re.split(r"[\s,;]+", self.tt_default_tags_var.get())
                if t.strip().lstrip("#")
            ]
            if raw_tags:
                tcfg["default_hashtags"] = raw_tags
            self._config_path.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            if hasattr(self._app, "auto_post_tiktok_var"):
                self._app.auto_post_tiktok_var.set(bool(tcfg["auto_post_after_render"]))
        except Exception as exc:
            self._set_feedback(f"Failed saving TikTok settings: {exc}", th.STATUS_ERROR_FG)
            return False
        self.refresh_state()
        self._app.refresh_platform_statuses()
        self._set_feedback("Saved TikTok settings to config.json ✓", th.STATUS_SUCCESS_FG)
        return True

    def _on_tiktok_connect(self) -> None:
        if not self._on_save_tiktok():
            return
        self._app.start_tiktok_connect()
        self._set_feedback("Launched TikTok OAuth browser flow (see main log).", th.STATUS_INFO_FG)

    def _on_tiktok_disconnect(self) -> None:
        if not messagebox.askyesno("Disconnect TikTok", "Disconnect TikTok and remove workspace/tiktok_auth.json?", parent=self):
            return
        tiktok.disconnect_account(self._workspace(), self._load_cfg())
        self.refresh_state()
        self._app.refresh_platform_statuses()
        self._set_feedback("Disconnected TikTok account.", th.TEXT_MUTED)

    def _on_copy_yt_redirect(self) -> None:
        uri = self.yt_redirect_var.get().strip() or youtube_pub.DEFAULT_REDIRECT_URI
        self.clipboard_clear()
        self.clipboard_append(uri)
        self._set_feedback(f"Copied Redirect URI to clipboard: {uri}", th.STATUS_INFO_FG)

    def _on_save_youtube(self) -> bool:
        try:
            raw = json.loads(self._config_path.read_text(encoding="utf-8"))
            ycfg = raw.get("youtube") if isinstance(raw.get("youtube"), dict) else {}
            ycfg["client_id"] = self.yt_client_id_var.get().strip()
            ycfg["client_secret"] = self.yt_client_secret_var.get().strip()
            ycfg["redirect_uri"] = self.yt_redirect_var.get().strip() or youtube_pub.DEFAULT_REDIRECT_URI
            ycfg["privacy_status"] = self.yt_privacy_var.get().strip() or "public"
            cat_lbl = self.yt_category_label_var.get().strip()
            cat_id = th.YOUTUBE_CATEGORY_ID_BY_LABEL.get(cat_lbl) or cat_lbl.split("—")[0].strip() or "24"
            ycfg["category_id"] = cat_id
            ycfg["made_for_kids"] = bool(self.yt_kids_var.get())
            ycfg["append_shorts_tag"] = bool(self.yt_shorts_tag_var.get())
            ycfg["use_native_schedule"] = bool(self.yt_native_sched_var.get())
            ycfg["publish_interval_minutes"] = max(0, int(float(self.yt_interval_var.get().strip() or "180")))
            raw["youtube"] = ycfg
            self._config_path.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        except Exception as exc:
            self._set_feedback(f"Failed saving YouTube settings: {exc}", th.STATUS_ERROR_FG)
            return False
        self.refresh_state()
        self._app.refresh_platform_statuses()
        self._set_feedback("Saved YouTube Shorts settings to config.json ✓", th.STATUS_SUCCESS_FG)
        return True

    def _on_youtube_connect(self) -> None:
        if not self._on_save_youtube():
            return
        if self._app._proc is not None:
            messagebox.showwarning("Process Busy", "Stop the running process before connecting YouTube.", parent=self)
            return
        cmd = [sys.executable, "-u", str(self._main_script), "--youtube-connect", "--config", str(self._config_path)]
        self._app._launch_subprocess(cmd, is_preview=False)
        self._set_feedback("Launched YouTube OAuth 2.0 + PKCE flow in browser (check main log).", th.STATUS_INFO_FG)

    def _on_youtube_check_status(self) -> None:
        self._yt_check_btn.configure(state="disabled", text="Checking...")
        ws, cfg = self._workspace(), self._load_cfg()

        def _worker() -> None:
            ok, msg = False, ""
            try:
                acc = youtube_pub.get_account_status(ws, cfg, verify_remote=True)
                if acc is None:
                    msg = "YouTube is not connected yet (click Connect via Browser)."
                else:
                    ok = True
                    msg = f"YouTube verified: {acc.label} (channel {acc.channel_id or 'ok'}) ✓"
            except Exception as exc:
                msg = str(exc)

            def _done() -> None:
                if not self.winfo_exists():
                    return
                self._yt_check_btn.configure(state="normal", text="Check Status")
                self.refresh_state()
                self._app.refresh_platform_statuses()
                self._set_feedback(msg, th.STATUS_SUCCESS_FG if ok else th.STATUS_ERROR_FG)

            self.after(0, _done)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_youtube_disconnect(self) -> None:
        if not messagebox.askyesno("Disconnect YouTube", "Remove workspace/youtube_auth.json?", parent=self):
            return
        youtube_pub.disconnect_account(self._workspace(), self._load_cfg())
        self.refresh_state()
        self._app.refresh_platform_statuses()
        self._set_feedback("Disconnected YouTube channel.", th.TEXT_MUTED)

    def _on_save_instagram(self) -> bool:
        ws = self._workspace()
        try:
            canon_mode = th.IG_HOSTING_CANON_BY_LABEL.get(self.ig_hosting_label_var.get(), "none")
            raw = json.loads(self._config_path.read_text(encoding="utf-8"))
            icfg = raw.get("instagram") if isinstance(raw.get("instagram"), dict) else {}
            icfg["api_version"] = self.ig_api_ver_var.get().strip() or instagram_pub.DEFAULT_API_VERSION
            icfg["share_to_feed"] = bool(self.ig_share_feed_var.get())
            icfg["hosting_mode"] = canon_mode
            icfg["s3_endpoint"] = self.ig_s3_endpoint_var.get().strip()
            icfg["s3_region"] = self.ig_s3_region_var.get().strip() or "auto"
            icfg["s3_bucket"] = self.ig_s3_bucket_var.get().strip()
            icfg["public_base_url"] = self.ig_public_url_var.get().strip()
            icfg["cleanup_after_publish"] = bool(self.ig_cleanup_var.get())
            icfg["publish_interval_minutes"] = max(0, int(float(self.ig_interval_var.get().strip() or "180")))
            raw["instagram"] = icfg
            self._config_path.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

            kwargs: dict = {
                "ig_user_id": self.ig_user_id_var.get().strip(),
                "app_id": self.ig_app_id_var.get().strip(),
            }
            if self.ig_token_var.get().strip():
                kwargs["access_token"] = self.ig_token_var.get().strip()
                self.ig_token_var.set("")
            if self.ig_app_secret_var.get().strip():
                kwargs["app_secret"] = self.ig_app_secret_var.get().strip()
                self.ig_app_secret_var.set("")
            if self.ig_s3_key_id_var.get().strip():
                kwargs["s3_access_key_id"] = self.ig_s3_key_id_var.get().strip()
                self.ig_s3_key_id_var.set("")
            if self.ig_s3_secret_var.get().strip():
                kwargs["s3_secret_access_key"] = self.ig_s3_secret_var.get().strip()
                self.ig_s3_secret_var.set("")
            instagram_pub.save_credentials(ws, **kwargs)
        except Exception as exc:
            self._set_feedback(f"Failed saving Instagram settings: {exc}", th.STATUS_ERROR_FG)
            return False
        self.refresh_state()
        self._app.refresh_platform_statuses()
        self._set_feedback("Saved Instagram config & secrets (workspace/instagram_auth.json 0600) ✓", th.STATUS_SUCCESS_FG)
        return True

    def _on_instagram_test(self) -> None:
        if not self._on_save_instagram():
            return
        self._ig_test_btn.configure(state="disabled", text="Testing...")
        ws, cfg = self._workspace(), self._load_cfg()

        def _worker() -> None:
            ok, msg = False, ""
            try:
                acc = instagram_pub.get_account_status(ws, cfg, verify_remote=True)
                if acc is None:
                    msg = "Missing Instagram User ID or Access Token."
                else:
                    ok = True
                    msg = f"Instagram verified: {acc.label} (hosting={acc.hosting_mode}) ✓"
            except Exception as exc:
                msg = str(exc)

            def _done() -> None:
                if not self.winfo_exists():
                    return
                self._ig_test_btn.configure(state="normal", text="Test Connection")
                self.refresh_state()
                self._app.refresh_platform_statuses()
                self._set_feedback(msg, th.STATUS_SUCCESS_FG if ok else th.STATUS_ERROR_FG)

            self.after(0, _done)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_instagram_exchange_token(self) -> None:
        if not self._on_save_instagram():
            return
        self._ig_exchange_btn.configure(state="disabled", text="Exchanging...")
        ws, cfg = self._workspace(), self._load_cfg()

        def _worker() -> None:
            ok, msg = False, ""
            try:
                res = instagram_pub.exchange_long_lived_token(ws, cfg)
                days = int(round(res["expires_in"] / 86400.0))
                ok = True
                msg = f"Exchanged for long-lived Meta token (~{days} days) ✓"
            except Exception as exc:
                msg = str(exc)

            def _done() -> None:
                if not self.winfo_exists():
                    return
                self._ig_exchange_btn.configure(state="normal", text="Exchange 60d Token")
                self.refresh_state()
                self._set_feedback(msg, th.STATUS_SUCCESS_FG if ok else th.STATUS_ERROR_FG)

            self.after(0, _done)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_instagram_disconnect(self) -> None:
        if not messagebox.askyesno("Disconnect Instagram", "Remove workspace/instagram_auth.json?", parent=self):
            return
        instagram_pub.disconnect_account(self._workspace())
        self.ig_user_id_var.set("")
        self.ig_token_var.set("")
        self.refresh_state()
        self._app.refresh_platform_statuses()
        self._set_feedback("Removed Instagram credentials.", th.TEXT_MUTED)

    def _run_multi_publish(self, *, dry_run: bool) -> None:
        plats = []
        if self.q_use_tt_var.get():
            plats.append("tiktok")
        if self.q_use_yt_var.get():
            plats.append("youtube")
        if self.q_use_ig_var.get():
            plats.append("instagram")
        if not plats:
            messagebox.showwarning("No Platforms Selected", "Select at least one platform to publish.", parent=self)
            return
        if self._app._proc is not None:
            messagebox.showwarning("Process Busy", "Another pipeline process is currently running.", parent=self)
            return

        interval_tok = (self.q_interval_var.get().strip().split() or ["3h"])[0]
        cmd = [
            sys.executable,
            "-u",
            str(self._main_script),
            "--step",
            "publish",
            "--platforms",
            ",".join(plats),
            "--publish-every",
            interval_tok,
            "--config",
            str(self._config_path),
        ]
        if dry_run:
            cmd.append("--dry-run-publish")
        only_raw = self._app.only_var.get().strip()
        if only_raw:
            cmd.extend(["--only", only_raw])
        if self._app.force_var.get():
            cmd.append("--force")

        self._app._launch_subprocess(cmd, is_preview=False)
        self._set_feedback(
            f"Started {'dry-run preview' if dry_run else 'multi-platform publish'} for {', '.join(plats)}.",
            th.STATUS_INFO_FG,
        )

    def _on_toggle_systemd_timer(self) -> None:
        try:
            sys_st = scheduler.get_systemd_scheduler_status()
            flag = "--uninstall-scheduler" if sys_st["active"] else "--install-scheduler"
            self._app.start_queue_command([flag])
            self._set_feedback(f"Running {flag} (check main log).", th.STATUS_INFO_FG)
        except Exception as exc:
            self._set_feedback(str(exc), th.STATUS_ERROR_FG)

    def _on_clear_failed(self) -> None:
        ws, cfg, out = self._workspace(), self._load_cfg(), self._output()
        n_tt = scheduler.clear_failed_entries(ws, cfg, output=out)
        n_mp = publisher.clear_failed_entries(ws)
        self.refresh_state()
        self._app.refresh_platform_statuses()
        self._set_feedback(f"Cleared {n_tt} TikTok + {n_mp} YouTube/Instagram failed entry/entries.", th.TEXT_MUTED)

    def _on_remove_queue_entry(self, entry_id: str, src: str) -> None:
        ws, cfg, out = self._workspace(), self._load_cfg(), self._output()
        if src == "tiktok":
            scheduler.remove_queue_entry(ws, entry_id, cfg=cfg, output=out)
        else:
            publisher.remove_queue_entry(ws, entry_id)
        self.refresh_state()
        self._app.refresh_platform_statuses()

    def _on_queue_entry_action(self, entry_id: str, src: str, status: str) -> None:
        ws, cfg, out = self._workspace(), self._load_cfg(), self._output()
        if status == "failed":
            if src == "tiktok":
                scheduler.retry_queue_entry(ws, entry_id, cfg=cfg, output=out)
            else:
                publisher.retry_queue_entry(ws, entry_id)
            self.refresh_state()
            self._set_feedback(f"Re-queued {entry_id} as pending.", th.STATUS_INFO_FG)
            return

        if src == "tiktok":
            self._app.start_queue_command(["--queue-publish-now", entry_id])
            self._set_feedback(f"Publishing TikTok item {entry_id} (check main log).", th.STATUS_INFO_FG)
            return

        self._set_feedback(f"Publishing {entry_id} now...", th.STATUS_INFO_FG)

        def _worker() -> None:
            res = publisher.run_multi_platform_tick(
                ws, cfg, output=out, target_id=entry_id, ignore_schedule_for_target=True
            )

            def _done() -> None:
                if not self.winfo_exists():
                    return
                self.refresh_state()
                self._app.refresh_platform_statuses()
                if res and res[0]["status"] == "published":
                    self._set_feedback(f"Published {res[0]['file']} ({res[0]['platform']}) ✓", th.STATUS_SUCCESS_FG)
                elif res:
                    self._set_feedback(f"Failed: {res[0].get('error', 'unknown error')}", th.STATUS_ERROR_FG)

            self.after(0, _done)

        threading.Thread(target=_worker, daemon=True).start()
