#!/usr/bin/env python3
"""auto-clipper: download -> transcribe -> find viral clips -> reframe to 9:16 -> burn subtitles + custom covers."""
import argparse
from dataclasses import dataclass
import hashlib
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import buffer_pub
import clip_finder
import config_store
import downloader
import instagram_pub
import llm_client
import profiles
import publisher
import renderer
import scheduler
import tiktok
import transcriber
import youtube_pub
from reframer import LAYOUTS, preview_smart_split, preview_split, resolve_split_boxes

ROOT = Path(__file__).resolve().parent
STEPS = ("download", "transcribe", "find", "render")
BATCH_META_FILENAME = ".batch_meta.json"
URL_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")


@dataclass
class _BatchVideoResult:
    index: int
    label: str
    status: str  # "ok", "skipped", "failed"
    clips_rendered: int = 0
    note: str = ""


def parse_only(text: str | None) -> set[int] | None:
    """'1,3,5-7' -> {1, 3, 5, 6, 7}"""
    if not text:
        return None
    picked: set[int] = set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        lo, _, hi = part.partition("-")
        picked.update(range(int(lo), int(hi or lo) + 1))
    return picked


class _TrackExplicitAction(argparse.Action):
    """Store argument value and record that the user explicitly supplied this flag on the CLI."""

    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, values)
        explicit = getattr(namespace, "_explicit_args", None)
        if explicit is None:
            explicit = set()
            setattr(namespace, "_explicit_args", explicit)
        explicit.add(self.dest)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Turn Twitch/YouTube videos into 1080x1920 subtitled clips.")
    p.add_argument(
        "--url",
        action="append",
        nargs="+",
        metavar="URL_OR_PATH",
        help="Video/VOD URL or local video path (repeatable or space-separated for multi-video batches)",
    )
    p.add_argument(
        "--urls-file",
        metavar="PATH",
        help="Text file containing one URL or local video path per line (blank lines and # comments ignored)",
    )
    p.add_argument(
        "--cookies-from-browser",
        metavar="BROWSER",
        default=None,
        help="Read yt-dlp cookies from a local browser (e.g. chrome, chromium, brave, firefox, edge; "
             "overrides config.json -> download.cookies_from_browser)",
    )
    p.add_argument(
        "--cookies-file",
        metavar="PATH",
        default=None,
        help="Path to a Netscape cookies.txt file for yt-dlp (overrides config.json -> download.cookies_file)",
    )
    p.add_argument(
        "--time-range",
        metavar="START-END",
        default=None,
        help="Download/trim only a partial range, e.g. 00:10:00-00:40:00, 10:00-40:00, or 60-180",
    )
    p.add_argument("--lang", default="en", action=_TrackExplicitAction, help="Transcription language (default: en)")
    p.add_argument("--mode", choices=clip_finder.MODES, default="auto", action=_TrackExplicitAction,
                   help="Clip selection: auto = local audio+text highlight detector, no LLM needed (default); "
                        "hybrid = auto + active Cloud/Local LLM polishes titles/hooks/copy; "
                        "llm = active Cloud/Local LLM (Gemini/Groq/OpenAI-compat/Ollama) picks clips with auto fallback; "
                        "ollama = local Ollama LLM picks the clips; manual = prompt files for Claude Web")
    p.add_argument("--llm-provider", choices=llm_client.PROVIDER_CHOICES, default=None,
                   help="Override LLM provider from config.json (auto, gemini, groq, openai_compat, ollama)")
    p.add_argument("--llm-model", default=None,
                   help="Override model name for the active LLM provider (e.g. gemini-2.5-flash, llama-3.3-70b-versatile)")
    p.add_argument("--llm-status", action="store_true",
                   help="Show resolved LLM provider and configured key sources (never prints secrets) and exit")
    p.add_argument("--llm-test", action="store_true",
                   help="Run a quick connectivity test against the active LLM provider and exit")
    p.add_argument("--max-clips", type=int, default=None,
                   help="In count-mode 'auto': maximum clips allowed (fewer if not enough strong moments). "
                        "In count-mode 'fixed': exact target number of clips "
                        "(default: clips.max_clips in config.json)")
    p.add_argument("--count-mode", choices=clip_finder.COUNT_MODES, default=None,
                   help="Clip count strategy: auto = quality-first upper limit requiring >= --min-score "
                        "(default: clips.count_mode in config.json); "
                        "fixed = exact target number of clips ranked by score")
    p.add_argument("--min-score", type=float, default=None,
                   help="Minimum 1-10 quality score required in --count-mode auto "
                        "(default: clips.auto_min_score in config.json; ignored in fixed mode)")
    p.add_argument("--ai-instructions", type=str, default=None,
                   help="Optional natural-language instructions (EN/IT) for AI clip selection")
    p.add_argument("--min-face-seconds", type=float, default=None,
                   help="Minimum seconds a face must be visible in each clip "
                        "(0 = disabled; also auto-parsed from --ai-instructions)")
    p.add_argument("--face-ref", type=str, default=None,
                   help="Optional comma-separated reference face name(s) or image path(s) "
                        "for identity-specific face-duration filtering")
    p.add_argument("--layout", choices=LAYOUTS, default="smart_face", action=_TrackExplicitAction,
                   help="Reframing layout (smart_split = scene-aware split-screen for streams / reaction videos)")
    p.add_argument("--step", choices=(*STEPS, "cover", "copy", "publish", "all"), default="all",
                   help="Run one step only (default: all; 'cover' regenerates covers; "
                        "'copy' regenerates distinct titles/descriptions/hashtags; "
                        "'publish' uploads/schedules rendered clips to TikTok)")
    p.add_argument("--stop-after-find", action="store_true",
                   help="Run download -> transcribe -> find and pause before render/publish for clip review")
    p.add_argument("--workspace-dir", metavar="PATH", default=None,
                   help="Optional override workspace directory (used e.g. when rendering a specific reviewed batch slot)")
    p.add_argument("--stem-prefix", metavar="PREFIX", default="",
                   help="Optional filename stem prefix for single-workspace render/cover/copy")
    p.add_argument("--split-preset", action=_TrackExplicitAction,
                   help="Webcam preset for split / smart_split (see config.json); "
                        "for smart_split it only hints which corner to look at first")
    p.add_argument("--preview-split", action="store_true",
                   help="Write workspace/split_preview.png + split_preview_safezone.png (+ split_preview_source.png "
                        "with a 0.0-1.0 grid for --layout split; a 3-timestamp contact sheet for --layout smart_split) and exit")
    p.add_argument("--safe-zone", action="store_true",
                   help="With --preview-split, highlight/return the TikTok/Reels/Shorts Safe-Zone & Hook/Subtitle overlay preview")
    p.add_argument("--profile", metavar="SLUG", default=None,
                   help="Apply a saved Creator / Channel Profile from workspace/creator_profiles.json in-memory "
                        "(overrides layout/preset/lang/mode defaults, subtitles, hook banner, watermark, hashtags, and audio)")
    p.add_argument("--list-profiles", action="store_true",
                   help="List all saved Creator / Channel Profiles in workspace/creator_profiles.json and exit")
    p.add_argument("--no-hook-banner", action="store_true",
                   help="Disable the opening visual hook banner during render for this run")
    p.add_argument("--watermark", metavar="TEXT", default=None,
                   help="Override discreet channel watermark text for this run (e.g. '@handle', or '' to disable)")
    p.add_argument("--preview-at", help="Timestamp for --preview-split (HH:MM:SS or seconds; default: middle "
                                        "for split, 3 timestamps inside the selected clip for smart_split)")
    p.add_argument("--only", help="Render/publish only these clip numbers, e.g. 2 or 1,3 or 2-4 "
                                  "(smart_split preview samples the first number)")
    p.add_argument("--no-cover", action="store_true",
                   help="Skip personalized cover image generation and MP4 attached_pic embedding during render")
    p.add_argument("--no-loudnorm", action="store_true",
                   help="Disable EBU R128 loudness normalization during render for this run")
    p.add_argument("--target-lufs", type=float, default=None,
                   help="Override target integrated loudness in LUFS (e.g. -14.0, -16.0)")
    p.add_argument("--cut-silences", action="store_true",
                   help="Enable frame-accurate internal dead-silence jump-cutting during render")
    p.add_argument("--no-cut-silences", action="store_true",
                   help="Disable internal dead-silence jump-cutting even if enabled in config.json")
    p.add_argument("--tiktok-connect", action="store_true",
                   help="Authorize a TikTok account via browser OAuth 2.0 + PKCE and exit")
    p.add_argument("--tiktok-status", action="store_true",
                   help="Show the currently connected TikTok account and exit")
    p.add_argument("--tiktok-disconnect", action="store_true",
                   help="Disconnect the stored TikTok account tokens and exit")
    p.add_argument("--post-tiktok", action="store_true",
                   help="Publish/schedule rendered clips to TikTok automatically after the render step")
    p.add_argument("--publish-every", metavar="INTERVAL",
                   help="Interval between TikTok posts, e.g. 30m, 2h, 6h, 24h or 0 for immediate "
                        "(default: tiktok.publish_interval_minutes in config.json)")
    p.add_argument("--tiktok-mode", choices=tiktok.POST_MODES, default=None,
                   help="TikTok publish mode: direct = Direct Post with caption; inbox = upload draft to TikTok Inbox")
    p.add_argument("--tiktok-privacy", choices=tiktok.PRIVACY_LEVELS, default=None,
                   help="TikTok privacy level for Direct Post (default: tiktok.privacy_level in config.json)")
    p.add_argument("--dry-run-tiktok", action="store_true",
                   help="Preview the TikTok publish schedule, titles, descriptions and hashtags without uploading")
    p.add_argument("--platforms", metavar="LIST", default=None,
                   help="Comma-separated publish platforms: tiktok,youtube,instagram,buffer (or 'all')")
    p.add_argument("--dry-run-publish", action="store_true",
                   help="Preview multi-platform publish schedule & metadata without uploading")
    p.add_argument("--publish-status", action="store_true",
                   help="Show connection and queue status across TikTok, YouTube Shorts, Instagram Reels, and Buffer, then exit")
    p.add_argument("--post-buffer", action="store_true",
                   help="Publish/schedule rendered clips via Buffer API automatically after the render step")
    p.add_argument("--buffer-status", action="store_true",
                   help="Show Buffer API key status and configured organization/channel, then exit")
    p.add_argument("--buffer-test", action="store_true",
                   help="Verify Buffer API key and list connected Buffer organizations and channels, then exit")
    p.add_argument("--buffer-mode", choices=buffer_pub.POST_MODES, default=None,
                   help="Override Buffer post mode for this run (shareNow, addToQueue, customScheduled)")
    p.add_argument("--dry-run-buffer", action="store_true",
                   help="Validate Buffer configuration and preview Buffer publish metadata without uploading")
    p.add_argument("--youtube-connect", action="store_true",
                   help="Authorize a YouTube channel via OAuth 2.0 + PKCE (workspace/youtube_auth.json) and exit")
    p.add_argument("--youtube-status", action="store_true",
                   help="Show connected YouTube channel status and exit")
    p.add_argument("--youtube-disconnect", action="store_true",
                   help="Disconnect YouTube OAuth tokens (remove workspace/youtube_auth.json) and exit")
    p.add_argument("--instagram-status", action="store_true",
                   help="Show configured Instagram Reels account & hosting bridge status and exit")
    p.add_argument("--instagram-disconnect", action="store_true",
                   help="Remove stored Instagram & S3/R2 credentials (workspace/instagram_auth.json) and exit")
    p.add_argument("--blocking-publish", action="store_true",
                   help="Keep foreground time.sleep() loop for TikTok scheduled posts instead of non-blocking background queue")
    p.add_argument("--queue-tick", action="store_true",
                   help="Process at most 1 due pending clip in workspace/tiktok_queue.json and exit (background worker entry)")
    p.add_argument("--queue-publish-now", metavar="ITEM_ID",
                   help="Immediately upload a specific queued item ID from workspace/tiktok_queue.json and exit")
    p.add_argument("--queue-status", action="store_true",
                   help="Show persistent TikTok publish queue, history, and systemd --user timer status, then exit")
    p.add_argument("--queue-clear-failed", action="store_true",
                   help="Remove failed/cancelled entries from workspace/tiktok_queue.json and exit")
    p.add_argument("--install-scheduler", action="store_true",
                   help="Install and enable the Linux systemd --user background timer (auto-clipper-scheduler.timer) and exit")
    p.add_argument("--uninstall-scheduler", action="store_true",
                   help="Disable and remove the Linux systemd --user background timer and exit")
    p.add_argument("--clean-cache", action="store_true",
                   help="Delete heavy batch media caches (source.mp4, audio.wav, temp_clip_*.mp4) safely and exit")
    p.add_argument("--force", action="store_true",
                   help="Redo steps even if their output already exists (with --step find: regenerate clips.json)")
    p.add_argument("--config", default=str(ROOT / "config.json"), help="Path to config.json")
    return p


