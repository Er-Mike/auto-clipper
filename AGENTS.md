# AGENTS.md — `auto-clipper` Project Guide

This document provides AI agents and developers with the architectural context, file map, dependencies, and development rules needed to work safely and consistently on **`auto-clipper`**.

---

## 1. Project Overview

`auto-clipper` is a local Python CLI pipeline that transforms horizontal (`16:9`) videos or VODs (from YouTube, Twitch, or local files) into vertical `9:16` (`1080x1920`) clips ready for TikTok, Instagram Reels, and YouTube Shorts, complete with dynamic burned-in `.ass` subtitles (word-by-word highlight), a custom `.jpg` cover (saved to disk and embedded in MP4 metadata as `attached_pic`), and `.txt` / `.post.json` files with title, description, and hashtags for publishing.

The pipeline is divided into **5 sequential steps** orchestrated by `main.py` (plus the `cover` step, also usable from the desktop GUI `gui.py`) and decoupled via files on disk in the `workspace/` folder:

1. **`download`** (`downloader.py`) — Downloads the source up to 1080p (`source.mp4`) or links/remuxes a local file, and extracts 16-bit PCM mono audio at 16 kHz (`audio.wav`).
2. **`transcribe`** (`transcriber.py`) — Transcribes the audio locally with `faster-whisper`, producing word-level timestamps (`words.json`) and readable per-second lines (`transcript.txt`).
3. **`find`** (`clip_finder.py`) — Identifies, validates, deduplicates, and ranks (score `1–10`) viral moments, saving them to `clips.json` (including `post_title`, `description`, and `hashtags`), via local multimodal analysis (`auto`), hybrid mode (`hybrid`), local LLM (`ollama`), or manual prompts (`manual`).
4. **`render`** (`renderer.py` + `reframer.py` + `cover.py`) — Generates dynamic `.ass` subtitles, applies `16:9 -> 9:16` reframing with the chosen layout, encodes the final MP4s in `output/`, generates/embeds the custom cover, and writes `.txt` / `.post.json` files with title, description, and hashtags.
5. **`publish`** (`tiktok.py`, optional / schedulable) — Connects a TikTok account via OAuth 2.0 + PKCE (Content Posting API v2) and publishes or queues rendered clips at the desired interval (`--publish-every`).

---

## 2. Strict TikTok Protection Rules — Zero Regressions and Zero Reconfiguration

> **WARNING — ABSOLUTE TOP PRIORITY CONSTRAINT**
> Automatic publishing to TikTok is already configured and working. **Any update, refactoring, fix, or new feature in any part of the repository MUST NEVER alter, reset, invalidate, or break the TikTok configuration, authentication, or publishing flow**, avoiding forcing the user to reconfigure apps, credentials, or accounts on every change.

### 2.1 Untouchable `config.json` -> `"tiktok"` Configuration
- **No overwrite/reset**: never overwrite, empty, clear, rename, or remove any non-secret setting in the `"tiktok"` block of `config.json` (`redirect_uri`, `post_mode`, `privacy_level`, `auto_fallback_self_only`, `disable_comment`, `disable_duet`, `disable_stitch`, `publish_interval_minutes`, `auto_post_after_render`, `censor_profanity_in_caption`, `max_hashtags`, `default_hashtags`). Keep the schema keys `tiktok.client_key`, `tiktok.client_secret`, `youtube.client_id`, and `youtube.client_secret` set to `""` in `config.json` — **`config.json` must never store plaintext OAuth keys or secrets**.
- **Surgical edits only**: any update to `config.json` (by agents, automated scripts, or GUI) must follow a **read-modify-write** pattern that preserves the existing `"tiktok"` object completely and bit-for-bit, unless the user explicitly asks to change TikTok settings.
- **Fixed OAuth parameters**: never change the default value of `redirect_uri` (`http://127.0.0.1:8765/callback/`) or the `SCOPES` constant (`user.info.basic,video.publish,video.upload`) without an explicit user request. They must match exactly what is registered in the TikTok Developer Portal; changing them invalidates the OAuth flow and forces reconnecting the account.
- **Secret protection**: OAuth app credentials (`tiktok.client_key`, `tiktok.client_secret`, `youtube.client_id`, `youtube.client_secret`) live strictly in environment variables or `workspace/oauth_secrets.json` (mode `0600`). Never store them in `config.json`, print them in logs, hardcode them in code or documentation, or commit OAuth keys, secrets, or tokens.

