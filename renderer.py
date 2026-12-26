"""Step 4b: dynamic .ass subtitles + final composition (reframing in reframer.py, personalized covers in cover.py).

Subtitle timing rule: every word timestamp has clip_start subtracted and is filtered to the clip window, using
the SAME bounds as the video cut (clip_finder.clip_bounds), so captions stay locked after cutting.
"""
import bisect
import json
import re
from pathlib import Path

import audio_master
import llm_client
import profiles
from clip_finder import (
    clip_bounds,
    compose_tiktok_caption,
    load_audio_profile,
    load_segments,
    make_tagger,
    normalize_hashtags,
    read_clips,
    refine_with_llm,
    refresh_social_copy,
)
from cover import generate_cover
from reframer import layout_zones, render_clip

HEX6 = re.compile(r"[0-9A-Fa-f]{6}")
HOLD_AFTER_CHUNK = 0.12   # seconds a finished chunk stays on screen
MIN_STEP = 0.03           # minimum spacing between word starts, so events never overlap (libass would stack them)


# ----------------------------------------------------------------------------- small helpers
def _color(value: str, key: str) -> str:
    value = str(value).lstrip("#")
    if not HEX6.fullmatch(value):
        raise ValueError(f"subtitles.{key} must be a 6-digit BGR hex such as 'FFFFFF', got {value!r}")
    return value.upper()


def ass_time(t: float) -> str:
    cs = max(0, int(round(t * 100)))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def _clean(word: str, upper: bool) -> str:
    """Strip characters that ASS would interpret as override tags or line breaks."""
    text = word.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ").strip()
    return text.upper() if upper else text


# ----------------------------------------------------------------------------- words -> chunks
def clip_words(words: list[dict], starts: list[float], t0: float, t1: float, upper: bool,
               timeline: audio_master.TimelineMap | None = None) -> list[dict]:
    """Words inside [t0, t1] with times relative to the output clip start (strictly increasing, never negative)."""
    out, prev = [], -MIN_STEP
    use_map = timeline is not None and timeline.is_cut
    for w in words[bisect.bisect_left(starts, t0 - 0.05):bisect.bisect_left(starts, t1)]:
        if w["end"] <= t0:
            continue
        text = _clean(w["word"], upper)
        if not text:
            continue
        if use_map:
            mapped = timeline.map_word_interval(w["start"], w["end"])
            if mapped is None:
                continue
            raw_start, raw_end = mapped
            start = max(raw_start, 0.0, prev + MIN_STEP)
            end = max(min(raw_end, timeline.output_duration), start + 0.06)
        else:
            start = max(w["start"] - t0, 0.0, prev + MIN_STEP)
            end = max(min(w["end"], t1) - t0, start + 0.06)
        out.append({"text": text, "start": start, "end": end})
        prev = start
    return out


def group_words(words: list[dict], scfg: dict) -> list[list[dict]]:
    """Chunks of min_words..max_words; break early on sentence punctuation, on commas once min_words is reached,
    and on pauses longer than pause_break_seconds (single-word chunks like 'NO.' are allowed)."""
    min_w, max_w = int(scfg.get("min_words", 2)), int(scfg.get("max_words", 4))
    pause = float(scfg.get("pause_break_seconds", 0.4))
    chunks, cur = [], []
    for w in words:
        if cur and w["start"] - cur[-1]["end"] > pause:
            chunks.append(cur)
            cur = []
        cur.append(w)
        tail = w["text"].rstrip("\"')]”’")
        if len(cur) >= max_w or tail.endswith((".", "!", "?", "…")) or (tail.endswith((",", ";", ":")) and len(cur) >= min_w):
            chunks.append(cur)
            cur = []
    if cur:
        chunks.append(cur)
    return chunks


# ----------------------------------------------------------------------------- .ass generation
_HOOK_STOPWORDS = frozenset({
    "THE", "AND", "FOR", "THAT", "THIS", "WITH", "FROM", "HAVE", "WHAT", "WHEN",
    "WHERE", "THEY", "THEM", "THEIR", "JUST", "INTO", "ABOUT", "YOUR", "YOU",
    "WAS", "WERE", "ARE", "NOT", "BUT", "ALL", "CAN", "HER", "HIS", "SHE",
    "CHE", "CON", "PER", "UNA", "UNO", "DEL", "DELLA", "NON", "SONO", "QUESTO",
})