def collect_video_sources(args: argparse.Namespace, parser: argparse.ArgumentParser) -> list[str]:
    """Flatten --url and --urls-file entries, stripping comments/blanks and deduplicating in order."""
    raw_entries: list[str] = []
    for group in args.url or []:
        if isinstance(group, (list, tuple)):
            raw_entries.extend(group)
        elif isinstance(group, str):
            raw_entries.append(group)

    if args.urls_file:
        uf_path = Path(args.urls_file).expanduser()
        if not uf_path.is_file():
            parser.error(f"--urls-file not found: {uf_path}")
        try:
            lines = uf_path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            parser.error(f"could not read --urls-file {uf_path}: {exc}")
        for line in lines:
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                raw_entries.append(stripped)

    deduped: list[str] = []
    seen: set[str] = set()
    duplicates = 0
    for item in raw_entries:
        cleaned = item.strip()
        if not cleaned or cleaned.startswith("#"):
            continue
        if cleaned in seen:
            duplicates += 1
            continue
        seen.add(cleaned)
        deduped.append(cleaned)
    if duplicates:
        print(f"[main] removed {duplicates} duplicate video entry/entries from queue")
    return deduped


def batch_video_slot(root_workspace: Path, source_entry: str, batch_index: int) -> tuple[Path, str, str]:
    """Return (per_video_workspace, collision_free_stem_prefix, human_label) for a batch item."""
    local = Path(source_entry).expanduser()
    is_url = bool(URL_SCHEME_RE.match(source_entry)) and not local.is_file()

    if not is_url:
        norm_key = str(local.resolve()) if local.exists() else str(local)
        short_hash = hashlib.sha1(norm_key.encode("utf-8")).hexdigest()[:8]
        clean_stem = re.sub(r"[^a-zA-Z0-9]+", "_", local.stem).strip("_").lower()[:18] or "video"
        safe_tag = re.sub(r"[^a-zA-Z0-9]+", "", clean_stem)[:12] or short_hash[:6]
        folder_key = f"local_{clean_stem}_{short_hash}"
        label = local.name or source_entry
    else:
        short_hash = hashlib.sha1(source_entry.encode("utf-8")).hexdigest()[:8]
        parsed = urlparse(source_entry)
        host = (parsed.hostname or "").lower().removeprefix("www.")
        qs = parse_qs(parsed.query)

        yt_match = re.search(r"(?:youtu\.be/|youtube\.com/(?:shorts|live|embed)/)([A-Za-z0-9_-]{11})", source_entry)
        yt_id = (qs.get("v", [""])[0] if "youtube.com" in host else "") or (yt_match.group(1) if yt_match else "")
        tw_vod = re.search(r"twitch\.tv/videos/(\d+)", source_entry)
        tw_clip = re.search(r"(?:twitch\.tv/[^/]+/clip/|clips\.twitch\.tv/)([A-Za-z0-9_-]+)", source_entry)

        if yt_id and re.fullmatch(r"[A-Za-z0-9_-]{6,16}", yt_id):
            safe_tag = re.sub(r"[^a-zA-Z0-9]+", "", yt_id)[:12] or short_hash[:6]
            folder_key = f"yt_{yt_id}_{short_hash[:6]}"
        elif tw_vod:
            vod_id = tw_vod.group(1)
            safe_tag = f"tw{vod_id}"[:12]
            folder_key = f"tw_{vod_id}_{short_hash[:6]}"
        elif tw_clip:
            clip_slug = tw_clip.group(1)[:16]
            safe_tag = re.sub(r"[^a-zA-Z0-9]+", "", clip_slug)[:12] or short_hash[:6]
            folder_key = f"twclip_{clip_slug}_{short_hash[:6]}"
        else:
            host_tag = re.sub(r"[^a-zA-Z0-9]+", "", host.split(".")[0])[:8]
            path_tag = re.sub(r"[^a-zA-Z0-9]+", "", Path(parsed.path).stem)[:10]
            safe_tag = (path_tag or host_tag or short_hash[:6])[:12]
            folder_key = f"url_{safe_tag.lower()}_{short_hash}"
        label = source_entry

    video_ws = root_workspace / "batch" / folder_key
    stem_prefix = f"v{batch_index:02d}_{safe_tag}"
    return video_ws, stem_prefix, label


