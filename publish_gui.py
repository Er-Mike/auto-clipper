"""Tabbed Multi-Platform Publish Manager GUI (YouTube Shorts, Instagram Reels, and TikTok shortcut).

Imported lazily by `gui.py` so `gui.py` stays lean and modular.
All config.json edits are surgical read-modify-write preserving the entire `tiktok` section verbatim.
Secrets for Instagram & S3/R2 are written strictly to `workspace/instagram_auth.json` (0600).
"""
from __future__ import annotations

import json
from pathlib import Path
import sys
import threading
import tkinter as tk
from tkinter import messagebox

import customtkinter as ctk

import instagram_pub
import publisher
import tiktok
import youtube_pub

# Obsidian dark theme palette matching gui.py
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
    """Tabbed multi-platform publishing & account setup dialog (YouTube Shorts, Instagram Reels, TikTok)."""

    def __init__(self, app, config_path: Path, main_script: Path) -> None:
        super().__init__(app, fg_color=BG_ROOT)
        self._app = app
        self._config_path = Path(config_path)
        self._main_script = Path(main_script)

        self.title("Auto-Clipper — Multi-Platform Publishing (YouTube Shorts, Instagram Reels & TikTok)")
        self.geometry("960x820")
        self.minsize(820, 700)
        self.transient(app)

        cfg = self._load_cfg()
        ycfg = youtube_pub.youtube_cfg(cfg)
        icfg = instagram_pub.instagram_cfg(cfg)
        ig_auth = instagram_pub.load_auth(self._workspace()) or {}

        # Tab 1 vars
        self.use_tiktok_var = tk.BooleanVar(value=True)
        self.use_youtube_var = tk.BooleanVar(value=True)
        self.use_instagram_var = tk.BooleanVar(value=False)
        self.interval_var = tk.StringVar(value="3h")

        # Tab 2 (YouTube) vars
        self.yt_client_id_var = tk.StringVar(value=str(ycfg.get("client_id") or ""))
        self.yt_client_secret_var = tk.StringVar(value=str(ycfg.get("client_secret") or ""))
        self.yt_redirect_var = tk.StringVar(value=str(ycfg.get("redirect_uri") or youtube_pub.DEFAULT_REDIRECT_URI))
        self.yt_privacy_var = tk.StringVar(value=str(ycfg.get("privacy_status") or "public"))
        self.yt_category_var = tk.StringVar(value=str(ycfg.get("category_id") or "24"))
        self.yt_kids_var = tk.BooleanVar(value=bool(ycfg.get("made_for_kids", False)))
        self.yt_shorts_tag_var = tk.BooleanVar(value=bool(ycfg.get("append_shorts_tag", True)))
        self.yt_native_sched_var = tk.BooleanVar(value=bool(ycfg.get("use_native_schedule", True)))
        self.yt_interval_var = tk.StringVar(value=str(int(float(ycfg.get("publish_interval_minutes", 180)))))

        # Tab 3 (Instagram + S3/R2) vars
        self.ig_user_id_var = tk.StringVar(value=str(ig_auth.get("ig_user_id") or ""))
        self.ig_token_var = tk.StringVar(value="")
        self.ig_app_id_var = tk.StringVar(value=str(ig_auth.get("app_id") or ""))
        self.ig_app_secret_var = tk.StringVar(value="")
        self.ig_api_ver_var = tk.StringVar(value=str(icfg.get("api_version") or instagram_pub.DEFAULT_API_VERSION))
        self.ig_share_feed_var = tk.BooleanVar(value=bool(icfg.get("share_to_feed", True)))
        self.ig_hosting_var = tk.StringVar(value=str(icfg.get("hosting_mode") or "none"))
        self.ig_s3_endpoint_var = tk.StringVar(value=str(icfg.get("s3_endpoint") or ""))
        self.ig_s3_region_var = tk.StringVar(value=str(icfg.get("s3_region") or "auto"))
        self.ig_s3_bucket_var = tk.StringVar(value=str(icfg.get("s3_bucket") or ""))
        self.ig_public_url_var = tk.StringVar(value=str(icfg.get("public_base_url") or ""))
        self.ig_cleanup_var = tk.BooleanVar(value=bool(icfg.get("cleanup_after_publish", True)))
        self.ig_interval_var = tk.StringVar(value=str(int(float(icfg.get("publish_interval_minutes", 180)))))
        self.ig_s3_key_id_var = tk.StringVar(value="")
        self.ig_s3_secret_var = tk.StringVar(value="")

        self._build_ui()
        self.refresh_state()
        self.after(80, self._bring_to_front)

    def _bring_to_front(self) -> None:
        if self.winfo_exists():
            self.lift()
            self.focus_force()

    def _workspace(self) -> Path:
        return self._app._workspace_dir()

    def _output(self) -> Path:
        return self._app._output_dir()

    def _load_cfg(self) -> dict:
        return self._app._load_config()

    def _set_feedback(self, text: str, color: str = TEXT_MUTED) -> None:
        if self.winfo_exists():
            self._feedback_lbl.configure(text=text, text_color=color)

    # ------------------------------------------------------------------ layout
    def _build_ui(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        hdr = ctk.CTkFrame(
            self, fg_color=BG_CARD, corner_radius=10, border_width=1, border_color=BORDER_SUBTLE
        )
        hdr.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 8))
        hdr.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            hdr,
            text="Multi-Platform Publishing Manager",
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(size=16, weight="bold"),
        ).grid(row=0, column=0, sticky="w", padx=14, pady=(10, 2))
        ctk.CTkLabel(
            hdr,
            text=(
                "Publish vertical clips to YouTube Shorts, Instagram Reels, and TikTok. "
                "OAuth tokens & API secrets live strictly in workspace/*_auth.json (0600)."
            ),
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11),
        ).grid(row=1, column=0, sticky="w", padx=14, pady=(0, 10))

        self._tabs = ctk.CTkTabview(
            self,
            fg_color=BG_CARD,
            segmented_button_fg_color=BG_INPUT,
            segmented_button_selected_color=BTN_PRIMARY,
            segmented_button_selected_hover_color=BTN_PRIMARY_HOVER,
            segmented_button_unselected_color=BTN_SECONDARY,
            segmented_button_unselected_hover_color=BTN_SECONDARY_HOVER,
            text_color=TEXT_PRIMARY,
            border_width=1,
            border_color=BORDER_SUBTLE,
            corner_radius=10,
        )
        self._tabs.grid(row=1, column=0, sticky="nsew", padx=14, pady=0)

        t_pub = self._tabs.add("Publish & Queue")
        t_yt = self._tabs.add("YouTube Shorts")
        t_ig = self._tabs.add("Instagram Reels")
        t_tt = self._tabs.add("TikTok")

        self._build_publish_tab(t_pub)
        self._build_youtube_tab(t_yt)
        self._build_instagram_tab(t_ig)
        self._build_tiktok_tab(t_tt)

        # Footer
        foot = ctk.CTkFrame(
            self, fg_color=BG_CARD, corner_radius=10, border_width=1, border_color=BORDER_SUBTLE
        )
        foot.grid(row=2, column=0, sticky="ew", padx=14, pady=(8, 12))
        foot.grid_columnconfigure(0, weight=1)

        self._feedback_lbl = ctk.CTkLabel(
            foot,
            text="Select target platforms to preview a dry-run or schedule/publish rendered clips.",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11),
        )
        self._feedback_lbl.grid(row=0, column=0, sticky="w", padx=14, pady=10)

        ctk.CTkButton(
            foot,
            text="Close",
            width=86,
            height=32,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            command=self.destroy,
        ).grid(row=0, column=1, sticky="e", padx=14, pady=10)

    # ------------------------------------------------------------------ Tab 1: Publish & Queue
    def _build_publish_tab(self, parent) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(2, weight=1)

        # Platform selection card
        top = ctk.CTkFrame(
            parent, fg_color=BG_CONSOLE, corner_radius=8, border_width=1, border_color=BORDER_SUBTLE
        )
        top.grid(row=0, column=0, sticky="ew", padx=8, pady=(8, 6))
        top.grid_columnconfigure(3, weight=1)

        self._plat_badges: dict[str, ctk.CTkLabel] = {}
        specs = [
            ("tiktok", "TikTok", self.use_tiktok_var, BTN_PINK, BTN_PINK_HOVER),
            ("youtube", "YouTube Shorts", self.use_youtube_var, "#dc2626", "#b91c1c"),
            ("instagram", "Instagram Reels", self.use_instagram_var, "#9333ea", "#7e22ce"),
        ]
        for col, (key, title, var, fg, hov) in enumerate(specs):
            cell = ctk.CTkFrame(top, fg_color=BG_CARD, corner_radius=8, border_width=1, border_color=BORDER_SUBTLE)
            cell.grid(row=0, column=col, sticky="ew", padx=6, pady=8)
            top.grid_columnconfigure(col, weight=1)
            ctk.CTkCheckBox(
                cell,
                text=title,
                variable=var,
                checkbox_width=18,
                checkbox_height=18,
                fg_color=fg,
                hover_color=hov,
                border_color=BORDER_INPUT,
                text_color=TEXT_PRIMARY,
                font=ctk.CTkFont(size=12, weight="bold"),
            ).grid(row=0, column=0, sticky="w", padx=10, pady=(8, 2))
            badge = ctk.CTkLabel(
                cell,
                text="Checking...",
                text_color=TEXT_DIM,
                font=ctk.CTkFont(size=11),
            )
            badge.grid(row=1, column=0, sticky="w", padx=10, pady=(0, 8))
            self._plat_badges[key] = badge

        # Action controls row
        bar = ctk.CTkFrame(parent, fg_color="transparent")
        bar.grid(row=1, column=0, sticky="ew", padx=8, pady=(2, 6))
        bar.grid_columnconfigure(2, weight=1)

        ctk.CTkLabel(bar, text="Interval:", text_color=TEXT_MUTED, font=ctk.CTkFont(size=12)).grid(
            row=0, column=0, padx=(2, 6)
        )
        ctk.CTkComboBox(
            bar,
            variable=self.interval_var,
            values=INTERVAL_PRESETS,
            width=142,
            height=32,
            fg_color=BG_INPUT,
            border_color=BORDER_INPUT,
            button_color=BTN_SECONDARY,
            button_hover_color=BTN_SECONDARY_HOVER,
            dropdown_fg_color=BG_CARD,
            text_color=TEXT_PRIMARY,
        ).grid(row=0, column=1, padx=(0, 10))

        ctk.CTkButton(
            bar,
            text="Preview Dry-Run",
            width=138,
            height=32,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=lambda: self._run_multi_publish(dry_run=True),
        ).grid(row=0, column=3, padx=(0, 6))

        ctk.CTkButton(
            bar,
            text="▲  Publish / Schedule Selected",
            width=210,
            height=32,
            fg_color=BTN_PRIMARY,
            hover_color=BTN_PRIMARY_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=lambda: self._run_multi_publish(dry_run=False),
        ).grid(row=0, column=4)

        # Queue section (YouTube & Instagram)
        q_card = ctk.CTkFrame(
            parent, fg_color=BG_CONSOLE, corner_radius=8, border_width=1, border_color=BORDER_SUBTLE
        )
        q_card.grid(row=2, column=0, sticky="nsew", padx=8, pady=(2, 8))
        q_card.grid_columnconfigure(0, weight=1)
        q_card.grid_rowconfigure(1, weight=1)

        q_hdr = ctk.CTkFrame(q_card, fg_color="transparent")
        q_hdr.grid(row=0, column=0, sticky="ew", padx=10, pady=(8, 4))
        q_hdr.grid_columnconfigure(0, weight=1)
        self._queue_hdr_lbl = ctk.CTkLabel(
            q_hdr,
            text="YOUTUBE & INSTAGRAM QUEUE (workspace/publish_queue.json)",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11, weight="bold"),
        )
        self._queue_hdr_lbl.grid(row=0, column=0, sticky="w")
        ctk.CTkButton(
            q_hdr,
            text="↻ Refresh",
            width=82,
            height=26,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=11),
            command=self.refresh_state,
        ).grid(row=0, column=1, padx=(0, 6))
        ctk.CTkButton(
            q_hdr,
            text="Clear Failed",
            width=92,
            height=26,
            fg_color="#3b1820",
            hover_color=BTN_DANGER_HOVER,
            border_width=1,
            border_color="#7f1d1d",
            text_color="#fca5a5",
            font=ctk.CTkFont(size=11),
            command=self._on_clear_failed,
        ).grid(row=0, column=2)

        self._queue_scroll = ctk.CTkScrollableFrame(q_card, fg_color="transparent")
        self._queue_scroll.grid(row=1, column=0, sticky="nsew", padx=8, pady=(0, 8))
        self._queue_scroll.grid_columnconfigure(0, weight=1)

    # ------------------------------------------------------------------ Tab 2: YouTube Shorts Setup
    def _build_youtube_tab(self, parent) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(0, weight=1)
        scroll = ctk.CTkScrollableFrame(parent, fg_color="transparent")
        scroll.grid(row=0, column=0, sticky="nsew", padx=4, pady=4)
        scroll.grid_columnconfigure(0, weight=1)

        # Account card
        acc_card = ctk.CTkFrame(
            scroll, fg_color=BG_CONSOLE, corner_radius=8, border_width=1, border_color=BORDER_SUBTLE
        )
        acc_card.grid(row=0, column=0, sticky="ew", padx=4, pady=(4, 8))
        acc_card.grid_columnconfigure(0, weight=1)

        self._yt_status_lbl = ctk.CTkLabel(
            acc_card, text="YouTube Channel: Not connected", text_color=TEXT_PRIMARY, font=ctk.CTkFont(size=13, weight="bold")
        )
        self._yt_status_lbl.grid(row=0, column=0, sticky="w", padx=12, pady=10)

        yt_btns = ctk.CTkFrame(acc_card, fg_color="transparent")
        yt_btns.grid(row=0, column=1, sticky="e", padx=12, pady=10)
        ctk.CTkButton(
            yt_btns,
            text="Connect YouTube (OAuth)",
            width=182,
            height=32,
            fg_color="#dc2626",
            hover_color="#b91c1c",
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_youtube_connect,
        ).grid(row=0, column=0, padx=(0, 8))
        ctk.CTkButton(
            yt_btns,
            text="Disconnect",
            width=96,
            height=32,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            command=self._on_youtube_disconnect,
        ).grid(row=0, column=1)

        # Config form
        form = ctk.CTkFrame(
            scroll, fg_color=BG_CONSOLE, corner_radius=8, border_width=1, border_color=BORDER_SUBTLE
        )
        form.grid(row=1, column=0, sticky="ew", padx=4, pady=(0, 8))
        form.grid_columnconfigure(1, weight=1)

        rows = [
            ("Google OAuth Client ID:", self.yt_client_id_var, False, "xxxxx.apps.googleusercontent.com"),
            ("Google OAuth Client Secret:", self.yt_client_secret_var, True, "Optional for PKCE Desktop app, required for Web app"),
            ("OAuth Redirect URI:", self.yt_redirect_var, False, youtube_pub.DEFAULT_REDIRECT_URI),
            ("Category ID (24=Entertainment):", self.yt_category_var, False, "24"),
            ("Default Publish Interval (min):", self.yt_interval_var, False, "180"),
        ]
        for r, (lbl, var, masked, ph) in enumerate(rows):
            ctk.CTkLabel(form, text=lbl, text_color=TEXT_MUTED, font=ctk.CTkFont(size=12)).grid(
                row=r, column=0, sticky="w", padx=(12, 8), pady=5
            )
            ctk.CTkEntry(
                form,
                textvariable=var,
                show="•" if masked else "",
                height=30,
                fg_color=BG_INPUT,
                border_color=BORDER_INPUT,
                text_color=TEXT_PRIMARY,
                placeholder_text=ph,
            ).grid(row=r, column=1, sticky="ew", padx=(0, 12), pady=5)

        r_priv = len(rows)
        ctk.CTkLabel(form, text="Default Privacy Status:", text_color=TEXT_MUTED, font=ctk.CTkFont(size=12)).grid(
            row=r_priv, column=0, sticky="w", padx=(12, 8), pady=5
        )
        ctk.CTkOptionMenu(
            form,
            variable=self.yt_privacy_var,
            values=list(youtube_pub.PRIVACY_STATUSES),
            width=160,
            height=30,
            fg_color=BG_INPUT,
            button_color=BTN_SECONDARY,
            button_hover_color=BTN_SECONDARY_HOVER,
            dropdown_fg_color=BG_CARD,
            text_color=TEXT_PRIMARY,
        ).grid(row=r_priv, column=1, sticky="w", padx=(0, 12), pady=5)

        opts = ctk.CTkFrame(form, fg_color="transparent")
        opts.grid(row=r_priv + 1, column=0, columnspan=2, sticky="w", padx=12, pady=(8, 6))
        ctk.CTkCheckBox(
            opts, text="Append #Shorts tag", variable=self.yt_shorts_tag_var,
            checkbox_width=18, checkbox_height=18, fg_color=BTN_PRIMARY, border_color=BORDER_INPUT, text_color=TEXT_PRIMARY,
        ).grid(row=0, column=0, padx=(0, 18))
        ctk.CTkCheckBox(
            opts, text="Use Native YouTube Schedule (publishAt)", variable=self.yt_native_sched_var,
            checkbox_width=18, checkbox_height=18, fg_color=BTN_PRIMARY, border_color=BORDER_INPUT, text_color=TEXT_PRIMARY,
        ).grid(row=0, column=1, padx=(0, 18))
        ctk.CTkCheckBox(
            opts, text="Made for Kids", variable=self.yt_kids_var,
            checkbox_width=18, checkbox_height=18, fg_color=BTN_PRIMARY, border_color=BORDER_INPUT, text_color=TEXT_PRIMARY,
        ).grid(row=0, column=2)

        ctk.CTkButton(
            form,
            text="Save YouTube Settings",
            width=180,
            height=34,
            fg_color=BTN_PRIMARY,
            hover_color=BTN_PRIMARY_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_save_youtube,
        ).grid(row=r_priv + 2, column=1, sticky="e", padx=12, pady=(6, 12))

        guide = ctk.CTkLabel(
            scroll,
            text=(
                "Setup guide: In Google Cloud Console -> APIs & Services, enable 'YouTube Data API v3', "
                "configure OAuth consent screen, create an OAuth 2.0 Client ID with authorized redirect URI "
                f"{youtube_pub.DEFAULT_REDIRECT_URI}, save above, then click 'Connect YouTube (OAuth)'."
            ),
            text_color=TEXT_DIM,
            wraplength=860,
            justify="left",
            font=ctk.CTkFont(size=11),
        )
        guide.grid(row=2, column=0, sticky="w", padx=8, pady=(0, 6))

    # ------------------------------------------------------------------ Tab 3: Instagram Reels & Hosting
    def _build_instagram_tab(self, parent) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(0, weight=1)
        scroll = ctk.CTkScrollableFrame(parent, fg_color="transparent")
        scroll.grid(row=0, column=0, sticky="nsew", padx=4, pady=4)
        scroll.grid_columnconfigure(0, weight=1)

        # Account header
        acc = ctk.CTkFrame(
            scroll, fg_color=BG_CONSOLE, corner_radius=8, border_width=1, border_color=BORDER_SUBTLE
        )
        acc.grid(row=0, column=0, sticky="ew", padx=4, pady=(4, 8))
        acc.grid_columnconfigure(0, weight=1)

        self._ig_status_lbl = ctk.CTkLabel(
            acc, text="Instagram Account: Not configured", text_color=TEXT_PRIMARY, font=ctk.CTkFont(size=13, weight="bold")
        )
        self._ig_status_lbl.grid(row=0, column=0, sticky="w", padx=12, pady=10)
        ig_btns = ctk.CTkFrame(acc, fg_color="transparent")
        ig_btns.grid(row=0, column=1, sticky="e", padx=12, pady=10)
        self._ig_verify_btn = ctk.CTkButton(
            ig_btns,
            text="Verify Connection",
            width=136,
            height=30,
            fg_color=BTN_TEAL,
            hover_color=BTN_TEAL_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_instagram_verify,
        )
        self._ig_verify_btn.grid(row=0, column=0, padx=(0, 6))
        ctk.CTkButton(
            ig_btns,
            text="Exchange 60d Token",
            width=140,
            height=30,
            fg_color=BTN_SECONDARY,
            hover_color=BTN_SECONDARY_HOVER,
            border_width=1,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(size=11),
            command=self._on_instagram_exchange_token,
        ).grid(row=0, column=1, padx=(0, 6))
        ctk.CTkButton(
            ig_btns,
            text="Disconnect",
            width=88,
            height=30,
            fg_color="#3b1820",
            hover_color=BTN_DANGER_HOVER,
            border_width=1,
            border_color="#7f1d1d",
            text_color="#fca5a5",
            command=self._on_instagram_disconnect,
        ).grid(row=0, column=2)

        # Meta Graph credentials (stored in workspace/instagram_auth.json 0600)
        cred_card = ctk.CTkFrame(
            scroll, fg_color=BG_CONSOLE, corner_radius=8, border_width=1, border_color=BORDER_SUBTLE
        )
        cred_card.grid(row=1, column=0, sticky="ew", padx=4, pady=(0, 8))
        cred_card.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(
            cred_card,
            text="META GRAPH CREDENTIALS (saved privately to workspace/instagram_auth.json with 0600)",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11, weight="bold"),
        ).grid(row=0, column=0, columnspan=2, sticky="w", padx=12, pady=(8, 4))

        cred_rows = [
            ("IG Business/Creator User ID:", self.ig_user_id_var, False, "e.g. 17841400000000000"),
            ("Meta Graph Access Token:", self.ig_token_var, True, "Leave blank to keep existing saved token"),
            ("Meta App ID (optional, 60d exchange):", self.ig_app_id_var, False, "Optional"),
            ("Meta App Secret (optional, 60d exchange):", self.ig_app_secret_var, True, "Leave blank to keep existing"),
        ]
        for idx, (lbl, var, masked, ph) in enumerate(cred_rows, start=1):
            ctk.CTkLabel(cred_card, text=lbl, text_color=TEXT_MUTED, font=ctk.CTkFont(size=12)).grid(
                row=idx, column=0, sticky="w", padx=(12, 8), pady=4
            )
            ctk.CTkEntry(
                cred_card,
                textvariable=var,
                show="•" if masked else "",
                height=30,
                fg_color=BG_INPUT,
                border_color=BORDER_INPUT,
                text_color=TEXT_PRIMARY,
                placeholder_text=ph,
            ).grid(row=idx, column=1, sticky="ew", padx=(0, 12), pady=4)

        # Reels & Public HTTPS Hosting Bridge (S3 / Cloudflare R2 / Public URL)
        host_card = ctk.CTkFrame(
            scroll, fg_color=BG_CONSOLE, corner_radius=8, border_width=1, border_color=BORDER_SUBTLE
        )
        host_card.grid(row=2, column=0, sticky="ew", padx=4, pady=(0, 8))
        host_card.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(
            host_card,
            text="REELS SETTINGS & PUBLIC HTTPS HOSTING BRIDGE (S3 / CLOUDFLARE R2)",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=11, weight="bold"),
        ).grid(row=0, column=0, columnspan=2, sticky="w", padx=12, pady=(8, 4))

        ctk.CTkLabel(host_card, text="Hosting Mode:", text_color=TEXT_MUTED, font=ctk.CTkFont(size=12)).grid(
            row=1, column=0, sticky="w", padx=(12, 8), pady=4
        )
        ctk.CTkOptionMenu(
            host_card,
            variable=self.ig_hosting_var,
            values=list(instagram_pub.HOSTING_MODES),
            width=160,
            height=30,
            fg_color=BG_INPUT,
            button_color=BTN_SECONDARY,
            button_hover_color=BTN_SECONDARY_HOVER,
            dropdown_fg_color=BG_CARD,
            text_color=TEXT_PRIMARY,
        ).grid(row=1, column=1, sticky="w", padx=(0, 12), pady=4)

        host_rows = [
            ("Graph API Version:", self.ig_api_ver_var, False, "v22.0"),
            ("S3 / R2 Endpoint URL:", self.ig_s3_endpoint_var, False, "https://<account_id>.r2.cloudflarestorage.com"),
            ("S3 / R2 Region:", self.ig_s3_region_var, False, "auto (Cloudflare R2) or us-east-1"),
            ("S3 / R2 Bucket:", self.ig_s3_bucket_var, False, "my-reels-staging"),
            ("Public HTTPS Base URL:", self.ig_public_url_var, False, "https://pub-xxxx.r2.dev (must be https://)"),
            ("S3 / R2 Access Key ID (0600):", self.ig_s3_key_id_var, True, "Leave blank to keep existing saved key"),
            ("S3 / R2 Secret Access Key (0600):", self.ig_s3_secret_var, True, "Leave blank to keep existing saved secret"),
            ("Default Publish Interval (min):", self.ig_interval_var, False, "180"),
        ]
        for offset, (lbl, var, masked, ph) in enumerate(host_rows, start=2):
            ctk.CTkLabel(host_card, text=lbl, text_color=TEXT_MUTED, font=ctk.CTkFont(size=12)).grid(
                row=offset, column=0, sticky="w", padx=(12, 8), pady=4
            )
            ctk.CTkEntry(
                host_card,
                textvariable=var,
                show="•" if masked else "",
                height=30,
                fg_color=BG_INPUT,
                border_color=BORDER_INPUT,
                text_color=TEXT_PRIMARY,
                placeholder_text=ph,
            ).grid(row=offset, column=1, sticky="ew", padx=(0, 12), pady=4)

        chk_row = 2 + len(host_rows)
        chks = ctk.CTkFrame(host_card, fg_color="transparent")
        chks.grid(row=chk_row, column=0, columnspan=2, sticky="w", padx=12, pady=(6, 6))
        ctk.CTkCheckBox(
            chks, text="Share Reel to Main Feed", variable=self.ig_share_feed_var,
            checkbox_width=18, checkbox_height=18, fg_color=BTN_PRIMARY, border_color=BORDER_INPUT, text_color=TEXT_PRIMARY,
        ).grid(row=0, column=0, padx=(0, 18))
        ctk.CTkCheckBox(
            chks, text="Delete Temporary S3/R2 Video After Publish", variable=self.ig_cleanup_var,
            checkbox_width=18, checkbox_height=18, fg_color=BTN_TEAL, border_color=BORDER_INPUT, text_color=TEXT_PRIMARY,
        ).grid(row=0, column=1)

        ctk.CTkButton(
            host_card,
            text="Save Instagram Settings",
            width=190,
            height=34,
            fg_color=BTN_PRIMARY,
            hover_color=BTN_PRIMARY_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._on_save_instagram,
        ).grid(row=chk_row + 1, column=1, sticky="e", padx=12, pady=(4, 12))

    # ------------------------------------------------------------------ Tab 4: TikTok Shortcut
    def _build_tiktok_tab(self, parent) -> None:
        parent.grid_columnconfigure(0, weight=1)
        card = ctk.CTkFrame(
            parent, fg_color=BG_CONSOLE, corner_radius=8, border_width=1, border_color=BORDER_SUBTLE
        )
        card.grid(row=0, column=0, sticky="ew", padx=10, pady=12)
        card.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            card,
            text="TikTok Publishing (Protected Existing Integration)",
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(size=14, weight="bold"),
        ).grid(row=0, column=0, sticky="w", padx=14, pady=(12, 4))
        self._tt_shortcut_lbl = ctk.CTkLabel(
            card,
            text="Checking TikTok status...",
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(size=12),
        )
        self._tt_shortcut_lbl.grid(row=1, column=0, sticky="w", padx=14, pady=(0, 10))
        ctk.CTkButton(
            card,
            text="Open TikTok Queue & Setup Window",
            width=240,
            height=36,
            fg_color=BTN_PINK,
            hover_color=BTN_PINK_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._app._open_tiktok_manager,
        ).grid(row=2, column=0, sticky="w", padx=14, pady=(0, 14))

    # ------------------------------------------------------------------ state refresh & actions
    def refresh_state(self) -> None:
        cfg = self._load_cfg()
        ws = self._workspace()
        statuses = publisher.get_all_platform_statuses(ws, cfg, verify_remote=False)

        for plat, badge in self._plat_badges.items():
            info = statuses[plat]
            if info["connected"]:
                badge.configure(text=f"● {info['label']}", text_color="#34d399")
            else:
                badge.configure(text=f"○ {info['label']}", text_color=TEXT_DIM)

        yt = statuses["youtube"]
        self._yt_status_lbl.configure(
            text=f"YouTube Channel: {yt['label']} ({yt['detail']})",
            text_color="#34d399" if yt["connected"] else TEXT_PRIMARY,
        )
        ig = statuses["instagram"]
        self._ig_status_lbl.configure(
            text=f"Instagram Account: {ig['label']} ({ig['detail']})",
            text_color="#34d399" if ig["connected"] else TEXT_PRIMARY,
        )
        tt = statuses["tiktok"]
        self._tt_shortcut_lbl.configure(
            text=f"Status: {'Connected as ' + tt['label'] if tt['connected'] else 'Not connected'} ({tt['detail']})"
        )

        self._rebuild_queue_rows()

    def _rebuild_queue_rows(self) -> None:
        for child in self._queue_scroll.winfo_children():
            child.destroy()
        snap = publisher.get_multi_queue_snapshot(self._workspace())
        schedule = snap.get("schedule", [])
        yt_h = len(snap.get("history", {}).get("youtube", {}))
        ig_h = len(snap.get("history", {}).get("instagram", {}))
        self._queue_hdr_lbl.configure(
            text=f"YOUTUBE & INSTAGRAM QUEUE ({len(schedule)} item(s)  •  history: YT {yt_h}, IG {ig_h})"
        )
        if not schedule:
            ctk.CTkLabel(
                self._queue_scroll,
                text="Queue is empty. Select YouTube Shorts and/or Instagram Reels above and click Publish / Schedule.",
                text_color=TEXT_DIM,
                font=ctk.CTkFont(size=12),
            ).grid(row=0, column=0, pady=24)
            return

        for idx, entry in enumerate(schedule):
            eid = str(entry.get("id") or "")
            plat = str(entry.get("platform") or "").upper()
            status = str(entry.get("status") or "pending")
            fname = str(entry.get("file") or "")
            when = str(entry.get("scheduled_at") or "")
            err = str(entry.get("last_error") or "")

            row = ctk.CTkFrame(
                self._queue_scroll, fg_color=BG_CARD, corner_radius=6, border_width=1, border_color=BORDER_SUBTLE
            )
            row.grid(row=idx, column=0, sticky="ew", padx=2, pady=3)
            row.grid_columnconfigure(1, weight=1)

            st_color = (
                "#34d399"
                if status in publisher.TERMINAL_PUBLISHED_STATUSES
                else ("#f87171" if status == "failed" else "#60a5fa")
            )
            ctk.CTkLabel(
                row,
                text=f"{plat:<9} {status}",
                text_color=st_color,
                width=195,
                anchor="w",
                font=ctk.CTkFont(family="DejaVu Sans Mono", size=11, weight="bold"),
            ).grid(row=0, column=0, padx=(10, 6), pady=6, sticky="w")

            info_txt = f"{fname}  •  {when}" + (f"\nError: {err[:90]}" if err else "")
            ctk.CTkLabel(
                row,
                text=info_txt,
                text_color=TEXT_PRIMARY if not err else "#fca5a5",
                anchor="w",
                justify="left",
                font=ctk.CTkFont(size=11),
            ).grid(row=0, column=1, sticky="ew", padx=4, pady=6)

            acts = ctk.CTkFrame(row, fg_color="transparent")
            acts.grid(row=0, column=2, sticky="e", padx=8, pady=6)
            if status in ("pending", "failed"):
                ctk.CTkButton(
                    acts,
                    text="Publish Now" if status == "pending" else "Retry",
                    width=84,
                    height=24,
                    fg_color=BTN_TEAL if status == "pending" else BTN_PRIMARY,
                    hover_color=BTN_TEAL_HOVER if status == "pending" else BTN_PRIMARY_HOVER,
                    font=ctk.CTkFont(size=11),
                    command=lambda i=eid, st=status: self._on_entry_action(i, st),
                ).grid(row=0, column=0, padx=(0, 4))
            ctk.CTkButton(
                acts,
                text="Remove",
                width=64,
                height=24,
                fg_color=BTN_SECONDARY,
                hover_color=BTN_SECONDARY_HOVER,
                border_width=1,
                border_color=BORDER_INPUT,
                font=ctk.CTkFont(size=11),
                command=lambda i=eid: self._on_remove_entry(i),
            ).grid(row=0, column=1)

    def _selected_platforms(self) -> list[str]:
        plats: list[str] = []
        if self.use_tiktok_var.get():
            plats.append("tiktok")
        if self.use_youtube_var.get():
            plats.append("youtube")
        if self.use_instagram_var.get():
            plats.append("instagram")
        return plats

    def _run_multi_publish(self, *, dry_run: bool) -> None:
        plats = self._selected_platforms()
        if not plats:
            messagebox.showwarning("No Platforms Selected", "Select at least one platform to publish.", parent=self)
            return
        if self._app._proc is not None:
            messagebox.showwarning("Process Busy", "Another pipeline process is currently running.", parent=self)
            return

        interval_tok = (self.interval_var.get().strip().split() or ["3h"])[0]
        cmd = [
            sys.executable,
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
            f"Started {'dry-run preview' if dry_run else 'multi-platform publish'} for {', '.join(plats)} (see main log).",
            "#60a5fa",
        )

    def _on_clear_failed(self) -> None:
        n = publisher.clear_failed_entries(self._workspace())
        self.refresh_state()
        self._set_feedback(f"Removed {n} failed/cancelled entry/entries from publish_queue.json.", TEXT_MUTED)

    def _on_remove_entry(self, entry_id: str) -> None:
        publisher.remove_queue_entry(self._workspace(), entry_id)
        self.refresh_state()

    def _on_entry_action(self, entry_id: str, status: str) -> None:
        if status == "failed":
            publisher.retry_queue_entry(self._workspace(), entry_id)
            self.refresh_state()
            self._set_feedback(f"Re-queued {entry_id} as pending.", "#60a5fa")
            return
        self._set_feedback(f"Publishing {entry_id} now...", "#60a5fa")
        ws, out, cfg = self._workspace(), self._output(), self._load_cfg()

        def _worker() -> None:
            res = publisher.run_multi_platform_tick(
                ws, cfg, output=out, target_id=entry_id, ignore_schedule_for_target=True
            )

            def _done() -> None:
                if not self.winfo_exists():
                    return
                self.refresh_state()
                if res and res[0]["status"] == "published":
                    self._set_feedback(f"Published {res[0]['file']} ({res[0]['platform']}) ✓", "#34d399")
                elif res:
                    self._set_feedback(f"Failed: {res[0].get('error', 'unknown error')}", "#f87171")

            self.after(0, _done)

        threading.Thread(target=_worker, daemon=True).start()

    # ------------------------------------------------------------------ YouTube actions
    def _on_save_youtube(self) -> None:
        try:
            raw = json.loads(self._config_path.read_text(encoding="utf-8"))
            ycfg = raw.get("youtube") if isinstance(raw.get("youtube"), dict) else {}
            ycfg["client_id"] = self.yt_client_id_var.get().strip()
            ycfg["client_secret"] = self.yt_client_secret_var.get().strip()
            ycfg["redirect_uri"] = self.yt_redirect_var.get().strip() or youtube_pub.DEFAULT_REDIRECT_URI
            ycfg["privacy_status"] = self.yt_privacy_var.get().strip() or "public"
            ycfg["category_id"] = self.yt_category_var.get().strip() or "24"
            ycfg["made_for_kids"] = bool(self.yt_kids_var.get())
            ycfg["append_shorts_tag"] = bool(self.yt_shorts_tag_var.get())
            ycfg["use_native_schedule"] = bool(self.yt_native_sched_var.get())
            ycfg["publish_interval_minutes"] = max(0, int(float(self.yt_interval_var.get().strip() or "180")))
            raw["youtube"] = ycfg
            self._config_path.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        except Exception as exc:
            self._set_feedback(f"Failed saving YouTube settings: {exc}", "#f87171")
            return
        self.refresh_state()
        self._set_feedback("Saved YouTube Shorts settings to config.json ✓", "#34d399")

    def _on_youtube_connect(self) -> None:
        self._on_save_youtube()
        if self._app._proc is not None:
            messagebox.showwarning("Process Busy", "Stop the running process before connecting YouTube.", parent=self)
            return
        cmd = [sys.executable, str(self._main_script), "--youtube-connect", "--config", str(self._config_path)]
        self._app._launch_subprocess(cmd, is_preview=False)
        self._set_feedback("Launched YouTube OAuth 2.0 + PKCE browser flow (check main console).", "#60a5fa")

    def _on_youtube_disconnect(self) -> None:
        if not messagebox.askyesno("Disconnect YouTube", "Remove workspace/youtube_auth.json?", parent=self):
            return
        youtube_pub.disconnect_account(self._workspace(), self._load_cfg())
        self.refresh_state()
        self._set_feedback("Disconnected YouTube account.", TEXT_MUTED)

    # ------------------------------------------------------------------ Instagram actions
    def _on_save_instagram(self) -> None:
        ws = self._workspace()
        try:
            raw = json.loads(self._config_path.read_text(encoding="utf-8"))
            icfg = raw.get("instagram") if isinstance(raw.get("instagram"), dict) else {}
            icfg["api_version"] = self.ig_api_ver_var.get().strip() or instagram_pub.DEFAULT_API_VERSION
            icfg["share_to_feed"] = bool(self.ig_share_feed_var.get())
            icfg["hosting_mode"] = self.ig_hosting_var.get().strip() or "none"
            icfg["s3_endpoint"] = self.ig_s3_endpoint_var.get().strip()
            icfg["s3_region"] = self.ig_s3_region_var.get().strip() or "auto"
            icfg["s3_bucket"] = self.ig_s3_bucket_var.get().strip()
            icfg["public_base_url"] = self.ig_public_url_var.get().strip()
            icfg["cleanup_after_publish"] = bool(self.ig_cleanup_var.get())
            icfg["publish_interval_minutes"] = max(0, int(float(self.ig_interval_var.get().strip() or "180")))
            raw["instagram"] = icfg
            self._config_path.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

            # Secrets go strictly to workspace/instagram_auth.json (0600)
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
            self._set_feedback(f"Failed saving Instagram settings: {exc}", "#f87171")
            return
        self.refresh_state()
        self._set_feedback(
            "Saved Instagram config (config.json) & secrets (workspace/instagram_auth.json 0600) ✓", "#34d399"
        )

    def _on_instagram_verify(self) -> None:
        self._on_save_instagram()
        self._ig_verify_btn.configure(state="disabled", text="Verifying...")
        ws, cfg = self._workspace(), self._load_cfg()

        def _worker() -> None:
            ok, msg = False, ""
            try:
                acc = instagram_pub.get_account_status(ws, cfg, verify_remote=True)
                if acc is None:
                    msg = "Missing IG User ID or Access Token"
                else:
                    ok = True
                    msg = f"Verified Instagram account: {acc.label} ✓"
            except Exception as exc:
                msg = str(exc)

            def _done() -> None:
                if not self.winfo_exists():
                    return
                self._ig_verify_btn.configure(state="normal", text="Verify Connection")
                self.refresh_state()
                self._set_feedback(msg, "#34d399" if ok else "#f87171")

            self.after(0, _done)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_instagram_exchange_token(self) -> None:
        self._on_save_instagram()
        ws, cfg = self._workspace(), self._load_cfg()
        try:
            res = instagram_pub.exchange_long_lived_token(ws, cfg)
            days = int(round(res["expires_in"] / 86400.0))
            self._set_feedback(f"Exchanged for long-lived Meta token (~{days} days) ✓", "#34d399")
        except Exception as exc:
            self._set_feedback(str(exc), "#f87171")

    def _on_instagram_disconnect(self) -> None:
        if not messagebox.askyesno("Disconnect Instagram", "Remove workspace/instagram_auth.json?", parent=self):
            return
        instagram_pub.disconnect_account(self._workspace())
        self.ig_user_id_var.set("")
        self.ig_token_var.set("")
        self.refresh_state()
        self._set_feedback("Disconnected Instagram account.", TEXT_MUTED)