def _placement(layout: str, cfg: dict) -> tuple[int, int]:
    """(ASS alignment, MarginV). Split: top-anchored just below the webcam/gameplay seam, so the streamer's face
    and the gameplay HUD in the lower half are not hidden by a bottom caption. Others: lower-middle safe zone
    above the TikTok/Reels bottom UI."""
    alignment, margin_v, _ = profiles.subtitle_geometry(layout, cfg)
    return alignment, margin_v


def _resolve_hook_banner_text(clip: dict | None, hcfg: dict) -> str:
    """Resolve and clean the opening hook banner copy according to hook_banner.source."""
    src = hcfg.get("source", "auto")
    raw = ""
    if src == "custom":
        raw = str(hcfg.get("custom_text") or "").strip()
    if not raw and clip:
        if src == "cover":
            candidates = (clip.get("cover"), clip.get("hook"), clip.get("post_title"), str(clip.get("title", "")).replace("_", " "))
        elif src == "hook":
            candidates = (clip.get("hook"), clip.get("cover"), clip.get("post_title"), str(clip.get("title", "")).replace("_", " "))
        elif src == "post_title":
            candidates = (clip.get("post_title"), clip.get("hook"), clip.get("cover"), str(clip.get("title", "")).replace("_", " "))
        else:
            candidates = (clip.get("cover"), clip.get("hook"), clip.get("post_title"), str(clip.get("title", "")).replace("_", " "))
        for cand in candidates:
            s = " ".join(str(cand or "").split()).strip()
            if s:
                raw = s
                break
    return _clean(raw, bool(hcfg.get("uppercase", True)))


def _wrap_hook_lines(text: str, max_chars: int, max_lines: int) -> list[str]:
    words = text.split()
    if not words:
        return []
    lines: list[str] = []
    cur: list[str] = []
    for w in words:
        trial = " ".join([*cur, w])
        if cur and len(trial) > max_chars:
            lines.append(" ".join(cur))
            cur = [w]
            if len(lines) >= max_lines:
                break
        else:
            cur.append(w)
    if cur and len(lines) < max_lines:
        lines.append(" ".join(cur))
    if not lines:
        lines = [text[:max_chars]]
    # Hard-trim last line if a single long token exceeded max_chars
    if len(lines[-1]) > max_chars + 4:
        lines[-1] = lines[-1][: max(4, max_chars - 1)].rstrip() + "…"
    return lines[:max_lines]


def _format_hook_banner_ass(text: str, hcfg: dict) -> str:
    """Wrap hook banner text, highlight one punchy accent word, and add smooth ASS pop/fade tags."""
    lines = _wrap_hook_lines(text, int(hcfg["max_chars_per_line"]), int(hcfg["max_lines"]))
    if not lines:
        return ""
    base = _color(hcfg["text_color"], "hook_banner.text_color")
    accent = _color(hcfg["accent_color"], "hook_banner.accent_color")

    # Pick one high-impact power word across all wrapped lines
    tokens: list[tuple[int, int, str]] = []
    for li, ln in enumerate(lines):
        for wi, w in enumerate(ln.split()):
            tokens.append((li, wi, w))
    best_pos: tuple[int, int] | None = None
    if accent != base and len(tokens) >= 2:
        best_score = -1.0
        for idx, (li, wi, w) in enumerate(tokens):
            plain = re.sub(r"[^A-Za-zÀ-ÿ0-9]", "", w).upper()
            if not plain:
                continue
            score = len(plain) * 1.0
            if plain in _HOOK_STOPWORDS or len(plain) <= 2:
                score *= 0.2
            if w.endswith(("!", "?", "?!")) or any(ch.isdigit() for ch in plain):
                score += 4.5
            if idx == len(tokens) - 1:
                score += 1.2
            if score > best_score:
                best_score = score
                best_pos = (li, wi)

    rendered_lines: list[str] = []
    for li, ln in enumerate(lines):
        parts = []
        for wi, w in enumerate(ln.split()):
            if best_pos == (li, wi):
                parts.append(f"{{\\c&H{accent}&}}{w}{{\\c&H{base}&}}")
            else:
                parts.append(w)
        rendered_lines.append(" ".join(parts))

    anim = r"{\fad(160,260)\fscx92\fscy92\t(0,140,\fscx100\fscy100)}"
    return anim + r"\N".join(rendered_lines)