### 2.2 Protected Persistent Local State in `workspace/`
- **Untouchable files**:
  - `workspace/oauth_secrets.json` — Contains local OAuth app credentials for TikTok (`client_key`, `client_secret`) and YouTube (`client_id`, `client_secret`) (permissions `0600`).
  - `workspace/tiktok_auth.json` — Contains `access_token`, `refresh_token`, `open_id`, and creator metadata (permissions `0600`).
  - `workspace/tiktok_queue.json` — Contains the history of already published clips (`history`) and the scheduled queue (`schedule`).
  - Also protect `workspace/youtube_auth.json`, `workspace/instagram_auth.json`, `workspace/buffer_auth.json` (`0600`), `workspace/publish_queue.json`, `workspace/llm_keys.json`, and `workspace/creator_profiles.json`.
  These files **must never be deleted, emptied, moved, or overwritten** during pipeline runs, refactoring, debugging, or `workspace/` cleanups.
- **No full wipe of `workspace/`**: never run `rm -rf workspace/`, `shutil.rmtree(workspace)`, or blind folder reset scripts. Any `workspace/` cleanup/reset function or command (in `downloader.py`, `main.py`, `web_api.py`, `scheduler.py`, `gui.py`, or from the terminal) must **explicitly exclude** `oauth_secrets.json`, `tiktok_auth.json`, `tiktok_queue.json`, and all other protected auth/key/profile files.
- **Name and path stability**: never rename `OAUTH_SECRETS_FILENAME` (`"oauth_secrets.json"`), `AUTH_FILENAME` (`"tiktok_auth.json"`), or `QUEUE_FILENAME` (`"tiktok_queue.json"`) or change their directory without an automatic backward-compatible migration of existing files.
- **No accidental disconnect**: never run `--tiktok-disconnect` or call `tiktok.disconnect_account()` during testing, verification, or troubleshooting.

### 2.3 Isolation and Compatibility of `tiktok.py`
- Do not modify `tiktok.py` unless the user explicitly requests work on TikTok publishing.
- Keep all public signatures, constants, and dataclasses imported by `main.py` and `gui.py` unchanged:
  - Constants: `POST_MODES`, `PRIVACY_LEVELS`, `SCOPES`, `AUTH_FILENAME`, `QUEUE_FILENAME`
  - Dataclasses: `TikTokAccount`, `PostItem`
  - Functions: `parse_interval_minutes`, `format_interval`, `auth_path`, `queue_path`, `load_auth`, `connect_account`, `disconnect_account`, `get_account_status`, `ensure_access_token`, `refresh_access_token`, `collect_post_items`, `publish_single_video`, `publish_clips`
- Preserve critical runtime behaviors:
  - OAuth 2.0 + PKCE flow on a local HTTP callback (`_CallbackHandler` / `_ReusableHTTPServer`).
  - Automatic rotation of `access_token` and `refresh_token` via `ensure_access_token` / `refresh_access_token`.
  - Automatic fallback to `privacy_level="SELF_ONLY"` for developer apps not yet audited (`auto_fallback_self_only`).
  - Chunked binary upload compliant with TikTok specifications (5–64 MB, `DEFAULT_CHUNK_BYTES = 10_000_000`, `MAX_SINGLE_CHUNK_BYTES = 64_000_000`) and rate-limit pacing (6 requests/minute on consecutive immediate sends).

### 2.4 Upstream Contracts Feeding TikTok (Do Not Break)
When modifying other pipeline modules, uphold the following contracts toward `tiktok.py`:
- **`clip_finder.py`**: keep the functions used by `tiktok.py` exported (`compose_tiktok_caption`, `enrich_clip_social`, `load_segments`, `normalize_hashtags`, `read_clips`) and continue populating the social fields (`post_title`, `description`, `hashtags`) on clips.
- **`renderer.py`**: preserve `write_post_files(output, stem, clip)`, the `<NN>_<title>.mp4` naming convention paired with `<NN>_<title>.post.json` and `<NN>_<title>.txt`, and the `.post.json` JSON schema (`stem`, `title`, `hook`, `post_title`, `description`, `hashtags`, `caption`). Also preserve compatibility with `_clip_signature` (`<filename>:<byte_size>`) and TikTok video requirements (`1080x1920`, H.264 `yuv420p`, `setsar=1`, `-movflags +faststart`, AAC audio).
- **`main.py`**: keep the `--step publish` step, automatic triggering via `tiktok.auto_post_after_render` after `render`, and all TikTok CLI flags (`--tiktok-connect`, `--tiktok-status`, `--tiktok-disconnect`, `--post-tiktok`, `--publish-every`, `--tiktok-mode`, `--tiktok-privacy`, `--dry-run-tiktok`).
- **`gui.py`**: preserve `TikTokManagerWindow`, the GUI controls for TikTok setup/status/publishing, and surgical saving of `config.json`.

