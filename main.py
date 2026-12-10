#!/usr/bin/env python3
"""auto-clipper: download -> transcribe -> find viral clips -> reframe to 9:16 -> burn subtitles + custom covers."""
import argparse
import json
import sys
from pathlib import Path

import clip_finder
import downloader
import renderer
import tiktok
import transcriber
from reframer import LAYOUTS, preview_smart_split, preview_split, resolve_split_boxes

ROOT = Path(__file__).resolve().parent
STEPS = ("download", "transcribe", "find", "render")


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


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Turn Twitch/YouTube videos into 1080x1920 subtitled clips.")
    p.add_argument("--url", help="Video/VOD URL (a local video file path also works)")
    p.add_argument("--lang", default="en", help="Transcription language (default: en)")
    p.add_argument("--mode", choices=clip_finder.MODES, default="auto",
                   help="Clip selection: auto = local audio+text highlight detector, no LLM needed (default); "
                        "hybrid = auto + Ollama polishes titles/hooks when it is running; "
                        "ollama = local LLM picks the clips; manual = prompt files for Claude Web")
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
    p.add_argument("--layout", choices=LAYOUTS, default="smart_face",
                   help="Reframing layout (smart_split = scene-aware split-screen for streams / reaction videos)")
    p.add_argument("--step", choices=(*STEPS, "cover", "copy", "publish", "all"), default="all",
                   help="Run one step only (default: all; 'cover' regenerates covers; "
                        "'copy' regenerates distinct titles/descriptions/hashtags; "
                        "'publish' uploads/schedules rendered clips to TikTok)")
    p.add_argument("--split-preset", help="Webcam preset for split / smart_split (see config.json); "
                                          "for smart_split it only hints which corner to look at first")
    p.add_argument("--preview-split", action="store_true",
                   help="Write workspace/split_preview.png (+ split_preview_source.png with a 0.0-1.0 grid for "
                        "--layout split; a 3-timestamp contact sheet for --layout smart_split) and exit")
    p.add_argument("--preview-at", help="Timestamp for --preview-split (HH:MM:SS or seconds; default: middle "
                                        "for split, 3 timestamps inside the selected clip for smart_split)")
    p.add_argument("--only", help="Render/publish only these clip numbers, e.g. 2 or 1,3 or 2-4 "
                                  "(smart_split preview samples the first number)")
    p.add_argument("--no-cover", action="store_true",
                   help="Skip personalized cover image generation and MP4 attached_pic embedding during render")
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
    p.add_argument("--force", action="store_true",
                   help="Redo steps even if their output already exists (with --step find: regenerate clips.json)")
    p.add_argument("--config", default=str(ROOT / "config.json"), help="Path to config.json")
    return p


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
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    ws_raw = Path(cfg["paths"]["workspace"]).expanduser()
    out_raw = Path(cfg["paths"]["output"]).expanduser()
    workspace = ws_raw if ws_raw.is_absolute() else (ROOT / ws_raw)
    output = out_raw if out_raw.is_absolute() else (ROOT / out_raw)
    workspace.mkdir(parents=True, exist_ok=True)
    source = workspace / "source.mp4"

    max_clips = args.max_clips if args.max_clips is not None else int(cfg["clips"].get("max_clips", 8))
    if max_clips < 1:
        parser.error("--max-clips must be at least 1")
    if args.min_score is not None and not (1.0 <= args.min_score <= 10.0):
        parser.error("--min-score must be between 1.0 and 10.0")
    count_mode, min_score = clip_finder.resolve_count_settings(cfg, args.count_mode, args.min_score)

    if args.tiktok_disconnect:
        if not tiktok.disconnect_account(workspace, cfg):
            print("[tiktok] no connected TikTok account found")
        return 0

    if args.tiktok_status:
        acc = tiktok.get_account_status(workspace, cfg, verify_remote=True)
        if acc is None:
            print("[tiktok] status: not connected (run --tiktok-connect to link an account)")
        else:
            priv = ", ".join(acc.privacy_options) or "unknown"
            print(f"[tiktok] status: connected as {acc.label} (open_id={acc.open_id[:12]}..., privacy={priv})")
        return 0

    if args.tiktok_connect:
        tiktok.connect_account(workspace, cfg)
        return 0

    publish_interval: float | None = None
    if args.publish_every is not None:
        publish_interval = tiktok.parse_interval_minutes(args.publish_every)

    if args.layout in ("split", "smart_split") or args.preview_split:
        resolve_split_boxes(cfg, args.split_preset)  # fail fast on an unknown preset

    if args.preview_split:
        if args.url and (args.force or not source.exists()):
            downloader.download_video(args.url, workspace, args.force)
        if not source.exists():
            parser.error("--preview-split needs workspace/source.mp4 (pass --url once to download it)")
        at = clip_finder.parse_hms(args.preview_at) if args.preview_at else None
        if args.layout == "smart_split":
            window = None if at is not None else preview_window(args, workspace, cfg)
            preview_smart_split(source, workspace, cfg, args.split_preset, window, at)
        else:
            preview_split(source, workspace, cfg, args.split_preset, at)
        return 0

    steps = STEPS if args.step == "all" else (args.step,)
    only = parse_only(args.only)

    want_publish = (
        "publish" in steps
        or args.post_tiktok
        or args.dry_run_tiktok
        or ("render" in steps and bool(cfg.get("tiktok", {}).get("auto_post_after_render", False)))
    )
    if want_publish and not args.dry_run_tiktok:
        acc = tiktok.preflight_publish(workspace, cfg, refresh=True)
        print(f"[tiktok] preflight OK: connected as {acc.label}")

    if "download" in steps:
        if args.url:
            clips_json = workspace / "clips.json"
            if (args.force or not source.exists()) and clips_json.exists():  # a new download invalidates the old clip list
                clips_json.replace(workspace / "clips.previous.json")
                clip_finder.clear_clips_meta(workspace)
                print("[main] moved the old clips.json to clips.previous.json")
            downloader.run(args.url, workspace, args.force)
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

    if "render" in steps:
        if (
            "find" not in steps
            and (args.max_clips is not None or args.count_mode is not None or args.min_score is not None)
            and not only
            and clip_finder.clips_need_refresh(
                workspace, cfg, args.mode, max_clips, count_mode=count_mode, min_score=min_score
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
                                           only, make_covers=make_covers, max_clips=render_cap, lang=args.lang)
        print(f"\n[main] rendered {len(done)} clip(s) into {output}/")
        for path in done:
            print(f"        {path.name}")
        if failed:
            print(f"[main] {len(failed)} clip(s) failed: {', '.join(failed)}")
            return 1

    if "cover" in steps:
        render_cap = args.max_clips if not only else None
        done, failed = renderer.render_covers(workspace, output, cfg, args.layout, args.split_preset,
                                              only, max_clips=render_cap)
        print(f"\n[main] generated {len(done)} cover(s) into {output}/")
        for path in done:
            print(f"        {path.name}")
        if failed:
            print(f"[main] {len(failed)} cover(s) failed: {', '.join(failed)}")
            return 1

    if "copy" in steps:
        render_cap = args.max_clips if not only else None
        written = renderer.render_post_copy(
            workspace, output, cfg, only=only, max_clips=render_cap, lang=args.lang
        )
        print(f"\n[main] updated post copy (title, description, hashtags) for {len(written)} clip(s) in {output}/")

    if want_publish:
        render_cap = args.max_clips if not only else None
        published, pub_failed = tiktok.publish_clips(
            workspace,
            output,
            cfg,
            interval_minutes=publish_interval,
            only=only,
            max_clips=render_cap,
            post_mode=args.tiktok_mode,
            privacy_level=args.tiktok_privacy,
            force=args.force,
            dry_run=args.dry_run_tiktok,
            lang=args.lang,
        )
        action_word = "scheduled (dry-run)" if args.dry_run_tiktok else "published"
        print(f"\n[main] {action_word} {len(published)} clip(s) on TikTok")
        if pub_failed:
            print(f"[main] {len(pub_failed)} clip(s) failed to publish: {', '.join(pub_failed)}")
            return 1
    return 0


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