def build_ass(chunks: list[list[dict]], duration: float, layout: str, cfg: dict,
              clip: dict | None = None) -> str:
    scfg = cfg["subtitles"]
    out_w, out_h = cfg["reframe"]["output_width"], cfg["reframe"]["output_height"]
    base = _color(scfg.get("text_color", "FFFFFF"), "text_color")
    hl = _color(scfg.get("highlight_color", "00FFFF"), "highlight_color")
    outline_c = _color(scfg.get("outline_color", "000000"), "outline_color")
    alignment, margin_v = _placement(layout, cfg)
    bold = -1 if scfg.get("bold", True) else 0

    styles = [
        f"Style: Default,{scfg.get('font', 'DejaVu Sans')},{int(scfg.get('font_size', 84))},"
        f"&H00{base},&H00{base},&H00{outline_c},&H80000000,{bold},0,0,0,100,100,0,0,1,"
        f"{scfg.get('outline', 7)},{scfg.get('shadow', 3)},{alignment},60,60,{margin_v},1"
    ]

    # Optional Layer 1: Opening Visual Hook Banner (first ~3s, BorderStyle=3 translucent pill box)
    hcfg = profiles.hook_banner_cfg(cfg)
    hook_text = _resolve_hook_banner_text(clip, hcfg) if hcfg["enabled"] else ""
    hook_ass_text = _format_hook_banner_ass(hook_text, hcfg) if hook_text and duration > 0.2 else ""
    if hook_ass_text:
        h_align, h_margin_v, _ = profiles.hook_banner_geometry(layout, cfg)
        h_text_c = _color(hcfg["text_color"], "hook_banner.text_color")
        h_box_c = _color(hcfg["box_color"], "hook_banner.box_color")
        h_box_a = profiles.validate_hex2(hcfg["box_alpha"], "38")
        styles.append(
            f"Style: HookBanner,{hcfg['font']},{int(hcfg['font_size'])},"
            f"&H00{h_text_c},&H00{h_text_c},&H{h_box_a}{h_box_c},&H88000000,-1,0,0,0,100,100,0,0,3,"
            f"16,4,{h_align},80,80,{h_margin_v},1"
        )

    # Optional Layer 2: Discreet Channel Watermark (disabled when branding.watermark == "")
    bcfg = profiles.branding_cfg(cfg)
    wm_text = _clean(bcfg["watermark"], upper=False) if bcfg["watermark"] else ""
    if wm_text and duration > 0.1:
        w_align, w_ml, w_mr, w_mv, _ = profiles.watermark_geometry(cfg)
        w_alpha = profiles.validate_hex2(bcfg["watermark_alpha"], "90")
        w_out_alpha = f"{min(255, int(w_alpha, 16) + 0x20):02X}"
        wm_font = scfg.get("font", "Montserrat ExtraBold")
        styles.append(
            f"Style: Watermark,{wm_font},{int(bcfg['watermark_font_size'])},"
            f"&H{w_alpha}FFFFFF,&H{w_alpha}FFFFFF,&H{w_out_alpha}000000,&H00000000,-1,0,0,0,100,100,0,0,1,"
            f"2,1,{w_align},{w_ml},{w_mr},{w_mv},1"
        )

    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {out_w}\nPlayResY: {out_h}\n"
        "WrapStyle: 0\nScaledBorderAndShadow: yes\nYCbCr Matrix: None\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
        "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
        "MarginL, MarginR, MarginV, Encoding\n"
        + "\n".join(styles)
        + "\n\n[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )

    lines = []
    for ci, chunk in enumerate(chunks):
        next_start = chunks[ci + 1][0]["start"] if ci + 1 < len(chunks) else duration
        texts = [w["text"] for w in chunk]
        for i, w in enumerate(chunk):
            start = w["start"]
            if i + 1 < len(chunk):
                end = chunk[i + 1]["start"]  # chunk stays on screen; highlight moves to the next word
            else:
                end = max(min(w["end"] + HOLD_AFTER_CHUNK, next_start), start + MIN_STEP)
            parts = [f"{{\\c&H{hl}&}}{t}{{\\c&H{base}&}}" if j == i else t for j, t in enumerate(texts)]
            pop = r"{\fscx88\fscy88\t(0,90,\fscx100\fscy100)}" if i == 0 else ""  # quick pop-in per chunk
            lines.append(f"Dialogue: 0,{ass_time(start)},{ass_time(end)},Default,,0,0,0,,{pop}{' '.join(parts)}")

    if hook_ass_text:
        banner_end = min(float(hcfg["duration_seconds"]), max(0.6, duration - 0.05))
        if banner_end > 0.15:
            lines.append(
                f"Dialogue: 1,{ass_time(0.0)},{ass_time(banner_end)},HookBanner,,0,0,0,,{hook_ass_text}"
            )

    if wm_text and duration > 0.1:
        lines.append(
            f"Dialogue: 2,{ass_time(0.0)},{ass_time(duration)},Watermark,,0,0,0,,{wm_text}"
        )

    return header + "\n".join(lines) + ("\n" if lines else "")