---

## 3. Project Structure

```text
auto-clipper/
├── main.py              # CLI entry point, argument parsing, step orchestration, and preview
├── gui.py               # Dark-mode desktop interface (CustomTkinter) + TikTok manager
├── downloader.py        # Step 1: yt-dlp download / local file ingest + 16 kHz WAV extraction
├── transcriber.py       # Step 2: faster-whisper transcription (CUDA with CPU fallback)
├── clip_finder.py       # Step 3: clip selection, title/description/hashtag generation, and JSON validation
├── reframer.py          # Step 4a: 16:9->9:16 reframing, face/shot tracking, FFmpeg filters and pipe
├── renderer.py          # Step 4b: dynamic .ass subtitle generation, social copy, and batch rendering
├── cover.py             # Step 4c: custom 9:16 covers by mood/peak + MP4 attached_pic
├── tiktok.py            # Step 5: TikTok OAuth 2.0 PKCE, Content Posting API v2, and interval scheduler
├── config.json          # Centralized configuration (paths, Whisper, Ollama, auto, sub, cover, reframe, encode, tiktok)
├── requirements.txt     # Project Python dependencies
├── venv/                # Local Python virtual environment (Python 3.12)
├── workspace/           # Intermediate artifacts and pipeline cache (generated at runtime)
│   ├── source.mp4               # Downloaded, remuxed, or symlinked source video
│   ├── audio.wav                # 16 kHz mono PCM s16le audio track for Whisper and volume analysis
│   ├── words.json               # Ordered list of {"word", "start", "end"} with ms precision
│   ├── transcript.txt           # "[HH:MM:SS - HH:MM:SS] text" lines for LLM and validation
│   ├── clips.json               # Selected and validated clips ready for rendering
│   ├── clips.previous.json      # Automatic backup of the previous clips.json
│   ├── oauth_secrets.json       # Local OAuth app credentials for TikTok/YouTube (permissions 0600, PROTECTED)
│   ├── tiktok_auth.json         # Locally saved TikTok OAuth 2.0 tokens (permissions 0600, PROTECTED)
│   ├── tiktok_queue.json        # TikTok publish history and scheduled queue (PROTECTED)
│   ├── buffer_auth.json         # Locally saved Buffer API key (permissions 0600, PROTECTED)
│   ├── prompts/prompt_XX.txt    # Chunked prompts for --mode manual
│   ├── subs/<NN>_<title>.ass    # ASS subtitles generated for each clip
│   ├── split_preview.png        # Split layout preview or smart_split contact sheet
│   └── split_preview_source.png # Source frame with normalized 0.0-1.0 grid and crop boxes
└── output/              # Final outputs ready for publishing (generated at runtime)
    ├── <NN>_<title>.mp4         # 1080x1920 H.264 + AAC vertical clip with subtitles + attached_pic cover
    ├── <NN>_<title>.jpg         # Custom 1080x1920 cover tailored to clip mood/frame
    ├── <NN>_<title>.txt         # Human-readable title, description, hashtags, and TikTok caption
    └── <NN>_<title>.post.json   # Structured social metadata for the TikTok scheduler and GUI
```