def _write_batch_meta(video_ws: Path, source_entry: str, label: str, stem_prefix: str, batch_index: int) -> None:
    video_ws.mkdir(parents=True, exist_ok=True)
    meta = {
        "source": source_entry,
        "label": label,
        "stem_prefix": stem_prefix,
        "batch_index": batch_index,
    }
    try:
        (video_ws / BATCH_META_FILENAME).write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


def preview_window(args: argparse.Namespace, workspace: Path, cfg: dict) -> tuple[float, float] | None:
    """(start, end) seconds of the clip the smart_split preview should sample, or None for the whole video."""
    clips_path, transcript = workspace / "clips.json", workspace / "transcript.txt"
    if not (clips_path.exists() and transcript.exists()):
        return None
    try:
        clips = clip_finder.read_clips(clips_path, clip_finder.load_segments(transcript), cfg["clips"])
    except (ValueError, OSError) as exc:
        print(f"[main] could not read clips.json ({exc}); sampling the whole video instead")
        return None
    only = parse_only(args.only)
    n = min(only) if only else 1
    if not 1 <= n <= len(clips):
        raise ValueError(f"--only {n} is out of range: clips.json has {len(clips)} clip(s)")
    print(f"[main] smart_split preview samples clip {n}: {clips[n - 1]['title']}")
    return clip_finder.clip_bounds(clips[n - 1], cfg)