def write_ass(path: Path, words: list[dict], starts: list[float], t0: float, t1: float,
              layout: str, cfg: dict, timeline: audio_master.TimelineMap | None = None,
              clip: dict | None = None) -> int:
    """Write the subtitle file for one clip window; returns the number of words it contains."""
    scfg = cfg["subtitles"]
    clip_ws = clip_words(words, starts, t0, t1, bool(scfg.get("uppercase", True)), timeline=timeline)
    out_dur = timeline.output_duration if (timeline is not None and timeline.is_cut) else (t1 - t0)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(build_ass(group_words(clip_ws, scfg), out_dur, layout, cfg, clip=clip), encoding="utf-8")
    return len(clip_ws)


# ----------------------------------------------------------------------------- post copy sidecars
def write_post_files(output: Path, stem: str, clip: dict, cfg: dict | None = None) -> tuple[Path, Path]:
    """Write human-readable <stem>.txt and structured <stem>.post.json (title, description, hashtags)."""
    post_title = str(clip.get("post_title") or clip.get("hook") or clip["title"]).strip()
    description = str(clip.get("description") or "").strip()
    raw_tags = clip.get("hashtags") or []
    if cfg is not None:
        bcfg = profiles.branding_cfg(cfg)
        extra_tags = bcfg.get("extra_hashtags") or []
        if extra_tags:
            raw_tags = [*raw_tags, *extra_tags] if isinstance(raw_tags, (list, tuple)) else [raw_tags, *extra_tags]
        footer = bcfg.get("caption_footer") or ""
        if footer and footer.lower() not in description.lower():
            description = f"{description}\n{footer}" if description else footer
    hashtags = normalize_hashtags(raw_tags, max_tags=12)
    caption = compose_tiktok_caption({"post_title": post_title, "description": description, "hashtags": hashtags})

    txt_lines = [f"Title: {post_title}"]
    if description:
        txt_lines.append(f"\nDescription:\n{description}")
    if hashtags:
        txt_lines.append(f"\nHashtags:\n{' '.join(hashtags)}")
    txt_lines.append(f"\n---\nTikTok Caption:\n{caption}\n")

    txt_path = output / f"{stem}.txt"
    json_path = output / f"{stem}.post.json"
    txt_path.write_text("\n".join(txt_lines), encoding="utf-8")
    payload = {
        "stem": stem,
        "title": clip["title"],
        "hook": clip.get("hook", ""),
        "post_title": post_title,
        "description": description,
        "hashtags": hashtags,
        "caption": caption,
    }
    json_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return txt_path, json_path


