"""Step 1: download the video with yt-dlp and extract 16 kHz mono WAV for Whisper."""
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


def _ffmpeg(*args: str) -> None:
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("ffmpeg not found in PATH (sudo apt install ffmpeg)")
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-stats", "-y", *args]
    if subprocess.run(cmd).returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {' '.join(cmd)}")


def _prepare_local(path: Path, source: Path) -> None:
    """Use a local video file instead of downloading (symlink if mp4, otherwise remux)."""
    if path.suffix.lower() == ".mp4":
        source.symlink_to(path.resolve())
    else:
        _ffmpeg("-i", str(path), "-c", "copy", "-movflags", "+faststart", str(source))


def download_video(url: str, workspace: Path, force: bool = False) -> Path:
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
        _prepare_local(local, source)
        return source

    opts = {
        "format": VIDEO_FORMAT,
        "merge_output_format": "mp4",
        "outtmpl": str(workspace / "source.%(ext)s"),
        "noplaylist": True,
        "retries": 10,
        "fragment_retries": 10,
        "concurrent_fragment_downloads": 4,
        "no_warnings": True,
    }
    print(f"[download] fetching {url}")
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])

    if not source.exists():
        leftovers = [p for p in workspace.glob("source.*") if p.suffix not in {".part", ".ytdl"}]
        if not leftovers:
            raise RuntimeError("yt-dlp finished but no video file was produced")
        print(f"[download] remuxing {leftovers[0].name} -> source.mp4")
        _ffmpeg("-i", str(leftovers[0]), "-c", "copy", "-movflags", "+faststart", str(source))
        leftovers[0].unlink()

    return source


def extract_audio(source: Path, audio: Path, force: bool = False) -> Path:
    if audio.exists() and not force:
        print(f"[download] {audio} already exists, skipping (use --force to redo)")
        return audio
    print("[download] extracting 16 kHz mono WAV")
    _ffmpeg("-i", str(source), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(audio))
    return audio


def run(url: str, workspace: Path, force: bool = False) -> tuple[Path, Path]:
    source = download_video(url, workspace, force)
    audio = extract_audio(source, workspace / "audio.wav", force)
    return source, audio