### Main Modules Breakdown
- **`main.py`**: defines the CLI (`--url`, `--lang`, `--mode`, `--max-clips`, `--layout`, `--step`, `--split-preset`, `--preview-split`, `--preview-at`, `--only`, `--no-cover`, `--force`, `--config`, plus the TikTok flags `--tiktok-connect`, `--tiktok-status`, `--tiktok-disconnect`, `--post-tiktok`, `--publish-every`, `--tiktok-mode`, `--tiktok-privacy`, `--dry-run-tiktok`), validates split presets up front, and maps known exceptions to clean exit codes (`0` success, `1` error, `130` `SIGINT`).
- **`clip_finder.py`**:
  - `auto` (default): analyzes `audio.wav` in ~60s blocks (`AudioProfile`: dBFS, robust median/MAD z-score, dynamic jumps in dB) and combines audio excitement, speech rate (`words/s`), and linguistic hooks on windows anchored to sentence boundaries (`_Engine`), extending the tail over trailing laughter/shouting (`extend_reaction`).
  - `hybrid`: runs `auto` and, if Ollama responds, refines `title`, `hook`, `cover`, and TikTok social copy without ever blocking the pipeline on error.
  - `ollama`: splits `transcript.txt` into overlapping chunks annotated with acoustic tags (`[SHOUTING]`, `[LOUD REACTION]`, `[SUDDEN BURST]`), queries Ollama in JSON format, and snaps (`snap=True`) timestamps to real segments.
  - `manual`: writes `workspace/prompts/prompt_XX.txt` for use on Claude Web and validates/merges pasted responses into `workspace/clips.json`.
- **`reframer.py`**:
  - OpenCV + MediaPipe layouts (`smart_face`, `smart_split`): perform a high-quality **frame-accurate pre-cut** (`workspace/temp_clip_<id>.mp4`), analyze frames in Python (`FaceCamera` with deadzone, framerate-normalized EMA smoothing, and backfill on scene cuts; or segmentation into `Shot` and voting `FULLSCREEN_SPEAKER` / `SPLIT_CORNER_CAM` / `NO_CAM_CONTENT` with `SplitComposer`), and pipe `bgr24` frames via `stdin` (`rawvideo`) to a single `ffmpeg` process that also burns in `.ass` subtitles and muxes the audio.
  - Pure FFmpeg layouts (`split`, `center`, `blur_bg`): perform seeking, `-filter_complex` filtering, subtitle burn-in, and encoding in a single pass with no intermediate file.
- **`renderer.py`**: groups words within the clip window into small chunks (`min_words..max_words`), applies an initial pop-in effect and word-by-word color highlighting in ASS v4.00+ format, placing the text just below the webcam/gameplay seam for `--layout split` or in the lower safe zone for all other layouts, and coordinates batch generation of videos, covers, `.txt`, and `.post.json`.
- **`cover.py`**: selects the best clean frame around the clip's audio/emotional peaks (sharpness, exposure, facial expressiveness), applies `1080x1920` reframing consistent with `--layout` without burned-in subtitles, classifies the mood (`rage`, `hype`, `shock`, `funny`, `drama`), places a punchy 2–6 word title with a highlighted power word while avoiding detected faces, and embeds the cover into the MP4 via lossless remux `-disposition:v:1 attached_pic`.
- **`tiktok.py`**: handles OAuth 2.0 + PKCE authentication with a local callback, automatic token refresh in `workspace/tiktok_auth.json`, collecting ready clips and their `.post.json` metadata, chunked upload to Content Posting API v2 (`direct` with `SELF_ONLY` fallback, or `inbox`), and the resumable scheduler backed by `workspace/tiktok_queue.json`.
- **`gui.py`**: dark-mode desktop interface in CustomTkinter that runs the pipeline in a subprocess, allows inspecting the split preview, and integrates `TikTokManagerWindow` for API configuration, account connection, and editing social copy for individual clips.

---

## 4. Dependencies and Requirements

### Python Environment
- **Python Version**: `>= 3.10` (the codebase uses PEP 604 `X | Y` union syntax; the local `venv/` uses **Python 3.12**).
- **Virtual Environment**: always use `./venv/bin/python` and `./venv/bin/pip` to run scripts or manage packages.