def _format_stem(index: int, title: str, stem_prefix: str = "") -> str:
    clean_prefix = stem_prefix.strip().strip("_")
    return f"{clean_prefix}_{index:02d}_{title}" if clean_prefix else f"{index:02d}_{title}"


# ----------------------------------------------------------------------------- batch rendering
def render_all(workspace: Path, output: Path, cfg: dict, layout: str, split_preset: str | None = None,
               only: set[int] | None = None, make_covers: bool | None = None,
               max_clips: int | None = None, lang: str | None = None,
               stem_prefix: str = "") -> tuple[list[Path], list[str]]:
    """Render all (or --only selected) clips into output/ with burned-in .ass subtitles, covers and post copy."""
    clips_path, words_path = workspace / "clips.json", workspace / "words.json"
    transcript_path = workspace / "transcript.txt"
    source = workspace / "source.mp4"
    for needed, step in (
        (clips_path, "find"),
        (words_path, "transcribe"),
        (transcript_path, "transcribe"),
        (source, "download"),
    ):
        if not needed.exists():
            raise FileNotFoundError(f"{needed} not found - run the '{step}' step first")

    lang = lang or cfg.get("whisper", {}).get("language", "en")
    segs = load_segments(transcript_path)
    raw_saved = json.loads(clips_path.read_text(encoding="utf-8"))
    needs_ai_copy = isinstance(raw_saved, list) and any(
        isinstance(it, dict)
        and it.get("enabled", True) is not False
        and not (it.get("post_title") and it.get("description") and it.get("hashtags"))
        for it in raw_saved
    )
    clips = read_clips(clips_path, segs, cfg["clips"],
                       None if only else max_clips, tcfg=cfg.get("tiktok", {}), lang=lang)
    words = sorted(json.loads(words_path.read_text(encoding="utf-8")), key=lambda w: w["start"])
    starts = [w["start"] for w in words]
    if only:
        missing = sorted(n for n in only if not 1 <= n <= len(clips))
        if missing:
            raise ValueError(f"--only refers to clip(s) {missing}, but clips.json has {len(clips)}")

    want_covers = bool(cfg.get("cover", {}).get("enabled", True)) if make_covers is None else make_covers
    profile = load_audio_profile(workspace / "audio.wav", cfg.get("auto", {})) if (want_covers or needs_ai_copy) else None
    if needs_ai_copy and llm_client.should_use_llm_for_social_copy(cfg):
        refine_with_llm(
            clips,
            segs,
            make_tagger(profile, cfg.get("auto", {})),
            cfg,
            workspace=workspace,
            tcfg=cfg.get("tiktok", {}),
            lang=lang,
            social_only=True,
            quiet_unavailable=True,
        )

    subs_dir = workspace / "subs"
    output.mkdir(parents=True, exist_ok=True)
    done: list[Path] = []
    failed: list[str] = []
    for i, clip in enumerate(clips, 1):
        if only and i not in only:
            continue
        stem = _format_stem(i, clip["title"], stem_prefix)
        if clip.get("enabled", True) is False:
            print(f"[render] skipping disabled clip {i}/{len(clips)}: {stem}")
            continue
        t0, t1 = clip_bounds(clip, cfg)
        print(f"\n[render] clip {i}/{len(clips)}: {stem}  ({clip['start']} -> {clip['end']}, layout={layout})")
        try:
            timeline = audio_master.plan_clip_timeline(source, t0, t1, cfg, words=words)
            ass = subs_dir / f"{stem}.ass"
            n_words = write_ass(ass, words, starts, t0, t1, layout, cfg, timeline=timeline, clip=clip)
            if n_words == 0:
                print("[render] warning: no words fall inside this clip, rendering without visible subtitles")
            out = output / f"{stem}.mp4"
            render_clip(source, t0, t1, layout, out, cfg, workspace, ass_path=ass, clip_id=f"{i:02d}",
                        split_preset=split_preset, timeline=timeline)
            if want_covers:
                try:
                    generate_cover(source, clip, output, stem, layout, cfg, words, profile=profile,
                                   split_preset=split_preset, mp4_path=out)
                except (RuntimeError, OSError, ValueError) as exc:
                    print(f"[cover] warning: could not generate cover for {stem} ({exc})")
            write_post_files(output, stem, clip, cfg=cfg)
            done.append(out)
        except (RuntimeError, OSError, ValueError) as exc:
            print(f"[render] FAILED {stem}: {exc}")
            failed.append(stem)
    return done, failed