def run(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    cfg_path = Path(args.config).expanduser()
    if not cfg_path.is_absolute():
        cfg_path = ROOT / cfg_path
    cfg = config_store.load_effective_config(cfg_path)
    ws_raw = Path(args.workspace_dir).expanduser() if args.workspace_dir else Path(cfg["paths"]["workspace"]).expanduser()
    out_raw = Path(cfg["paths"]["output"]).expanduser()
    workspace = ws_raw if ws_raw.is_absolute() else (ROOT / ws_raw)
    root_ws_raw = Path(cfg["paths"]["workspace"]).expanduser()
    root_workspace = root_ws_raw if root_ws_raw.is_absolute() else (ROOT / root_ws_raw)
    output = out_raw if out_raw.is_absolute() else (ROOT / out_raw)
    workspace.mkdir(parents=True, exist_ok=True)
    source = workspace / "source.mp4"

    if args.list_profiles:
        saved_profs = profiles.list_profiles(root_workspace)
        active_slug = profiles.get_active_profile_slug(root_workspace)
        if not saved_profs:
            print(f"[profiles] no creator profiles saved in {profiles.profiles_path(root_workspace)}")
        else:
            print(f"[profiles] {len(saved_profs)} saved creator profile(s):")
            for pr in saved_profs:
                mark = "*" if pr["slug"] == active_slug else " "
                wm = pr.get("branding", {}).get("watermark") or "(none)"
                hk = "on" if pr.get("hook_banner", {}).get("enabled", True) else "off"
                print(
                    f"  {mark} {pr['slug']:<20} {pr['name']:<24} "
                    f"layout={pr['layout']} preset={pr['split_preset']} lang={pr['lang']} hook={hk} wm={wm}"
                )
        return 0

    # Apply Creator / Channel Profile overlay strictly in-memory (never mutates config.json or credentials)
    explicit_args: set[str] = set(getattr(args, "_explicit_args", set()))
    if args.profile:
        prof = profiles.get_profile(root_workspace, args.profile)
        if prof is None:
            avail = ", ".join(p["slug"] for p in profiles.list_profiles(root_workspace)) or "none"
            parser.error(f"unknown --profile {args.profile!r} (available: {avail})")
        cfg = profiles.apply_profile_to_config(cfg, prof)
        if "layout" not in explicit_args:
            args.layout = prof["layout"]
        if "split_preset" not in explicit_args and prof.get("split_preset"):
            args.split_preset = prof["split_preset"]
        if "lang" not in explicit_args and prof.get("lang"):
            args.lang = prof["lang"]
        if "mode" not in explicit_args and prof.get("mode"):
            args.mode = prof["mode"]
        print(
            f"[profiles] applied profile '{prof['name']}' ({prof['slug']}): "
            f"layout={args.layout}, preset={args.split_preset or cfg['reframe']['split']['preset']}, "
            f"hook={'on' if cfg.get('hook_banner', {}).get('enabled', True) else 'off'}, "
            f"watermark={cfg.get('branding', {}).get('watermark') or 'off'}"
        )

    # Apply CLI hook banner & watermark overrides in-memory only
    if args.no_hook_banner:
        cfg.setdefault("hook_banner", {})["enabled"] = False
    if args.watermark is not None:
        cfg.setdefault("branding", {})["watermark"] = args.watermark.strip()

    # Apply CLI audio mastering overrides in-memory only (never mutates config.json)
    if args.no_loudnorm:
        cfg.setdefault("audio", {})["normalize"] = False
    if args.target_lufs is not None:
        cfg.setdefault("audio", {})["target_lufs"] = float(args.target_lufs)
    if args.cut_silences and args.no_cut_silences:
        parser.error("Cannot combine --cut-silences with --no-cut-silences")
    if args.cut_silences:
        cfg.setdefault("audio", {})["cut_silences"] = True
    elif args.no_cut_silences:
        cfg.setdefault("audio", {})["cut_silences"] = False

    # Apply CLI LLM overrides in-memory only (never mutates config.json)
    if args.llm_provider:
        cfg.setdefault("llm", {})["provider"] = args.llm_provider
    if args.llm_model:
        eff_prov = (args.llm_provider or cfg.get("llm", {}).get("provider") or "auto").strip().lower()
        if eff_prov == "ollama":
            cfg.setdefault("ollama", {})["model"] = args.llm_model
        elif eff_prov == "gemini":
            cfg.setdefault("llm", {})["gemini_model"] = args.llm_model
        elif eff_prov == "groq":
            cfg.setdefault("llm", {})["groq_model"] = args.llm_model
        elif eff_prov == "openai_compat":
            cfg.setdefault("llm", {})["openai_model"] = args.llm_model
        else:
            probe = llm_client.resolve_provider(cfg, root_workspace, check_ollama=False)
            if probe is not None and probe.provider == "gemini":
                cfg.setdefault("llm", {})["gemini_model"] = args.llm_model
            elif probe is not None and probe.provider == "groq":
                cfg.setdefault("llm", {})["groq_model"] = args.llm_model
            elif probe is not None and probe.provider == "openai_compat":
                cfg.setdefault("llm", {})["openai_model"] = args.llm_model
            else:
                cfg.setdefault("ollama", {})["model"] = args.llm_model

    if args.llm_status:
        lcfg = llm_client.llm_cfg(cfg)
        resolved = llm_client.resolve_provider(cfg, root_workspace, check_ollama=True, ollama_timeout=2.0)
        print(f"[llm] configured provider: {lcfg.get('provider', 'auto')}")
        print(f"[llm] active resolved:     {resolved.label if resolved else 'none (local offline fallback)'}")
        for prov in llm_client.CLOUD_PROVIDERS:
            src = llm_client.key_status(root_workspace, prov)
            m_key = {"gemini": "gemini_model", "groq": "groq_model", "openai_compat": "openai_model"}[prov]
            print(f"[llm]   {prov:<14} model={lcfg.get(m_key)}  key={src}")
        print(f"[llm]   {'ollama':<14} model={cfg.get('ollama', {}).get('model')}  url={cfg.get('ollama', {}).get('url')}")
        return 0

    if args.llm_test:
        ok, msg = llm_client.test_connection(
            cfg, root_workspace, provider=args.llm_provider, model=args.llm_model
        )
        print(f"[llm] {msg}")
        return 0 if ok else 1

    max_clips = args.max_clips if args.max_clips is not None else int(cfg["clips"].get("max_clips", 8))
    if max_clips < 1:
        parser.error("--max-clips must be at least 1")
    if args.min_score is not None and not (1.0 <= args.min_score <= 10.0):
        parser.error("--min-score must be between 1.0 and 10.0")
    if args.min_face_seconds is not None and args.min_face_seconds < 0.0:
        parser.error("--min-face-seconds must be >= 0")
    count_mode, min_score = clip_finder.resolve_count_settings(cfg, args.count_mode, args.min_score)
    ai_instructions = (
        args.ai_instructions
        if args.ai_instructions is not None
        else str(cfg.get("clips", {}).get("ai_instructions", "") or "")
    ).strip()
    min_face_seconds = max(
        0.0,
        float(
            args.min_face_seconds
            if args.min_face_seconds is not None
            else (cfg.get("clips", {}).get("min_face_seconds", 0.0) or 0.0)
        ),
    )
    face_refs = [s.strip() for s in args.face_ref.split(",") if s.strip()] if args.face_ref else []

    if args.tiktok_disconnect:
        if not tiktok.disconnect_account(root_workspace, cfg):
            print("[tiktok] no connected TikTok account found")
        return 0

    if args.tiktok_status:
        acc = tiktok.get_account_status(root_workspace, cfg, verify_remote=True)
        if acc is None:
            print("[tiktok] status: not connected (run --tiktok-connect to link an account)")
        else:
            priv = ", ".join(acc.privacy_options) or "unknown"
            print(f"[tiktok] status: connected as {acc.label} (open_id={acc.open_id[:12]}..., privacy={priv})")
        return 0

    if args.tiktok_connect:
        tiktok.connect_account(root_workspace, cfg)
        return 0

    if args.youtube_disconnect:
        if not youtube_pub.disconnect_account(root_workspace, cfg):
            print("[youtube] no connected YouTube account found")
        return 0

    if args.youtube_status:
        acc = youtube_pub.get_account_status(root_workspace, cfg, verify_remote=True)
        if acc is None:
            print("[youtube] status: not connected (run --youtube-connect to link a channel)")
        else:
            print(f"[youtube] status: connected as {acc.label} (channel_id={acc.channel_id or 'unknown'})")
        return 0

    if args.youtube_connect:
        youtube_pub.connect_account(root_workspace, cfg)
        return 0

    if args.instagram_disconnect:
        if not instagram_pub.disconnect_account(root_workspace):
            print("[instagram] no stored Instagram credentials found")
        return 0

    if args.instagram_status:
        acc = instagram_pub.get_account_status(root_workspace, cfg, verify_remote=False)
        if acc is None:
            print("[instagram] status: not configured (set credentials via GUI Multi-Platform Setup)")
        else:
            print(f"[instagram] status: configured as {acc.label} (hosting_mode={acc.hosting_mode})")
        return 0

    if args.buffer_mode:
        cfg.setdefault("buffer", {})["post_mode"] = args.buffer_mode

    if args.buffer_status:
        st = buffer_pub.get_status(root_workspace, cfg)
        key_info = f"configured ({st['api_key_hint']}, source={st['key_source']})" if st["has_api_key"] else "not set"
        print(f"[buffer] API key         : {key_info}")
        print(f"[buffer] enabled         : {st['enabled']}")
        print(f"[buffer] organization_id : {st['organization_id'] or '(not set)'}")
        print(f"[buffer] channel_id      : {st['channel_id'] or '(not set)'}")
        print(f"[buffer] post_mode       : {st['post_mode']}")
        return 0

    if args.buffer_test:
        res = buffer_pub.test_connection(cfg, root_workspace)
        if not res.get("ok"):
            print(f"[buffer] connection test FAILED: {res.get('error') or 'unknown error'}")
            return 1
        orgs = res.get("organizations") or []
        channels = res.get("channels") or []
        print(f"[buffer] connection OK: {len(orgs)} organization(s), {len(channels)} channel(s)")
        for org in orgs:
            print(f"  Organization: {org.get('name') or '(unnamed)'}  id={org.get('id')}")
        for ch in channels:
            tt_tag = " [TikTok]" if ch.get("is_tiktok") else ""
            flags = []
            if ch.get("is_disconnected"):
                flags.append("disconnected")
            if ch.get("is_locked"):
                flags.append("locked")
            if ch.get("is_queue_paused"):
                flags.append("queue_paused")
            flag_str = f" ({', '.join(flags)})" if flags else ""
            label = ch.get("display_name") or ch.get("name") or ch.get("id")
            print(
                f"  Channel: {label}{tt_tag}{flag_str}  service={ch.get('service')}  "
                f"channel_id={ch.get('id')}  org_id={ch.get('organization_id')}"
            )
        return 0

    if args.publish_status:
        publisher.print_publish_status(root_workspace, cfg, output=output, verify_remote=False)
        return 0

    if args.install_scheduler:
        scheduler.install_systemd_scheduler(project_root=ROOT, config_path=cfg_path)
        return 0

    if args.uninstall_scheduler:
        scheduler.uninstall_systemd_scheduler()
        return 0

    if args.clean_cache:
        cleaned, freed_b, names = scheduler.clean_batch_media_caches(root_workspace, cfg, output=output, manual=True)
        freed_mb = freed_b / (1024 * 1024)
        if cleaned or freed_b > 0:
            detail = f" ({', '.join(names)})" if names else ""
            print(
                f"[scheduler] cleaned heavy media cache in {cleaned} batch folder(s){detail} — "
                f"reclaimed {freed_mb:.1f} MB (transcripts, output/, and TikTok state preserved)"
            )
        else:
            print("[scheduler] no heavy batch media cache files found to clean")
        return 0

    if args.queue_clear_failed:
        removed_tt = scheduler.clear_failed_entries(root_workspace, cfg, output=output)
        removed_mp = publisher.clear_failed_entries(root_workspace)
        print(
            f"[scheduler] removed {removed_tt} failed/cancelled entry/entries from {tiktok.QUEUE_FILENAME} "
            f"and {removed_mp} from {publisher.MULTI_QUEUE_FILENAME}"
        )
        return 0

    if args.queue_status:
        scheduler.print_queue_status(root_workspace, cfg, output=output)
        publisher.print_publish_status(root_workspace, cfg, output=output, verify_remote=False)
        return 0

    if args.queue_publish_now:
        tid = args.queue_publish_now.strip()
        if tid.startswith(("yt_", "ig_", "buf_")):
            mp_res = publisher.run_multi_platform_tick(
                root_workspace, cfg, output=output, target_id=tid, ignore_schedule_for_target=True
            )
            return 1 if any(r.get("status") == "failed" for r in mp_res) else 0
        res = scheduler.run_queue_tick(
            root_workspace,
            cfg,
            output=output,
            target_id=tid,
            ignore_schedule_for_target=True,
        )
        return 1 if res.status == "failed" else 0

    if args.queue_tick:
        res = scheduler.run_queue_tick(root_workspace, cfg, output=output)
        mp_res = publisher.run_multi_platform_tick(root_workspace, cfg, output=output)
        mp_failed = any(r.get("status") == "failed" for r in mp_res)
        return 1 if (res.status == "failed" or mp_failed) else 0

    publish_interval: float | None = None
    if args.publish_every is not None:
        publish_interval = tiktok.parse_interval_minutes(args.publish_every)

    if args.layout in ("split", "smart_split") or args.preview_split:
        resolve_split_boxes(cfg, args.split_preset)  # fail fast on an unknown preset

    urls = collect_video_sources(args, parser)
    is_batch = len(urls) >= 2
    download_kwargs = _resolve_download_kwargs(args, cfg)

    if args.preview_split:
        if is_batch:
            first_url = urls[0]
            preview_ws, _, first_label = batch_video_slot(workspace, first_url, 1)
            print(f"[main] batch --preview-split: previewing first video (1/{len(urls)}): {first_label}")
            preview_src = preview_ws / "source.mp4"
            if args.force or not preview_src.exists():
                downloader.download_video(first_url, preview_ws, args.force, **download_kwargs)
        else:
            single_url = urls[0] if urls else None
            preview_ws = workspace
            preview_src = source
            if single_url and (args.force or not preview_src.exists()):
                downloader.download_video(single_url, workspace, args.force, **download_kwargs)
        if not preview_src.exists():
            parser.error("--preview-split needs workspace/source.mp4 (pass --url once to download it)")
        at = clip_finder.parse_hms(args.preview_at) if args.preview_at else None
        if args.layout == "smart_split":
            window = None if at is not None else preview_window(args, preview_ws, cfg)
            preview_smart_split(preview_src, workspace, cfg, args.split_preset, window, at, safe_zone=args.safe_zone)
        else:
            preview_split(preview_src, workspace, cfg, args.split_preset, at, safe_zone=args.safe_zone)
        return 0

    if args.stop_after_find and args.step == "all":
        steps: tuple[str, ...] = ("download", "transcribe", "find")
    else:
        steps = STEPS if args.step == "all" else (args.step,)
    only = parse_only(args.only)

    target_platforms = _resolve_target_platforms(args, steps)
    use_multi_publish = bool(target_platforms or args.dry_run_publish or args.dry_run_buffer)
    if args.dry_run_publish and not target_platforms:
        target_platforms = list(publisher.PLATFORMS)

    want_publish = (
        not args.stop_after_find
        and (
            "publish" in steps
            or args.post_tiktok
            or args.post_buffer
            or args.dry_run_tiktok
            or args.dry_run_buffer
            or use_multi_publish
            or ("render" in steps and bool(cfg.get("tiktok", {}).get("auto_post_after_render", False)))
        )
    )
    need_tiktok_preflight = (
        want_publish
        and not args.dry_run_tiktok
        and not args.dry_run_publish
        and not args.dry_run_buffer
        and (not use_multi_publish or "tiktok" in target_platforms)
    )
    if need_tiktok_preflight:
        acc = tiktok.preflight_publish(root_workspace, cfg, refresh=True)
        print(f"[tiktok] preflight OK: connected as {acc.label}")

    if is_batch:
        return _run_batch(
            urls=urls,
            args=args,
            cfg=cfg,
            workspace=workspace,
            output=output,
            steps=steps,
            only=only,
            max_clips=max_clips,
            count_mode=count_mode,
            min_score=min_score,
            ai_instructions=ai_instructions,
            min_face_seconds=min_face_seconds,
            face_refs=face_refs,
            want_publish=want_publish,
            publish_interval=publish_interval,
            download_kwargs=download_kwargs,
        )

    single_url = urls[0] if urls else None
    if "download" in steps:
        if single_url:
            clips_json = workspace / "clips.json"
            if (args.force or not source.exists()) and clips_json.exists():  # a new download invalidates the old clip list
                clips_json.replace(workspace / "clips.previous.json")
                clip_finder.clear_clips_meta(workspace)
                print("[main] moved the old clips.json to clips.previous.json")
            downloader.run(single_url, workspace, args.force, **download_kwargs)
        elif source.exists():
            print("[main] no --url given, reusing workspace/source.mp4")
            downloader.extract_audio(source, workspace / "audio.wav", args.force)
        else:
            parser.error("--url is required because workspace/source.mp4 does not exist yet")

    if "transcribe" in steps:
        transcriber.transcribe(workspace, cfg["whisper"], args.lang, args.force)

    if "find" in steps:
        if args.min_score is not None and count_mode == "fixed":
            print("[main] note: --min-score is ignored when --count-mode is 'fixed'")
        clips = clip_finder.find_clips(
            workspace,
            cfg,
            args.mode,
            args.force,
            max_clips,
            lang=args.lang,
            count_mode=count_mode,
            min_score=min_score,
            ai_instructions=ai_instructions,
            min_face_seconds=min_face_seconds,
            face_refs=face_refs,
        )
        if clips is None:  # manual mode, still waiting for the pasted JSON
            if "render" in steps:
                print("[main] stopping before render: save clips.json first, then run --step render")
            return 0
        if len(clips) == 0:  # count_mode='auto' found 0 clips meeting min_score
            if "render" in steps or want_publish:
                print(
                    f"[main] 0 clips met the quality bar (min_score={min_score:.1f}) — "
                    "skipping render and publish"
                )
            return 0

    rendered_mp4s: list[Path] | None = None
    stem_prefix = (args.stem_prefix or "").strip()
    if "render" in steps:
        if (
            "find" not in steps
            and (
                args.max_clips is not None
                or args.count_mode is not None
                or args.min_score is not None
                or args.ai_instructions is not None
                or args.min_face_seconds is not None
                or args.face_ref is not None
            )
            and not only
            and clip_finder.clips_need_refresh(
                workspace,
                cfg,
                args.mode,
                max_clips,
                count_mode=count_mode,
                min_score=min_score,
                ai_instructions=ai_instructions,
                min_face_seconds=min_face_seconds,
                face_refs=face_refs,
            )
        ):
            refreshed = clip_finder.find_clips(
                workspace,
                cfg,
                args.mode,
                args.force,
                max_clips,
                lang=args.lang,
                count_mode=count_mode,
                min_score=min_score,
                ai_instructions=ai_instructions,
                min_face_seconds=min_face_seconds,
                face_refs=face_refs,
            )
            if refreshed is not None and len(refreshed) == 0:
                print(
                    f"[main] 0 clips met the quality bar (min_score={min_score:.1f}) — "
                    "skipping render and publish"
                )
                return 0
        make_covers = None if not args.no_cover else False
        render_cap = args.max_clips if not only else None
        done, failed = renderer.render_all(workspace, output, cfg, args.layout, args.split_preset,
                                           only, make_covers=make_covers, max_clips=render_cap, lang=args.lang,
                                           stem_prefix=stem_prefix)
        rendered_mp4s = done
        print(f"\n[main] rendered {len(done)} clip(s) into {output}/")
        for path in done:
            print(f"        {path.name}")
        if failed:
            print(f"[main] {len(failed)} clip(s) failed: {', '.join(failed)}")
            return 1

    if "cover" in steps:
        render_cap = args.max_clips if not only else None
        done, failed = renderer.render_covers(workspace, output, cfg, args.layout, args.split_preset,
                                              only, max_clips=render_cap, stem_prefix=stem_prefix)
        print(f"\n[main] generated {len(done)} cover(s) into {output}/")
        for path in done:
            print(f"        {path.name}")
        if failed:
            print(f"[main] {len(failed)} cover(s) failed: {', '.join(failed)}")
            return 1

    if "copy" in steps:
        render_cap = args.max_clips if not only else None
        written = renderer.render_post_copy(
            workspace, output, cfg, only=only, max_clips=render_cap, lang=args.lang, stem_prefix=stem_prefix
        )
        print(f"\n[main] updated post copy (title, description, hashtags) for {len(written)} clip(s) in {output}/")

    if want_publish:
        if rendered_mp4s is not None and not rendered_mp4s:
            print("\n[main] no enabled clips were rendered — skipping TikTok publish")
            return 0
        render_cap = args.max_clips if not only else None
        ok = _execute_publish(
            args=args,
            workspace=root_workspace,
            output=output,
            cfg=cfg,
            publish_interval=publish_interval,
            only=only,
            max_clips=render_cap,
            mp4_paths=rendered_mp4s,
            label_noun="clip(s)",
        )
        if not ok:
            return 1
    return 0


def _resolve_target_platforms(args: argparse.Namespace, steps: tuple[str, ...] = ()) -> list[str]:
    plats = publisher.parse_platforms(args.platforms) if args.platforms else []
    if args.post_buffer and "buffer" not in plats:
        plats.append("buffer")
    if args.dry_run_buffer and "buffer" not in plats:
        plats.append("buffer")
    if args.buffer_mode and "publish" in steps and not plats:
        plats.append("buffer")
    if args.post_tiktok and plats and "tiktok" not in plats:
        plats.append("tiktok")
    return plats


def _execute_publish(
    *,
    args: argparse.Namespace,
    workspace: Path,
    output: Path,
    cfg: dict,
    publish_interval: float | None,
    only: set[int] | None = None,
    max_clips: int | None = None,
    mp4_paths: list[Path] | None = None,
    batch_sources: list[tuple[Path, str]] | None = None,
    label_noun: str = "clip(s)",
) -> bool:
    """Enqueue clips into persistent background queue (+ immediate tick if due) or block if --blocking-publish."""
    steps_hint = STEPS if args.step == "all" else (args.step,)
    target_plats = _resolve_target_platforms(args, steps_hint)
    if target_plats or args.dry_run_publish or args.dry_run_buffer:
        plats = target_plats if target_plats else list(publisher.PLATFORMS)
        summary = publisher.publish_multi_platform(
            workspace,
            output,
            cfg,
            platforms=plats,
            interval_minutes=publish_interval,
            only=only,
            max_clips=max_clips,
            force=args.force,
            dry_run=bool(args.dry_run_publish or args.dry_run_tiktok or args.dry_run_buffer),
            lang=args.lang,
            mp4_paths=mp4_paths,
            batch_sources=batch_sources,
            tiktok_mode=args.tiktok_mode,
            tiktok_privacy=args.tiktok_privacy,
            buffer_mode=args.buffer_mode,
            blocking=bool(args.blocking_publish),
        )
        return not any(info.get("failed", 0) > 0 for info in summary.values())

    if args.dry_run_tiktok:
        entries, _ = tiktok.enqueue_clips(
            workspace,
            output,
            cfg,
            interval_minutes=publish_interval,
            only=only,
            max_clips=max_clips,
            post_mode=args.tiktok_mode,
            privacy_level=args.tiktok_privacy,
            force=args.force,
            dry_run=True,
            lang=args.lang,
            mp4_paths=mp4_paths,
            batch_sources=batch_sources,
        )
        print(f"\n[main] scheduled (dry-run) {len(entries)} {label_noun} on TikTok")
        return True

    if args.blocking_publish:
        published, pub_failed = tiktok.publish_clips(
            workspace,
            output,
            cfg,
            interval_minutes=publish_interval,
            only=only,
            max_clips=max_clips,
            post_mode=args.tiktok_mode,
            privacy_level=args.tiktok_privacy,
            force=args.force,
            dry_run=False,
            lang=args.lang,
            mp4_paths=mp4_paths,
            batch_sources=batch_sources,
        )
        print(f"\n[main] published {len(published)} {label_noun} on TikTok")
        if pub_failed:
            print(f"[main] {len(pub_failed)} clip(s) failed to publish: {', '.join(pub_failed)}")
            return False
        return True

    entries, _ = tiktok.enqueue_clips(
        workspace,
        output,
        cfg,
        interval_minutes=publish_interval,
        only=only,
        max_clips=max_clips,
        post_mode=args.tiktok_mode,
        privacy_level=args.tiktok_privacy,
        force=args.force,
        dry_run=False,
        lang=args.lang,
        mp4_paths=mp4_paths,
        batch_sources=batch_sources,
    )
    print(f"\n[main] enqueued {len(entries)} {label_noun} into persistent TikTok queue")
    now = time.time()
    has_due_now = any(float(e.get("scheduled_epoch", 0)) <= now + 2.0 for e in entries)
    has_future = any(float(e.get("scheduled_epoch", 0)) > now + 2.0 for e in entries)

    ok = True
    if has_due_now:
        tick_res = scheduler.run_queue_tick(workspace, cfg, output=output)
        if tick_res.status == "failed":
            ok = False

    if has_future:
        sys_st = scheduler.get_systemd_scheduler_status()
        if sys_st["active"]:
            print(
                f"[main] remaining scheduled clip(s) will be published automatically in the background "
                f"by {scheduler.SYSTEMD_TIMER_NAME}"
            )
        else:
            print(
                "[main] note: background systemd timer is currently inactive — run "
                "'./venv/bin/python main.py --install-scheduler' (or enable it in GUI -> TikTok Setup) "
                "so future queued clips publish automatically"
            )
    return ok


def _resolve_download_kwargs(args: argparse.Namespace, cfg: dict) -> dict:
    """Resolve cookies and optional time-range settings from CLI flags and config.json -> download."""
    dcfg = cfg.get("download") if isinstance(cfg.get("download"), dict) else {}
    browser = (
        args.cookies_from_browser
        if args.cookies_from_browser is not None
        else str(dcfg.get("cookies_from_browser") or "").strip()
    )
    cookies_file = (
        args.cookies_file
        if args.cookies_file is not None
        else str(dcfg.get("cookies_file") or "").strip()
    )
    time_range = downloader.parse_time_range(args.time_range) if args.time_range else None
    return {
        "cookies_from_browser": browser or None,
        "cookies_file": cookies_file or None,
        "time_range": time_range,
        "force_keyframes_at_cuts": bool(dcfg.get("force_keyframes_at_cuts", False)),
    }


def _run_batch(
    *,
    urls: list[str],
    args: argparse.Namespace,
    cfg: dict,
    workspace: Path,
    output: Path,
    steps: tuple[str, ...],
    only: set[int] | None,
    max_clips: int,
    count_mode: str,
    min_score: float,
    want_publish: bool,
    publish_interval: float | None,
    download_kwargs: dict | None = None,
    ai_instructions: str = "",
    min_face_seconds: float = 0.0,
    face_refs: list[str] | None = None,
) -> int:
    """Process 2+ videos in isolated workspace/batch/<key>/ folders with collision-free output stems."""
    total = len(urls)
    print(
        f"[main] starting multi-video batch: {total} videos "
        f"(mode={args.mode}, count_mode={count_mode}, max_clips={max_clips}/video)"
    )
    if "find" in steps and args.min_score is not None and count_mode == "fixed":
        print("[main] note: --min-score is ignored when --count-mode is 'fixed'")

    slots = [batch_video_slot(workspace, u, idx) for idx, u in enumerate(urls, 1)]
    batch_sources = [(v_ws, prefix) for v_ws, prefix, _ in slots]
    results: list[_BatchVideoResult] = []
    all_rendered_mp4s: list[Path] = []
    any_error = False

    non_publish_steps = tuple(s for s in steps if s != "publish")
    make_covers = None if not args.no_cover else False
    render_cap = args.max_clips if not only else None

    if non_publish_steps:
        for idx, (url, (video_ws, stem_prefix, label)) in enumerate(zip(urls, slots), 1):
            print(f"\n========== [batch {idx}/{total}] {label} ==========")
            _write_batch_meta(video_ws, url, label, stem_prefix, idx)
            v_source = video_ws / "source.mp4"
            v_clips = video_ws / "clips.json"

            try:
                if "download" in steps:
                    if (args.force or not v_source.exists()) and v_clips.exists():
                        v_clips.replace(video_ws / "clips.previous.json")
                        clip_finder.clear_clips_meta(video_ws)
                        print("[main] moved previous clips.json to clips.previous.json")
                    downloader.run(url, video_ws, args.force, **(download_kwargs or {}))

                if "transcribe" in steps:
                    transcriber.transcribe(video_ws, cfg["whisper"], args.lang, args.force)

                if "find" in steps:
                    clips = clip_finder.find_clips(
                        video_ws,
                        cfg,
                        args.mode,
                        args.force,
                        max_clips,
                        lang=args.lang,
                        count_mode=count_mode,
                        min_score=min_score,
                        ai_instructions=ai_instructions,
                        min_face_seconds=min_face_seconds,
                        face_refs=face_refs,
                    )
                    if clips is None:
                        note = f"waiting for manual clips.json in {video_ws}"
                        if "render" in steps:
                            print(f"[main] {note} — skipping render for this video")
                        results.append(_BatchVideoResult(idx, label, "skipped", 0, note))
                        continue
                    if len(clips) == 0:
                        note = f"0 clips met min_score={min_score:.1f}"
                        if "render" in steps:
                            print(f"[main] {note} — skipping render for this video")
                        results.append(_BatchVideoResult(idx, label, "skipped", 0, note))
                        continue

                if "render" in steps:
                    if (
                        "find" not in steps
                        and (
                            args.max_clips is not None
                            or args.count_mode is not None
                            or args.min_score is not None
                            or args.ai_instructions is not None
                            or args.min_face_seconds is not None
                            or args.face_ref is not None
                        )
                        and not only
                        and clip_finder.clips_need_refresh(
                            video_ws,
                            cfg,
                            args.mode,
                            max_clips,
                            count_mode=count_mode,
                            min_score=min_score,
                            ai_instructions=ai_instructions,
                            min_face_seconds=min_face_seconds,
                            face_refs=face_refs,
                        )
                    ):
                        refreshed = clip_finder.find_clips(
                            video_ws,
                            cfg,
                            args.mode,
                            args.force,
                            max_clips,
                            lang=args.lang,
                            count_mode=count_mode,
                            min_score=min_score,
                            ai_instructions=ai_instructions,
                            min_face_seconds=min_face_seconds,
                            face_refs=face_refs,
                        )
                        if refreshed is not None and len(refreshed) == 0:
                            note = f"0 clips met min_score={min_score:.1f}"
                            print(f"[main] {note} — skipping render for this video")
                            results.append(_BatchVideoResult(idx, label, "skipped", 0, note))
                            continue

                    done, failed = renderer.render_all(
                        video_ws,
                        output,
                        cfg,
                        args.layout,
                        args.split_preset,
                        only,
                        make_covers=make_covers,
                        max_clips=render_cap,
                        lang=args.lang,
                        stem_prefix=stem_prefix,
                    )
                    all_rendered_mp4s.extend(done)
                    print(f"\n[main] [batch {idx}/{total}] rendered {len(done)} clip(s) into {output}/")
                    for path in done:
                        print(f"        {path.name}")
                    if failed:
                        any_error = True
                        note = f"{len(failed)} clip(s) failed ({', '.join(failed)})"
                        print(f"[main] [batch {idx}/{total}] {note}")
                        results.append(_BatchVideoResult(idx, label, "failed", len(done), note))
                    else:
                        results.append(_BatchVideoResult(idx, label, "ok", len(done), f"prefix={stem_prefix}"))
                    continue

                if "cover" in steps:
                    done_cov, failed_cov = renderer.render_covers(
                        video_ws,
                        output,
                        cfg,
                        args.layout,
                        args.split_preset,
                        only,
                        max_clips=render_cap,
                        stem_prefix=stem_prefix,
                    )
                    print(f"\n[main] [batch {idx}/{total}] generated {len(done_cov)} cover(s) into {output}/")
                    if failed_cov:
                        any_error = True
                        results.append(
                            _BatchVideoResult(idx, label, "failed", len(done_cov), f"{len(failed_cov)} cover(s) failed")
                        )
                    else:
                        results.append(_BatchVideoResult(idx, label, "ok", len(done_cov), "covers generated"))
                    continue

                if "copy" in steps:
                    written = renderer.render_post_copy(
                        video_ws,
                        output,
                        cfg,
                        only=only,
                        max_clips=render_cap,
                        lang=args.lang,
                        stem_prefix=stem_prefix,
                    )
                    print(f"\n[main] [batch {idx}/{total}] updated post copy for {len(written)} clip(s)")
                    results.append(_BatchVideoResult(idx, label, "ok", len(written), "post copy updated"))
                    continue

                results.append(_BatchVideoResult(idx, label, "ok", 0, f"completed {'+'.join(non_publish_steps)}"))
            except Exception as exc:
                any_error = True
                err_line = str(exc).strip().splitlines()[0] if str(exc).strip() else exc.__class__.__name__
                print(f"[main] [batch {idx}/{total}] FAILED ({label}): {err_line}")
                results.append(_BatchVideoResult(idx, label, "failed", 0, err_line))

    if want_publish:
        try:
            if "render" in steps:
                if all_rendered_mp4s:
                    pub_ok = _execute_publish(
                        args=args,
                        workspace=workspace,
                        output=output,
                        cfg=cfg,
                        publish_interval=publish_interval,
                        mp4_paths=all_rendered_mp4s,
                        label_noun="batch clip(s)",
                    )
                    if not pub_ok:
                        any_error = True
                else:
                    print("\n[main] no clips were rendered across the batch — skipping TikTok publish")
            else:
                pub_ok = _execute_publish(
                    args=args,
                    workspace=workspace,
                    output=output,
                    cfg=cfg,
                    publish_interval=publish_interval,
                    only=only,
                    max_clips=render_cap,
                    batch_sources=batch_sources,
                    label_noun="batch clip(s)",
                )
                if not pub_ok:
                    any_error = True
        except Exception as exc:
            any_error = True
            print(f"\n[main] TikTok batch publish error: {exc}")

    if results:
        ok_count = sum(1 for r in results if r.status == "ok")
        skip_count = sum(1 for r in results if r.status == "skipped")
        fail_count = sum(1 for r in results if r.status == "failed")
        total_rendered = sum(r.clips_rendered for r in results)
        print(f"\n========== [batch summary: {total} video(s)] ==========")
        for r in results:
            tag = "OK" if r.status == "ok" else ("SKIPPED" if r.status == "skipped" else "FAILED")
            note_sfx = f" — {r.note}" if r.note else ""
            clip_part = f"{r.clips_rendered} clip(s)" if "render" in steps else tag
            if "render" in steps:
                print(f"  [{r.index}/{total}] [{tag:<7}] {r.label} -> {clip_part}{note_sfx}")
            else:
                print(f"  [{r.index}/{total}] [{tag:<7}] {r.label}{note_sfx}")
        if "render" in steps:
            print(
                f"[main] batch finished: {ok_count}/{total} succeeded, {skip_count} skipped, "
                f"{fail_count} failed | total clips rendered in {output}/: {total_rendered}"
            )
        else:
            print(
                f"[main] batch finished: {ok_count}/{total} succeeded, {skip_count} skipped, {fail_count} failed"
            )

    return 1 if any_error else 0


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return run(args, parser)
    except KeyboardInterrupt:
        print("\n[main] interrupted")
        return 130
    except (RuntimeError, FileNotFoundError, ValueError, KeyError) as exc:
        print(f"\nerror: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())