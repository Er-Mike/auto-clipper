"""Step 1: download the video with yt-dlp and extract 16 kHz mono WAV for Whisper."""
from __future__ import annotations

import math
import shutil
import subprocess
from pathlib import Path

import yt_dlp

# Your requested selector first, then progressively looser fallbacks (all capped at 1080p).
# Twitch VODs have no separate m4a audio track, so they fall through to the muxed "best" options.
VIDEO_FORMAT = (
    "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]"
    "/best[height<=1080][ext=mp4]"
    "/bestvideo[height<=1080]+bestaudio"
    "/best[height<=1080]"
    "/best"
)

BROWSER_COOKIE_OPTIONS = ("", "chrome", "chromium", "brave", "firefox", "edge")

_BOT_GATE_INDICATORS = (
    "sign in to confirm",
    "not a bot",
    "cookies",
    "age-restricted",
    "confirm your age",
    "sign in to view",
    "login required",
)


def _parse_time_token(token: str) -> float:
    """Parse HH:MM:SS, MM:SS, or plain seconds into non-negative float seconds."""
    raw = token.strip()
    if not raw or raw.startswith(("-", "+")):
        raise ValueError(f"Invalid timestamp {token!r}")
    parts = raw.split(":")
    try:
        if len(parts) == 1:
            sec = float(parts[0])
            if not math.isfinite(sec) or sec < 0:
                raise ValueError
            return sec
        if len(parts) == 2:
            if not parts[0].isdigit():
                raise ValueError
            mins = int(parts[0])
            sec = float(parts[1])
            if mins < 0 or not math.isfinite(sec) or sec < 0 or sec >= 60:
                raise ValueError
            return mins * 60.0 + sec
        if len(parts) == 3:
            if not (parts[0].isdigit() and parts[1].isdigit()):
                raise ValueError
            hrs = int(parts[0])
            mins = int(parts[1])
            sec = float(parts[2])
            if hrs < 0 or mins < 0 or mins >= 60 or not math.isfinite(sec) or sec < 0 or sec >= 60:
                raise ValueError
            return hrs * 3600.0 + mins * 60.0 + sec
    except ValueError as exc:
        raise ValueError(
            f"Invalid timestamp {token!r} (expected HH:MM:SS, MM:SS, or seconds)"
        ) from exc
    raise ValueError(f"Invalid timestamp {token!r} (expected HH:MM:SS, MM:SS, or seconds)")


def parse_time_range(spec: str) -> tuple[float, float]:
    """Parse 'START-END' (HH:MM:SS, MM:SS, or seconds) into validated (start_sec, end_sec)."""
    if not isinstance(spec, str) or not spec.strip():
        raise ValueError("Time range cannot be empty (expected 'START-END', e.g. '00:10:00-00:40:00')")
    parts = [p.strip() for p in spec.strip().split("-")]
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValueError(
            f"Invalid time range {spec!r}: expected 'START-END' (e.g. '00:10:00-00:40:00', '10:00-40:00', or '60-180')"
        )
    start = _parse_time_token(parts[0])
    end = _parse_time_token(parts[1])
    if start < 0 or end <= start:
        raise ValueError(
            f"Invalid time range {spec!r}: start ({start:g}s) must be >= 0 and strictly less than end ({end:g}s)"
        )
    return start, end


def _normalize_time_range(time_range: tuple[float, float] | str | None) -> tuple[float, float] | None:
    if time_range is None:
        return None
    if isinstance(time_range, str):
        return parse_time_range(time_range)
    if len(time_range) != 2:
        raise ValueError("time_range must be a (start, end) tuple")
    start, end = float(time_range[0]), float(time_range[1])
    if not (math.isfinite(start) and math.isfinite(end)) or start < 0 or end <= start:
        raise ValueError(f"Invalid time_range {(start, end)!r}: start must be >= 0 and strictly less than end")
    return start, end


def build_ydl_opts(
    workspace: Path,
    *,
    cookies_from_browser: str | None = None,
    cookies_file: str | Path | None = None,
    time_range: tuple[float, float] | None = None,
    force_keyframes_at_cuts: bool = False,
) -> dict:
    """Build yt-dlp options dict with optional cookies and partial time-range download."""
    opts: dict = {
        "format": VIDEO_FORMAT,
        "merge_output_format": "mp4",
        "outtmpl": str(Path(workspace) / "source.%(ext)s"),
        "noplaylist": True,
        "retries": 10,
        "fragment_retries": 10,
        "concurrent_fragment_downloads": 4,
        "no_warnings": False,
        "extractor_args": {
            "youtube": {
                "player_client": ["default", "-visionos"],
            }
        },
    }

    cf_raw = str(cookies_file).strip() if cookies_file is not None else ""
    cf_path = Path(cf_raw).expanduser() if cf_raw else None
    browser = str(cookies_from_browser or "").strip().lower()
    if browser == "none":
        browser = ""

    if cf_path is not None and cf_path.is_file():
        opts["cookiefile"] = str(cf_path)
    elif browser:
        opts["cookiesfrombrowser"] = (browser,)

    norm_range = _normalize_time_range(time_range)
    if norm_range is not None:
        opts["download_ranges"] = yt_dlp.utils.download_range_func(None, [norm_range])
        opts["force_keyframes_at_cuts"] = bool(force_keyframes_at_cuts)

    return opts


