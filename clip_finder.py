"""Step 3: pick viral clips.

  --mode auto    (default) fully local multimodal highlight detector: audio loudness / dynamics from audio.wav
                 + speech pacing and hook words from words.json. No GPU, no Ollama, no network.
  --mode hybrid  auto, then an active LLM (Gemini/Groq/OpenAI-compat or local Ollama) polishes titles/hooks/copy (silent fallback).
  --mode llm     every audio-tagged transcript chunk goes to the active Cloud/Local LLM (falls back to auto if unavailable).
  --mode ollama  every transcript chunk goes to a local Ollama model; lines carry audio tags such as
                 [LOUD REACTION] so the model can "hear" hype moments.
  --mode manual  writes ready-to-paste prompt files into workspace/prompts/ (Claude Web), then validates clips.json.

clips.json (renderer compatible; the extra "score" key is ignored by the renderer):
  [{"title": "short_safe_filename", "start": "HH:MM:SS", "end": "HH:MM:SS", "hook": "English caption hook", "score": 8.4}]

Time stamps: transcript lines only have whole-second precision, so whole-second stamps ("00:02:57") get a small tail
pad when cutting (clips.end_pad_seconds). Auto mode knows word-accurate times and writes centisecond stamps
("00:02:51.80"); those are treated as exact and are cut without padding. parse_hms() reads both formats.
"""
import bisect
import json
import math
import re
import wave
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import requests

import clip_constraints
import face_identity
import llm_client
from transcriber import hms

MODES = ("auto", "hybrid", "llm", "ollama", "manual")
COUNT_MODES = ("auto", "fixed")
DEFAULT_AUTO_MIN_SCORE = 6.0
CLIPS_META = ".clips_meta.json"
LINE_RE = re.compile(r"^\[(\d+:\d{2}:\d{2}) - (\d+:\d{2}:\d{2})\]\s*(.*)$")


def resolve_count_settings(
    cfg: dict, count_mode: str | None = None, min_score: float | None = None
) -> tuple[str, float]:
    """Resolve effective (count_mode, min_score) from CLI overrides and config.json."""
    ccfg = cfg.get("clips", {})
    resolved_mode = str(
        count_mode if count_mode is not None else ccfg.get("count_mode", "auto")
    ).strip().lower()
    if resolved_mode not in COUNT_MODES:
        raise ValueError(f"unknown count_mode '{resolved_mode}' (use {', '.join(COUNT_MODES)})")
    raw_min = min_score if min_score is not None else ccfg.get("auto_min_score", DEFAULT_AUTO_MIN_SCORE)
    resolved_min = round(float(raw_min), 3)
    if not 1.0 <= resolved_min <= 10.0:
        raise ValueError(f"min_score must be between 1.0 and 10.0, got {resolved_min}")
    return resolved_mode, resolved_min


# ----------------------------------------------------------------------------- time helpers
def parse_hms(value) -> float:
    """'HH:MM:SS', 'HH:MM:SS.cc', 'MM:SS' or plain seconds -> float seconds."""
    if isinstance(value, (int, float)):
        return float(value)
    parts = str(value).strip().split(":")
    if not 1 <= len(parts) <= 3:
        raise ValueError(f"bad timestamp: {value!r}")
    seconds = 0.0
    for part in parts:
        seconds = seconds * 60 + float(part)
    return seconds


def fmt_time(t: float) -> str:
    cs = max(0, int(round(t * 100)))
    return f"{cs // 360000:02d}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def stamp(t: float) -> str:
    """Whole seconds -> 'HH:MM:SS' (schema format); sub-second precision -> 'HH:MM:SS.cc'."""
    if abs(t - round(t)) < 0.005:
        return hms(round(t))
    return fmt_time(t)


def clip_bounds(clip: dict, cfg: dict) -> tuple[float, float]:
    """Exact (start, end) in seconds used for cutting AND for subtitle windows.
    Whole-second ends come from whole-second transcript lines (the real end can be up to 1 s later), so they get
    clips.end_pad_seconds. Sub-second ends are exact (auto mode) and are used as they are."""
    start, end = parse_hms(clip["start"]), parse_hms(clip["end"])
    if abs(end - round(end)) < 1e-6:
        end += float(cfg.get("clips", {}).get("end_pad_seconds", 0.8))
    return start, end


def _clip01(x: float) -> float:
    return float(min(1.0, max(0.0, x)))


# ----------------------------------------------------------------------------- transcript handling
def load_segments(transcript: Path) -> list[tuple[float, float, str]]:
    segs = []
    for line in transcript.read_text(encoding="utf-8").splitlines():
        m = LINE_RE.match(line.strip())
        if m:
            segs.append((parse_hms(m[1]), parse_hms(m[2]), m[3]))
    if not segs:
        raise ValueError(f"No '[HH:MM:SS - HH:MM:SS] text' lines found in {transcript}")
    return segs


def load_words(path: Path) -> list[dict]:
    if not path.exists():
        raise FileNotFoundError(f"{path} not found - run the transcribe step first")
    data = json.loads(path.read_text(encoding="utf-8"))
    words = []
    for w in data:
        if isinstance(w, dict) and str(w.get("word", "")).strip() and "start" in w and "end" in w:
            start = float(w["start"])
            words.append({"word": str(w["word"]).strip(), "start": start, "end": max(float(w["end"]), start + 0.02)})
    if not words:
        raise ValueError(f"{path} contains no words")
    words.sort(key=lambda w: w["start"])
    return words


def make_chunks(segs, chunk_minutes: float, overlap_seconds: float):
    """Split segments into ~chunk_minutes chunks; consecutive chunks share a short overlap
    so a moment straddling a boundary is still seen whole by at least one chunk."""
    size = chunk_minutes * 60
    overlap = min(overlap_seconds, size / 4)
    chunks, cur, chunk_start = [], [], segs[0][0]
    for seg in segs:
        if cur and seg[0] - chunk_start >= size:
            chunks.append(cur)
            cur = [s for s in cur if s[0] >= seg[0] - overlap]
            chunk_start = cur[0][0] if cur else seg[0]
        cur.append(seg)
    if cur:
        chunks.append(cur)
    return chunks