### Python Dependencies (`requirements.txt`)
| Package | Constraint | Project Usage |
| :--- | :--- | :--- |
| `yt-dlp` | `>=2025.1.1` | Download videos/VODs from YouTube, Twitch, and other platforms |
| `faster-whisper` | `>=1.1.0` | Local speech-to-text transcription based on CTranslate2 |
| `av` | `<19` | Multimedia decoding required by `faster-whisper` |
| `nvidia-cublas-cu12` | latest | CUDA 12 cuBLAS runtime loaded via `ctypes` by `transcriber.py` |
| `nvidia-cudnn-cu12` | `==9.*` | cuDNN 9 runtime for CUDA 12 without needing a system CUDA Toolkit |
| `opencv-python-headless` | `>=4.9` | Video analysis, histograms, Lanczos/Area crop/resize, and preview generation |
| `mediapipe` | `==0.10.21` | Face detection (`mp.solutions.face_detection`); pinned version |
| `numpy` | `<2` | Vectorized audio/video computation; kept `<2` for MediaPipe/OpenCV compatibility |
| `requests` | `>=2.31` | HTTP calls to local Ollama and TikTok Content Posting API v2 |
| `Pillow` | `>=10.0` | Multi-layer typography, glow/shadows, color filters, and JPEG 4:4:4 cover export |
| `customtkinter` | `>=5.2.2` | Dark-mode desktop interface (`gui.py`) and `TikTokManagerWindow` |

> **Note on version constraints**: do not remove the `numpy<2`, `av<19`, and `mediapipe==0.10.21` pins without verifying binary compatibility with CTranslate2 and the availability of `mp.solutions.face_detection`.

### System and External Dependencies
- **`ffmpeg` and `ffprobe`** *(required in `PATH`)*: must include `libass` (`ass=` filter), `libx264`, and optionally `h264_nvenc`.
- **NVIDIA GPU** *(optional but recommended)*: automatically leveraged in both `transcriber.py` (`cuda` `int8_float16`) and `reframer.py` (`h264_nvenc`, verified via a real test encode using `_nvenc_works()`), both with transparent fallback to CPU / `libx264`.
- **Ollama** *(optional)*: required only for `--mode ollama` and leveraged when active in `--mode hybrid` (`ollama serve` on `http://localhost:11434`, default model `qwen2.5:7b` configurable in `config.json`).
- **Subtitle Font**: `config.json` requests `"Montserrat ExtraBold"`; if missing on the system, `libass` automatically falls back to the default sans-serif font.

---

## 5. Useful Reference Commands

```bash
# Full pipeline (default auto mode + smart_face layout)
./venv/bin/python main.py --url "https://www.youtube.com/watch?v=..."

# Pipeline for streams/reactions with adaptive split-screen and title refinement via Ollama
./venv/bin/python main.py --url "https://www.twitch.tv/videos/..." --mode hybrid --layout smart_split

# Visual calibration of split or smart_split layout (writes workspace/split_preview*.png and exits)
./venv/bin/python main.py --layout split --split-preset cam_bottom_left --preview-split
./venv/bin/python main.py --layout smart_split --only 1 --preview-split

# Run a single step or targeted re-render of specific clips / covers only
./venv/bin/python main.py --step find --mode auto --max-clips 6 --force
./venv/bin/python main.py --step render --layout smart_split --only 1,3-4
./venv/bin/python main.py --step cover --layout smart_split --only 1,2

# Connect TikTok account and scheduled automatic publishing (e.g., 1 clip every 3 hours)
./venv/bin/python main.py --tiktok-connect
./venv/bin/python main.py --step publish --publish-every 3h --dry-run-tiktok
./venv/bin/python main.py --step publish --publish-every 3h
```

---

## 6. Critical Invariants and Data Contracts

When modifying the codebase, **never violate** the following internal contracts:

1. **Video Cut / Subtitle / Cover Synchronization (`clip_finder.clip_bounds`)**
   - Video trimming (`renderer.py` -> `reframer.render_clip`), `.ass` word extraction (`renderer.write_ass`), and cover frame selection (`cover.generate_cover`) must **exclusively** use `clip_finder.clip_bounds(clip, cfg)`.
   - Timestamp precision rule: whole-second timestamps (`"HH:MM:SS"`, produced by `ollama`/`manual`) automatically receive `+ clips.end_pad_seconds` (`0.8s`), whereas sub-second timestamps (`"HH:MM:SS.cc"`, produced by `auto`) are considered exact and do **not** receive padding.