def _ffmpeg(*args: str) -> None:
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("ffmpeg not found in PATH (sudo apt install ffmpeg)")
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-stats", "-y", *args]
    if subprocess.run(cmd).returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {' '.join(cmd)}")


def _prepare_local(
    path: Path,
    source: Path,
    *,
    time_range: tuple[float, float] | None = None,
) -> None:
    """Use a local video file instead of downloading (trim if time_range given, else symlink mp4 or remux)."""
    if time_range is not None:
        start, end = time_range
        print(f"[download] trimming local file {path.name} ({start:.2f}s - {end:.2f}s)")
        try:
            _ffmpeg(
                "-ss", f"{start:.3f}",
                "-to", f"{end:.3f}",
                "-i", str(path),
                "-c", "copy",
                "-movflags", "+faststart",
                str(source),
            )
            if source.exists() and source.stat().st_size > 0:
                return
            source.unlink(missing_ok=True)
            raise RuntimeError("stream-copy produced an empty file")
        except RuntimeError:
            source.unlink(missing_ok=True)
            print("[download] stream-copy trim failed; falling back to fast re-encode")
            try:
                _ffmpeg(
                    "-ss", f"{start:.3f}",
                    "-to", f"{end:.3f}",
                    "-i", str(path),
                    "-c:v", "libx264",
                    "-preset", "veryfast",
                    "-crf", "20",
                    "-pix_fmt", "yuv420p",
                    "-c:a", "aac",
                    "-b:a", "192k",
                    "-movflags", "+faststart",
                    str(source),
                )
            except Exception:
                source.unlink(missing_ok=True)
                raise
        return

    if path.suffix.lower() == ".mp4":
        source.symlink_to(path.resolve())
    else:
        try:
            _ffmpeg("-i", str(path), "-c", "copy", "-movflags", "+faststart", str(source))
        except Exception:
            source.unlink(missing_ok=True)
            raise


def download_video(
    url: str,
    workspace: Path,
    force: bool = False,
    *,
    cookies_from_browser: str | None = None,
    cookies_file: str | Path | None = None,
    time_range: tuple[float, float] | str | None = None,
    force_keyframes_at_cuts: bool = False,
) -> Path:
    norm_range = _normalize_time_range(time_range)
    source = workspace / "source.mp4"
    if source.exists() and not force:
        print(f"[download] {source} already exists, skipping (use --force to redo)")
        return source

    workspace.mkdir(parents=True, exist_ok=True)
    for old in workspace.glob("source.*"):
        old.unlink()

    local = Path(url).expanduser()
    if local.is_file():
        print(f"[download] using local file {local}")
        _prepare_local(local, source, time_range=norm_range)
        return source

    opts = build_ydl_opts(
        workspace,
        cookies_from_browser=cookies_from_browser,
        cookies_file=cookies_file,
        time_range=norm_range,
        force_keyframes_at_cuts=force_keyframes_at_cuts,
    )
    if "cookiefile" in opts:
        print("[download] using cookies file for yt-dlp")
    elif "cookiesfrombrowser" in opts:
        print(f"[download] using browser cookies ({opts['cookiesfrombrowser'][0]}) for yt-dlp")
    if norm_range is not None:
        print(f"[download] partial download range: {norm_range[0]:.2f}s - {norm_range[1]:.2f}s")

    print(f"[download] fetching {url}")
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
    except yt_dlp.utils.DownloadError as exc:
        err_text = str(exc).strip()
        low = err_text.lower()
        has_cookies = "cookiefile" in opts or "cookiesfrombrowser" in opts
        if not has_cookies and any(tok in low for tok in _BOT_GATE_INDICATORS):
            raise RuntimeError(
                f"yt-dlp download blocked ({err_text}).\n"
                "Hint: pass --cookies-from-browser chrome (or firefox/brave) "
                "or configure Browser Cookies in Settings."
            ) from exc
        raise

    if not source.exists():
        leftovers = [p for p in workspace.glob("source.*") if p.suffix not in {".part", ".ytdl"}]
        if not leftovers:
            raise RuntimeError("yt-dlp finished but no video file was produced")
        print(f"[download] remuxing {leftovers[0].name} -> source.mp4")
        try:
            _ffmpeg("-i", str(leftovers[0]), "-c", "copy", "-movflags", "+faststart", str(source))
        except Exception:
            source.unlink(missing_ok=True)
            raise
        leftovers[0].unlink()

    return source


def extract_audio(source: Path, audio: Path, force: bool = False) -> Path:
    if audio.exists() and not force:
        print(f"[download] {audio} already exists, skipping (use --force to redo)")
        return audio
    print("[download] extracting 16 kHz mono WAV")
    _ffmpeg("-i", str(source), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(audio))
    return audio


def run(
    url: str,
    workspace: Path,
    force: bool = False,
    *,
    cookies_from_browser: str | None = None,
    cookies_file: str | Path | None = None,
    time_range: tuple[float, float] | str | None = None,
    force_keyframes_at_cuts: bool = False,
) -> tuple[Path, Path]:
    source = download_video(
        url,
        workspace,
        force,
        cookies_from_browser=cookies_from_browser,
        cookies_file=cookies_file,
        time_range=time_range,
        force_keyframes_at_cuts=force_keyframes_at_cuts,
    )
    audio = extract_audio(source, workspace / "audio.wav", force)
    return source, audio