def per_chunk_range(
    chunk,
    cfg: dict,
    total_chunks: int = 1,
    max_clips: int | None = None,
    count_mode: str = "auto",
    min_score: float | None = None,
    chunk_minutes: float | None = None,
) -> tuple[int, int]:
    """How many clips to ask the LLM for in this chunk (0..hi in auto count_mode, target range in fixed)."""
    _ = min_score
    ccfg = cfg["clips"]
    dur = max(0.0, chunk[-1][1] - chunk[0][0])
    full = float(chunk_minutes if chunk_minutes is not None else cfg.get("ollama", {}).get("chunk_minutes", 15)) * 60
    scale = min(1.0, dur / full) if full > 0 else 1.0
    fit_cap = max(1, int(dur // max(float(ccfg.get("min_seconds", 25)), 10.0)))
    base_hi = max(1, round(int(ccfg.get("per_chunk_max", 6)) * scale))

    if count_mode == "auto":
        hi = base_hi
        if max_clips is not None and total_chunks >= 1:
            needed = math.ceil(max_clips / total_chunks)
            if needed > hi:
                hi = min(fit_cap, needed + (1 if total_chunks > 1 else 0))
            hi = max(1, min(hi, max_clips, fit_cap))
        else:
            hi = max(1, min(hi, fit_cap))
        return 0, hi

    lo = max(1, min(fit_cap, round(int(ccfg.get("per_chunk_min", 3)) * scale)))
    hi = max(lo, min(fit_cap, base_hi))
    if max_clips is not None and total_chunks >= 1:
        needed = math.ceil(max_clips / total_chunks)
        lo = min(fit_cap, max(1, needed))
        hi = min(fit_cap, max(lo, needed + (2 if total_chunks > 1 or max_clips < fit_cap else 0)))
    return lo, hi


# ----------------------------------------------------------------------------- audio analysis (wave + numpy only)
@dataclass
class AudioProfile:
    win: float            # window length in seconds (0.5)
    db: np.ndarray        # RMS loudness per window, dBFS
    z: np.ndarray         # robust z-score of the loudness vs the video's median speech loudness
    jump: np.ndarray      # dB rise of each window over the preceding ~2.5 s (quiet setup -> loud payoff)
    exc: np.ndarray       # 0..1 excitement = loudness spike + sudden dynamic jump
    median_db: float

    def span(self, t0: float, t1: float) -> slice:
        last = max(len(self.db) - 1, 0)
        i0 = min(max(int(t0 / self.win), 0), last)
        i1 = min(len(self.db), max(i0 + 1, int(math.ceil(t1 / self.win))))
        return slice(i0, i1)


def load_audio_profile(audio: Path, acfg: dict) -> AudioProfile | None:
    """Short-window RMS loudness of workspace/audio.wav, normalised against the video's median loudness.
    Reads in ~60 s blocks, so multi-hour VODs never have to fit in memory."""
    if not audio.exists():
        print(f"[find] {audio.name} not found: audio signals disabled")
        return None
    win = float(acfg.get("window_seconds", 0.5))
    levels = []
    try:
        with wave.open(str(audio), "rb") as wf:
            rate, channels, width = wf.getframerate(), wf.getnchannels(), wf.getsampwidth()
            if width != 2:
                print(f"[find] {audio.name} is not 16-bit PCM: audio signals disabled")
                return None
            per = max(1, int(round(rate * win)))
            win = per / rate
            while True:
                raw = wf.readframes(per * 120)
                if not raw:
                    break
                x = np.frombuffer(raw, dtype="<i2").astype(np.float32)
                if channels > 1:
                    x = x[: x.size // channels * channels].reshape(-1, channels).mean(axis=1)
                n = x.size // per
                if n:
                    body = x[: n * per].reshape(n, per)
                    levels.append(np.sqrt((body * body).mean(axis=1)))
    except (wave.Error, OSError, EOFError) as exc:
        print(f"[find] cannot read {audio.name} ({exc}): audio signals disabled")
        return None
    if not levels:
        return None

    db = 20.0 * np.log10(np.concatenate(levels) / 32768.0 + 1e-6)
    floor = float(np.percentile(db, 10))
    active = db[db > floor + 8.0]                     # speech / game audio, not the noise floor
    if active.size < max(10, 0.1 * db.size):
        active = db
    median = float(np.median(active))
    mad = float(np.median(np.abs(active - median)))
    scale = max(1.4826 * mad, float(acfg.get("min_scale_db", 2.5)))
    z = (db - median) / scale

    idx = np.arange(db.size)                          # baseline = mean of the previous 5 windows (2.5 s)
    lo = np.maximum(idx - 5, 0)
    csum = np.concatenate(([0.0], np.cumsum(db)))
    base = (csum[idx] - csum[lo]) / np.maximum(idx - lo, 1)
    base[0] = db[0]
    jump = db - base

    spike = np.clip(z / 3.5, 0.0, 1.0)
    exc = np.clip(0.7 * spike + 0.3 * np.clip(jump / 12.0, 0.0, 1.0), 0.0, 1.0)
    print(f"[find] audio: {db.size} windows of {win:g}s, median loudness {median:.1f} dBFS")
    return AudioProfile(win, db, z, jump, exc, median)


def make_tagger(profile: AudioProfile | None, acfg: dict):
    """(start, end) -> '[SHOUTING]' | '[LOUD REACTION]' | '[SUDDEN BURST]' | '' for transcript lines."""
    if profile is None:
        return None
    loud = float(acfg.get("tag_loud_z", 2.3))
    shout = float(acfg.get("tag_shout_z", 3.5))
    jump_db = float(acfg.get("tag_jump_db", 10.0))

    def tagger(start: float, end: float) -> str:
        sl = profile.span(start, end + 1.0)  # transcript lines are floored to whole seconds
        z = profile.z[sl]
        if z.size == 0:
            return ""
        zs = float(np.sort(z)[-2:].mean())   # two loudest windows: a single click or key press is ignored
        if zs >= shout:
            return "[SHOUTING]"
        if zs >= loud:
            return "[LOUD REACTION]"
        if float(profile.jump[sl].max()) >= jump_db and zs >= 1.0:
            return "[SUDDEN BURST]"
        return ""

    return tagger


# ----------------------------------------------------------------------------- prompt (manual + ollama)
LANG_NAMES = {
    "en": "English",
    "it": "Italian",
    "es": "Spanish",
    "fr": "French",
    "de": "German",
    "pt": "Portuguese",
}


def _lang_name(lang: str | None) -> str:
    code = str(lang or "en").strip().lower().split("-")[0].split("_")[0]
    return LANG_NAMES.get(code, "English")


def build_prompt(chunk, index: int, total: int, ccfg: dict, as_object: bool = False,
                 tagger=None, per_chunk: tuple[int, int] = (3, 6), lang: str = "en",
                 used_titles: list[str] | None = None, used_tags: list[str] | None = None,
                 count_mode: str = "auto", min_score: float | None = None,
                 ai_instructions: str = "") -> str:
    lo, hi = int(ccfg["min_seconds"]), int(ccfg["max_seconds"])
    aim_lo, aim_hi = max(lo, 30), min(hi, 60)
    if aim_lo > aim_hi:
        aim_lo, aim_hi = lo, hi
    n_lo, n_hi = per_chunk
    eff_min = float(min_score if min_score is not None else ccfg.get("auto_min_score", DEFAULT_AUTO_MIN_SCORE))
    target_lang = _lang_name(lang)
    lines = []
    for s, e, t in chunk:
        tag = tagger(s, e) if tagger else ""
        lines.append(f"[{hms(s)} - {hms(e)}] {tag + ' ' if tag else ''}{t}")
    body = "\n".join(lines)
    schema = ('{"title": "snake_case_title", "start": "HH:MM:SS", "end": "HH:MM:SS", '
              '"hook": "On-screen caption hook", "cover": "2-5 WORD THUMBNAIL TEXT", '
              '"post_title": "Specific Catchy TikTok Video Title", '
              '"description": "Clip-specific 1-2 sentence context + unique comment question", '
              '"hashtags": ["#specifictopic", "#clipdetail", "#niche", "#fyp"], "score": 8}')
    if as_object:
        empty_ex = ' (or {"clips": []} if 0 moments qualify)' if count_mode == "auto" else ""
        output = f'Return ONLY a JSON object, no commentary{empty_ex}: {{"clips": [{schema}, ...]}}'
    else:
        empty_ex = " (or [] if 0 moments qualify)" if count_mode == "auto" else ""
        output = f"Return ONLY a JSON array, no commentary and no markdown fences{empty_ex}: [{schema}, ...]"
    if count_mode == "auto":
        task_instruction = (
            f"Select 0 to {n_hi} genuinely strong moments from this chunk that would perform best as standalone "
            f"vertical clips (returning 0 clips is completely fine if this chunk has nothing standout — NEVER pad "
            f"with weak filler just to reach a number). Only pick moments that genuinely deserve a viral quality "
            f"score of {eff_min:g}/10 or higher."
        )
    else:
        range_txt = f"{n_lo}" if n_lo == n_hi else f"{n_lo} to {n_hi}"
        task_instruction = (
            f"Select {range_txt} non-overlapping moments from this chunk ranked by viral potential so the full "
            f"video reaches its exact target clip count (aim for at least {n_lo}; return fewer only if this chunk "
            f"is physically too short to fit {n_lo} non-overlapping clips of {lo}+ seconds)."
        )
    tag_help = ""
    if tagger:
        tag_help = (
            "\nSome lines start with an AUDIO TAG measured from the real audio track: [SHOUTING] = very loud "
            "shouting or screaming, [LOUD REACTION] = clear volume spike (laughing, yelling, a big reaction), "
            "[SUDDEN BURST] = sudden jump from quiet to loud. Strongly prefer moments that contain these tags "
            "(for example a hot take or a story with a loud payoff), but the words must still make a good clip "
            "on their own.\n"
        )
    diversity_note = ""
    if used_titles or used_tags:
        prev_t = "; ".join(used_titles[-8:]) if used_titles else "none yet"
        prev_h = " ".join(used_tags[-16:]) if used_tags else "none yet"
        diversity_note = (
            "\nCROSS-CLIP DIVERSITY (already used in earlier chunks — NEVER repeat these angles, phrasings or topic tags):\n"
            f"- Previous post_titles: {prev_t}\n"
            f"- Previous topic hashtags: {prev_h}\n"
        )
    custom_block = clip_constraints.format_prompt_instructions(ai_instructions, count_mode=count_mode)
    return f"""You are a short-form video editor who finds viral moments in livestream and YouTube transcripts for {target_lang}-speaking TikTok, Instagram Reels and YouTube Shorts audiences.

Below is chunk {index} of {total} of a transcript ({hms(chunk[0][0])} to {hms(chunk[-1][1])}). Every line looks like "[HH:MM:SS - HH:MM:SS] spoken text".
{tag_help}{diversity_note}{custom_block}
TASK
{task_instruction}

WHAT GOES VIRAL (highest priority first)
1. Rage, crashout and meltdown moments, sudden emotional explosions.
2. Hot takes and spicy opinions people will argue about in the comments.
3. Funny chat banter, roasts and fast back-and-forth with chat or guests.
4. Complete mini-stories (setup, escalation, payoff) that fit in {aim_lo}-{aim_hi} seconds.
5. Shocking reveals, jump-scares, epic fails, clutch plays, "wait, WHAT?" beats.

HARD RULES
- Duration must be between {lo} and {hi} seconds. Aim for {aim_lo}-{aim_hi} seconds.
- The first 3 seconds must hook the viewer: open on a punchy statement, question, shock or bold claim. Never open on filler ("so", "um", "anyway"), greetings, or mid-sentence.
- End right after the punchline, payoff or reaction. Never end mid-thought.
- Self-contained: it must make sense with zero context. Skip inside jokes, sponsor reads, setup/BRB talk, game-lobby chatter, dead air, and donation or sub alerts unless the reaction is the joke.
- Clips must not overlap each other.
- "start" is the start time of the FIRST transcript line you use and "end" is the end time of the LAST line you use. Copy the timestamps exactly (HH:MM:SS). Never invent times outside this chunk.

FIELDS (Write hook, cover, post_title, description and hashtags in {target_lang})
- "title": lowercase snake_case, 2-6 words, only a-z, 0-9 and underscores, naming the specific topic/joke of THIS clip (never generic like "what_the_fuck").
- "hook": {target_lang} on-screen caption, at most 12 words, creates curiosity or provokes emotion, no hashtags, no emoji.
- "cover": ultra-short thumbnail headline, 2-5 words, punchy and readable on a tiny phone grid, no hashtags, no emoji.
- "post_title": catchy human-readable TikTok title in {target_lang}, 5-11 words, no hashtags. MUST reference the specific quote, entity, or twist of THIS clip; every clip MUST use a different wording structure and opening words.
- "description": engaging 1-2 sentence TikTok post description in {target_lang} summarizing what specifically happens in THIS clip and ending with a topic-relevant question/comment prompt, no hashtags. NEVER repeat generic boilerplate like "Watch till the end!" across multiple clips.
- "hashtags": JSON array of 5-7 lowercase hashtags starting with "#": put 3-4 specific topic/entity/concept hashtags unique to THIS clip first, then 1-2 niche tags and 1-2 discovery tags. Do NOT reuse the exact same hashtag set across clips.
- "score": integer 1-10, how likely the clip is to go viral (10 = near-certain, 5 = decent, 1 = weak). Be honest and spread the scores out; do not give every clip 8 or more.

OUTPUT
{output}

TRANSCRIPT
{body}
"""


# ----------------------------------------------------------------------------- JSON handling
def _json_values(text: str) -> list:
    """Every top-level JSON array/object found in text (tolerates fences, chatter, several pasted replies)."""
    text = re.sub(r"```(?:json)?", "", text)
    decoder, values, i = json.JSONDecoder(), [], 0
    while i < len(text):
        if text[i] in "[{":
            try:
                value, end = decoder.raw_decode(text, i)
                values.append(value)
                i = end
                continue
            except json.JSONDecodeError:
                pass
        i += 1
    return values


def _parse_model_output(text: str) -> list[dict] | None:
    """Clip dicts from model output; None means no JSON was found at all (empty list = valid 'no clips')."""
    values = _json_values(text)
    if not values:
        return None
    items = []
    for value in values:
        if isinstance(value, list):
            items += [v for v in value if isinstance(v, dict)]
        elif isinstance(value, dict):
            if isinstance(value.get("clips"), list):
                items += [v for v in value["clips"] if isinstance(v, dict)]
            elif "start" in value and "end" in value:
                items.append(value)
    return items


# ----------------------------------------------------------------------------- validation / ranking
def _nearest(sorted_values: list[float], t: float) -> float:
    i = bisect.bisect_left(sorted_values, t)
    return min(sorted_values[max(0, i - 1): i + 1], key=lambda v: abs(v - t))


def _slug(text, fallback: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", str(text or "").lower()).strip("_")[:48].strip("_")
    return slug or fallback


def _score(value) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v != v:
        return None
    return round(min(10.0, max(1.0, v)), 1)


def normalize_clips(items: list[dict], segs, ccfg: dict, snap: bool, default_score: float | None = None,
                    tcfg: dict | None = None, lang: str = "en") -> list[dict]:
    """Validate, optionally snap to transcript line boundaries, and enforce min/max duration."""
    starts = sorted(s[0] for s in segs)
    ends = sorted(s[1] for s in segs)
    total_end = ends[-1] + 1.0  # transcript line ends are floored to whole seconds
    min_s, max_s = float(ccfg["min_seconds"]), float(ccfg["max_seconds"])
    clips = []
    for n, item in enumerate(items, 1):
        try:
            start, end = parse_hms(item["start"]), parse_hms(item["end"])
        except (KeyError, ValueError, TypeError):
            print(f"[find] skipping clip #{n}: missing or invalid start/end")
            continue
        is_reviewed = "enabled" in item
        if snap:  # small local models hallucinate timestamps; snap them to real line boundaries
            start, end = _nearest(starts, start), _nearest(ends, end)
        if is_reviewed:
            if start < 0.0 or end <= start:
                print(f"[find] skipping clip #{n}: invalid reviewed range {hms(start)}-{hms(end)}")
                continue
        else:
            end = min(end, total_end)
            if start >= total_end or end <= start:
                print(f"[find] skipping clip #{n}: range {hms(start)}-{hms(end)} is outside the transcript")
                continue
            if end - start > max_s:  # trim over-long clips back to the last line end that fits
                fitting = [e for e in ends if start < e <= start + max_s]
                if not fitting:
                    print(f"[find] skipping clip #{n}: longer than {max_s:.0f}s and cannot be trimmed")
                    continue
                end = max(fitting)
            if end - start < min_s:
                print(f"[find] skipping clip #{n}: only {end - start:.0f}s (minimum {min_s:.0f}s)")
                continue
        title = _slug(item.get("title"), f"clip_{n:02d}")
        hook = str(item.get("hook") or title.replace("_", " ")).strip()
        cover = " ".join(str(item.get("cover") or "").split())
        mood = str(item.get("mood") or "").strip().lower()
        score = _score(item.get("score"))
        window_text = " ".join(t for s, e, t in segs if e > start and s < end)
        entry = {"title": title, "start": start, "end": end, "hook": hook,
                 "score": score if score is not None else default_score}
        if is_reviewed:
            entry["enabled"] = bool(item["enabled"])
        if cover:
            entry["cover"] = cover
        if mood:
            entry["mood"] = mood
        if item.get("post_title"):
            entry["post_title"] = " ".join(str(item["post_title"]).split())
            entry["_explicit_post_title"] = True
        if item.get("description"):
            entry["description"] = " ".join(str(item["description"]).split())
            entry["_explicit_description"] = True
        if item.get("hashtags"):
            entry["hashtags"] = item["hashtags"]
            entry["_explicit_hashtags"] = True
        clips.append(entry)
    return clips


def dedupe(clips: list[dict], ratio: float) -> list[dict]:
    """Drop overlapping clips, keeping the higher-scored one (earlier one on ties); returns chronological order."""
    kept = []
    for c in sorted(clips, key=lambda c: (-(c.get("score") or 0.0), c["start"])):
        length = c["end"] - c["start"]
        duplicate = False
        for k in kept:
            inter = min(c["end"], k["end"]) - max(c["start"], k["start"])
            if inter > 0 and inter / min(length, k["end"] - k["start"]) >= ratio:
                duplicate = True
                break
        if not duplicate:
            kept.append(c)
    return sorted(kept, key=lambda c: c["start"])


def _unique_titles(clips: list[dict]) -> None:
    seen: dict[str, int] = {}
    for c in clips:
        base = c["title"]
        seen[base] = seen.get(base, 0) + 1
        if seen[base] > 1:
            c["title"] = f"{base}_{seen[base]}"


def _finalize(
    clips: list[dict],
    ratio: float,
    max_clips: int | None = None,
    count_mode: str = "auto",
    min_score: float | None = None,
) -> list[dict]:
    kept = dedupe(clips, ratio)
    if count_mode == "auto" and min_score is not None and any(c.get("score") is not None for c in kept):
        kept = [c for c in kept if c.get("score") is None or float(c["score"]) >= min_score]
    if max_clips and len(kept) > max_clips:
        if any(c.get("score") is not None for c in kept):
            best = sorted(kept, key=lambda c: (-(c.get("score") or 0.0), c["start"]))[:max_clips]
            kept = sorted(best, key=lambda c: c["start"])
            print(f"[find] keeping the best {max_clips} clip(s) by score")
        elif count_mode == "fixed" or min_score is not None:
            kept = kept[:max_clips]
            print(f"[find] keeping the first {max_clips} clip(s) (no scores present)")
        else:
            print(f"[find] {len(kept)} clips but none has a score to rank by: keeping all of them")
    final = []
    for c in kept:
        item = {"title": c["title"], "start": stamp(c["start"]), "end": stamp(c["end"]), "hook": c["hook"]}
        if c.get("cover"):
            item["cover"] = c["cover"]
        if c.get("mood"):
            item["mood"] = c["mood"]
        if c.get("post_title"):
            item["post_title"] = c["post_title"]
        if c.get("description"):
            item["description"] = c["description"]
        if c.get("hashtags"):
            item["hashtags"] = c["hashtags"]
        if c.get("score") is not None:
            item["score"] = c["score"]
        if "enabled" in c:
            item["enabled"] = bool(c["enabled"])
        final.append(item)
    _unique_titles(final)
    return final


def _print_clips(clips: list[dict], details: list[str] | None = None) -> None:
    for i, c in enumerate(clips, 1):
        length = parse_hms(c["end"]) - parse_hms(c["start"])
        score = f"  score {c['score']:.1f}" if c.get("score") is not None else ""
        print(f"        {i:02d}  {c['start']} -> {c['end']} ({length:.0f}s){score}  {c['title']}")
        if details and i - 1 < len(details) and details[i - 1]:
            print(f"            {details[i - 1]}")


def _save(clips: list[dict], path: Path, details: list[str] | None = None, backup: bool = False) -> None:
    if backup and path.exists():
        path.replace(path.with_name("clips.previous.json"))
        print("[find] previous clips.json kept as clips.previous.json")
    path.write_text(json.dumps(clips, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"[find] {len(clips)} clip(s) -> {path}")
    _print_clips(clips, details)


def _read_clips_meta(workspace: Path) -> dict | None:
    meta_path = workspace / CLIPS_META
    if not meta_path.exists():
        return None
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _face_refs_meta_state(
    workspace: Path,
    ai_instructions: str = "",
    face_refs: list[str] | str | None = None,
) -> tuple[list[face_identity.FaceRef], list[str], str]:
    """Resolve target face refs and compute stable (refs, names, hash) for clips_meta.json."""
    resolved = face_identity.resolve_target_refs(workspace, ai_instructions, face_refs)
    if resolved:
        names = sorted({r.name for r in resolved})
        return resolved, names, face_identity.refs_fingerprint(resolved)
    tokens = face_identity.parse_face_ref_tokens(face_refs)
    if tokens:
        names = sorted(tokens, key=str.lower)
        token_hash = clip_constraints.instructions_hash(",".join(t.lower() for t in names))
        return [], names, token_hash
    return [], [], ""


def _write_clips_meta(
    workspace: Path,
    clips_path: Path,
    transcript: Path,
    mode: str,
    max_clips: int,
    ccfg: dict,
    count: int,
    count_mode: str = "auto",
    min_score: float | None = None,
    ai_instructions: str = "",
    min_face_seconds: float = 0.0,
    face_refs: list[str] | str | None = None,
) -> None:
    eff_min = round(
        float(min_score if min_score is not None else ccfg.get("auto_min_score", DEFAULT_AUTO_MIN_SCORE)),
        3,
    )
    cleaned_ai = clip_constraints.clean_instructions(ai_instructions)
    eff_face = clip_constraints.effective_min_face_seconds(min_face_seconds, cleaned_ai)
    _, ref_names, refs_hash = _face_refs_meta_state(workspace, cleaned_ai, face_refs)
    meta = {
        "mode": mode,
        "count_mode": count_mode,
        "min_score": eff_min,
        "max_clips": int(max_clips),
        "clips_count": int(count),
        "min_seconds": float(ccfg["min_seconds"]),
        "max_seconds": float(ccfg["max_seconds"]),
        "ai_instructions": cleaned_ai,
        "ai_instructions_hash": clip_constraints.instructions_hash(cleaned_ai),
        "min_face_seconds": round(eff_face, 3),
        "face_refs": ref_names,
        "face_refs_hash": refs_hash,
        "clips_mtime_ns": clips_path.stat().st_mtime_ns,
        "transcript_mtime_ns": transcript.stat().st_mtime_ns,
    }
    try:
        (workspace / CLIPS_META).write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


def clear_clips_meta(workspace: Path) -> None:
    (workspace / CLIPS_META).unlink(missing_ok=True)


def _clear_stale_clips_on_empty(workspace: Path, clips_path: Path) -> None:
    """Remove any stale clips.json (moving it to clips.previous.json) when count_mode='auto' yields 0 clips."""
    clear_clips_meta(workspace)
    if clips_path.exists():
        clips_path.replace(clips_path.with_name("clips.previous.json"))
        print("[find] moved previous clips.json to clips.previous.json")


def clips_need_refresh(
    workspace: Path,
    cfg: dict,
    mode: str,
    max_clips: int,
    count_mode: str = "auto",
    min_score: float | None = None,
    ai_instructions: str = "",
    min_face_seconds: float = 0.0,
    face_refs: list[str] | str | None = None,
) -> bool:
    """True when an auto/LLM-generated clips.json exists on disk but was built for different selection parameters."""
    if mode == "manual":
        return False
    count_mode, eff_min = resolve_count_settings(cfg, count_mode, min_score)
    ai_hash = clip_constraints.instructions_hash(ai_instructions)
    eff_face = clip_constraints.effective_min_face_seconds(min_face_seconds, ai_instructions)
    _, _, refs_hash = _face_refs_meta_state(workspace, ai_instructions, face_refs)
    clips_path = workspace / "clips.json"
    transcript = workspace / "transcript.txt"
    if not (clips_path.exists() and transcript.exists()):
        return False
    meta = _read_clips_meta(workspace)
    if meta is not None:
        if meta.get("hand_edited") or meta.get("clips_mtime_ns") != clips_path.stat().st_mtime_ns:
            return False  # hand-edited after generation; never overwrite silently
        meta_ai_hash = (
            str(meta["ai_instructions_hash"])
            if "ai_instructions_hash" in meta
            else clip_constraints.instructions_hash(meta.get("ai_instructions"))
        )
        meta_face = float(meta.get("min_face_seconds", 0.0) or 0.0)
        meta_refs_hash = str(meta.get("face_refs_hash", "") or "")
        if (
            meta.get("max_clips") != max_clips
            or meta.get("mode") != mode
            or meta.get("count_mode") != count_mode
            or meta_ai_hash != ai_hash
            or abs(meta_face - eff_face) > 1e-6
            or meta_refs_hash != refs_hash
        ):
            return True
        meta_min = meta.get("min_score")
        if (count_mode == "auto" or min_score is not None) and (
            meta_min is None or abs(float(meta_min) - eff_min) > 1e-6
        ):
            return True
        return False
    try:
        items = _parse_model_output(clips_path.read_text(encoding="utf-8"))
    except OSError:
        return False
    if not items or any("enabled" in it for it in items) or not any(it.get("score") is not None for it in items):
        return False  # hand-reviewed or custom/manual clips; preserve as-is
    if ai_hash or eff_face > 0.0 or refs_hash:
        return True
    if count_mode == "auto":
        return len(items) > max_clips or any(
            it.get("score") is not None and float(it["score"]) < eff_min for it in items
        )
    return len(items) != max_clips


def read_clips(path: Path, segs, ccfg: dict, max_clips: int | None = None,
               tcfg: dict | None = None, lang: str = "en") -> list[dict]:
    """Read + validate a clips.json (also accepts several pasted JSON replies / fenced JSON)."""
    items = _parse_model_output(path.read_text(encoding="utf-8"))
    if items is None:
        raise ValueError(f"{path} does not contain valid JSON")
    is_reviewed = any(isinstance(it, dict) and "enabled" in it for it in items)
    norm = normalize_clips(items, segs, ccfg, snap=False, tcfg=tcfg, lang=lang)
    if is_reviewed:
        kept = sorted(norm, key=lambda c: c["start"])
        enrich_clips_social_batch(kept, segs, tcfg=tcfg, lang=lang, overwrite=False)
        clips = _finalize(kept, ratio=1.01, max_clips=None)
    else:
        kept = dedupe(norm, ccfg.get("dedupe_overlap_ratio", 0.5))
        if max_clips and len(kept) > max_clips and any(c.get("score") is not None for c in kept):
            best = sorted(kept, key=lambda c: (-(c.get("score") or 0.0), c["start"]))[:max_clips]
            kept = sorted(best, key=lambda c: c["start"])
        enrich_clips_social_batch(kept, segs, tcfg=tcfg, lang=lang, overwrite=False)
        clips = _finalize(kept, ccfg.get("dedupe_overlap_ratio", 0.5), max_clips)
    if not clips:
        raise ValueError(f"{path} contains no usable clips (check timestamps against transcript.txt)")
    return clips


# ----------------------------------------------------------------------------- auto mode: text signals
HOOK_RULES = [(re.compile(p), w) for p, w in (
    (r"\bno way\b", 1.0),
    (r"\bare you (?:serious|kidding|insane|joking)\b|\byou(?:'re| are) kidding\b", 1.0),
    (r"\bwait\b", 0.9),
    (r"\bwhat the\b", 0.9),
    (r"\boh my (?:god|gosh)\b|\bomg\b", 0.9),
    (r"\bi can'?t believe\b", 0.9),
    (r"\bhold (?:on|up)\b", 0.8),
    (r"\bwhat is (?:he|she|this|that|happening|going on)\b|\bwhat are (?:you|they) (?:doing|saying)\b", 0.8),
    (r"\bbro\b|\bbruh\b|\bdude\b", 0.7),
    (r"\bunbelievable\b|\binsane\b|\bunreal\b|\bcrazy\b|\bwild\b", 0.7),
    (r"\bliterally\b", 0.6),
    (r"\bhere'?s the thing\b|\blet me tell you\b|\blisten\b|\bi swear\b|\bseriously\b", 0.6),
    (r"\bworst\b|\bbest\b|\boverrated\b|\bunderrated\b|\btrash\b|\bgarbage\b|\bscam\b", 0.6),
    (r"\b(?:why|how) (?:would|did|is|are|do|does|can|could)\b", 0.6),
    (r"\bactually\b", 0.5),
    (r"\bshut up\b|\bstop\b|\bget out\b", 0.5),
    (r"\bnever\b|\bnobody\b|\beveryone\b", 0.4),
)]
PROFANITY_RE = re.compile(r"\b(?:fuck\w*|shit\w*|damn\w*|wtf|wth|bitch\w*|crap|asshole|dumbass|hell no)\b")
FILLER_RE = re.compile(
    r"\bsubscrib\w*|\bsponsor\w*|link in (?:the |my )?(?:description|bio|chat)|\bwelcome back\b|"
    r"\bwelcome to (?:the|my|today)\b|\bthanks for (?:watching|tuning in)\b|\bdon'?t forget to\b|"
    r"\bhit the (?:bell|like)\b|\bpatreon\b|\bdiscount code\b|\buse code\b|\bbrought to you by\b|"
    r"\bturn on notifications\b|\bsmash (?:that )?like\b|\bfollow (?:me|the channel)\b|"
    r"\bin today'?s video\b|\bbefore we (?:start|get started|begin)\b|\bsee you (?:in the )?next\b"
)
OPEN_FILLER_RE = re.compile(r"^(?:so|um+|uh+|and|but|anyway|anyways|okay|ok|yeah|well|like|alright|right)\b[,.\s]")
TERMINAL = (".", "?", "!", "…")


def _is_terminal(token: str) -> bool:
    return token.rstrip("\"')]”’»").endswith(TERMINAL)


def text_signals(text: str, rules) -> tuple[float, list[str], int, int, int]:
    """(hook score 0-2, matched phrases, question marks, exclamation marks, profanity count)."""
    t = text.lower().replace("’", "'")
    hits, matched = 0.0, []
    for rx, weight in rules:
        m = rx.search(t)
        if m:
            hits += weight
            matched.append(m.group(0).strip())
    return min(hits, 2.0), matched, t.count("?"), t.count("!"), len(PROFANITY_RE.findall(t))


def title_from(text: str, fallback: str) -> str:
    words = [w for w in re.findall(r"[a-z0-9]+", text.lower().replace("'", "").replace("’", ""))
             if w not in ("um", "uh", "umm", "uhh")]
    return _slug("_".join(words[:6]), fallback) if len(words) >= 2 else fallback


DANGLING_WORDS = {
    "a", "an", "the", "to", "of", "in", "on", "at", "by", "for", "with", "from", "into", "onto",
    "and", "or", "but", "so", "if", "as", "is", "are", "was", "were", "be", "been", "am",
    "that", "this", "these", "those", "my", "your", "his", "her", "its", "our", "their",
}
GENERIC_CLAUSE_RE = re.compile(
    r"^(?:what the (?:fuck|hell|heck)|oh my (?:god|gosh)|are you (?:kidding|serious)|"
    r"wait(?: a (?:second|minute))?|hold (?:on|up)|bro+|bruh|dude|man|yo+|hey|listen|look)"
    r"(?:\s+(?:bro+|bruh|dude|man))?$",
    re.IGNORECASE,
)


def make_hook(text: str, limit: int = 12) -> str:
    words = [w for w in text.replace("’", "'").split() if w.lower().strip(",.!?") not in ("um", "uh", "umm", "uhh")]
    cut = len(words) > limit
    hook = " ".join(words[:limit]).rstrip(",;:-")
    if cut:
        hook = hook.rstrip(".!?") + "..."
    return hook[:1].upper() + hook[1:]


def make_cover_text(text: str, limit: int = 6) -> str:
    """Condense a hook or sentence into a punchy 2..limit word headline for a 9:16 cover thumbnail."""
    clean = re.sub(r"\s+", " ", str(text or "").replace("’", "'").replace("…", "...")).strip()
    if clean.endswith("..."):
        clean = clean[:-3].rstrip()
    clauses = [c.strip() for c in re.split(r"[,;:\u2014]+", clean) if c.strip()]
    if len(clauses) >= 2 and len(clean.split()) > limit:
        first_plain = re.sub(r"[^a-zA-Z0-9\s']", "", clauses[0]).strip()
        rest = " ".join(clauses[1:]).strip()
        if len(rest.split()) >= 3 and (len(clean.split()) > limit + 1 or GENERIC_CLAUSE_RE.match(first_plain)):
            clean = rest

    words = [w for w in clean.split() if w.lower().strip(",.!?\"'()") not in ("um", "uh", "umm", "uhh")]
    while len(words) > 3 and words[0].lower().strip(",.!?\"'") in ("so", "and", "but", "well", "okay", "ok", "like"):
        words.pop(0)
    if not words:
        return "WATCH THIS"

    if len(words) > limit:
        if len(words) == limit + 1 and words[-1].rstrip("\"'").endswith(("!", "?")):
            picked = words  # keep the final punch word rather than chopping off a 1-word tail
        else:
            picked = words[:limit]
            while len(picked) > 2 and picked[-1].lower().strip(",.!?\"'()") in DANGLING_WORDS:
                picked.pop()
    else:
        picked = words

    out = " ".join(picked).rstrip(",;:-")
    return out[:1].upper() + out[1:]


# ----------------------------------------------------------------------------- social post metadata (title/desc/tags)
CAPTION_MASK_RE = re.compile(
    r"\b(f)(uck\w*)|(s)(hit\w*)|(b)(itch\w*)|(a)(sshole\w*)|(d)(umbass\w*)"
    r"|(c)(azz\w*)|(m)(erd\w*)|(s)(tronz\w*)|(p)(uttan\w*)|(v)(affancul\w*)",
    re.IGNORECASE,
)
# Spoken filler intensifiers ("a fucking setup", "really fucking bad", "un cazzo di ...") that read much
# cleaner when removed altogether rather than turned into "f***g" inside TikTok titles & descriptions.
FILLER_INTENSIFIER_RE = re.compile(
    r"\b(?:mother)?fuck(?:ing|in')\s+(?=[A-Za-zÀ-ÿ0-9])"
    r"|\b(?:un\s+)?cazzo\s+di\s+(?=[A-Za-zÀ-ÿ0-9])"
    r"|\bfottut[oaie]\s+(?=[A-Za-zÀ-ÿ0-9])",
    re.IGNORECASE,
)
LEAD_EXPLETIVE_RE = re.compile(
    r"^(?:(?:what\s+the\s+(?:fuck|hell|heck)(?=\s*[,!?.—:-]|\s+(?:bro+|brother|bruh|dude|man|is\s+(?:that|this))\b)|"
    r"holy\s+(?:fucking\s+)?shit|oh\s+my\s+(?:fucking\s+)?god|shut\s+the\s+fuck\s+up|"
    r"ma\s+che\s+cazzo(?=\s*[,!?.—:-])|porca\s+(?:puttana|troia|miseria)|oh\s+mio\s+dio)"
    r"[\s,!?.—:-]*)+(?:(?:bro+|brother|bruh|dude|man|raga|ragazzi|frate)[\s,!?.—:-]+)*",
    re.IGNORECASE,
)
LEAD_DISCOURSE_RE = re.compile(
    r"^(?:(?:so|uh+|um+|and|but|anyway|anyways|okay|ok|yeah|well|alright|right|listen|look|"
    r"bro+|brother|bruh|dude|man|allora|cioè|cioe|comunque|insomma|guarda|ascolta|raga|ragazzi)"
    r"\s*[,.:;—-]\s*)+",
    re.IGNORECASE,
)
ASR_NORMALIZE_RULES = (
    (re.compile(r"\bchat\s+gb[tp]\b|\bchat\s+gpt\b", re.IGNORECASE), "ChatGPT"),
    (re.compile(r"\buk\s+is\s+worst\s+city\b", re.IGNORECASE), "UK's worst city"),
    (re.compile(r"\bagulag\b", re.IGNORECASE), "a gulag"),
    (re.compile(r"\bon\s+the\s+cover\s+as\s+a\b", re.IGNORECASE), "undercover as a"),
)

STOPWORDS_SOCIAL = DANGLING_WORDS | {
    # English common words / conversational fillers
    "about", "after", "again", "all", "also", "always", "any", "anyway", "anyways", "around", "back",
    "because", "before", "being", "better", "between", "both", "bro", "brother", "bruh", "came", "can",
    "cant", "come", "coming", "could", "couldnt", "did", "didnt", "does", "doesnt", "doing", "done",
    "dont", "down", "dude", "even", "ever", "every", "everybody", "everyone", "everything", "feel",
    "felt", "first", "getting", "give", "given", "going", "gonna", "good", "got", "gotta", "guys", "guy",
    "had", "has", "have", "having", "hell", "here", "heres", "him", "himself", "how", "idk", "into",
    "isnt", "ive", "just", "keep", "kind", "kinda", "knew", "know", "knows", "let", "lets", "like",
    "literally", "little", "look", "looked", "looking", "looks", "made", "make", "makes", "making",
    "man", "many", "maybe", "mean", "means", "meant", "more", "most", "motherfucker", "much", "must",
    "need", "needs", "never", "next", "nice", "nobody", "none", "nothing", "now", "off", "okay", "once",
    "only", "other", "others", "out", "outta", "over", "people", "put", "really", "right", "said",
    "same", "saw", "say", "saying", "says", "see", "seeing", "seem", "seems", "she", "shes", "should",
    "shouldnt", "some", "somebody", "someone", "something", "sort", "sorta", "still", "stop", "stopped",
    "such", "sure", "take", "taken", "takes", "taking", "talk", "talked", "talking", "tell", "telling",
    "than", "thank", "thanks", "thats", "their", "them", "then", "there", "theres", "they", "theyre",
    "theyve", "thing", "things", "think", "thinking", "thought", "through", "time", "times", "today",
    "told", "too", "took", "turn", "turned", "two", "under", "until", "very", "wait", "waiting", "want",
    "wanted", "wants", "wanna", "wasnt", "way", "well", "went", "werent", "what", "whatever", "whats",
    "when", "where", "which", "while", "who", "whole", "whos", "why", "will", "with", "without", "wont",
    "would", "wouldnt", "yeah", "yes", "you", "youll", "youre", "yourself", "youve",
    # Italian common words / fillers
    "abbiamo", "adesso", "allora", "altri", "altro", "altra", "altre", "anche", "ancora", "avere",
    "aveva", "avevo", "bellissimo", "bene", "cazzo", "che", "chi", "cioe", "cioè", "come", "comunque",
    "con", "cosa", "cose", "cosi", "così", "cui", "dal", "dalla", "dalle", "degli", "dei", "del",
    "della", "delle", "dello", "dentro", "detto", "deve", "devi", "devo", "dice", "dico", "dire", "dopo",
    "dove", "ecco", "era", "erano", "essere", "fare", "fatto", "fino", "forse", "fosse", "fra", "frate",
    "fuori", "gia", "già", "gli", "guarda", "hai", "hanno", "insomma", "loro", "lui", "lei", "mai",
    "male", "meno", "mentre", "mia", "mie", "miei", "mio", "molto", "nei", "nel", "nella", "nelle",
    "niente", "noi", "non", "nostra", "nostro", "nulla", "ogni", "oggi", "oltre", "oppure", "ora",
    "per", "perche", "perché", "pero", "però", "piu", "più", "poco", "poi", "prima", "proprio", "puo",
    "può", "puoi", "qualche", "qualcosa", "qualcuno", "quale", "quando", "quasi", "quella", "quelle",
    "quelli", "quello", "questa", "queste", "questi", "questo", "qui", "quindi", "raga", "ragazzi",
    "sei", "sempre", "senza", "sia", "siamo", "siete", "solo", "sono", "sopra", "sotto", "sta", "stai",
    "stanno", "stato", "stavo", "stiamo", "stesso", "sua", "sue", "sui", "sul", "sulla", "suo", "suoi",
    "tipo", "tra", "troppo", "tua", "tue", "tuo", "tuoi", "tutta", "tutte", "tutti", "tutto", "una",
    "uno", "uomo", "va", "vai", "vede", "vedere", "vedi", "vero", "voi", "volta", "volte", "vostro",
}

# Generic verbs, adverbs and vague meta-nouns that make poor standalone TikTok hashtags (#happen, #able, #month...)
HASHTAG_BANNED_WORDS = STOPWORDS_SOCIAL | {
    "able", "actually", "ago", "almost", "already", "also", "although", "amazing", "amount", "another", "anyone",
    "anything", "anywhere", "appear", "approached", "approaching", "arent", "asked", "asking", "away",
    "badly", "basic", "basically", "became", "become", "becomes", "began", "begin", "behind", "believe",
    "believed", "beside", "best", "bigger", "bring", "brought", "call", "called", "calling", "cannot",
    "cause", "certain", "change", "changed", "clear", "clearly", "clip", "clips", "close", "closer",
    "common", "complete", "completely", "consider", "considering", "couple", "course", "crazy", "create",
    "created", "current", "days", "definitely", "different", "differently", "directly", "early", "easily",
    "easy", "either", "else", "ended", "ending", "endless", "enough", "entire", "especially", "exact", "exactly",
    "expect", "expected", "extra", "fact", "fast", "feeling", "few", "figure", "filmed", "filming", "final",
    "finally", "find", "finding", "fine", "finish", "finished", "five", "follow", "followed", "following",
    "follows", "forward", "four", "friend", "friends", "front", "full", "fully", "funny", "further",
    "gave", "general", "generally", "girl", "girls", "gives", "giving", "goes", "gone", "great", "guess",
    "half", "hand", "hands", "happen", "happened", "happening", "happens", "hard", "head", "hear",
    "heard", "hearing", "help", "high", "hold", "holding", "home", "honest", "honestly", "hope", "hour",
    "hours", "huge", "human", "humans", "hundred", "idea", "imagine", "imagined", "inside", "instead",
    "kind", "known", "large", "last", "late", "later", "learn", "learned", "learning", "leave", "leaving", "left", "less", "life",
    "likes", "liked", "line", "lines", "listen", "live", "lived", "lives", "living", "long", "longer",
    "lost", "lots", "loud", "love", "loved", "main", "major", "matter", "maybe", "meet", "meeting",
    "might", "mind", "mine", "minute", "minutes", "moment", "moments", "month", "months", "morning",
    "move", "moved", "moving", "multiple", "name", "named", "names", "near", "nearly", "neither",
    "night", "nine", "normal", "normally", "note", "noticed", "number", "obvious", "obviously", "often",
    "okay", "open", "opened", "order", "outside", "part", "parts", "pass", "passed", "passing", "past",
    "percent", "perhaps", "person", "persons", "pick", "picked", "place", "places", "play", "played",
    "playing", "plenty", "point", "points", "possible", "possibly", "pretty", "probably", "problem",
    "pull", "pulled", "pulling", "pure", "puts", "putting", "gets", "sets", "lets", "cuts", "hits", "runs", "soft", "question", "questions", "quick", "quickly", "quiet", "quite",
    "random", "rather", "read", "ready", "real", "realize", "realized", "reason", "recent", "recently",
    "record", "recorded", "remember", "rest", "return", "room", "round", "said", "saying", "screen",
    "second", "seconds", "seen", "send", "sending", "sense", "sent", "serious", "seriously", "seven",
    "several", "short", "show", "showed", "showing", "side", "simple", "simply", "since", "single",
    "small", "slightly", "slow", "slowly", "somehow", "sort", "sound", "sounds", "speak", "speaking",
    "special", "stand", "standing", "start", "started", "starting", "state", "stay", "stayed", "step",
    "stood", "straight", "stuff", "sudden", "suddenly", "super", "suppose", "supposed", "system",
    "talking", "three", "throw", "threw", "together", "tonight", "total", "totally", "touch", "tried",
    "true", "truly", "trying", "turn", "turned", "turning", "type", "types", "ultra", "understand",
    "used", "using", "usual", "usually", "video", "videos", "view", "views", "voice", "walk", "walked",
    "walking", "walks", "watch", "watched", "watching", "week", "weeks", "weird", "whatever", "whole",
    "woman", "women", "word", "words", "work", "worked", "working", "works", "world", "worse", "worst",
    "worth", "write", "wrong", "wrote", "year", "years", "young",
    # Italian generic verbs/adverbs/meta-nouns
    "abbastanza", "accade", "alcuni", "andando", "andare", "andato", "anni", "anno", "appena", "arriva",
    "arrivato", "aspetta", "avanti", "basta", "bella", "bello", "bisogno", "bravo", "buona", "buono",
    "capire", "capito", "caso", "certo", "chiaro", "cinque", "circa", "completamente", "conto", "contro",
    "davvero", "detto", "diceva", "dicendo", "dietro", "diversi", "diverso", "domanda", "donne", "donna",
    "durante", "esattamente", "facendo", "facile", "fatta", "fatti", "fine", "forza", "gente", "giorni",
    "giorno", "grande", "grazie", "guardando", "guardare", "idea", "importante", "incredibile", "indietro",
    "inizio", "insieme", "invece", "lavoro", "letteralmente", "lontano", "lungo", "magari", "meglio",
    "mese", "mesi", "mettere", "mezzo", "minuti", "minuto", "modo", "molti", "momento", "mondo",
    "nessuna", "nessuno", "normale", "nuova", "nuovo", "ovviamente", "parlando", "parlare", "parlato",
    "parola", "parole", "parte", "passato", "peggio", "pensa", "pensare", "pensato", "penso", "persona",
    "persone", "piace", "piccolo", "posto", "potuto", "praticamente", "prendere", "preso", "presto",
    "primo", "probabilmente", "problema", "proprio", "prossimo", "punto", "quattro", "ragazza", "ragazze",
    "ragazzo", "reale", "realta", "realtà", "resto", "riesco", "risposta", "sapere", "sapevo", "scusa",
    "secondi", "secondo", "sembra", "semplice", "senso", "sentire", "sentito", "sera", "serio",
    "settimana", "sicuramente", "sicuro", "solito", "spesso", "stare", "stata", "stati", "storia",
    "strano", "subito", "succede", "successo", "tanto", "tardi", "tempo", "tenere", "terra", "testa",
    "trovare", "trovato", "ultimo", "unico", "usare", "usato", "uscire", "uscito", "vedendo", "vedere",
    "venuto", "venire", "veramente", "verso", "vicino", "video", "visto", "vita", "volere", "voluto",
}

MOOD_HASHTAGS = {
    "en": {
        "rage": ["meltdown", "crashout", "streamerclips", "rawreaction", "livecommentary", "heated"],
        "shock": ["plottwist", "unexpected", "caughtoncamera", "unbelievable", "waitforit", "wildmoment"],
        "funny": ["comedy", "funnyreaction", "streamhighlights", "hilarious", "banter", "laughoutloud"],
        "drama": ["hottake", "storytime", "unpopularopinion", "realtalk", "debate", "commentary"],
        "hype": ["highlights", "mustwatch", "streamclips", "epicmoment", "liveclips", "topclips"],
        "awkward": ["awkwardmoment", "cringereaction", "unhinged", "secondhandembarrassment", "irlstream", "redflags"],
    },
    "it": {
        "rage": ["sfogo", "reazionelive", "nervi", "streamerita", "momentiassurdi", "commentolive"],
        "shock": ["colpodiscena", "inaspettato", "incredibile", "assurdo", "ripresadalvivo", "nonciocredo"],
        "funny": ["divertente", "risate", "comicita", "momentidivertenti", "ironia", "clipdivertenti"],
        "drama": ["opinione", "storiavera", "dibattito", "polemica", "racconto", "commento"],
        "hype": ["momentivirali", "imperdibile", "clipitaliane", "highlightsita", "liveita", "topmoment"],
        "awkward": ["imbarazzante", "cringeita", "situazioneassurda", "incontriassurdi", "disagio", "redflag"],
    },
}

NICHE_TAG_RULES = (
    (
        re.compile(r"\b(?:street|city|center|train|walk\w*|approach\w*|follow\w*|bushes|stranger|public|undercover|"
                   r"strada|citta|città|stazione|cammin\w*|segu\w*|sconosciut\w*|pubblico)\b", re.IGNORECASE),
        {"en": ["streetencounter", "irlstream", "publicreaction", "caughtoncamera"],
         "it": ["incontriassurdi", "irlitalia", "intervistastrada", "ripresadalvivo"]},
    ),
    (
        re.compile(r"\b(?:game|gaming|gameplay|lobby|match|rank|clutch|boss|spawn|aim|hp|pixel|twitch|fps)\b", re.IGNORECASE),
        {"en": ["gamingclips", "streamerclips", "gameplay", "twitchclips"],
         "it": ["gamingita", "clipgaming", "streamerita", "twitchitalia"]},
    ),
    (
        re.compile(r"\b(?:flirt\w*|boyfriend|girlfriend|date|dating|kiss|beautiful|ick|cringe\w*|likes you|"
                   r"fidanzat[oa]|appuntamento|bacio|rimorchi\w*)\b", re.IGNORECASE),
        {"en": ["datinghorror", "cringetok", "redflags", "awkwardencounter"],
         "it": ["redflag", "cringeita", "appuntamento", "disagio"]},
    ),
    (
        re.compile(r"\b(?:rewatch\w*|footage|edit\w*|subtitles|sound design|music|review|youtube|"
                   r"montaggio|sottotitoli|musica|recensione)\b", re.IGNORECASE),
        {"en": ["streamreaction", "livecommentary", "videoreview", "reactionclips"],
         "it": ["reazionevideo", "commentolive", "recensione", "liveita"]},
    ),
)

# Large pool of varied, natural engagement questions/CTAs keyed by (lang, mood) so clips in the same batch
# never repeat the same closing sentence.
DIVERSE_CTAS = {
    "en": {
        "rage": [
            ("rage_1", "Valid crashout or complete overreaction?"),
            ("rage_2", "Be honest — would you have kept your cool here?"),
            ("rage_3", "At what point do you just lose patience in this situation?"),
            ("rage_4", "Harsh take or 100% deserved?"),
            ("rage_5", "Who was actually in the wrong here?"),
        ],
        "shock": [
            ("shock_1", "How fast are you walking the other way if this happens to you?"),
            ("shock_2", "Every single sentence somehow got wilder than the last."),
            ("shock_3", "Genuine coincidence or did every alarm bell go off for you too?"),
            ("shock_4", "How does a conversation even escalate to this point?"),
            ("shock_5", "Real life really writes crazier scripts than fiction."),
            ("shock_6", "What is your immediate move in a situation like this?"),
        ],
        "funny": [
            ("funny_1", "How do people say things like this with a completely straight face?"),
            ("funny_2", "The delivery alone makes this ten times funnier."),
            ("funny_3", "Be honest, what would your response have been on the spot?"),
            ("funny_4", "That comparison at the end was way too accurate."),
            ("funny_5", "Zero hesitation and zero self-awareness."),
        ],
        "drama": [
            ("drama_1", "Fair point or way too harsh? Let's hear your verdict."),
            ("drama_2", "Do you side with this take or see it completely differently?"),
            ("drama_3", "Bold claim — is there any truth to it?"),
            ("drama_4", "Where do you draw the line on this one?"),
            ("drama_5", "Hot take or just saying what everyone is thinking?"),
        ],
        "hype": [
            ("hype_1", "Timing could not have been more chaotic."),
            ("hype_2", "Would you have handled this the same way?"),
            ("hype_3", "Everything about this interaction went off the rails."),
            ("hype_4", "Quick thinking or pure luck?"),
            ("hype_5", "Drop your honest rating of how this played out."),
        ],
        "awkward": [
            ("awk_1", "The secondhand embarrassment on this one is physically painful."),
            ("awk_2", "How do you even respond when someone drops a line like that?"),
            ("awk_3", "Confidence level: 100. Self-awareness: 0."),
            ("awk_4", "At what second would you have hit the emergency exit?"),
            ("awk_5", "You truly cannot make interactions like this up."),
        ],
    },
    "it": {
        "rage": [
            ("rage_1", "Sfogo comprensibile o reazione esagerata?"),
            ("rage_2", "Sinceramente: voi avreste mantenuto la calma qui?"),
            ("rage_3", "Critica severa ma giusta o troppo dura?"),
            ("rage_4", "A che punto avreste perso la pazienza anche voi?"),
            ("rage_5", "Chi aveva davvero ragione in questa situazione?"),
        ],
        "shock": [
            ("shock_1", "Quanto veloce avreste cambiato strada al posto suo?"),
            ("shock_2", "Ogni frase riesce a essere più assurda della precedente."),
            ("shock_3", "Coincidenza o campanello d'allarme immediato anche per voi?"),
            ("shock_4", "Come fa una conversazione normale a degenerare così in fretta?"),
            ("shock_5", "La realtà supera davvero qualsiasi sceneggiatura."),
            ("shock_6", "Qual è la vostra prima mossa in una situazione del genere?"),
        ],
        "funny": [
            ("funny_1", "Ma come si fa a dire una frase del genere restando seri?"),
            ("funny_2", "Il paragone finale era fin troppo accurato."),
            ("funny_3", "Ditemi la verità: cosa avreste risposto sul momento?"),
            ("funny_4", "Zero esitazione e zero autoconsapevolezza."),
            ("funny_5", "Solo il tono con cui lo dice vale tutta la clip."),
        ],
        "drama": [
            ("drama_1", "Analisi lucida o giudizio troppo severo? Ditemi la vostra."),
            ("drama_2", "Siete d'accordo con questa opinione o la vedete all'opposto?"),
            ("drama_3", "Esagerazione o ha semplicemente detto quello che pensano tutti?"),
            ("drama_4", "Voi da che parte state su questo punto?"),
            ("drama_5", "C'è del vero o è una provocazione totale?"),
        ],
        "hype": [
            ("hype_1", "Tempismo più caotico di così era impossibile."),
            ("hype_2", "Voi l'avreste gestita allo stesso modo?"),
            ("hype_3", "Sangue freddo o pura fortuna?"),
            ("hype_4", "Tutta la scena ha preso una piega completamente imprevista."),
            ("hype_5", "Che voto date a come se l'è cavata qui?"),
        ],
        "awkward": [
            ("awk_1", "L'imbarazzo di riflesso in questa scena è quasi fisico."),
            ("awk_2", "Come si risponde a un'uscita del genere senza scappare?"),
            ("awk_3", "Sicurezza: 100. Autoconsapevolezza: zero assoluto."),
            ("awk_4", "Dopo quanti secondi avreste cercato una via di fuga?"),
            ("awk_5", "Certe interazioni sembrano scritte apposta per metterti a disagio."),
        ],
    },
}

MOOD_CTAS = {
    lang_k: {mood_k: items[0][1] for mood_k, items in moods.items()}
    for lang_k, moods in DIVERSE_CTAS.items()
}


def _mask_profanity(text: str) -> str:
    def _sub(m: re.Match) -> str:
        for i in range(1, len(m.groups()), 2):
            if m.group(i):
                first, tail = m.group(i), m.group(i + 1)
                return first + "*" * min(3, max(2, len(tail) - 1)) + (tail[-1] if len(tail) > 2 else "")
        return m.group(0)

    return CAPTION_MASK_RE.sub(_sub, text)


def _polish_social_text(text: str, censor: bool = True, strip_lead_expletive: bool = True) -> str:
    """Clean ASR glitches, spoken self-repairs and filler profanity so copy reads like a human editor wrote it."""
    s = re.sub(r"\s+", " ", str(text or "").replace("’", "'").replace("“", '"').replace("”", '"')).strip()
    if not s:
        return ""
    for rx, repl in ASR_NORMALIZE_RULES:
        s = rx.sub(repl, s)
    if strip_lead_expletive:
        stripped = LEAD_EXPLETIVE_RE.sub("", s).strip()
        if len(stripped.split()) >= 4:
            s = stripped
    if censor:
        s = FILLER_INTENSIFIER_RE.sub("", s)
    # Collapse spoken self-repairs such as "my British, my British ChatGPT" or "with the boyfriend and with the boyfriend"
    s = re.sub(
        r"\b([A-Za-zÀ-ÿ']+(?:\s+[A-Za-zÀ-ÿ']+){0,2})\s*(?:,\s*|\s+(?:and|e)\s+|\s+)\1\b",
        r"\1",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(r"\s+([,.;:!?])", r"\1", s)
    s = re.sub(r"\s{2,}", " ", s).strip()
    if censor:
        s = _mask_profanity(s)
    return s


def _token_clean(tok: str) -> str:
    return re.sub(r"[^\w]", "", tok.replace("'", "").replace("’", ""), flags=re.UNICODE).lower().strip("_")


def _content_tokens(text: str) -> list[str]:
    out = []
    for raw in re.findall(r"\d+%|[A-Za-zÀ-ÿ0-9']{3,24}", str(text or "")):
        if raw.endswith("%"):
            out.append(raw)
            continue
        low = _token_clean(raw)
        if len(low) >= 3 and not low.isdigit() and low not in DANGLING_WORDS and not PROFANITY_RE.search(low):
            if low not in {"bro", "brother", "bruh", "dude", "man", "like", "just", "really", "actually", "literally"}:
                out.append(low)
    return out


def _containment(small: set[str], big: set[str]) -> float:
    if not small or not big:
        return 0.0
    return len(small & big) / len(small)


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


class CorpusStats:
    """Video-wide IDF + proper-noun statistics so clip titles and hashtags highlight what is unique to EACH clip."""

    def __init__(self, doc_count: int, df: dict[str, int], proper: dict[str, int]):
        self.doc_count = max(1, doc_count)
        self.df = df
        self.proper = proper

    @classmethod
    def from_segments(cls, segs: list[tuple[float, float, str]] | None) -> "CorpusStats":
        if not segs:
            return cls(1, {}, {})
        blocks: list[list[str]] = []
        cur: list[str] = []
        block_start = segs[0][0]
        for s, e, t in segs:
            if cur and s - block_start >= 20.0:
                blocks.append(cur)
                cur = []
                block_start = s
            cur.append(t)
        if cur:
            blocks.append(cur)
        return cls.from_blocks([" ".join(b) for b in blocks])

    @classmethod
    def from_blocks(cls, blocks: list[str]) -> "CorpusStats":
        df: dict[str, int] = {}
        proper: dict[str, int] = {}
        for blk in blocks:
            seen_in_doc: set[str] = set()
            # Detect mid-sentence capitalized tokens as likely proper nouns / named entities
            for sent in re.split(r"(?<=[.!?])\s+", blk):
                raw_words = re.findall(r"[A-Za-zÀ-ÿ0-9']{2,24}", sent)
                for idx, rw in enumerate(raw_words):
                    low = _token_clean(rw)
                    if len(low) < 3 or low.isdigit():
                        continue
                    seen_in_doc.add(low)
                    if idx > 0 and rw[0].isupper() and not rw.isupper() and low not in STOPWORDS_SOCIAL:
                        proper[low] = proper.get(low, 0) + 1
            for tok in seen_in_doc:
                df[tok] = df.get(tok, 0) + 1
        return cls(len(blocks), df, proper)

    def idf(self, word: str) -> float:
        low = _token_clean(word)
        if not low or low in STOPWORDS_SOCIAL:
            return 0.0
        if self.doc_count <= 1:
            return 2.4 if low not in HASHTAG_BANNED_WORDS else 1.1
        return math.log((self.doc_count + 1.5) / (self.df.get(low, 0) + 1.0)) + 1.0

    def is_proper(self, word: str) -> bool:
        return self.proper.get(_token_clean(word), 0) >= 1

    def sentence_specificity(self, text: str) -> float:
        cleaned = _polish_social_text(text, censor=False, strip_lead_expletive=True)
        plain = re.sub(r"[^a-zA-ZÀ-ÿ0-9\s']", "", cleaned).strip()
        if not plain or GENERIC_CLAUSE_RE.match(plain):
            return 0.0
        toks = _content_tokens(cleaned)
        if not toks:
            return 0.0
        scores = sorted(
            (self.idf(t) * (1.35 if self.is_proper(t) else 1.0) * (1.25 if t not in HASHTAG_BANNED_WORDS else 0.72)
             for t in set(toks)),
            reverse=True,
        )
        top_sum = sum(scores[:4])
        # Bonus for numbers/percentages, concrete comparisons ("like a ...", "better than ...") and direct quotes
        bonus = 0.0
        if re.search(r"\b\d+(?:%| percent|\s*(?:minute|minutes|month|months|hour|hours|year|years))?\b", cleaned, re.I):
            bonus += 1.1
        if re.search(r"\b(?:like a|better than|worse than|kind of like|act like|plan b|sembra un|meglio di|peggio di)\b",
                     cleaned, re.I):
            bonus += 1.3
        return top_sum + bonus


def _infer_social_mood(hook: str, clip_text: str) -> str:
    combined = f"{hook} {clip_text}".lower()
    if re.search(r"\b(?:cring\w*|ick\w*|awkward|embarrass\w*|imbarazz\w*|disagio|amaze me|beautiful eyes)\b", combined):
        return "awkward"
    if re.search(r"\b(?:asshole\w*|bitch\w*|stupid|trash|garbage|rage\w*|quit\w*|shut up|stronzo|merda|schifo)\b", combined):
        return "rage"
    if re.search(r"\b(?:setup|kidnap\w*|trafficking|follow\w* me|bushes|stalk\w*|wait|no way|oh my god|omg|"
                 r"are you kidding|assurdo|incredibile)\b", combined):
        return "shock"
    if re.search(r"\b(?:funny|hilarious|joke\w*|lmao|lol|like a\b|turret|dentist|chatgpt|chat gbt|gulag|"
                 r"divertente|ridere|battuta)\b", combined):
        return "funny"
    if re.search(r"\b(?:honestly|opinion|overrated|underrated|scam|exposed|truth|here'?s the thing|worst video|"
                 r"worst city|opinione|secondo me|verità)\b", combined):
        return "drama"
    return "hype"


TRUNC_DANGLING_WORDS = (DANGLING_WORDS - {"her", "him", "them", "me", "us", "you", "it"}) | {
    "i'm", "im", "he's", "she's", "it's", "we're", "they're", "was", "were", "is", "are", "been",
}
CONJ_START_RE = re.compile(r"^(?:and|but|or|so|because|then|e|ma|però|quindi|perché)\b\s+", re.IGNORECASE)


def _split_clean_clauses(text: str, censor: bool = False) -> list[str]:
    polished = _polish_social_text(text, censor=censor, strip_lead_expletive=False)
    raw_parts = [p.strip() for p in re.split(r"(?<=[.!?…])\s+|\s+[—–]\s+", polished) if p.strip()]
    parts: list[str] = []
    for rp in raw_parts:
        # Break long run-on spoken sentences at clear ", but " / ", so " pivots so crisp punchlines stand alone
        if len(rp.split()) > 16 and re.search(r",\s+(?:but|so|and then)\s+", rp, re.IGNORECASE):
            sub_parts = [sp.strip() for sp in re.split(r",\s+(?:but|so|and then)\s+", rp, flags=re.IGNORECASE) if sp.strip()]
            parts.extend(sub_parts)
        else:
            parts.append(rp)
    out = []
    for p in parts:
        p = LEAD_DISCOURSE_RE.sub("", p).strip()
        p_no_exp = LEAD_EXPLETIVE_RE.sub("", p).strip()
        if len(p_no_exp.split()) >= 4:
            p = p_no_exp
        p = CONJ_START_RE.sub("", p).strip()
        words = [w for w in p.split() if w.lower().strip(",.!?") not in ("um", "uh", "umm", "uhh")]
        while len(words) > 4 and words[-1].lower().strip(",.!?\"'()") in TRUNC_DANGLING_WORDS:
            words.pop()
        if len(words) >= 4:
            s = " ".join(words).strip()
            if s and not GENERIC_CLAUSE_RE.match(re.sub(r"[^a-zA-Z0-9\s']", "", s).strip()):
                out.append(s[:1].upper() + s[1:])
    return out


def extract_clip_topics(clip_text: str, hook: str = "", corpus: CorpusStats | None = None,
                        used_primary_tags: set[str] | None = None, limit: int = 6) -> list[tuple[str, str]]:
    """Return [(hashtag_token_without_hash, readable_phrase), ...] ranked by clip specificity and cross-clip novelty."""
    corpus = corpus or CorpusStats.from_blocks([f"{hook} {clip_text}"])
    used = {t.lstrip("#").lower() for t in (used_primary_tags or set())}
    combined = _polish_social_text(f"{hook}. {clip_text}", censor=True, strip_lead_expletive=True)

    # 1. Score 2-word compound topic phrases (e.g. "dental treatment" -> "dentaltreatment", "British ChatGPT", "Plan B")
    phrase_scores: dict[str, tuple[float, str]] = {}
    special_short = {"b", "uk", "ai", "vr", "pc", "tv", "dj", "iq", "dm"}
    for clause in re.split(r"[.!?,;:()\[\]\"—–]+", combined):
        raw_words = re.findall(r"[A-Za-zÀ-ÿ0-9']{1,22}", clause)
        cleaned_seq: list[tuple[str, str, bool]] = []
        for idx, rw in enumerate(raw_words):
            low = _token_clean(rw)
            is_prop = (idx > 0 and rw[0].isupper() and not rw.isupper()) or corpus.is_proper(low)
            cleaned_seq.append((rw, low, is_prop))

        for i in range(len(cleaned_seq) - 1):
            rw1, w1, p1 = cleaned_seq[i]
            rw2, w2, p2 = cleaned_seq[i + 1]
            if not w1 or not w2 or w1 == w2:
                continue
            allow_plan_x = (w1 == "plan" and len(w2) == 1 and w2.isalpha())
            if not allow_plan_x:
                if (len(w1) < 3 and w1 not in special_short) or (len(w2) < 3 and w2 not in special_short):
                    continue
                if w1 in STOPWORDS_SOCIAL or w2 in STOPWORDS_SOCIAL:
                    continue
                if PROFANITY_RE.search(w1) or PROFANITY_RE.search(w2) or "*" in rw1 or "*" in rw2:
                    continue
                if w1 in HASHTAG_BANNED_WORDS and w2 in HASHTAG_BANNED_WORDS:
                    continue
                # Avoid verb+noun or determiner/quantifier filler bigrams (#fewminutes, #ownteeth, #endlessamount...)
                weak_bigram_parts = {
                    "started", "starting", "quickly", "slightly", "really", "actually", "literally",
                    "definitely", "probably", "already", "completely", "entire", "another", "someone",
                    "nothing", "something", "everything", "talking", "walking", "looking", "waiting",
                    "following", "filming", "watching", "trying", "saying", "asking", "thinking",
                    "own", "few", "many", "much", "some", "any", "every", "endless", "amount", "full",
                    "little", "other", "same", "next", "last", "first", "second", "uks", "soft", "year",
                    "minutes", "minute", "seconds", "hours", "months", "month", "days", "looking",
                    "allo", "alla", "agli", "alle", "dall", "dalla", "nell", "nella", "sull", "sulla",
                    "contro", "dovrebbe", "dovrebbero", "potrebbe", "vorrebbe", "tre", "due", "cinque",
                    "dieci", "venti", "cento", "mille", "ore", "ora", "euro", "pagare", "proviamo",
                    "esultare", "nemmeno", "ultimo", "ultima", "nuovo", "nuova", "diretto", "finita",
                }
                if w1 in weak_bigram_parts or w2 in weak_bigram_parts:
                    continue
            tag_key = f"{w1}{w2}"
            if not (5 <= len(tag_key) <= 21) or tag_key.isdigit():
                continue
            base_score = (corpus.idf(w1) + corpus.idf(w2)) * 0.72
            if p1 or p2:
                base_score *= 1.30
            if allow_plan_x:
                base_score += 2.2
            if tag_key in used:
                base_score *= 0.25
            prev = phrase_scores.get(tag_key)
            readable = f"{rw1} {rw2}"
            phrase_scores[tag_key] = ((prev[0] + 0.65) if prev else base_score, prev[1] if prev else readable)

    # 2. Score single distinctive nouns / named entities / concepts
    word_counts: dict[str, int] = {}
    word_display: dict[str, str] = {}
    word_proper: dict[str, bool] = {}
    for clause in re.split(r"[.!?]+", combined):
        rws = re.findall(r"[A-Za-zÀ-ÿ0-9']{3,22}", clause)
        for idx, rw in enumerate(rws):
            if "*" in rw:
                continue
            low = _token_clean(rw)
            if len(low) < 4 or low.isdigit() or low in HASHTAG_BANNED_WORDS or PROFANITY_RE.search(low):
                continue
            if FILLER_RE.search(low):
                continue
            word_counts[low] = word_counts.get(low, 0) + 1
            if low not in word_display or (rw[0].isupper() and not rw.isupper()):
                word_display[low] = rw
            if (idx > 0 and rw[0].isupper() and not rw.isupper()) or corpus.is_proper(low):
                word_proper[low] = True

    candidates: list[tuple[float, str, str]] = []
    for tag_key, (sc, readable) in phrase_scores.items():
        if sc >= 2.5:
            candidates.append((sc, tag_key, readable))

    for low, cnt in word_counts.items():
        sc = corpus.idf(low) * (1.0 + 0.28 * math.log1p(cnt))
        if word_proper.get(low):
            sc *= 1.45
        if low in used:
            sc *= 0.28
        candidates.append((sc, low, word_display[low]))

    candidates.sort(key=lambda x: (-x[0], len(x[1])))
    picked: list[tuple[str, str]] = []
    covered_roots: set[str] = set()
    for _, tag_key, readable in candidates:
        root = tag_key[:6]
        if any(tag_key in existing or existing in tag_key or root == r for existing, _ in picked for r in [existing[:6]]):
            continue
        picked.append((tag_key, readable))
        covered_roots.add(root)
        if len(picked) >= limit:
            break
    return picked


def _merge_unpunctuated_lines(lines: list[tuple[float, str, str]]) -> list[tuple[float, str, str]]:
    """Join consecutive transcript lines when a line lacks terminal punctuation and continues onto the next line."""
    if not lines:
        return []
    tag_rank = {"": 0, "[SUDDEN BURST]": 1, "[LOUD REACTION]": 2, "[SHOUTING]": 3}
    merged: list[tuple[float, str, str]] = []
    cur_t, cur_tag, cur_parts = lines[0][0], lines[0][1], [lines[0][2].strip()]

    for t, atag, raw in lines[1:]:
        txt = raw.strip()
        if not txt:
            continue
        prev = cur_parts[-1]
        cur_words = sum(len(x.split()) for x in cur_parts)
        ends_open = not prev.rstrip("\"')»”’").endswith(TERMINAL)
        starts_cont = bool(txt[:1].islower() or CONJ_START_RE.match(txt))
        if ends_open and (starts_cont or cur_words < 9) and cur_words + len(txt.split()) <= 26:
            cur_parts.append(txt)
            if tag_rank.get(atag, 0) > tag_rank.get(cur_tag, 0):
                cur_tag = atag
        else:
            merged.append((cur_t, cur_tag, " ".join(cur_parts)))
            cur_t, cur_tag, cur_parts = t, atag, [txt]

    if cur_parts:
        merged.append((cur_t, cur_tag, " ".join(cur_parts)))
    return merged


def _analyze_clip_clauses(
    lines: list[tuple[float, str, str]],
    corpus: CorpusStats,
    censor: bool = True,
) -> dict:
    """Extract distinct narrative roles (punchline/quote, setup, payoff, question) from a clip's lines."""
    merged_lines = _merge_unpunctuated_lines(lines)
    scored: list[dict] = []
    total = max(1, len(merged_lines))
    for idx, (_t, audio_tag, raw_line) in enumerate(merged_lines):
        rel_pos = idx / max(1, total - 1)
        has_near_spike = bool(audio_tag) or (
            idx + 1 < total and bool(merged_lines[idx + 1][1])
        ) or (idx > 0 and bool(merged_lines[idx - 1][1]))
        for cl in _split_clean_clauses(raw_line, censor=censor):
            if FILLER_RE.search(cl.lower()):
                continue
            words = cl.split()
            nw = len(words)
            if nw < 4:
                continue
            toks = set(_content_tokens(cl))
            if not toks:
                continue
            spec = corpus.sentence_specificity(cl)
            audio_bonus = 1.35 if audio_tag == "[SHOUTING]" else 0.95 if audio_tag else (0.55 if has_near_spike else 0.0)
            # Strongly prefer crisp, complete 5-13 word headlines that do not require "..." truncation
            len_bonus = 1.45 if 5 <= nw <= 13 else (0.35 if nw <= 16 else -0.95)
            star_penalty = 1.6 * cl.count("*")
            punch_score = spec + audio_bonus + len_bonus - star_penalty
            scored.append({
                "text": cl,
                "tokens": toks,
                "nw": nw,
                "pos": rel_pos,
                "spec": spec,
                "punch": punch_score,
                "is_q": cl.endswith("?"),
            })

    if not scored:
        return {"punch": "", "setup": "", "payoff": "", "second_punch": "", "question": ""}

    # Deduplicate near-identical clauses within the clip
    unique: list[dict] = []
    for item in sorted(scored, key=lambda x: -x["punch"]):
        if any(_jaccard(item["tokens"], u["tokens"]) >= 0.62 for u in unique):
            continue
        unique.append(item)

    punch = unique[0]
    second_punch = unique[1] if len(unique) > 1 else None

    chron = sorted(unique, key=lambda x: x["pos"])
    setup_cands = [
        u for u in chron
        if u["text"] != punch["text"]
        and _jaccard(u["tokens"], punch["tokens"]) < 0.42
        and u["pos"] <= max(0.65, punch["pos"])
    ]
    if not setup_cands:
        setup_cands = [u for u in chron if u["text"] != punch["text"] and _jaccard(u["tokens"], punch["tokens"]) < 0.48]
    setup = max(setup_cands, key=lambda u: u["spec"] + 0.5 * (1.0 - u["pos"])) if setup_cands else None

    payoff_cands = [
        u for u in chron
        if u["text"] != punch["text"]
        and (setup is None or (u["text"] != setup["text"] and _jaccard(u["tokens"], setup["tokens"]) < 0.42))
        and _jaccard(u["tokens"], punch["tokens"]) < 0.42
        and (setup is None or u["pos"] >= setup["pos"])
    ]
    payoff = max(payoff_cands, key=lambda u: u["punch"] + 0.4 * u["pos"]) if payoff_cands else None

    q_cands = [u for u in unique if u["is_q"] and u["spec"] >= 2.2 and u["nw"] <= 14]
    question = q_cands[0]["text"] if q_cands else ""

    return {
        "punch": punch["text"],
        "punch_pos": punch["pos"],
        "second_punch": second_punch["text"] if second_punch else "",
        "setup": setup["text"] if setup else "",
        "payoff": payoff["text"] if payoff else "",
        "question": question,
    }


def _trim_title_clause(clause: str, max_words: int = 13) -> str:
    s = CONJ_START_RE.sub("", re.sub(r"\s+", " ", clause.strip())).rstrip(".,;:-")
    words = s.split()
    if len(words) > max_words:
        trimmed = words[:max_words]
        while len(trimmed) > 5 and trimmed[-1].lower().strip(",.!?\"'()") in (
            TRUNC_DANGLING_WORDS | {"non", "che", "per"}
        ):
            trimmed.pop()
        s = " ".join(trimmed).rstrip(",;:-.!?") + "..."
    return s[:1].upper() + s[1:] if s else ""


@dataclass
class _BatchSocialState:
    used_title_tokens: list[set[str]]
    used_title_prefixes: set[str]
    used_title_styles: list[str]
    used_cta_ids: set[str]
    used_desc_openers: set[str]
    used_primary_tags: set[str]
    niche_usage: dict[str, int]
    discovery_cursor: int = 0
    variant_seed: int = 0

    @classmethod
    def create(cls, variant_seed: int = 0) -> "_BatchSocialState":
        return cls([], set(), [], set(), set(), set(), {}, discovery_cursor=variant_seed, variant_seed=variant_seed)


def _compose_diverse_title(
    hook: str,
    roles: dict,
    topics: list[tuple[str, str]],
    corpus: CorpusStats,
    state: _BatchSocialState,
    lang: str = "en",
    censor: bool = True,
) -> tuple[str, set[str]]:
    """Build multiple candidate titles for this clip and choose the most pertinent, non-repetitive editorial angle."""
    lang_key = "it" if str(lang).lower().startswith("it") else "en"
    punch = _trim_title_clause(roles.get("punch", ""), max_words=12)
    second = _trim_title_clause(roles.get("second_punch", ""), max_words=10)
    setup = _trim_title_clause(roles.get("setup", ""), max_words=10)
    question = _trim_title_clause(roles.get("question", ""), max_words=12)
    clean_hook = _polish_social_text(str(hook or "").replace("_", " "), censor=censor, strip_lead_expletive=True)
    clean_hook = _trim_title_clause(clean_hook, max_words=11)

    topic_label = topics[0][1] if topics else ""
    candidates: list[tuple[str, str]] = []  # (style_id, candidate_title)

    if punch:
        candidates.append(("direct_punch", punch))

    # Style: "<Short sharp quote>" — <complementary context>
    short_quotes = [q for q in (punch, second, clean_hook) if q and 3 <= len(q.split()) <= 8 and "*" not in q]
    contexts = [cx for cx in (second, setup, punch) if cx and 4 <= len(cx.split()) <= 9]
    for sq in short_quotes[:2]:
        sq_toks = set(_content_tokens(sq))
        for cx in contexts:
            cx_toks = set(_content_tokens(cx))
            if sq != cx and _jaccard(sq_toks, cx_toks) < 0.35:
                q_clean = sq.rstrip(".!?,;:")
                cx_clean = cx.rstrip(".")
                combined = f'"{q_clean}" — {cx_clean}'
                if len(combined.split()) <= 14 and len(combined) <= 95:
                    candidates.append(("quote_dash", combined))
                    break

    # Style: Topical question from the clip itself
    if question and len(question.split()) >= 5:
        candidates.append(("question", question if question.endswith("?") else question + "?"))

    # Style: Situational "When ..." / "Quando ..." framing for realization/percentage/comparison lines
    for src in (punch, second):
        if not src:
            continue
        low_src = src.lower()
        if lang_key == "en" and re.match(r"^(?:\d+%|ninety|almost|this guy|he |she |a woman|the entire)", low_src):
            body = src[0].lower() + src[1:] if not src[:2].isupper() else src
            when_t = _trim_title_clause(f"When {body}", max_words=13).rstrip(".")
            candidates.append(("when_frame", when_t))
            break
        if lang_key == "it" and re.match(r"^(?:\d+%|questo|questa|un tipo|una tipa|tutto il)", low_src):
            body = src[0].lower() + src[1:] if not src[:2].isupper() else src
            when_t = _trim_title_clause(f"Quando {body}", max_words=13).rstrip(".")
            candidates.append(("when_frame", when_t))
            break

    # Style: Alternative second punchline or topic-prefixed hook (crucial when variant_seed rotates or punch collides)
    if second and second != punch:
        candidates.append(("alt_punch", second))
    if topic_label and punch and topic_label.lower() not in punch.lower() and len(punch.split()) <= 10:
        t_cap = " ".join(w[:1].upper() + w[1:] for w in topic_label.split())
        candidates.append(("topic_colon", f"{t_cap}: {punch}"))
    if clean_hook and corpus.sentence_specificity(clean_hook) >= 2.5:
        candidates.append(("clean_hook", clean_hook))

    if not candidates:
        fallback = clean_hook or ("Unplanned chaos caught mid-clip" if lang_key == "en" else "Momento inaspettato in piena live")
        candidates.append(("fallback", fallback))

    best_title = candidates[0][1]
    best_style = candidates[0][0]
    best_score = -1e9
    last_style = state.used_title_styles[-1] if state.used_title_styles else ""

    for idx, (style, cand) in enumerate(candidates):
        cand_clean = _polish_social_text(cand, censor=censor, strip_lead_expletive=False).strip()
        if not cand_clean:
            continue
        toks = set(_content_tokens(cand_clean))
        nw = len(cand_clean.split())
        spec = corpus.sentence_specificity(cand_clean)
        score = spec
        if 5 <= nw <= 12:
            score += 1.4
        elif nw < 4 or nw > 15:
            score -= 1.0
        if "*" in cand_clean:
            score -= 1.5 * cand_clean.count("*")
        if cand_clean.endswith("..."):
            score -= 1.7
        if style == "quote_dash":
            score += 0.65
        # Cross-clip diversity penalties
        if style == last_style:
            score -= 1.35
        elif style in state.used_title_styles:
            score -= 0.45
        prefix = " ".join(re.findall(r"[a-zA-ZÀ-ÿ0-9]+", cand_clean.lower())[:2])
        if prefix and prefix in state.used_title_prefixes:
            score -= 2.8
        max_ov = max((_jaccard(toks, prev_t) for prev_t in state.used_title_tokens), default=0.0)
        score -= 4.5 * max_ov
        # Small deterministic rotation when regenerating variations
        if state.variant_seed and (idx + state.variant_seed) % len(candidates) == 0:
            score += 1.6
        if score > best_score:
            best_score = score
            best_title = cand_clean
            best_style = style

    best_title = (best_title[:1].upper() + best_title[1:])[:100].rstrip()
    used_toks = set(_content_tokens(best_title))
    prefix = " ".join(re.findall(r"[a-zA-ZÀ-ÿ0-9]+", best_title.lower())[:2])
    state.used_title_tokens.append(used_toks)
    if prefix:
        state.used_title_prefixes.add(prefix)
    state.used_title_styles.append(best_style)
    return best_title, used_toks


def _pick_dynamic_cta(
    clip_text: str,
    roles: dict,
    topics: list[tuple[str, str]],
    mood: str,
    used_copy_tokens: set[str],
    state: _BatchSocialState,
    lang: str = "en",
    censor: bool = True,
) -> str:
    """Choose an editorial question or comment prompt tailored to this clip that never repeats across the batch."""
    lang_key = "it" if str(lang).lower().startswith("it") else "en"
    low_all = clip_text.lower()

    # 1. Topic-tailored dynamic prompts triggered by specific rhetorical cues in THIS clip
    topic_phrase = topics[0][1] if topics else ""
    contextual_options: list[tuple[str, str]] = []
    if lang_key == "en":
        if re.search(r"\bplan b\b|\bact like you know me\b", low_all):
            contextual_options.append(("ctx_planb", "Smartest Plan B on the spot or pure survival instinct?"))
        if re.search(r"\bbetter than\b|\bworse than\b|\bworst city\b", low_all):
            contextual_options.append(("ctx_comp", "Brutally honest comparison or going way too far?"))
        if re.search(r"\bsetup\b|\btrafficking\b|\bfriend (?:really )?likes you\b", low_all):
            contextual_options.append(("ctx_setup", "Obvious setup from a mile away or harmless coincidence?"))
        if re.search(r"\bdental\b|\bdentist\b|\bone month\b|\bown yard\b", low_all):
            contextual_options.append(("ctx_pitch", "Wildest pitch ever heard or unmatched confidence?"))
        if re.search(r"\bworst video\b|\b90%\b|\bsound design\b|\bsubtitles\b", low_all):
            contextual_options.append(("ctx_review", "Fair final verdict after sitting through all of that?"))
        if re.search(r"\bapology to\b|\bcat ?calling\b", low_all):
            contextual_options.append(("ctx_apology", "When you start owing another city an apology, you know it's bad."))
    else:
        if re.search(r"\bpiano b\b|\bfingere\b", low_all):
            contextual_options.append(("ctx_planb_it", "Piano B geniale sul momento o puro istinto di sopravvivenza?"))
        if re.search(r"\bmeglio di\b|\bpeggio di\b|\bpeggiore\b|\billegale\b", low_all):
            contextual_options.append(("ctx_comp_it", "Giudizio brutalmente onesto o esagerazione totale?"))
        if re.search(r"\bvar\b|\barbitro\b|\bfuorigioco\b|\bgol\b", low_all):
            contextual_options.append(("ctx_sport_it", "Decisione corretta da regolamento o calcio ormai rovinato?"))
        if re.search(r"\bvaligia\b|\bbagagli\w*\b|\baeroporto\b|\bvolo\b", low_all):
            contextual_options.append(("ctx_travel_it", "Incubo peggiore prima di partire: voi come avreste reagito?"))
        if re.search(r"\bbatteria\b|\bsmartphone\b|\btelefono\b|\baggiornamento\b", low_all):
            contextual_options.append(("ctx_tech_it", "Succede anche al vostro dopo l'ultimo aggiornamento?"))

    for cid, ctext in contextual_options:
        if cid not in state.used_cta_ids:
            state.used_cta_ids.add(cid)
            return ctext

    # 2. Rotate through mood pool (and spill over into adjacent moods if all 5-6 in one mood were claimed)
    mood_pool = DIVERSE_CTAS[lang_key]
    order = [mood] + [m for m in ("hype", "funny", "shock", "drama", "awkward", "rage") if m != mood]
    for m_key in order:
        entries = mood_pool.get(m_key, [])
        if state.variant_seed and entries:
            shift = state.variant_seed % len(entries)
            entries = entries[shift:] + entries[:shift]
        for cid, ctext in entries:
            if cid not in state.used_cta_ids:
                state.used_cta_ids.add(cid)
                return ctext

    return mood_pool["hype"][0][1]


def _compose_diverse_description(
    post_title: str,
    roles: dict,
    topics: list[tuple[str, str]],
    clip_text: str,
    mood: str,
    state: _BatchSocialState,
    lang: str = "en",
    censor: bool = True,
) -> str:
    """Synthesize a clip-specific 1-3 sentence description that adds new detail beyond post_title + unique CTA."""
    title_toks = set(_content_tokens(post_title))

    # Pick up to 2 complementary narrative clauses from the clip that do NOT repeat any part of post_title
    narrative_pool = []
    for key in ("setup", "payoff", "second_punch", "punch"):
        cl = roles.get(key, "")
        if not cl:
            continue
        cl_clean = _polish_social_text(cl, censor=censor, strip_lead_expletive=True)
        toks = set(_content_tokens(cl_clean))
        if not toks or _jaccard(toks, title_toks) >= 0.45 or _containment(toks, title_toks) >= 0.58:
            continue
        if any(_jaccard(toks, prev_toks) >= 0.48 or _containment(toks, prev_toks) >= 0.60
               for _, prev_toks in narrative_pool):
            continue
        words = cl_clean.split()
        if len(words) > 20:
            cl_clean = " ".join(words[:20]).rstrip(",;:-") + "..."
        elif not cl_clean.endswith((".", "!", "?", "…")):
            cl_clean += "."
        narrative_pool.append((cl_clean, toks))
        if len(narrative_pool) >= 2:
            break

    # Fallback: scan all clauses in clip_text if roles all overlapped with post_title
    if not narrative_pool:
        merged_fallback = _merge_unpunctuated_lines([(0.0, "", s) for s in clip_text.splitlines() if s.strip()])
        joined_text = " ".join(t for _, _, t in merged_fallback) or clip_text
        for cl in _split_clean_clauses(joined_text, censor=censor):
            if FILLER_RE.search(cl.lower()):
                continue
            toks = set(_content_tokens(cl))
            if not toks or _jaccard(toks, title_toks) >= 0.50 or _containment(toks, title_toks) >= 0.62:
                continue
            words = cl.split()
            if len(words) > 20:
                cl = " ".join(words[:20]).rstrip(",;:-") + "..."
            elif not cl.endswith((".", "!", "?", "…")):
                cl += "."
            narrative_pool.append((cl, toks))
            break

    body_parts = [p[0] for p in narrative_pool]
    if len(body_parts) == 2 and len(body_parts[0].split()) + len(body_parts[1].split()) > 26:
        body_parts = [body_parts[0]]
    body = " ".join(body_parts).strip()
    used_copy_toks = title_toks | set().union(*(p[1] for p in narrative_pool)) if narrative_pool else title_toks

    cta = _pick_dynamic_cta(clip_text, roles, topics, mood, used_copy_toks, state, lang=lang, censor=censor)
    desc = f"{body} {cta}".strip() if body else cta
    return _polish_social_text(desc, censor=censor, strip_lead_expletive=False)


def _compose_diverse_hashtags(
    clip_text: str,
    hook: str,
    topics: list[tuple[str, str]],
    mood: str,
    state: _BatchSocialState,
    lang: str = "en",
    tcfg: dict | None = None,
) -> list[str]:
    """Assemble 3-4 clip-unique topic hashtags + 1-2 niche/mood tags + 1-2 rotated discovery tags."""
    tcfg = tcfg or {}
    lang_key = "it" if str(lang).lower().startswith("it") else "en"
    max_tags = max(3, int(tcfg.get("max_hashtags", 7)))

    # Tier 1: Clip-specific topic/compound/entity tags (target: up to max_tags - 3, usually 4 of 7)
    topic_budget = max(2, max_tags - 3)
    tier1 = [tag_key for tag_key, _ in topics[:topic_budget]]
    for tk in tier1:
        state.used_primary_tags.add(tk)

    # Tier 2: Domain/niche + mood tags rotated by least-used across this batch
    combined = f"{hook} {clip_text}"
    niche_candidates: list[str] = []
    for rx, lang_map in NICHE_TAG_RULES:
        if rx.search(combined):
            niche_candidates.extend(lang_map[lang_key])
    mood_list = MOOD_HASHTAGS[lang_key].get(mood, MOOD_HASHTAGS[lang_key]["hype"])
    niche_candidates.extend(mood_list)
    # Deduplicate preserving order, then sort by least used in batch so sibling clips get different niche tags
    seen_n: set[str] = set()
    uniq_niche: list[str] = []
    for idx, nt in enumerate(niche_candidates):
        if nt not in seen_n and nt not in tier1:
            seen_n.add(nt)
            uniq_niche.append(nt)
    uniq_niche.sort(key=lambda t: (state.niche_usage.get(t, 0), (hash(t) + state.variant_seed) % 7))
    tier2 = uniq_niche[:2]
    for nt in tier2:
        state.niche_usage[nt] = state.niche_usage.get(nt, 0) + 1

    # Tier 3: Rotate 2 broad discovery tags from default_hashtags instead of repeating all 4 on every clip
    raw_defaults = list(tcfg.get("default_hashtags") or (
        ["perte", "virale", "fyp", "clip"] if lang_key == "it" else ["fyp", "viral", "foryou", "clips"]
    ))
    clean_defaults = [d.lstrip("#").lower() for d in raw_defaults if d.strip().lstrip("#")]
    if not clean_defaults:
        clean_defaults = ["perte", "virale"] if lang_key == "it" else ["fyp", "viral"]
    cur = state.discovery_cursor % len(clean_defaults)
    rotated_defaults = clean_defaults[cur:] + clean_defaults[:cur]
    state.discovery_cursor += 2
    tier3 = rotated_defaults[:2]

    # If clip had fewer Tier-1 topic tags (e.g. very short clip), top up from remaining niche + rotated defaults
    extra_fill = uniq_niche[2:] + rotated_defaults[2:]
    return normalize_hashtags([*tier1, *tier2, *tier3, *extra_fill], max_tags=max_tags)


def normalize_hashtags(raw, max_tags: int = 7) -> list[str]:
    """Turn a list or string of tags into deduplicated '#tag' items (safe, lowercase, max_tags)."""
    if isinstance(raw, str):
        tokens = re.split(r"[\s,;]+", raw)
    elif isinstance(raw, (list, tuple, set)):
        tokens = []
        for item in raw:
            tokens.extend(re.split(r"[\s,;]+", str(item)))
    else:
        tokens = []
    tags: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        clean = re.sub(r"[^\w]", "", tok.lstrip("#"), flags=re.UNICODE).lower().strip("_")
        if len(clean) < 2 or len(clean) > 28 or clean.isdigit() or PROFANITY_RE.search(clean):
            continue
        if clean not in seen:
            seen.add(clean)
            tags.append(f"#{clean}")
        if len(tags) >= max_tags:
            break
    return tags


def make_post_title(hook: str, clip_text: str, lang: str = "en", censor: bool = True) -> str:
    """Catchy human-readable TikTok post title (5-13 words, specific to clip content, never snake_case)."""
    corpus = CorpusStats.from_blocks(_split_clean_clauses(clip_text, censor=False) or [f"{hook} {clip_text}"])
    lines = [(0.0, "", s) for s in re.split(r"(?<=[.!?])\s+", f"{clip_text}".strip()) if s.strip()]
    roles = _analyze_clip_clauses(lines, corpus, censor=censor)
    topics = extract_clip_topics(clip_text, hook=hook, corpus=corpus)
    state = _BatchSocialState.create()
    title, _ = _compose_diverse_title(hook, roles, topics, corpus, state, lang=lang, censor=censor)
    return title


def make_post_description(post_title: str, hook: str, clip_text: str, mood: str = "hype",
                          lang: str = "en", censor: bool = True) -> str:
    """1-3 sentence engaging TikTok description combining clip-specific context and a tailored comment prompt."""
    corpus = CorpusStats.from_blocks(_split_clean_clauses(clip_text, censor=False) or [f"{hook} {clip_text}"])
    lines = [(0.0, "", s) for s in re.split(r"(?<=[.!?])\s+", f"{clip_text}".strip()) if s.strip()]
    roles = _analyze_clip_clauses(lines, corpus, censor=censor)
    topics = extract_clip_topics(clip_text, hook=hook, corpus=corpus)
    state = _BatchSocialState.create()
    return _compose_diverse_description(
        post_title, roles, topics, clip_text, mood=mood, state=state, lang=lang, censor=censor
    )


def make_hashtags(clip_text: str, hook: str, mood: str = "hype", lang: str = "en",
                  tcfg: dict | None = None) -> list[str]:
    """Build 5..max_hashtags clip-pertinent + niche + discovery TikTok hashtags."""
    corpus = CorpusStats.from_blocks(_split_clean_clauses(clip_text, censor=False) or [f"{hook} {clip_text}"])
    state = _BatchSocialState.create()
    topics = extract_clip_topics(clip_text, hook=hook, corpus=corpus, used_primary_tags=state.used_primary_tags)
    return _compose_diverse_hashtags(clip_text, hook, topics, mood=mood, state=state, lang=lang, tcfg=tcfg)


def enrich_clip_social(clip: dict, clip_text: str = "", tcfg: dict | None = None, lang: str = "en") -> dict:
    """Populate or normalize post_title, description and hashtags on a single clip dict in-place."""
    tcfg = tcfg or {}
    censor = bool(tcfg.get("censor_profanity_in_caption", True))
    max_tags = max(3, int(tcfg.get("max_hashtags", 7)))
    hook = str(clip.get("hook") or clip.get("title", "").replace("_", " ")).strip()
    mood = str(clip.get("mood") or "").strip().lower() or _infer_social_mood(hook, clip_text)

    post_title = " ".join(str(clip.get("post_title") or "").split()).strip()
    if not post_title:
        post_title = make_post_title(hook, clip_text, lang=lang, censor=censor)
    elif censor:
        post_title = _polish_social_text(post_title, censor=True, strip_lead_expletive=False)

    description = " ".join(str(clip.get("description") or "").split()).strip()
    if not description:
        description = make_post_description(post_title, hook, clip_text, mood=mood, lang=lang, censor=censor)
    elif censor:
        description = _polish_social_text(description, censor=True, strip_lead_expletive=False)

    hashtags = normalize_hashtags(clip.get("hashtags"), max_tags=max_tags)
    if len(hashtags) < 3:
        fallback_tags = make_hashtags(clip_text, hook, mood=mood, lang=lang, tcfg=tcfg)
        hashtags = normalize_hashtags([*hashtags, *fallback_tags], max_tags=max_tags)

    clip["post_title"] = post_title
    clip["description"] = description
    clip["hashtags"] = hashtags
    return clip


def enrich_clips_social_batch(
    clips: list[dict],
    segs: list[tuple[float, float, str]] | None = None,
    *,
    tcfg: dict | None = None,
    lang: str = "en",
    tagger=None,
    overwrite: bool = False,
    diversify_existing: bool = False,
    variant_seed: int = 0,
) -> list[dict]:
    """Generate or validate post_title, description and hashtags across a batch of clips so every video gets
    distinct, non-repetitive, topic-pertinent metadata."""
    if not clips:
        return clips
    tcfg = tcfg or {}
    censor = bool(tcfg.get("censor_profanity_in_caption", True))
    max_tags = max(3, int(tcfg.get("max_hashtags", 7)))
    corpus = CorpusStats.from_segments(segs)
    state = _BatchSocialState.create(variant_seed=variant_seed)

    for idx, clip in enumerate(clips):
        t0, t1 = parse_hms(clip["start"]), parse_hms(clip["end"])
        lines: list[tuple[float, str, str]] = []
        if segs:
            for s, e, t in segs:
                if e > t0 and s < t1:
                    atag = tagger(s, e) if tagger else ""
                    lines.append((s, atag, t))
        if not lines and clip.get("_window_text"):
            lines = [(t0, "", str(clip["_window_text"]))]
        clip_text = " ".join(t for _, _, t in lines) or str(clip.get("hook") or clip.get("title", "")).replace("_", " ")
        hook = str(clip.get("hook") or clip.get("title", "").replace("_", " ")).strip()
        mood = str(clip.get("mood") or "").strip().lower() or _infer_social_mood(hook, clip_text)

        roles = _analyze_clip_clauses(lines, corpus, censor=censor)
        topics = extract_clip_topics(
            clip_text, hook=hook, corpus=corpus, used_primary_tags=state.used_primary_tags, limit=max_tags
        )

        # 1. post_title
        existing_title = " ".join(str(clip.get("post_title") or "").split()).strip()
        keep_title = bool(existing_title) and not overwrite
        if keep_title and diversify_existing:
            et_toks = set(_content_tokens(existing_title))
            et_prefix = " ".join(re.findall(r"[a-zA-ZÀ-ÿ0-9]+", existing_title.lower())[:2])
            too_close = any(_jaccard(et_toks, pt) >= 0.55 for pt in state.used_title_tokens) or (
                bool(et_prefix) and et_prefix in state.used_title_prefixes and len(et_toks) <= 3
            )
            plain_et = re.sub(r"[^a-zA-Z0-9\s']", "", existing_title).strip()
            if too_close or GENERIC_CLAUSE_RE.match(plain_et):
                keep_title = False

        if keep_title:
            post_title = _polish_social_text(existing_title, censor=True, strip_lead_expletive=False) if censor else existing_title
            title_toks = set(_content_tokens(post_title))
            state.used_title_tokens.append(title_toks)
            pref = " ".join(re.findall(r"[a-zA-ZÀ-ÿ0-9]+", post_title.lower())[:2])
            if pref:
                state.used_title_prefixes.add(pref)
        else:
            post_title, title_toks = _compose_diverse_title(
                hook, roles, topics, corpus, state, lang=lang, censor=censor
            )

        # 2. description
        existing_desc = " ".join(str(clip.get("description") or "").split()).strip()
        keep_desc = bool(existing_desc) and not overwrite
        if keep_desc and diversify_existing:
            desc_toks = set(_content_tokens(existing_desc))
            # Regenerate if LLM copied the title verbatim or repeated a boilerplate sentence
            if _jaccard(desc_toks, title_toks) >= 0.72 or existing_desc.lower() in state.used_desc_openers:
                keep_desc = False

        if keep_desc:
            description = _polish_social_text(existing_desc, censor=True, strip_lead_expletive=False) if censor else existing_desc
            state.used_desc_openers.add(description.lower())
        else:
            description = _compose_diverse_description(
                post_title, roles, topics, clip_text, mood=mood, state=state, lang=lang, censor=censor
            )
            state.used_desc_openers.add(description.lower())

        # 3. hashtags
        existing_tags = normalize_hashtags(clip.get("hashtags"), max_tags=max_tags)
        # Strip vague banned tags (#video, #happen, #able...) when validating auto/LLM output
        specific_existing = [
            t for t in existing_tags
            if t.lstrip("#") not in HASHTAG_BANNED_WORDS
        ]
        keep_tags = len(specific_existing) >= 4 and not overwrite
        if keep_tags and diversify_existing:
            # Ensure at least 2 hashtags in this clip haven't already been used as primary topic tags
            novel = [t for t in specific_existing if t.lstrip("#") not in state.used_primary_tags]
            if len(novel) < 2:
                keep_tags = False

        if keep_tags:
            generated_tags = _compose_diverse_hashtags(
                clip_text, hook, topics, mood=mood, state=state, lang=lang, tcfg=tcfg
            )
            hashtags = normalize_hashtags([*specific_existing, *generated_tags], max_tags=max_tags)
            for t in specific_existing[:3]:
                state.used_primary_tags.add(t.lstrip("#"))
        else:
            hashtags = _compose_diverse_hashtags(
                clip_text, hook, topics, mood=mood, state=state, lang=lang, tcfg=tcfg
            )
            if existing_tags and not overwrite:
                hashtags = normalize_hashtags([*specific_existing[:2], *hashtags], max_tags=max_tags)

        clip["post_title"] = post_title
        clip["description"] = description
        clip["hashtags"] = hashtags
        clip.pop("_explicit_post_title", None)
        clip.pop("_explicit_description", None)
        clip.pop("_explicit_hashtags", None)
        clip.pop("_window_text", None)

    return clips


def compose_tiktok_caption(clip: dict, max_chars: int = 2200) -> str:
    """Combine post_title, description and hashtags into a single TikTok API caption (<= 2200 UTF-16 units)."""
    post_title = str(clip.get("post_title") or clip.get("hook") or clip.get("title", "")).strip()
    description = str(clip.get("description") or "").strip()
    tags = normalize_hashtags(clip.get("hashtags"), max_tags=12)
    tags_line = " ".join(tags)

    blocks = [b for b in (post_title, description, tags_line) if b]
    caption = "\n\n".join(blocks)
    # Measure UTF-16 code units (surrogate pairs count as 2 in TikTok's API)
    while len(caption.encode("utf-16-le")) // 2 > max_chars and len(description) > 20:
        description = description[:-20].rsplit(" ", 1)[0].rstrip(",;:-") + "..."
        blocks = [b for b in (post_title, description, tags_line) if b]
        caption = "\n\n".join(blocks)
    if len(caption.encode("utf-16-le")) // 2 > max_chars:
        caption = caption[: max_chars - 3].rstrip() + "..."
    return caption


@dataclass
class Sentence:
    start: float
    end: float
    first: int      # index of its first word in words.json order
    last: int       # index of its last word (inclusive)
    text: str
    terminal: bool  # ends with . ? ! (a "clean" place to cut)


def build_sentences(words: list[dict], gap_break: float) -> list[Sentence]:
    """Sentences from word-level data: break on terminal punctuation or a pause; long run-ons are split too."""
    sents, first = [], 0
    for i, w in enumerate(words):
        last_word = i == len(words) - 1
        gap = 99.0 if last_word else words[i + 1]["start"] - w["end"]
        dur = w["end"] - words[first]["start"]
        if last_word or _is_terminal(w["word"]) or gap > gap_break or (dur >= 12.0 and gap >= 0.3) or dur >= 20.0:
            sents.append(Sentence(words[first]["start"], w["end"], first, i,
                                  " ".join(x["word"] for x in words[first:i + 1]), _is_terminal(w["word"])))
            first = i + 1
    return sents


@dataclass
class _Cand:
    raw: float
    audio: float
    pacing: float
    hook: float
    penalty: float
    peak_t: float
    peak_db: float
    peak_jump: float
    speed: float   # mean speech rate / the video's median rate
    burst: float   # fastest 3 s burst / the video's median rate


class _Engine:
    """Sliding-window highlight scorer: audio excitement + speech pacing + linguistic hooks, with dead-air,
    filler/sponsor and boundary penalties. Candidate windows always start/end on sentence boundaries."""

    def __init__(
        self,
        words: list[dict],
        profile: AudioProfile | None,
        cfg: dict,
        lang: str = "en",
        ai_instructions: str = "",
    ):
        ccfg, acfg = cfg["clips"], cfg.get("auto", {})
        self.ccfg = ccfg
        self.tcfg = cfg.get("tiktok", {})
        self.lang = lang
        self.profile = profile
        self.min_s, self.max_s = float(ccfg["min_seconds"]), float(ccfg["max_seconds"])
        self.pref_lo, self.pref_hi = max(self.min_s, 30.0), min(self.max_s, 55.0)
        if self.pref_lo > self.pref_hi:
            self.pref_lo = self.pref_hi = (self.min_s + self.max_s) / 2
        wts = acfg.get("weights", {})
        wa, wp, wh = (float(wts.get(k, d)) for k, d in (("audio", 0.40), ("pacing", 0.25), ("hook", 0.35)))
        if profile is None:
            wa = 0.0
        total = (wa + wp + wh) or 1.0
        self.wa, self.wp, self.wh = wa / total, wp / total, wh / total
        self.lead = float(acfg.get("lead_in_seconds", 0.2))
        self.max_gap = float(acfg.get("max_gap_seconds", 4.0))
        self.min_gap = float(acfg.get("min_gap_seconds", 2.0))
        self.min_clips = int(acfg.get("min_clips", 0))
        self.min_score = float(acfg.get("min_score", 3.0))
        self.floor = float(acfg.get("score_floor", 0.20))
        self.ceiling = max(float(acfg.get("score_ceiling", 0.72)), self.floor + 0.05)
        self.react_max = float(acfg.get("reaction_tail_max_seconds", 2.0))
        self.react_z = float(acfg.get("reaction_tail_z", 1.2))

        extra_hook = [str(p).lower() for p in acfg.get("extra_hook_phrases", [])]
        extra_filler = [str(p).lower() for p in acfg.get("extra_filler_phrases", [])]
        self.hook_rules = HOOK_RULES + [(re.compile(r"\b" + re.escape(p) + r"\b"), 0.6) for p in extra_hook]
        self.filler_re = FILLER_RE
        if extra_filler:
            self.filler_re = re.compile(FILLER_RE.pattern + "|" + "|".join(r"\b" + re.escape(p) + r"\b" for p in extra_filler))

        self.sents = build_sentences(words, float(acfg.get("sentence_gap_seconds", 0.7)))
        self.corpus = CorpusStats.from_segments([(s.start, s.end, s.text) for s in self.sents])
        self.instruction_keywords = clip_constraints.extract_instruction_keywords(ai_instructions)
        self._sent_kw_mask: list[int] = []
        n = self.n = len(self.sents)
        if n == 0:
            return
        if self.instruction_keywords:
            kw_pats = [re.compile(r"\b" + re.escape(k) + r"\b", re.IGNORECASE) for k in self.instruction_keywords]
            self._sent_kw_mask = [
                sum(1 << idx for idx, pat in enumerate(kw_pats) if pat.search(s.text))
                for s in self.sents
            ]
        self.s0 = np.array([s.start for s in self.sents])
        self.s1 = np.array([s.end for s in self.sents])
        gap = np.zeros(n)
        gap[1:] = np.maximum(self.s0[1:] - self.s1[:-1], 0.0)
        self.gap_cum = np.concatenate(([0.0], np.cumsum(np.maximum(gap - 1.0, 0.0))))     # dead air beyond 1 s
        self.bad_cum = np.concatenate(([0.0], np.cumsum(gap > self.max_gap)))              # silences that kill a clip
        self.speech_cum = np.concatenate(([0.0], np.cumsum(self.s1 - self.s0)))

        self.emo = np.zeros(n)
        self.open = np.zeros(n)
        self.open_matches: list[list[str]] = []
        for i, s in enumerate(self.sents):
            hits, _, q, ex, prof = text_signals(s.text, self.hook_rules)
            self.emo[i] = min(1.0, 0.25 * min(ex, 2) + 0.15 * min(q, 2) + 0.40 * min(hits, 1.5) + 0.30 * min(prof, 2))
            j, texts = i, [s.text]                       # opening = words spoken in the first ~3.5 s (up to 3 sentences)
            while j + 1 < n and len(texts) < 3 and self.sents[j + 1].start < s.start + 3.5:
                j += 1
                texts.append(self.sents[j].text)
            open_snippet = " ".join(" ".join(texts).split()[:14])
            ohits, omatched, oq, oex, oprof = text_signals(open_snippet, self.hook_rules)
            nw = s.last - s.first + 1
            score = 0.5 * min(1.0, ohits) + 0.22 * min(1, oq) + 0.18 * min(1, oex) + 0.25 * min(1, oprof)
            if 3 <= nw <= 9:
                score += 0.10                            # punchy, conversational opener
            if OPEN_FILLER_RE.match(s.text.lower()):
                score -= 0.25
            if nw < 2 and not ohits:
                score -= 0.15
            self.open[i] = _clip01(score)
            self.open_matches.append(omatched)

        self.filler = np.array([bool(self.filler_re.search(s.text.lower().replace("’", "'"))) for s in self.sents])
        self.fill_cum = np.concatenate(([0.0], np.cumsum(self.filler)))

        wstart = np.array([w["start"] for w in words])
        counts = np.bincount(wstart.astype(int), minlength=int(self.s1[-1]) + 4).astype(float)
        self.wps = np.convolve(counts, np.ones(3) / 3.0, mode="same")                      # words/s, 3 s smoothing
        active = self.wps[self.wps >= 0.8]
        self.med_wps = float(np.median(active)) if active.size >= 10 else 2.4

    # -- boundaries
    def t_start(self, a: int) -> float:
        s0 = float(self.s0[a])
        if a == 0:
            return max(0.0, s0 - self.lead)
        return max(s0 - self.lead, (float(self.s1[a - 1]) + s0) / 2.0)   # never reaches into the previous sentence

    def t_end(self, b: int) -> float:
        e = float(self.s1[b])
        gap = float(self.s0[b + 1]) - e if b + 1 < self.n else 2.0
        return e + min(0.45, max(0.10, 0.6 * gap))

    def length_factor(self, dur: float) -> float:
        if dur < self.pref_lo:
            return 0.88 + 0.12 * _clip01((dur - self.min_s) / max(self.pref_lo - self.min_s, 1.0))
        if dur > self.pref_hi:
            return 1.0 - 0.08 * _clip01((dur - self.pref_hi) / max(self.max_s - self.pref_hi, 1.0))
        return 1.0

    def to10(self, raw: float) -> float:
        return round(1.0 + 9.0 * _clip01((raw - self.floor) / (self.ceiling - self.floor)), 1)

    # -- scoring
    def evaluate(self, a: int, b: int, t0: float, t1: float, allow_issues: bool = False) -> _Cand | None:
        dur = t1 - t0
        has_bad_gap = (self.bad_cum[b + 1] - self.bad_cum[a + 1]) > 0
        has_edge_filler = bool(self.filler[a] or self.filler[b])
        if not allow_issues and (has_bad_gap or has_edge_filler):
            return None
        nfill = int(self.fill_cum[b + 1] - self.fill_cum[a])

        # speech pacing
        nwords = self.sents[b].last - self.sents[a].first + 1
        speed = (nwords / dur) / self.med_wps
        seg_w = self.wps[int(t0):int(t1) + 2]
        burst = float(seg_w.max()) / self.med_wps if seg_w.size else 0.0
        pacing = 0.55 * _clip01((speed - 0.8) / 0.9) + 0.45 * _clip01(burst - 1.0)

        # audio excitement
        emo = self.emo[a:b + 1]
        audio, peak_db, peak_jump = 0.0, 0.0, 0.0
        peak_t = float(self.s0[a + int(emo.argmax())])
        p = self.profile
        if p is not None:
            sl = p.span(t0, t1)
            seg = p.exc[sl]
            if seg.size:
                top = np.partition(seg, -3)[-3:] if seg.size >= 3 else seg
                peak_jump = float(p.jump[sl].max())
                audio = (0.5 * float(top.mean()) + 0.3 * min(1.0, float(seg.mean()) / 0.3)
                         + 0.2 * _clip01(peak_jump / 12.0))
                k = sl.start + int(seg.argmax())
                peak_t, peak_db = k * p.win, float(p.db[k] - p.median_db)

        # linguistic hook: strong opener + emotional peaks / density across the window
        top_emo = float(np.sort(emo)[-3:].mean())
        density = min(1.0, float(emo.sum()) / (dur / 12.0))
        hook = 0.55 * float(self.open[a]) + 0.45 * (0.6 * top_emo + 0.4 * density)

        # dead air, thin speech, weak filler opener, sponsor/CTA filler in the middle
        dead = float(self.gap_cum[b + 1] - self.gap_cum[a + 1])
        speech = float(self.speech_cum[b + 1] - self.speech_cum[a]) / dur
        open_pen = 0.08 if OPEN_FILLER_RE.match(self.sents[a].text.lower()) else 0.0
        penalty = (
            min(0.5, 2.0 * dead / dur)
            + (0.22 if speech < 0.55 else 0.0)
            + min(0.65, 0.35 * nfill)
            + open_pen
        )
        penalty = min(penalty, 0.85)

        # the clip should end shortly after the peak (punchline + reaction), not drag on
        after = t1 - peak_t
        tail = 0.6 if after < 0.8 else 1.0 if after <= 6.0 else max(0.0, 1.0 - (after - 6.0) / 12.0)

        raw = (self.wa * audio + self.wp * pacing + self.wh * hook) * (1.0 - penalty)
        raw *= self.length_factor(dur) * (0.85 + 0.15 * tail)
        if not (a == 0 or self.sents[a - 1].terminal):
            raw *= 0.85                                       # starts mid-sentence (relaxed mode only)
        if not self.sents[b].terminal:
            raw *= 0.85                                       # ends mid-sentence (relaxed mode only)
        if has_bad_gap or has_edge_filler:
            raw *= 0.55                                       # emergency fallback penalty in fixed count_mode
        if self._sent_kw_mask:
            kw_mask = 0
            for idx in range(a, b + 1):
                kw_mask |= self._sent_kw_mask[idx]
            if kw_mask:
                hits = kw_mask.bit_count()
                raw += min(0.22, 0.12 + 0.05 * (hits - 1))
        return _Cand(min(1.0, raw), audio, pacing, hook, penalty, peak_t, peak_db, peak_jump, speed, burst)

    def generate(
        self,
        strict: bool,
        max_dur: float | None = None,
        allow_issues: bool = False,
    ) -> list[tuple]:
        """All candidate windows as (raw, t0, t1, a, b). Strict = start after a sentence end, end on one."""
        hi_dur = (self.max_s if max_dur is None else min(self.max_s, max_dur)) - 0.05
        out = []
        for a in range(self.n):
            if (not allow_issues and self.filler[a]) or (strict and a > 0 and not self.sents[a - 1].terminal):
                continue
            t0 = self.t_start(a)
            for b in range(a, self.n):
                if strict and not self.sents[b].terminal:
                    continue
                t1 = self.t_end(b)
                dur = t1 - t0
                if dur > hi_dur:
                    break
                if dur < self.min_s + 0.05:
                    continue
                cand = self.evaluate(a, b, t0, t1, allow_issues=allow_issues)
                if cand:
                    out.append((cand.raw, t0, t1, a, b))
        return out

    @staticmethod
    def _overlaps(c: tuple, chosen: list[tuple], gap: float) -> bool:
        return any(c[1] < k[2] + gap and k[1] < c[2] + gap for k in chosen)

    def select(
        self,
        cands: list[tuple],
        max_clips: int,
        *,
        count_mode: str = "auto",
        min_score: float | None = None,
    ) -> list[tuple]:
        """Best-first non-overlapping selection respecting count_mode ('auto' quality cutoff vs 'fixed' top-N)."""
        eff_min = float(min_score if min_score is not None else self.min_score)
        ordered = sorted(cands, key=lambda c: (-c[0], c[1]))
        chosen: list[tuple] = []
        for c in ordered:
            if len(chosen) >= max_clips:
                break
            if count_mode == "auto" and self.to10(c[0]) < eff_min:
                break
            if self._overlaps(c, chosen, self.min_gap):
                continue
            chosen.append(c)
        return sorted(chosen, key=lambda c: c[1])

    def _max_pack_fixed(self, max_clips: int) -> list[tuple]:
        """Earliest-finish-time interval schedule + per-slot score upgrade when greedy selection fits < max_clips."""
        video_span = max(0.0, self.t_end(self.n - 1) - self.t_start(0))
        compact_hi = max(self.min_s + 5.0, min(self.max_s, video_span / max(1, max_clips)))
        compact_pool = self.generate(strict=False, max_dur=compact_hi, allow_issues=True)
        full_pool = self.generate(strict=False, allow_issues=True)
        if not full_pool:
            return []

        gap = 0.08
        # 1. Try score-first greedy on compact windows first
        greedy_compact: list[tuple] = []
        for c in sorted(compact_pool or full_pool, key=lambda c: (-c[0], c[1])):
            if len(greedy_compact) >= max_clips:
                break
            if not self._overlaps(c, greedy_compact, gap):
                greedy_compact.append(c)
        if len(greedy_compact) >= max_clips:
            return sorted(greedy_compact, key=lambda c: c[1])

        # 2. Optimal earliest-end interval schedule guarantees the maximum physically fitting non-overlapping count
        schedule: list[tuple] = []
        last_end = -1e9
        for c in sorted(full_pool, key=lambda c: (c[2], -c[0], c[1])):
            if c[1] >= last_end + gap:
                schedule.append(c)
                last_end = c[2]
                if len(schedule) >= max_clips:
                    break

        best_set = schedule if len(schedule) > len(greedy_compact) else sorted(greedy_compact, key=lambda c: c[1])
        if not best_set:
            return []

        # 3. Upgrade each slot to the highest-scoring candidate window that fits cleanly between its neighbors
        by_score = sorted(full_pool, key=lambda c: (-c[0], c[1]))
        upgraded = list(best_set)
        for idx in range(len(upgraded)):
            lo_bound = upgraded[idx - 1][2] + gap if idx > 0 else -1e9
            hi_bound = upgraded[idx + 1][1] - gap if idx + 1 < len(upgraded) else float("inf")
            for cand in by_score:
                if cand[0] <= upgraded[idx][0]:
                    break
                if cand[1] >= lo_bound and cand[2] <= hi_bound:
                    upgraded[idx] = cand
                    break
        return sorted(upgraded, key=lambda c: c[1])

    # -- finishing touches
    def extend_reaction(self, b: int, t1: float, t0: float, next_start: float | None) -> float:
        """If loud laughter/screaming without words follows the last sentence, keep a short reaction tail."""
        p = self.profile
        if p is None or self.react_max <= 0:
            return t1
        nxt = float(self.s0[b + 1]) - 0.15 if b + 1 < self.n else float("inf")
        limit = min(nxt, t0 + self.max_s - 0.05, len(p.z) * p.win)
        if next_start is not None:
            limit = min(limit, next_start - self.min_gap)
        end = t1
        t = math.ceil(float(self.s1[b]) / p.win) * p.win       # first full window after the last word
        while t + p.win <= limit and t - float(self.s1[b]) < self.react_max:
            k = int(round(t / p.win))
            if k >= len(p.z) or p.z[k] < self.react_z:
                break
            t += p.win
            end = max(end, min(t + 0.1, limit))
        return end

    def strongest(self, a: int, b: int, used_slug_prefixes: set[str] | None = None) -> int:
        """Pick the most vivid, topic-specific sentence in [a..b] rather than generic expletive outbursts."""
        best_i, best = a, -1e9
        for i in range(a, b + 1):
            s = self.sents[i]
            if self.filler[i]:
                continue
            nw = s.last - s.first + 1
            val = float(self.emo[i]) + 0.45 * float(self.open[i])
            if self.profile is not None:
                # Include immediate post-sentence reaction spike (speakers often yell right after a wild quote)
                span_end = min(s.end + 1.2, float(self.s1[b]) + 0.5)
                val += 0.75 * float(self.profile.exc[self.profile.span(s.start, span_end)].max())
            spec = self.corpus.sentence_specificity(s.text)
            val += 0.34 * min(spec, 9.0)
            plain = re.sub(r"[^a-zA-Z0-9\s']", "", s.text).strip()
            if GENERIC_CLAUSE_RE.match(plain) or spec < 1.2:
                val -= 1.8
            if nw < 4:
                val -= 0.9
            if nw > 22:
                val -= 0.35
            if used_slug_prefixes:
                cand_slug = title_from(_polish_social_text(s.text, censor=False, strip_lead_expletive=True), "")
                pref = "_".join(cand_slug.split("_")[:2])
                if pref and pref in used_slug_prefixes:
                    val -= 1.5
            if val > best:
                best, best_i = val, i
        return best_i

    def explain(self, cand: _Cand, a: int, b: int) -> str:
        parts = []
        if self.profile is not None:
            if cand.peak_db >= 4:
                parts.append(f"loud peak +{cand.peak_db:.0f} dB @ {hms(cand.peak_t)}")
            if cand.peak_jump >= 6:
                parts.append(f"sudden jump +{cand.peak_jump:.0f} dB")
        if cand.burst >= 1.4:
            parts.append(f"fast talk x{cand.burst:.1f}")
        if self.open_matches[a]:
            parts.append("opener: " + ", ".join(f"'{m}'" for m in self.open_matches[a][:3]))
        _, _, q, ex, prof = text_signals(" ".join(s.text for s in self.sents[a:b + 1]), self.hook_rules)
        if ex:
            parts.append(f"{ex} exclamation(s)")
        if q:
            parts.append(f"{q} question(s)")
        if prof:
            parts.append("strong language")
        why = ", ".join(parts) or "steady pace, clean sentence boundaries"
        return (f"audio {cand.audio:.2f} | pacing {cand.pacing:.2f} | hook {cand.hook:.2f} "
                f"| penalty {cand.penalty:.2f}  ->  {why}")

    def build(self, c: tuple, next_start: float | None,
              used_slug_prefixes: set[str] | None = None) -> tuple[dict, str]:
        raw, t0, t1, a, b = c
        cand = self.evaluate(a, b, t0, t1, allow_issues=True)
        end = self.extend_reaction(b, t1, t0, next_start)
        if abs(end - round(end)) < 0.02:
            if next_start is not None and end + 0.03 >= next_start - 0.02:
                end = max(t0 + self.min_s + 0.01, end - 0.03)
            else:
                end += 0.03                  # keep it a sub-second (exact) stamp: whole seconds would get the pad
        line = self.strongest(a, b, used_slug_prefixes=used_slug_prefixes)
        text = _polish_social_text(self.sents[line].text, censor=False, strip_lead_expletive=True) or self.sents[line].text
        if len(text.split()) < 3 and line < b:
            nxt_txt = _polish_social_text(self.sents[line + 1].text, censor=False, strip_lead_expletive=True)
            text = f"{text} {nxt_txt or self.sents[line + 1].text}".strip()
        window_text = " ".join(s.text for s in self.sents[a:b + 1])
        slug = title_from(text, f"clip_{int(t0)}")
        if used_slug_prefixes is not None:
            pref = "_".join(slug.split("_")[:2])
            if pref:
                used_slug_prefixes.add(pref)
        clip = {"title": slug, "start": t0, "end": end,
                "hook": make_hook(text), "cover": make_cover_text(text), "score": self.to10(raw),
                "_window_text": window_text}
        return clip, self.explain(cand, a, b)

    def run(
        self,
        max_clips: int,
        count_mode: str = "auto",
        min_score: float | None = None,
    ) -> tuple[list[dict], list[str]]:
        if self.n == 0:
            return [], []
        count_mode, eff_min = resolve_count_settings({"clips": self.ccfg}, count_mode, min_score)
        print(f"[find] auto: {self.n} sentences, median speech rate {self.med_wps * 60:.0f} words/min")

        strict_cands = sorted(self.generate(strict=True), key=lambda c: (-c[0], c[1]))
        relaxed_cands = sorted(self.generate(strict=False), key=lambda c: (-c[0], c[1]))

        if count_mode == "auto":
            chosen: list[tuple] = []
            for pool in (strict_cands, relaxed_cands):
                for c in pool:
                    if len(chosen) >= max_clips or self.to10(c[0]) < eff_min:
                        break
                    if not self._overlaps(c, chosen, self.min_gap):
                        chosen.append(c)
                if len(chosen) >= max_clips:
                    break

            skip_cap = max(1, max_clips - len(chosen))
            skipped_below: list[tuple] = []
            for pool in (strict_cands, relaxed_cands):
                for c in pool:
                    if len(skipped_below) >= skip_cap:
                        break
                    if self.to10(c[0]) >= eff_min:
                        continue
                    if not self._overlaps(c, chosen, self.min_gap) and not self._overlaps(c, skipped_below, self.min_gap):
                        skipped_below.append(c)
                if len(skipped_below) >= skip_cap:
                    break
            skipped_below.sort(key=lambda c: (-c[0], c[1]))

            if not chosen:
                allow_zero = bool(self.ccfg.get("auto_allow_zero", True))
                best_cand = skipped_below[0] if skipped_below else None
                best_score = self.to10(best_cand[0]) if best_cand is not None else None
                if not allow_zero and best_cand is not None:
                    chosen = [best_cand]
                    print(
                        f"[find] count_mode=auto (max={max_clips}, min_score={eff_min:.1f}): "
                        f"0 clip(s) met min_score (highest: {best_score:.1f}); "
                        "keeping top 1 clip because clips.auto_allow_zero=false"
                    )
                else:
                    if best_score is not None:
                        suggest = max(1.0, round(best_score - 0.1, 1))
                        print(
                            f"[find] count_mode=auto (max={max_clips}, min_score={eff_min:.1f}): "
                            f"selected 0/{max_clips} clip(s) — no moments met min_score={eff_min:.1f} "
                            f"(highest score found: {best_score:.1f}). "
                            f"Lower --min-score (e.g. --min-score {suggest:.1f}) or switch to --count-mode fixed."
                        )
                    else:
                        print(
                            f"[find] count_mode=auto (max={max_clips}, min_score={eff_min:.1f}): "
                            f"selected 0/{max_clips} clip(s) — no valid {self.min_s:.0f}-{self.max_s:.0f}s "
                            "candidate windows found."
                        )
                    return [], []
            else:
                chosen.sort(key=lambda c: c[1])
                if len(chosen) < max_clips and skipped_below:
                    next_best = self.to10(skipped_below[0][0])
                    print(
                        f"[find] count_mode=auto (max={max_clips}, min_score={eff_min:.1f}): "
                        f"selected {len(chosen)}/{max_clips} clip(s) — skipped {len(skipped_below)} "
                        f"lower-scoring candidate(s) (next best: {next_best:.1f})"
                    )
                else:
                    print(
                        f"[find] count_mode=auto (max={max_clips}, min_score={eff_min:.1f}): "
                        f"selected {len(chosen)}/{max_clips} clip(s)"
                    )
        else:
            # count_mode == "fixed": pick top max_clips non-overlapping windows regardless of min_score
            chosen = []
            for pool in (strict_cands, relaxed_cands):
                for c in pool:
                    if len(chosen) >= max_clips:
                        break
                    if not self._overlaps(c, chosen, self.min_gap):
                        chosen.append(c)
                if len(chosen) >= max_clips:
                    break
            chosen.sort(key=lambda c: c[1])

            if len(chosen) < max_clips:
                packed = self._max_pack_fixed(max_clips)
                if len(packed) > len(chosen):
                    chosen = packed

            if len(chosen) < max_clips:
                video_span = max(0.0, self.t_end(self.n - 1) - self.t_start(0))
                print(
                    f"[find] warning: count_mode=fixed requested {max_clips} clip(s), but the "
                    f"{video_span:.0f}s transcript can physically fit at most {len(chosen)} "
                    f"non-overlapping clip(s) of >={self.min_s:.0f}s"
                )
            print(f"[find] count_mode=fixed (target={max_clips}): selected {len(chosen)}/{max_clips} clip(s)")

        clips, details = [], []
        used_slug_prefixes: set[str] = set()
        for i, c in enumerate(chosen):
            clip, why = self.build(
                c,
                chosen[i + 1][1] if i + 1 < len(chosen) else None,
                used_slug_prefixes=used_slug_prefixes,
            )
            clips.append(clip)
            details.append(why)
        seg_like = [(s.start, s.end, s.text) for s in self.sents]
        tagger = make_tagger(self.profile, {})
        enrich_clips_social_batch(clips, seg_like, tcfg=self.tcfg, lang=self.lang, tagger=tagger, overwrite=True)
        return clips, details


def auto_select(
    words: list[dict],
    profile: AudioProfile | None,
    cfg: dict,
    max_clips: int,
    lang: str = "en",
    count_mode: str = "auto",
    min_score: float | None = None,
    ai_instructions: str = "",
):
    """Local highlight detector. Returns (clips with float start/end seconds, one explanation string per clip)."""
    return _Engine(words, profile, cfg, lang=lang, ai_instructions=ai_instructions).run(
        max_clips, count_mode=count_mode, min_score=min_score
    )


# ----------------------------------------------------------------------------- Ollama & Cloud LLM layer
EMBED_MODEL_RE = re.compile(r"(?:embed|bge-|nomic-embed|mxbai-embed|minilm|arctic-embed|e5-)", re.IGNORECASE)
PREFERRED_MODEL_PREFIXES = ("qwen2.5", "qwen3", "llama3", "gemma3", "gemma2", "mistral", "phi4", "phi3", "deepseek")


def resolve_ollama_model(ocfg: dict, timeout: float = 1.8, verbose: bool = True) -> str | None:
    """Return an available local Ollama chat/instruct model name (configured model first, or best installed fallback)."""
    return llm_client.resolve_ollama_model(ocfg, timeout=timeout, verbose=verbose)


def _ollama_generate(ocfg: dict, prompt: str, timeout: float | None = None,
                     num_predict: int | None = None, model: str | None = None) -> str:
    return llm_client.generate_json(
        {"ollama": ocfg},
        None,
        prompt,
        provider="ollama",
        model=model or ocfg.get("model"),
        timeout=timeout or ocfg.get("timeout_seconds", 900),
        temperature=ocfg.get("temperature", 0.35),
        json_mode=True,
        max_tokens=num_predict,
        max_retries=0,
    )


def _ask_llm(
    cfg: dict,
    workspace: Path | None,
    prompt: str,
    *,
    resolved: llm_client.ResolvedLLM,
    attempts: int = 3,
) -> list[dict]:
    for attempt in range(1, attempts + 1):
        raw = llm_client.generate_json(cfg, workspace, prompt, resolved=resolved, json_mode=True)
        items = _parse_model_output(raw)
        if items is not None:
            return items
        print(f"[find]   model ({resolved.label}) returned invalid JSON (attempt {attempt}/{attempts})")
    print("[find]   giving up on this chunk")
    return []


def _ask_ollama(ocfg: dict, prompt: str, attempts: int = 3, model: str | None = None) -> list[dict]:
    active_model = model or ocfg["model"]
    resolved = llm_client.ResolvedLLM(
        provider="ollama",
        model=active_model,
        base_url=str(ocfg.get("url") or llm_client.DEFAULT_OLLAMA_URL),
    )
    return _ask_llm({"ollama": ocfg}, None, prompt, resolved=resolved, attempts=attempts)


def ollama_available(ocfg: dict) -> bool:
    """Quick check (2.5 s) that Ollama is running and at least one usable local model is pulled."""
    return resolve_ollama_model(ocfg, timeout=2.5, verbose=True) is not None


def refine_with_llm(
    clips: list[dict],
    segs,
    tagger,
    cfg: dict,
    workspace: Path | None = None,
    *,
    tcfg: dict | None = None,
    lang: str = "en",
    social_only: bool = False,
    quiet_unavailable: bool = False,
    provider: str | None = None,
    model: str | None = None,
    ai_instructions: str = "",
    count_mode: str = "auto",
) -> int:
    """Let the active Cloud/Local LLM craft distinct, clip-pertinent titles, descriptions and hashtags across the batch.
    Never raises; returns the number of updated clips."""
    ocfg = cfg.get("ollama", {})
    lcfg = llm_client.llm_cfg(cfg)
    try:
        resolved = llm_client.resolve_provider(
            cfg,
            workspace,
            provider_override=provider,
            model_override=model,
            check_ollama=True,
            ollama_timeout=1.5 if quiet_unavailable else 2.5,
            verbose=not quiet_unavailable,
        )
    except ValueError as exc:
        print(f"[find] LLM configuration error ({exc}); keeping locally generated copy")
        return 0

    if resolved is None:
        if not quiet_unavailable:
            print("[find] hybrid: no LLM provider available (configure an API key or start Ollama), keeping local copy")
        return 0

    tcfg = tcfg if tcfg is not None else cfg.get("tiktok", {})
    censor = bool(tcfg.get("censor_profanity_in_caption", True))
    max_tags = max(3, int(tcfg.get("max_hashtags", 7)))
    target_lang = _lang_name(lang)
    corpus = CorpusStats.from_segments(segs)

    used_titles: list[str] = []
    used_ctas: list[str] = []
    used_topic_tags: set[str] = set()
    updated = 0
    label = "social-ai" if social_only else "hybrid"
    req_timeout = (
        float(ocfg.get("refine_timeout_seconds", 120))
        if resolved.provider == "ollama"
        else float(lcfg.get("timeout_seconds", 60))
    )
    req_max_tokens = 300 if resolved.provider == "ollama" else 600
    cleaned_ai = clip_constraints.clean_instructions(ai_instructions) if not social_only else ""
    custom_block = (
        clip_constraints.format_hybrid_instructions(cleaned_ai, count_mode=count_mode)
        if cleaned_ai
        else ""
    )

    for n, clip in enumerate(clips, 1):
        t0, t1 = parse_hms(clip["start"]), parse_hms(clip["end"])
        lines = []
        plain_lines = []
        for s, e, t in segs:
            if e > t0 and s < t1:
                tag = tagger(s, e) if tagger else ""
                lines.append(f"{tag + ' ' if tag else ''}{t}")
                plain_lines.append(t)
        if not lines:
            continue

        clip_text = " ".join(plain_lines)
        topics = extract_clip_topics(
            clip_text,
            hook=str(clip.get("hook") or ""),
            corpus=corpus,
            used_primary_tags=used_topic_tags,
            limit=5,
        )
        topic_hint = ", ".join(readable for _, readable in topics[:4]) or "key quote and reaction in transcript"
        avoid_block = ""
        if used_titles or used_topic_tags:
            avoid_lines = []
            if used_titles:
                avoid_lines.append("Already used post_titles (DO NOT reuse structure or opening words): "
                                   + " | ".join(used_titles[-6:]))
            if used_ctas:
                avoid_lines.append("Already used closing questions/CTAs (write a DIFFERENT angle): "
                                   + " | ".join(used_ctas[-5:]))
            if used_topic_tags:
                avoid_lines.append("Already used primary topic hashtags (pick tags specific to THIS clip instead): "
                                   + " ".join(f"#{t}" for t in sorted(used_topic_tags)[:14]))
            avoid_block = "\nCROSS-CLIP ANTI-REPETITION:\n- " + "\n- ".join(avoid_lines) + "\n"

        if social_only:
            schema_hint = '{"post_title": "...", "description": "...", "hashtags": ["#...", "#..."]}'
            fields_spec = (
                f"- post_title: catchy human-readable TikTok video title in {target_lang}, 5-11 words, no hashtags, "
                "no generic profanity filler. Must spotlight the unique quote, comparison or twist in THIS clip.\n"
                f"- description: engaging 1-2 sentence post description in {target_lang} adding specific context from "
                "THIS clip and ending with a unique, relevant question/comment prompt, no hashtags. NEVER use generic "
                'cliches like "Watch until the end!".\n'
                f"- hashtags: JSON array of 5-{max_tags} lowercase hashtags starting with '#': start with 3-4 specific "
                "topic/entity/concept tags from THIS clip, then 1-2 niche tags and 1-2 discovery tags.\n"
            )
        else:
            score_schema = ', "score": 8' if cleaned_ai else ""
            score_spec = (
                '- score: integer 1-10 reflecting both viral potential and how well THIS clip satisfies '
                "the user's custom instructions.\n"
                if cleaned_ai
                else ""
            )
            schema_hint = (
                '{"title": "...", "hook": "...", "cover": "...", '
                f'"post_title": "...", "description": "...", "hashtags": ["#...", "#..."]{score_schema}}}'
            )
            fields_spec = (
                "- title: lowercase snake_case, 2-6 words, only a-z, 0-9 and underscores, naming THIS clip's specific topic.\n"
                f"- hook: on-screen caption in {target_lang}, at most 12 words, creates curiosity or emotion, no hashtags, no emoji.\n"
                f"- cover: ultra-short thumbnail text in {target_lang}, 2-5 words, punchy, no hashtags, no emoji.\n"
                f"- post_title: catchy human-readable TikTok video title in {target_lang}, 5-11 words, no hashtags, "
                "spotlighting the unique quote, comparison or twist in THIS clip.\n"
                f"- description: engaging 1-2 sentence post description in {target_lang} adding specific context from "
                "THIS clip and ending with a unique, relevant question/comment prompt, no hashtags. NEVER use generic "
                'cliches like "Watch until the end!".\n'
                f"- hashtags: JSON array of 5-{max_tags} lowercase hashtags starting with '#': start with 3-4 specific "
                "topic/entity/concept tags from THIS clip, then 1-2 niche tags and 1-2 discovery tags.\n"
                f"{score_spec}"
            )

        prompt = (
            f"You write high-performing, non-repetitive social copy for vertical clips (TikTok, Reels, Shorts) aimed at "
            f"{target_lang}-speaking audiences.\n"
            f"This is clip {n} of {len(clips)} from the same video. Every clip MUST have a completely distinct title angle, "
            "description and topic hashtags tied strictly to what happens in its own transcript.\n"
            f"DISTINCTIVE TOPICS DETECTED IN THIS CLIP: {topic_hint}\n"
            f"{avoid_block}{custom_block}\n"
            f"Return ONLY JSON: {schema_hint}\n"
            f"{fields_spec}"
            "- Only use facts and quotes that actually appear in the transcript below.\n\n"
            "TRANSCRIPT\n" + "\n".join(lines)
        )
        try:
            text = llm_client.generate_json(
                cfg,
                workspace,
                prompt,
                timeout=req_timeout,
                json_mode=True,
                max_tokens=req_max_tokens,
                resolved=resolved,
            )
        except RuntimeError as exc:
            err_head = str(exc).splitlines()[0]
            print(f"[find] {label}: {resolved.provider} failed ({err_head}); keeping local copy")
            break
        obj = next((v for v in _json_values(text) if isinstance(v, dict)), None)
        if not obj:
            continue

        post_title = " ".join(str(obj.get("post_title") or "").split())
        description = " ".join(str(obj.get("description") or "").split())
        hashtags = normalize_hashtags(obj.get("hashtags"), max_tags=max_tags)
        changed = False

        if not social_only:
            title = _slug(obj.get("title"), "")
            hook = " ".join(str(obj.get("hook") or "").split())
            cover = " ".join(str(obj.get("cover") or "").split())
            if title:
                clip["title"], changed = title, True
            if hook and len(hook.split()) <= 14:
                clip["hook"], changed = hook, True
            if cover and 2 <= len(cover.split()) <= 7:
                clip["cover"], changed = cover, True
            if cleaned_ai:
                new_score = _score(obj.get("score"))
                if new_score is not None:
                    clip["score"], changed = new_score, True

        if post_title and 3 <= len(post_title.split()) <= 16:
            clip["post_title"] = _polish_social_text(post_title, censor=censor, strip_lead_expletive=False)
            used_titles.append(clip["post_title"])
            changed = True
        if description and len(description.split()) >= 5:
            clip["description"] = _polish_social_text(description, censor=censor, strip_lead_expletive=False)
            tail_sent = re.split(r"(?<=[.!?])\s+", clip["description"].strip())[-1]
            if tail_sent:
                used_ctas.append(tail_sent)
            changed = True
        if len(hashtags) >= 3:
            clip["hashtags"] = hashtags
            for h in hashtags[:3]:
                clean_h = h.lstrip("#")
                if clean_h not in HASHTAG_BANNED_WORDS:
                    used_topic_tags.add(clean_h)
            changed = True

        updated += int(changed)
        print(f"[find] {label} ({resolved.label}): clip {n}/{len(clips)} refined" if changed
              else f"[find] {label} ({resolved.label}): clip {n}/{len(clips)} unchanged")

    if not social_only:
        _unique_titles(clips)
    # Final pass guarantees cross-clip uniqueness and strips any vague banned hashtags
    enrich_clips_social_batch(
        clips, segs, tcfg=tcfg, lang=lang, tagger=tagger, overwrite=False, diversify_existing=True
    )
    return updated


def refine_with_ollama(clips: list[dict], segs, tagger, ocfg: dict,
                       tcfg: dict | None = None, lang: str = "en",
                       social_only: bool = False, quiet_unavailable: bool = False) -> int:
    """Backward-compatible wrapper targeting local Ollama (use refine_with_llm for unified cloud + Ollama support)."""
    return refine_with_llm(
        clips,
        segs,
        tagger,
        {"ollama": ocfg or {}, "tiktok": tcfg or {}},
        workspace=None,
        tcfg=tcfg,
        lang=lang,
        social_only=social_only,
        quiet_unavailable=quiet_unavailable,
        provider="ollama",
    )


def refresh_social_copy(
    workspace: Path,
    cfg: dict,
    *,
    only: set[int] | None = None,
    max_clips: int | None = None,
    lang: str | None = None,
    use_ollama: bool = True,
    variant_seed: int = 0,
) -> list[dict]:
    """Regenerate distinct, pertinent post_title, description and hashtags for existing clips in clips.json
    without altering timestamps or MP4 filename slugs."""
    clips_path = workspace / "clips.json"
    transcript = workspace / "transcript.txt"
    if not clips_path.exists():
        raise FileNotFoundError(f"{clips_path} not found - run the 'find' step first")
    if not transcript.exists():
        raise FileNotFoundError(f"{transcript} not found - run the 'transcribe' step first")

    lang = lang or cfg.get("whisper", {}).get("language", "en")
    ccfg, acfg, tcfg = cfg["clips"], cfg.get("auto", {}), cfg.get("tiktok", {})
    segs = load_segments(transcript)
    clips = read_clips(clips_path, segs, ccfg, None if only else max_clips, tcfg=tcfg, lang=lang)
    if only:
        missing = sorted(n for n in only if not 1 <= n <= len(clips))
        if missing:
            raise ValueError(f"--only refers to clip(s) {missing}, but clips.json has {len(clips)}")

    profile = load_audio_profile(workspace / "audio.wav", acfg)
    tagger = make_tagger(profile, acfg)

    # First compute fresh corpus-aware local metadata across ALL clips so sibling exclusion state is populated
    originals = [dict(c) for c in clips]
    enrich_clips_social_batch(
        clips, segs, tcfg=tcfg, lang=lang, tagger=tagger, overwrite=True, variant_seed=variant_seed
    )

    # Restore untouched clips when --only is active, while keeping their exclusion footprint
    if only:
        target_clips = []
        for idx, c in enumerate(clips, 1):
            if idx in only:
                target_clips.append(c)
            else:
                clips[idx - 1] = originals[idx - 1]
    else:
        target_clips = clips

    if use_ollama and llm_client.should_use_llm_for_social_copy(cfg):
        refine_with_llm(
            target_clips,
            segs,
            tagger,
            cfg,
            workspace=workspace,
            tcfg=tcfg,
            lang=lang,
            social_only=True,
            quiet_unavailable=True,
        )
        if only:
            enrich_clips_social_batch(
                clips, segs, tcfg=tcfg, lang=lang, tagger=tagger, overwrite=False, diversify_existing=True
            )

    clips_path.write_text(json.dumps(clips, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    meta = _read_clips_meta(workspace)
    if meta is not None:
        meta["clips_mtime_ns"] = clips_path.stat().st_mtime_ns
        try:
            (workspace / CLIPS_META).write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        except OSError:
            pass
    return clips


# ----------------------------------------------------------------------------- public entry point
def find_clips(
    workspace: Path,
    cfg: dict,
    mode: str = "auto",
    force: bool = False,
    max_clips: int | None = None,
    lang: str | None = None,
    count_mode: str | None = None,
    min_score: float | None = None,
    ai_instructions: str = "",
    min_face_seconds: float = 0.0,
    face_refs: list[str] | str | None = None,
) -> list[dict] | None:
    """Returns the validated clip list (possibly [] in auto count_mode), or None when manual mode awaits clips.json."""
    if mode not in MODES:
        raise ValueError(f"unknown mode '{mode}' (use {', '.join(MODES)})")
    count_mode, eff_min = resolve_count_settings(cfg, count_mode, min_score)
    ai_instructions = clip_constraints.clean_instructions(ai_instructions)
    ai_hash = clip_constraints.instructions_hash(ai_instructions)
    eff_min_face = clip_constraints.effective_min_face_seconds(min_face_seconds, ai_instructions)
    target_refs, _, refs_hash = _face_refs_meta_state(workspace, ai_instructions, face_refs)
    explicit_ref_tokens = face_identity.parse_face_ref_tokens(face_refs)
    if explicit_ref_tokens and target_refs and eff_min_face <= 0.0:
        eff_min_face = 1.0
        print(
            "[find] reference photo filter active without explicit min_face_seconds; "
            "requiring >= 1.0s of target face visibility"
        )
    transcript = workspace / "transcript.txt"
    if not transcript.exists():
        raise FileNotFoundError(f"{transcript} not found - run the transcribe step first")
    segs = load_segments(transcript)
    ccfg, acfg, tcfg = cfg["clips"], cfg.get("auto", {}), cfg.get("tiktok", {})
    ocfg = cfg.get("ollama", {})
    lang = lang or cfg.get("whisper", {}).get("language", "en")
    max_clips = int(max_clips if max_clips is not None else ccfg.get("max_clips", 8))
    if max_clips < 1:
        raise ValueError("max_clips must be at least 1")
    allow_zero = bool(ccfg.get("auto_allow_zero", True))
    ratio = ccfg.get("dedupe_overlap_ratio", 0.5)
    clips_path = workspace / "clips.json"

    if mode != "manual" and clips_path.exists() and not force:
        meta = _read_clips_meta(workspace)
        t_mtime = transcript.stat().st_mtime_ns
        c_mtime = clips_path.stat().st_mtime_ns
        stale_reason: str | None = None

        if t_mtime > c_mtime:
            stale_reason = "transcript.txt is newer than clips.json"
        elif meta is not None and not meta.get("hand_edited") and meta.get("clips_mtime_ns") == c_mtime:
            meta_min = meta.get("min_score")
            if meta.get("max_clips") != max_clips:
                stale_reason = f"max_clips changed ({meta.get('max_clips')} -> {max_clips})"
            elif meta.get("mode") != mode:
                stale_reason = f"mode changed ({meta.get('mode')} -> {mode})"
            elif meta.get("count_mode") != count_mode:
                stale_reason = f"count_mode changed ({meta.get('count_mode')} -> {count_mode})"
            elif (count_mode == "auto" or min_score is not None) and (
                meta_min is None or abs(float(meta_min) - eff_min) > 1e-6
            ):
                stale_reason = f"min_score changed ({meta_min} -> {eff_min:g})"
            elif (meta.get("min_seconds") != float(ccfg["min_seconds"])
                  or meta.get("max_seconds") != float(ccfg["max_seconds"])):
                stale_reason = "clip duration bounds changed"
            elif (
                str(meta["ai_instructions_hash"])
                if "ai_instructions_hash" in meta
                else clip_constraints.instructions_hash(meta.get("ai_instructions"))
            ) != ai_hash:
                stale_reason = "custom AI instructions changed"
            elif abs(float(meta.get("min_face_seconds", 0.0) or 0.0) - eff_min_face) > 1e-6:
                stale_reason = (
                    f"min_face_seconds changed ({float(meta.get('min_face_seconds', 0.0) or 0.0):g} -> {eff_min_face:g})"
                )
            elif str(meta.get("face_refs_hash", "") or "") != refs_hash:
                stale_reason = "target face reference(s) changed"
            elif meta.get("transcript_mtime_ns") != t_mtime:
                stale_reason = "transcript.txt was updated"

        if stale_reason is None:
            try:
                cap = max_clips if (meta is not None and meta.get("clips_mtime_ns") != c_mtime) else None
                clips = read_clips(clips_path, segs, ccfg, cap, tcfg=tcfg, lang=lang)
            except ValueError as exc:
                stale_reason = f"cached clips.json is no longer valid ({exc})"
            else:
                is_reviewed = any("enabled" in c for c in clips)
                if meta is None and not is_reviewed and (ai_hash or eff_min_face > 0.0 or refs_hash):
                    stale_reason = "custom AI instructions, min_face_seconds, or face_refs provided"
                elif meta is None and not is_reviewed and count_mode == "fixed" and len(clips) != max_clips:
                    stale_reason = f"max_clips={max_clips} differs from cached clips.json ({len(clips)} clip(s))"
                elif meta is None and not is_reviewed and count_mode == "auto" and (
                    len(clips) > max_clips
                    or any(c.get("score") is not None and float(c["score"]) < eff_min for c in clips)
                ):
                    stale_reason = f"cached clips.json does not match count_mode=auto (max={max_clips}, min_score={eff_min:g})"
                else:
                    if meta is None and not is_reviewed:
                        _write_clips_meta(
                            workspace, clips_path, transcript, mode, max_clips, ccfg, len(clips),
                            count_mode=count_mode, min_score=eff_min,
                            ai_instructions=ai_instructions, min_face_seconds=eff_min_face,
                            face_refs=face_refs,
                        )
                    mode_summary = (
                        f"count_mode=auto, max_clips={max_clips}, min_score={eff_min:g}"
                        if count_mode == "auto"
                        else f"count_mode=fixed, target={max_clips}"
                    )
                    print(f"[find] {clips_path.name} already exists ({mode_summary}): "
                          f"reusing {len(clips)} clip(s) (use --force to regenerate)")
                    _print_clips(clips)
                    return clips

        print(f"[find] {stale_reason}: regenerating {clips_path.name}")

    profile = load_audio_profile(workspace / "audio.wav", acfg)
    tagger = make_tagger(profile, acfg)

    def _run_local_auto(*, polish_mode: str) -> list[dict]:
        if ai_instructions and polish_mode in ("auto", "none"):
            print(
                "[find] custom AI instructions require an LLM (--mode llm, hybrid, ollama, or manual) "
                "for semantic event matching; applying local face-duration check only."
            )
        words = load_words(workspace / "words.json")
        widen_pool = bool(eff_min_face > 0.0 or (polish_mode == "hybrid" and ai_instructions))
        select_cap = min(max(max_clips * 2, max_clips + 4), 24) if widen_pool else max_clips
        raw_clips, details = auto_select(
            words,
            profile,
            cfg,
            select_cap,
            lang=lang,
            count_mode=count_mode,
            min_score=eff_min,
            ai_instructions=ai_instructions if polish_mode == "hybrid" else "",
        )
        if eff_min_face > 0.0 and raw_clips:
            raw_clips, details = clip_constraints.apply_visual_constraints(
                raw_clips,
                workspace,
                cfg,
                ai_instructions,
                min_face_seconds=eff_min_face,
                target_refs=target_refs,
                count_mode=count_mode,
                max_clips=max_clips,
                bounds_fn=clip_bounds,
                details=details,
            )
        pre_cap = select_cap if (polish_mode == "hybrid" and ai_instructions) else max_clips
        local_clips = _finalize(
            raw_clips, ratio, pre_cap, count_mode=count_mode, min_score=eff_min if count_mode == "auto" else None
        )
        if not local_clips:
            if count_mode == "auto" and allow_zero:
                _clear_stale_clips_on_empty(workspace, clips_path)
                return []
            raise RuntimeError(
                "Auto mode found no valid moments that fit clip duration bounds. "
                "Lower clips.min_seconds in config.json or try --mode llm."
            )
        enrich_clips_social_batch(local_clips, segs, tcfg=tcfg, lang=lang, tagger=tagger, overwrite=True)
        if polish_mode == "hybrid":
            refine_with_llm(
                local_clips,
                segs,
                tagger,
                cfg,
                workspace=workspace,
                tcfg=tcfg,
                lang=lang,
                social_only=False,
                ai_instructions=ai_instructions,
                count_mode=count_mode,
            )
            if ai_instructions:
                if count_mode == "auto":
                    local_clips = [
                        c for c in local_clips if c.get("score") is None or float(c["score"]) >= eff_min
                    ]
                if len(local_clips) > max_clips:
                    best = sorted(
                        local_clips, key=lambda c: (-(c.get("score") or 0.0), parse_hms(c["start"]))
                    )[:max_clips]
                    local_clips = sorted(best, key=lambda c: parse_hms(c["start"]))
                _unique_titles(local_clips)
                details = None
                if not local_clips:
                    if count_mode == "auto" and allow_zero:
                        _clear_stale_clips_on_empty(workspace, clips_path)
                        return []
                    raise RuntimeError(
                        "Hybrid mode found no clips satisfying the custom AI instructions and minimum score."
                    )
        elif polish_mode == "auto" and llm_client.should_use_llm_for_social_copy(cfg):
            # Opportunistically upgrade social post_title/description/hashtags if a Cloud LLM or Ollama is active
            refine_with_llm(
                local_clips,
                segs,
                tagger,
                cfg,
                workspace=workspace,
                tcfg=tcfg,
                lang=lang,
                social_only=True,
                quiet_unavailable=True,
            )
        _save(local_clips, clips_path, details, backup=True)
        _write_clips_meta(
            workspace, clips_path, transcript, mode, max_clips, ccfg, len(local_clips),
            count_mode=count_mode, min_score=eff_min,
            ai_instructions=ai_instructions, min_face_seconds=eff_min_face,
            face_refs=face_refs,
        )
        return local_clips

    if mode in ("auto", "hybrid"):
        return _run_local_auto(polish_mode=mode)

    if mode in ("llm", "ollama"):
        force_provider = "ollama" if mode == "ollama" else None
        resolved = llm_client.resolve_provider(
            cfg,
            workspace,
            provider_override=force_provider,
            check_ollama=True,
            ollama_timeout=3.0,
            verbose=True,
        )
        if resolved is None:
            if mode == "llm":
                print(
                    "[find] llm: no cloud API key configured and Ollama is offline — "
                    "falling back to local 'auto' detector"
                )
                return _run_local_auto(polish_mode="none")
            resolved = llm_client.ResolvedLLM(
                provider="ollama",
                model=str(ocfg.get("model") or "qwen2.5:7b"),
                base_url=str(ocfg.get("url") or llm_client.DEFAULT_OLLAMA_URL),
            )

        chunk_mins = llm_client.effective_chunk_minutes(cfg, resolved)
        chunks = make_chunks(segs, chunk_mins, ccfg.get("chunk_overlap_seconds", 45))
        items: list[dict] = []
        seen_titles: list[str] = []
        seen_tags: list[str] = []
        api_error: str | None = None
        for i, chunk in enumerate(chunks, 1):
            rng = per_chunk_range(
                chunk,
                cfg,
                len(chunks),
                max_clips,
                count_mode=count_mode,
                min_score=eff_min,
                chunk_minutes=chunk_mins,
            )
            ask_desc = (
                f"asking for 0-{rng[1]} strong clips, min_score={eff_min:g}"
                if count_mode == "auto"
                else f"asking for {rng[0]}-{rng[1]} clips"
            )
            print(f"[find] chunk {i}/{len(chunks)} ({hms(chunk[0][0])} - {hms(chunk[-1][1])}) -> {resolved.label} "
                  f"({ask_desc})")
            try:
                found = _ask_llm(
                    cfg,
                    workspace,
                    build_prompt(
                        chunk, i, len(chunks), ccfg, as_object=True, tagger=tagger, per_chunk=rng, lang=lang,
                        used_titles=seen_titles, used_tags=seen_tags, count_mode=count_mode, min_score=eff_min,
                        ai_instructions=ai_instructions,
                    ),
                    resolved=resolved,
                )
            except RuntimeError as exc:
                if mode == "llm":
                    api_error = str(exc).splitlines()[0]
                    print(f"[find] llm: {api_error}")
                    break
                raise
            print(f"[find]   {len(found)} candidate clip(s)")
            for f in found:
                if f.get("post_title"):
                    seen_titles.append(str(f["post_title"]))
                for tg in normalize_hashtags(f.get("hashtags"), max_tags=4)[:3]:
                    if tg.lstrip("#") not in HASHTAG_BANNED_WORDS:
                        seen_tags.append(tg)
            items += found

        if api_error and not items:
            print("[find] llm: falling back to local 'auto' detector so the pipeline continues cleanly")
            return _run_local_auto(polish_mode="none")
        if api_error and items:
            print(f"[find] llm: continuing with {len(items)} candidate(s) collected before the error")

        norm = normalize_clips(items, segs, ccfg, snap=True, default_score=None, tcfg=tcfg, lang=lang)
        kept = dedupe(norm, ratio)
        if eff_min_face > 0.0 and kept:
            kept, _ = clip_constraints.apply_visual_constraints(
                kept,
                workspace,
                cfg,
                ai_instructions,
                min_face_seconds=eff_min_face,
                target_refs=target_refs,
                count_mode=count_mode,
                max_clips=max_clips,
                bounds_fn=clip_bounds,
            )

        if count_mode == "auto":
            has_scores = any(c.get("score") is not None for c in kept)
            skipped = (
                sorted(
                    [c for c in kept if c.get("score") is not None and float(c["score"]) < eff_min],
                    key=lambda c: -(c.get("score") or 0.0),
                )
                if has_scores
                else []
            )
            clips = _finalize(kept, ratio, max_clips, count_mode="auto", min_score=eff_min)
            if not clips:
                best_score = float(skipped[0]["score"]) if skipped else None
                if not allow_zero and skipped:
                    top_fallback = [skipped[0]]
                    enrich_clips_social_batch(
                        top_fallback, segs, tcfg=tcfg, lang=lang, tagger=tagger,
                        overwrite=False, diversify_existing=True,
                    )
                    clips = _finalize(top_fallback, ratio, 1, count_mode="fixed")
                    print(
                        f"[find] count_mode=auto (max={max_clips}, min_score={eff_min:.1f}): "
                        f"0 clip(s) met min_score (highest: {best_score:.1f}); "
                        "keeping top 1 clip because clips.auto_allow_zero=false"
                    )
                elif allow_zero:
                    best_note = f" (highest score found: {best_score:.1f})" if best_score is not None else ""
                    print(
                        f"[find] count_mode=auto (max={max_clips}, min_score={eff_min:.1f}): "
                        f"selected 0/{max_clips} clip(s) — no LLM moments met min_score={eff_min:.1f}{best_note}. "
                        "Lower --min-score or switch to --count-mode fixed."
                    )
                    _clear_stale_clips_on_empty(workspace, clips_path)
                    return []
                else:
                    if mode == "llm":
                        print("[find] llm: model returned no usable clips — falling back to local 'auto' detector")
                        return _run_local_auto(polish_mode="none")
                    raise RuntimeError("The model returned no usable clips; try a larger Ollama model or --mode auto")
            else:
                enrich_clips_social_batch(
                    clips, segs, tcfg=tcfg, lang=lang, tagger=tagger, overwrite=False, diversify_existing=True
                )
                skip_note = (
                    f" — skipped {len(skipped)} lower-scoring candidate(s) (next best: {float(skipped[0]['score']):.1f})"
                    if skipped and len(clips) < max_clips
                    else ""
                )
                print(
                    f"[find] count_mode=auto (max={max_clips}, min_score={eff_min:.1f}): "
                    f"selected {len(clips)}/{max_clips} clip(s){skip_note}"
                )
        else:
            enrich_clips_social_batch(
                kept, segs, tcfg=tcfg, lang=lang, tagger=tagger, overwrite=False, diversify_existing=True
            )
            clips = _finalize(kept, ratio, max_clips, count_mode="fixed", min_score=None)
            if not clips:
                if mode == "llm":
                    print("[find] llm: model returned no usable clips — falling back to local 'auto' detector")
                    return _run_local_auto(polish_mode="none")
                raise RuntimeError("The model returned no usable clips; try a larger Ollama model or --mode auto")
            if len(clips) < max_clips:
                video_span = max(0.0, segs[-1][1] - segs[0][0])
                fit_cap = max(1, int(video_span // max(float(ccfg.get("min_seconds", 25)), 1.0)))
                reason = (
                    f"the {video_span:.0f}s transcript fits at most ~{fit_cap} clip(s) of >={float(ccfg['min_seconds']):.0f}s"
                    if fit_cap < max_clips
                    else "the model returned fewer non-overlapping clips than requested"
                )
                print(f"[find] warning: count_mode=fixed requested {max_clips} clip(s), got {len(clips)} ({reason})")
            print(f"[find] count_mode=fixed (target={max_clips}): selected {len(clips)}/{max_clips} clip(s)")

        _save(clips, clips_path, backup=True)
        _write_clips_meta(
            workspace, clips_path, transcript, mode, max_clips, ccfg, len(clips),
            count_mode=count_mode, min_score=eff_min,
            ai_instructions=ai_instructions, min_face_seconds=eff_min_face,
            face_refs=face_refs,
        )
        return clips

    # manual: write prompts for Claude Web, then read + validate whatever JSON was saved into clips.json
    if force and clips_path.exists():
        clips_path.replace(workspace / "clips.previous.json")
        clear_clips_meta(workspace)
        print("[find] moved the old clips.json to clips.previous.json")
    chunks = make_chunks(segs, ocfg.get("chunk_minutes", 15), ccfg.get("chunk_overlap_seconds", 45))
    prompts_dir = workspace / "prompts"
    prompts_dir.mkdir(parents=True, exist_ok=True)
    for old in prompts_dir.glob("prompt_*.txt"):
        old.unlink()
    for i, chunk in enumerate(chunks, 1):
        rng = per_chunk_range(chunk, cfg, len(chunks), max_clips, count_mode=count_mode, min_score=eff_min)
        prompt = build_prompt(
            chunk, i, len(chunks), ccfg, tagger=tagger, per_chunk=rng, lang=lang,
            count_mode=count_mode, min_score=eff_min, ai_instructions=ai_instructions,
        )
        (prompts_dir / f"prompt_{i:02d}.txt").write_text(prompt, encoding="utf-8")
    print(f"[find] wrote {len(chunks)} prompt file(s) to {prompts_dir}/"
          + (" (with audio tags)" if tagger else ""))

    if clips_path.exists():
        raw_items = _parse_model_output(clips_path.read_text(encoding="utf-8"))
        if raw_items is None:
            raise ValueError(f"{clips_path} does not contain valid JSON")
        norm = normalize_clips(raw_items, segs, ccfg, snap=False, tcfg=tcfg, lang=lang)
        kept = dedupe(norm, ratio)
        if eff_min_face > 0.0 and kept:
            kept, _ = clip_constraints.apply_visual_constraints(
                kept,
                workspace,
                cfg,
                ai_instructions,
                min_face_seconds=eff_min_face,
                target_refs=target_refs,
                count_mode=count_mode,
                max_clips=max_clips,
                bounds_fn=clip_bounds,
            )
        if count_mode == "auto":
            has_scores = any(c.get("score") is not None for c in kept)
            skipped = (
                sorted(
                    [c for c in kept if c.get("score") is not None and float(c["score"]) < eff_min],
                    key=lambda c: -(c.get("score") or 0.0),
                )
                if has_scores
                else []
            )
            clips = _finalize(kept, ratio, max_clips, count_mode="auto", min_score=eff_min)
            if not clips:
                best_score = float(skipped[0]["score"]) if skipped else None
                if allow_zero:
                    best_note = f" (highest score found: {best_score:.1f})" if best_score is not None else ""
                    print(
                        f"[find] count_mode=auto (max={max_clips}, min_score={eff_min:.1f}): "
                        f"selected 0/{max_clips} clip(s) from {clips_path.name} — "
                        f"no moments met min_score={eff_min:.1f}{best_note}."
                    )
                    _clear_stale_clips_on_empty(workspace, clips_path)
                    return []
                raise ValueError(f"{clips_path} contains no clips meeting min_score={eff_min:.1f}")
        else:
            clips = _finalize(kept, ratio, max_clips, count_mode="fixed", min_score=None)
            if not clips:
                raise ValueError(f"{clips_path} contains no usable clips (check timestamps against transcript.txt)")
        enrich_clips_social_batch(
            clips, segs, tcfg=tcfg, lang=lang, tagger=tagger, overwrite=False, diversify_existing=True
        )
        clear_clips_meta(workspace)
        _save(clips, clips_path, backup=True)  # rewrite as one clean, merged, validated array
        return clips

    keep_rule = (
        f"up to {max_clips} clips scoring >= {eff_min:.1f} are kept"
        if count_mode == "auto"
        else f"the best {max_clips} by score are kept"
    )
    print(
        "\n[find] Waiting for clips.json:\n"
        f"  1. Paste each prompt_XX.txt from {prompts_dir}/ into Claude Web.\n"
        f"  2. Save the JSON replies into {clips_path} (pasting them one after another is fine, they get merged;\n"
        f"     {keep_rule}).\n"
        "  3. Re-run with --step find (to validate) or --step render."
    )
    return None