2. **Schema of `workspace/clips.json`**
   - Expected format:
     ```json
     [
       {
         "title": "snake_case_slug",
         "start": "00:01:30.19",
         "end": "00:02:00.03",
         "hook": "Short English caption hook",
         "cover": "2-5 WORD THUMBNAIL TEXT",
         "score": 7.8,
         "post_title": "Catchy TikTok video title",
         "description": "Engaging 1-2 sentence description",
         "hashtags": ["#fyp", "#viral", "#foryou", "#clips"]
       }
     ]
     ```
   - The `"cover"`, `"mood"`, `"post_title"`, `"description"`, and `"hashtags"` fields are optional or automatically enriched: if missing, `cover.py` derives `cover`/`mood` and `clip_finder.enrich_clip_social` generates social metadata for TikTok. `title` is sanitized to `snake_case` (`[a-z0-9_]`) and made unique because it becomes part of the `<NN>_<title>.mp4` filename. Before regenerating `clips.json`, always back up the existing file as `clips.previous.json`.
3. **Subtitle Colors in BGR Order (ASS Format)**
   - In `config.json -> subtitles`, colors are 6-digit hex strings in **BGR** (`BBGGRR`) order, **not** RGB: for example, `"00FFFF"` is yellow and `"FFFFFF"` is white. Do not introduce standard RGB codes without conversion.
4. **Even Geometry and Pixel Format in FFmpeg / OpenCV**
   - Every width, height, and crop offset destined for `yuv420p` video must be an **even integer** (`val & ~1` in Python or `2*trunc(.../2)` in FFmpeg expressions). Every output must keep `setsar=1`, `-pix_fmt yuv420p`, and `-movflags +faststart`, without ever stretching the aspect ratio.
5. **Safe Paths for the FFmpeg `ass=` Filter**
   - Always go through `reframer._prepare_subs()`: FFmpeg is invoked with `cwd` set to the `.ass` file's directory, passing only the sanitized filename (`SAFE_NAME`), preventing `:`, spaces, or special characters in absolute paths from breaking the `-vf` / `-filter_complex` parser.
6. **Cache Semantics and `--force`**
   - The `download`, `transcribe`, and `find` steps are **idempotent with caching**: if their outputs in `workspace/` exist and `force=False`, they skip processing.
   - The `render` step instead **always overwrites** target files in `output/` to allow fast iteration on layouts, presets, and subtitle styling without having to pass `--force`.
7. **`.post.json` Contract and TikTok State Persistence**
   - Every rendered clip must have a consistent `<NN>_<title>.post.json` (`stem`, `title`, `hook`, `post_title`, `description`, `hashtags`, `caption`) produced by `renderer.write_post_files`.
   - `workspace/tiktok_auth.json` and `workspace/tiktok_queue.json` are persistent user state outside the video pipeline cache cycle: no download, transcription, clip-finding, or rendering operation may delete or reset them.

---

## 7. Development Rules and Coding Conventions

- **Codebase Language**: all source code (identifiers, docstrings, inline comments, `--help` messages, LLM prompts, and terminal logs) must be written in **English**, maintaining full consistency with existing modules.
- **Python Style and Typing**:
  - Use modern type hints (`Path | None`, `list[dict]`, `tuple[float, float]`), `pathlib.Path` instead of string path manipulation, and `@dataclass` for structured containers (`AudioProfile`, `Sentence`, `VideoInfo`, `CropGeom`, `Face`, `Shot`, `TikTokAccount`, `PostItem`).
  - Keep the architecture flat and lean: focused modules at the root, internal helpers prefixed with `_`, constants in `UPPER_SNAKE_CASE`, no unnecessary abstractions or non-essential dependencies.
- **Log Format**: use `print()` with the component prefix in square brackets: `[main]`, `[download]`, `[transcribe]`, `[find]`, `[reframe]`, `[render]`, `[cover]`, `[tiktok]`, `[gui]`. For single-line progress updates use `\r` with `end="", flush=True` followed by a final `print()`.
- **Resilience, Lazy Imports, and Fallbacks**:
  - Import heavy or optional libraries (`faster_whisper`, `ctranslate2`, `mediapipe`, `cv2`, `PIL`) lazily or guarded (`try/except ImportError`) so that `main.py --help` and pure FFmpeg layouts work instantaneously even in minimal environments.
  - Always preserve fallback mechanisms: `cuda -> cpu` in `transcriber.py`, `h264_nvenc -> libx264` (`_with_fallback`) in `reframer.py`, silent fallback in `hybrid` if Ollama is unreachable, and `SELF_ONLY` fallback in `tiktok.py` for unaudited apps.
  - In batch rendering (`renderer.render_all`), an error on a single clip must be caught, logged, and appended to the `failed` list without stopping rendering of subsequent clips.
  - Always delete temporary files (`temp_clip_*.mp4`, `_tmp_cover_*.mp4`, `_sub_*.ass`, `_preview_frame.png`) in `try ... finally` blocks using `unlink(missing_ok=True)` and remove any partial `.mp4` files if `ffmpeg` exits with an error.