def render_covers(workspace: Path, output: Path, cfg: dict, layout: str, split_preset: str | None = None,
                  only: set[int] | None = None, max_clips: int | None = None,
                  stem_prefix: str = "") -> tuple[list[Path], list[str]]:
    """Generate personalized cover images (and update attached_pic on existing MP4s) without re-encoding video."""
    clips_path, words_path = workspace / "clips.json", workspace / "words.json"
    source = workspace / "source.mp4"
    for needed, step in ((clips_path, "find"), (words_path, "transcribe"), (source, "download")):
        if not needed.exists():
            raise FileNotFoundError(f"{needed} not found - run the '{step}' step first")

    clips = read_clips(clips_path, load_segments(workspace / "transcript.txt"), cfg["clips"],
                       None if only else max_clips)
    words = sorted(json.loads(words_path.read_text(encoding="utf-8")), key=lambda w: w["start"])
    if only:
        missing = sorted(n for n in only if not 1 <= n <= len(clips))
        if missing:
            raise ValueError(f"--only refers to clip(s) {missing}, but clips.json has {len(clips)}")

    profile = load_audio_profile(workspace / "audio.wav", cfg.get("auto", {}))
    output.mkdir(parents=True, exist_ok=True)
    done: list[Path] = []
    failed: list[str] = []
    for i, clip in enumerate(clips, 1):
        if only and i not in only:
            continue
        stem = _format_stem(i, clip["title"], stem_prefix)
        if clip.get("enabled", True) is False:
            print(f"[cover] skipping disabled clip {i}/{len(clips)}: {stem}")
            continue
        mp4 = output / f"{stem}.mp4"
        try:
            cov = generate_cover(source, clip, output, stem, layout, cfg, words, profile=profile,
                                 split_preset=split_preset, mp4_path=mp4 if mp4.exists() else None)
            done.append(cov)
        except (RuntimeError, OSError, ValueError) as exc:
            print(f"[cover] FAILED {stem}: {exc}")
            failed.append(stem)
    return done, failed


def render_post_copy(workspace: Path, output: Path, cfg: dict, only: set[int] | None = None,
                     max_clips: int | None = None, lang: str | None = None,
                     variant_seed: int = 0, stem_prefix: str = "") -> list[Path]:
    """Regenerate distinct, clip-pertinent title, description and hashtags into clips.json and output/*.post.json."""
    clips = refresh_social_copy(
        workspace, cfg, only=only, max_clips=max_clips, lang=lang, use_ollama=True, variant_seed=variant_seed
    )
    output.mkdir(parents=True, exist_ok=True)
    clean_prefix = stem_prefix.strip().strip("_")
    written: list[Path] = []
    for i, clip in enumerate(clips, 1):
        if only and i not in only:
            continue
        stem = _format_stem(i, clip["title"], clean_prefix)
        if clip.get("enabled", True) is False:
            print(f"[render] skipping disabled clip {i}/{len(clips)}: {stem}")
            continue
        if not (output / f"{stem}.mp4").exists():
            pat = f"{clean_prefix}_*_{clip['title']}.mp4" if clean_prefix else f"*_{clip['title']}.mp4"
            alt = sorted(output.glob(pat))
            if alt:
                stem = alt[0].stem
        _, json_path = write_post_files(output, stem, clip, cfg=cfg)
        print(f"\n[render] {stem}")
        print(f"         Title: {clip['post_title']}")
        print(f"         Desc:  {clip['description']}")
        print(f"         Tags:  {' '.join(clip['hashtags'])}")
        written.append(json_path)
    return written