- **Configuration (`config.json`)**:
  - New tuning parameters (thresholds, weights, dimensions, presets) should be added to `config.json` and read in code via `.get("key", default_value)` so as not to break pre-existing configuration files. Any explanatory notes in JSON use the `"_note"` key.
  - Any programmatic or manual edit to `config.json` must be **surgical** and leave the entire `"tiktok"` section intact.
- **Repository Hygiene and Secrets**:
  - Do not track or commit `venv/`, `__pycache__/`, `workspace/` (including `workspace/oauth_secrets.json` and `workspace/tiktok_auth.json`), or `output/`.
  - `config.json` must never store plaintext OAuth keys or secrets (`tiktok.client_key`, `tiktok.client_secret`, `youtube.client_id`, `youtube.client_secret` remain `""`; store secrets in `workspace/oauth_secrets.json` with `0600` permissions or env vars). Never expose credentials or OAuth tokens in logs or snippets.

---

## 8. Verifying and Testing Changes

Before finishing any change, verify the work with these checks in the listed order:

1. **Syntax and import check**:
   ```bash
   ./venv/bin/python -m py_compile oauth_secrets.py main.py gui.py web_api.py downloader.py transcriber.py clip_finder.py reframer.py cover.py renderer.py tiktok.py youtube_pub.py publisher.py scheduler.py
   ```
2. **Offline automated test suite (`unittest`)**:
   ```bash
   ./venv/bin/python -m unittest discover -s tests -v
   ```
3. **CLI smoke test (including download, TikTok, and multi-platform flags)**:
   ```bash
   ./venv/bin/python main.py --help
   ```
4. **Non-destructive TikTok protection check**:
   - If `config.json` was touched, verify with a **read-only** Python snippet that the file is valid JSON, that `tiktok.client_key`, `tiktok.client_secret`, `youtube.client_id`, and `youtube.client_secret` remain `""` (never plaintext secrets in `config.json`), that `tiktok.redirect_uri` is intact, and that `workspace/oauth_secrets.json` (`0600`) still holds the non-empty TikTok OAuth keys (without printing their values).
   - If you want to verify the publishing flow after changes to `main.py`, `clip_finder.py`, `renderer.py`, or `gui.py`, use **exclusively** dry-run mode:
     ```bash
     ./venv/bin/python main.py --step publish --dry-run-tiktok
     ```
   - **Never** perform real uploads, `workspace/` resets, or `--tiktok-disconnect` during tests.
5. **Quick layout/geometry test (if touching `reframer.py` or `config.json`)**:
   ```bash
   ./venv/bin/python main.py --layout split --preview-split
   ./venv/bin/python main.py --layout smart_split --only 1 --preview-split
   ```
6. **End-to-end test on a single clip and covers (if `workspace/` is already populated)**:
   ```bash
   ./venv/bin/python main.py --step cover --only 1 --layout smart_split
   ./venv/bin/python main.py --step render --only 1 --layout smart_face
   ```

---

## Engineering Discipline & Token Hygiene

- **Surgical diffs**: edit only the lines required for the task; never reformat or refactor unrelated code in large files (`clip_finder.py`, `gui.py`, `reframer.py`, `tiktok.py`). If requirements touching critical contracts are ambiguous, ask one targeted clarifying question before editing.
- **Minimal code & dependencies**: prefer the simplest working solution and place cohesive new features in dedicated flat-root modules instead of growing monolithic files. Do not add packages to `requirements.txt` when stdlib or existing dependencies suffice, and keep existing compatibility pins (`av<19`, `mediapipe==0.10.21`, `numpy<2`) intact.
- **Token hygiene**: on files over 1,000 lines, inspect targeted line ranges or symbols instead of reading entire files unnecessarily, and apply targeted patches rather than full-file rewrites.
