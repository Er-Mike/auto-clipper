"""Backend helpers for the interactive Clip Review & Transcript Correction Studio.

Supports single-video (workspace/) and multi-video batch (workspace/batch/<id>/) layouts,
exact word-level transcript patching for .ass subtitles, global typo find & replace,
safe clips.json persistence with backup/cache-meta protection, OpenCV thumbnail scrubbing,
and low-latency ffplay / xdg-open segment playback.
"""
from __future__ import annotations

import bisect
import copy
from dataclasses import dataclass
import difflib
from functools import lru_cache
import io
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import time

try:
    import cv2
except ImportError:
    cv2 = None

try:
    from PIL import Image, ImageOps
except ImportError:
    Image = ImageOps = None

import clip_finder
import llm_client
from transcriber import hms

BATCH_META_FILENAME = ".batch_meta.json"
WORDS_BACKUP_FILENAME = "words.original.json"
TRANSCRIPT_BACKUP_FILENAME = "transcript.original.txt"
CLIPS_BACKUP_FILENAME = "clips.previous.json"
PREVIEW_SNIPPET_FILENAME = "_review_preview.mp4"

_LEADING_PUNCT_RE = re.compile(r'^([\"\'(\[{“‘«]+)')
_TRAILING_PUNCT_RE = re.compile(r'([\"\')\]}”’».,!?;:…]+)$')
_NORM_TOKEN_RE = re.compile(r"[^a-z0-9']+")


@dataclass
class WorkspaceTarget:
    workspace: Path
    label: str
    stem_prefix: str = ""
    source_entry: str = ""
    is_batch: bool = False
    batch_index: int = 0


@dataclass
class ReviewBundle:
    workspace: Path
    clips: list[dict]
    words: list[dict]
    transcript_lines: list[str]
    source_path: Path
    has_words_backup: bool


@dataclass
class ReplaceSummary:
    words_replaced: int = 0
    transcript_lines_updated: int = 0
    clips_fields_updated: int = 0

    @property
    def total(self) -> int:
        return self.words_replaced + self.transcript_lines_updated + self.clips_fields_updated


@dataclass
class PreviewHandle:
    proc: subprocess.Popen | None
    temp_path: Path | None = None
    mode: str = "ffplay"

    def is_running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None


# ----------------------------------------------------------------------------- workspace discovery
def discover_review_workspaces(
    root_workspace: Path, queued_urls: list[str] | None = None
) -> list[WorkspaceTarget]:
    """Discover reviewable workspaces across workspace/ and workspace/batch/<id>/."""
    targets: list[WorkspaceTarget] = []
    seen_dirs: set[Path] = set()

    # If 2+ URLs are currently queued in GUI, resolve their batch folders first in queue order
    if queued_urls and len(queued_urls) >= 2:
        from main import batch_video_slot

        for idx, url in enumerate(queued_urls, 1):
            b_ws, prefix, label = batch_video_slot(root_workspace, url, idx)
            if (b_ws / "clips.json").exists():
                resolved = b_ws.resolve()
                seen_dirs.add(resolved)
                short_lbl = label if len(label) <= 56 else f"{label[:53]}..."
                targets.append(
                    WorkspaceTarget(
                        workspace=b_ws,
                        label=f"[Batch {idx:02d}] {short_lbl}",
                        stem_prefix=prefix,
                        source_entry=url,
                        is_batch=True,
                        batch_index=idx,
                    )
                )

    root_clips = root_workspace / "clips.json"
    root_target: WorkspaceTarget | None = None
    if root_clips.exists():
        src = root_workspace / "source.mp4"
        src_note = ""
        if src.is_symlink():
            try:
                src_note = f" — {src.resolve().name}"
            except OSError:
                pass
        root_target = WorkspaceTarget(
            workspace=root_workspace,
            label=f"Single Video (workspace/{src_note})",
            stem_prefix="",
            source_entry="",
            is_batch=False,
            batch_index=0,
        )

    # Scan workspace/batch/* for any other cached batch workspaces with clips.json
    batch_root = root_workspace / "batch"
    other_batch: list[tuple[float, int, WorkspaceTarget]] = []
    if batch_root.is_dir():
        for entry in sorted(batch_root.iterdir(), key=lambda p: p.name):
            if not entry.is_dir():
                continue
            resolved = entry.resolve()
            if resolved in seen_dirs:
                continue
            c_path = entry / "clips.json"
            if not c_path.exists():
                continue
            meta_path = entry / BATCH_META_FILENAME
            meta: dict = {}
            if meta_path.exists():
                try:
                    loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        meta = loaded
                except (OSError, ValueError):
                    meta = {}
            b_idx = int(meta.get("batch_index") or 0)
            raw_lbl = str(meta.get("label") or meta.get("source") or entry.name)
            short_lbl = raw_lbl if len(raw_lbl) <= 56 else f"{raw_lbl[:53]}..."
            prefix = str(meta.get("stem_prefix") or entry.name[:16])
            tag = f"[Batch {b_idx:02d}]" if b_idx > 0 else "[Batch]"
            try:
                mtime = c_path.stat().st_mtime
            except OSError:
                mtime = 0.0
            other_batch.append(
                (
                    -mtime,
                    b_idx if b_idx > 0 else 9999,
                    WorkspaceTarget(
                        workspace=entry,
                        label=f"{tag} {short_lbl} ({entry.name})",
                        stem_prefix=prefix,
                        source_entry=str(meta.get("source") or ""),
                        is_batch=True,
                        batch_index=b_idx,
                    ),
                )
            )

    other_batch.sort(key=lambda item: (item[0], item[1]))
    discovered_batches = [item[2] for item in other_batch]

    # If no active batch queue was matched, put whichever is newer (root vs batch) first
    if not targets:
        if root_target is not None and discovered_batches:
            try:
                root_mtime = root_clips.stat().st_mtime
                top_batch_mtime = (discovered_batches[0].workspace / "clips.json").stat().st_mtime
            except OSError:
                root_mtime, top_batch_mtime = 1.0, 0.0
            if top_batch_mtime > root_mtime:
                targets.extend(discovered_batches)
                targets.append(root_target)
            else:
                targets.append(root_target)
                targets.extend(discovered_batches)
        elif root_target is not None:
            targets.append(root_target)
        else:
            targets.extend(discovered_batches)
    else:
        if root_target is not None:
            targets.append(root_target)
        targets.extend(discovered_batches)

    # Deduplicate labels if two folders produced the same display label
    seen_labels: dict[str, int] = {}
    for t in targets:
        count = seen_labels.get(t.label, 0) + 1
        seen_labels[t.label] = count
        if count > 1:
            t.label = f"{t.label} #{count}"

    return targets


# ----------------------------------------------------------------------------- load & save review state
def _parse_raw_clips(clips_path: Path) -> list[dict]:
    raw_text = clips_path.read_text(encoding="utf-8")
    try:
        parsed = json.loads(raw_text)
        if isinstance(parsed, dict) and isinstance(parsed.get("clips"), list):
            parsed = parsed["clips"]
    except ValueError:
        parsed = clip_finder._parse_model_output(raw_text)
    if not isinstance(parsed, list):
        raise ValueError(f"{clips_path} does not contain a valid JSON clip list")
    return [dict(item) for item in parsed if isinstance(item, dict)]


def load_review_bundle(workspace: Path, cfg: dict, lang: str | None = None) -> ReviewBundle:
    """Load clips.json, words.json, and transcript.txt for interactive review."""
    clips_path = workspace / "clips.json"
    words_path = workspace / "words.json"
    transcript_path = workspace / "transcript.txt"
    source_path = workspace / "source.mp4"

    if not clips_path.exists():
        raise FileNotFoundError(f"{clips_path} not found — run 'Find Clips' first")

    lang = lang or cfg.get("whisper", {}).get("language", "en")
    tcfg = cfg.get("tiktok", {})

    words: list[dict] = []
    if words_path.exists():
        raw_words = json.loads(words_path.read_text(encoding="utf-8"))
        if isinstance(raw_words, list):
            for w in raw_words:
                if isinstance(w, dict) and str(w.get("word", "")).strip() and "start" in w and "end" in w:
                    s = float(w["start"])
                    e = max(float(w["end"]), round(s + 0.01, 3))
                    words.append({"word": str(w["word"]).strip(), "start": s, "end": e})
            words.sort(key=lambda item: item["start"])

    transcript_lines: list[str] = []
    segs: list[tuple[float, float, str]] | None = None
    if transcript_path.exists():
        transcript_lines = transcript_path.read_text(encoding="utf-8").splitlines()
        try:
            segs = clip_finder.load_segments(transcript_path)
        except ValueError:
            segs = None

    raw_items = _parse_raw_clips(clips_path)
    clips: list[dict] = []
    for idx, item in enumerate(raw_items, 1):
        try:
            start_s = clip_finder.parse_hms(item["start"])
            end_s = clip_finder.parse_hms(item["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if end_s <= start_s:
            continue
        title = clip_finder._slug(item.get("title"), f"clip_{idx:02d}")
        hook = " ".join(str(item.get("hook") or title.replace("_", " ")).split()).strip()
        start_str = item["start"] if isinstance(item.get("start"), str) and ":" in item["start"] else clip_finder.stamp(start_s)
        end_str = item["end"] if isinstance(item.get("end"), str) and ":" in item["end"] else clip_finder.stamp(end_s)

        entry: dict = {
            "title": title,
            "start": str(start_str).strip(),
            "end": str(end_str).strip(),
            "hook": hook,
            "enabled": bool(item.get("enabled", True)),
        }
        score_val = clip_finder._score(item.get("score"))
        if score_val is not None:
            entry["score"] = score_val

        t0, t1 = clip_finder.clip_bounds(entry, cfg)
        win_words = extract_clip_words(words, t0, t1) if words else []
        win_text = " ".join(w["word"] for w in win_words)

        cover = " ".join(str(item.get("cover") or "").split()).strip()
        if not cover and (win_text or hook):
            cover = clip_finder.make_cover_text(win_text or hook)
        if cover:
            entry["cover"] = cover

        mood = str(item.get("mood") or "").strip().lower()
        if mood:
            entry["mood"] = mood
        if item.get("post_title"):
            entry["post_title"] = " ".join(str(item["post_title"]).split()).strip()
        if item.get("description"):
            entry["description"] = " ".join(str(item["description"]).split()).strip()
        if item.get("hashtags"):
            entry["hashtags"] = clip_finder.normalize_hashtags(item["hashtags"], max_tags=12)
        if win_text:
            entry["_window_text"] = win_text
        clips.append(entry)

    clip_finder._unique_titles(clips)
    if clips:
        clip_finder.enrich_clips_social_batch(
            clips, segs, tcfg=tcfg, lang=lang, overwrite=False
        )
        for c in clips:
            c.pop("_window_text", None)

    has_backup = (workspace / WORDS_BACKUP_FILENAME).exists()
    return ReviewBundle(
        workspace=workspace,
        clips=clips,
        words=words,
        transcript_lines=transcript_lines,
        source_path=source_path,
        has_words_backup=has_backup,
    )


def ensure_words_backup(words_path: Path) -> Path | None:
    """Create words.original.json once before the very first edit so the user can always revert."""
    if not words_path.exists():
        return None
    backup = words_path.with_name(WORDS_BACKUP_FILENAME)
    if not backup.exists():
        shutil.copy2(words_path, backup)
    transcript_path = words_path.with_name("transcript.txt")
    t_backup = words_path.with_name(TRANSCRIPT_BACKUP_FILENAME)
    if transcript_path.exists() and not t_backup.exists():
        shutil.copy2(transcript_path, t_backup)
    return backup


def revert_words_backup(workspace: Path) -> bool:
    """Restore words.json (and transcript.txt if backed up) from words.original.json."""
    words_path = workspace / "words.json"
    backup = workspace / WORDS_BACKUP_FILENAME
    if not backup.exists():
        return False
    shutil.copy2(backup, words_path)
    t_backup = workspace / TRANSCRIPT_BACKUP_FILENAME
    t_path = workspace / "transcript.txt"
    if t_backup.exists():
        shutil.copy2(t_backup, t_path)
    _touch_clips_after_transcript(workspace)
    return True


def _touch_clips_after_transcript(workspace: Path) -> None:
    """Keep clips.json mtime >= transcript.txt mtime and mark .clips_meta.json as hand-edited."""
    clips_path = workspace / "clips.json"
    transcript_path = workspace / "transcript.txt"
    if not clips_path.exists():
        return
    now_ns = time.time_ns()
    if transcript_path.exists():
        t_ns = transcript_path.stat().st_mtime_ns
        target_ns = max(now_ns, t_ns + 1_000_000)
    else:
        target_ns = now_ns
    try:
        os.utime(clips_path, ns=(target_ns, target_ns))
    except OSError:
        pass
    _mark_clips_meta_hand_edited(workspace, clips_path, transcript_path)


def _mark_clips_meta_hand_edited(workspace: Path, clips_path: Path, transcript_path: Path) -> None:
    """Update .clips_meta.json so clips_need_refresh() and find_clips() respect hand-edited clips."""
    meta_path = workspace / clip_finder.CLIPS_META
    meta: dict = {}
    if meta_path.exists():
        try:
            loaded = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                meta = loaded
        except (OSError, ValueError):
            meta = {}
    try:
        c_mtime_ns = clips_path.stat().st_mtime_ns
    except OSError:
        return
    # clips_need_refresh() returns False whenever meta["clips_mtime_ns"] != clips_path.stat().st_mtime_ns
    meta["hand_edited"] = True
    meta["clips_mtime_ns"] = c_mtime_ns - 1
    if transcript_path.exists():
        try:
            meta["transcript_mtime_ns"] = transcript_path.stat().st_mtime_ns
        except OSError:
            pass
    try:
        meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


def apply_replaces_to_transcript(
    transcript_path: Path,
    replaces: list[tuple[str, str, bool, bool]],
) -> int:
    """Apply pending Find & Replace tuples directly to transcript.txt lines (with one-time backup)."""
    if not transcript_path.exists() or not replaces:
        return 0
    raw_lines = transcript_path.read_text(encoding="utf-8").splitlines()
    changed_total = 0
    for find_text, replace_text, match_case, whole_word in replaces:
        needle = find_text.strip()
        if not needle:
            continue
        pat = _compile_text_pattern(needle, match_case=match_case, whole_word=whole_word)
        new_lines: list[str] = []
        for line in raw_lines:
            m = clip_finder.LINE_RE.match(line.strip())
            if not m:
                new_lines.append(line)
                continue
            new_body, n_sub = pat.subn(lambda _m: replace_text.strip(), m[3])
            new_body = " ".join(new_body.split())
            if n_sub > 0 and new_body:
                changed_total += 1
                new_lines.append(f"[{m[1]} - {m[2]}] {new_body}")
            else:
                new_lines.append(line)
        raw_lines = new_lines
    if changed_total > 0:
        t_backup = transcript_path.with_name(TRANSCRIPT_BACKUP_FILENAME)
        if not t_backup.exists():
            shutil.copy2(transcript_path, t_backup)
        transcript_path.write_text("\n".join(raw_lines) + "\n", encoding="utf-8")
    return changed_total


def save_review_state(
    workspace: Path,
    clips: list[dict],
    cfg: dict,
    *,
    words: list[dict] | None = None,
    old_words: list[dict] | None = None,
    output_dir: Path | None = None,
    stem_prefix: str = "",
    pending_transcript_replaces: list[tuple[str, str, bool, bool]] | None = None,
) -> list[dict]:
    """Persist edited clips.json (with clips.previous.json backup) and optional words.json edits."""
    workspace.mkdir(parents=True, exist_ok=True)
    clips_path = workspace / "clips.json"
    words_path = workspace / "words.json"
    transcript_path = workspace / "transcript.txt"

    # 1. Persist word-level edits if modified
    transcript_synced_from_words = False
    if words is not None:
        words_sorted = sorted(
            [
                {
                    "word": str(w["word"]).strip(),
                    "start": round(float(w["start"]), 3),
                    "end": round(max(float(w["end"]), float(w["start"]) + 0.001), 3),
                }
                for w in words
                if str(w.get("word", "")).strip()
            ],
            key=lambda item: item["start"],
        )
        prev_words: list[dict] | None = old_words
        if prev_words is None and words_path.exists():
            try:
                prev_words = json.loads(words_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                prev_words = None
        if prev_words != words_sorted:
            ensure_words_backup(words_path)
            words_path.write_text(json.dumps(words_sorted, ensure_ascii=False), encoding="utf-8")
            if transcript_path.exists() and prev_words:
                sync_transcript_from_words(transcript_path, prev_words, words_sorted)
                transcript_synced_from_words = True

    if pending_transcript_replaces and transcript_path.exists() and not transcript_synced_from_words:
        apply_replaces_to_transcript(transcript_path, pending_transcript_replaces)

    # 2. Sanitize and normalize clips before saving
    max_tags = max(3, int(cfg.get("tiktok", {}).get("max_hashtags", 7)))
    cleaned_clips: list[dict] = []
    for idx, c in enumerate(clips, 1):
        start_s = clip_finder.parse_hms(c["start"])
        end_s = clip_finder.parse_hms(c["end"])
        if end_s <= start_s:
            raise ValueError(f"Clip #{idx} ({c.get('title', 'untitled')}): end timestamp must be after start")

        start_str = c["start"].strip() if isinstance(c.get("start"), str) and ":" in c["start"] else clip_finder.stamp(start_s)
        end_str = c["end"].strip() if isinstance(c.get("end"), str) and ":" in c["end"] else clip_finder.stamp(end_s)
        slug = clip_finder._slug(c.get("title"), f"clip_{idx:02d}")
        hook = " ".join(str(c.get("hook") or slug.replace("_", " ")).split()).strip()

        item: dict = {
            "title": slug,
            "start": start_str,
            "end": end_str,
            "hook": hook,
            "enabled": bool(c.get("enabled", True)),
        }
        cover = " ".join(str(c.get("cover") or "").split()).strip()
        if cover:
            item["cover"] = cover
        mood = str(c.get("mood") or "").strip().lower()
        if mood:
            item["mood"] = mood
        score_val = clip_finder._score(c.get("score"))
        if score_val is not None:
            item["score"] = score_val
        post_title = " ".join(str(c.get("post_title") or "").split()).strip()
        if post_title:
            item["post_title"] = post_title
        description = " ".join(str(c.get("description") or "").split()).strip()
        if description:
            item["description"] = description
        hashtags = clip_finder.normalize_hashtags(c.get("hashtags"), max_tags=max(max_tags, 12))
        if hashtags:
            item["hashtags"] = hashtags
        cleaned_clips.append(item)

    clip_finder._unique_titles(cleaned_clips)

    # 3. Back up previous clips.json -> clips.previous.json
    if clips_path.exists():
        shutil.copy2(clips_path, workspace / CLIPS_BACKUP_FILENAME)

    clips_path.write_text(json.dumps(cleaned_clips, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    _touch_clips_after_transcript(workspace)

    # 4. Sync already-rendered .post.json / .txt sidecars in output/ if present
    if output_dir is not None and output_dir.is_dir():
        import renderer

        clean_prefix = stem_prefix.strip().strip("_")
        for idx, item in enumerate(cleaned_clips, 1):
            stem = f"{clean_prefix}_{idx:02d}_{item['title']}" if clean_prefix else f"{idx:02d}_{item['title']}"
            if (output_dir / f"{stem}.mp4").exists() or (output_dir / f"{stem}.post.json").exists():
                renderer.write_post_files(output_dir, stem, item)

    return cleaned_clips


# ----------------------------------------------------------------------------- exact word-level transcript editing
def extract_clip_word_indices(words: list[dict], clip_start: float, clip_end: float) -> list[int]:
    """Return indices into sorted `words` falling inside [clip_start, clip_end], matching renderer.clip_words."""
    if not words or clip_end <= clip_start:
        return []
    starts = [float(w["start"]) for w in words]
    lo = bisect.bisect_left(starts, clip_start - 0.05)
    hi = bisect.bisect_left(starts, clip_end)
    return [
        idx
        for idx in range(lo, hi)
        if float(words[idx]["end"]) > clip_start and str(words[idx].get("word", "")).strip()
    ]


def extract_clip_words(words_or_path: list[dict] | Path, clip_start: float, clip_end: float) -> list[dict]:
    """Extract the exact slice of word objects inside [clip_start, clip_end]."""
    if isinstance(words_or_path, Path):
        words = sorted(json.loads(words_or_path.read_text(encoding="utf-8")), key=lambda w: float(w["start"]))
    else:
        words = words_or_path
    indices = extract_clip_word_indices(words, clip_start, clip_end)
    return [
        {
            "word": str(words[i]["word"]),
            "start": float(words[i]["start"]),
            "end": float(words[i]["end"]),
        }
        for i in indices
    ]


def format_clip_transcript(words: list[dict], clip_start: float, clip_end: float) -> str:
    """Return space-joined spoken words inside [clip_start, clip_end]."""
    return " ".join(w["word"] for w in extract_clip_words(words, clip_start, clip_end))


def tokenize_transcript_text(text: str | list[str]) -> list[str]:
    if isinstance(text, list):
        out: list[str] = []
        for item in text:
            out.extend(str(item).split())
        return [tok for tok in out if tok]
    return [tok for tok in str(text).split() if tok]


def _norm_for_align(token: str) -> str:
    cleaned = _NORM_TOKEN_RE.sub("", token.lower()).strip("'")
    return cleaned or token.lower().strip()


def _subdivide_span(span_start: float, span_end: float, tokens: list[str]) -> list[dict]:
    """Proportionally subdivide [span_start, span_end] across `tokens` with monotonic timestamps."""
    m = len(tokens)
    if m == 0:
        return []
    if m == 1:
        s = round(span_start, 3)
        e = round(max(span_end, s + 0.001), 3)
        return [{"word": tokens[0], "start": s, "end": e}]

    avail = max(0.0, span_end - span_start)
    # Keep subdivisions inside [span_start, span_end] whenever the span fits at millisecond resolution
    if avail >= 0.01 * m:
        min_step = 0.01
    elif avail >= 0.001 * m:
        min_step = 0.001
    else:
        min_step = 0.001
    total_dur = max(avail, min_step * m)
    weights = [max(1, len(_norm_for_align(tok)) or len(tok)) for tok in tokens]
    weight_sum = float(sum(weights))

    raw_edges = [span_start]
    acc = 0.0
    for w in weights[:-1]:
        acc += total_dur * (w / weight_sum)
        raw_edges.append(span_start + acc)
    raw_edges.append(span_start + total_dur)

    result: list[dict] = []
    prev_end = round(span_start, 3)
    hard_end = round(span_start + total_dur, 3)
    for idx, tok in enumerate(tokens):
        max_allowed_start = round(hard_end - min_step * (m - idx), 3)
        s = max(prev_end, round(raw_edges[idx], 3))
        if s > max_allowed_start and max_allowed_start >= prev_end:
            s = max_allowed_start
        if idx == m - 1:
            e = max(hard_end, round(s + min_step, 3))
        else:
            max_allowed_end = round(hard_end - min_step * (m - idx - 1), 3)
            e = max(round(raw_edges[idx + 1], 3), round(s + min_step, 3))
            if e > max_allowed_end and max_allowed_end >= round(s + min_step, 3):
                e = max_allowed_end
        result.append({"word": tok, "start": s, "end": e})
        prev_end = e
    return result


def _resolve_replace_block(orig_sub: list[dict], new_sub: list[str]) -> list[dict]:
    """Resolve a SequenceMatcher 'replace' block, isolating exact 1:K splits, K:1 merges, and 1:1 edits
    before falling back to proportional K:M span subdivision."""
    n_old, n_new = len(orig_sub), len(new_sub)
    if n_old == 0 or n_new == 0:
        return []
    if n_old == n_new:
        return [
            {
                "word": new_sub[k],
                "start": float(orig_sub[k]["start"]),
                "end": float(orig_sub[k]["end"]),
            }
            for k in range(n_old)
        ]
    if n_new == 1:
        return [
            {
                "word": new_sub[0],
                "start": float(orig_sub[0]["start"]),
                "end": float(orig_sub[-1]["end"]),
            }
        ]
    if n_old == 1:
        return _subdivide_span(float(orig_sub[0]["start"]), float(orig_sub[0]["end"]), new_sub)

    old_norms = [_norm_for_align(w["word"]) for w in orig_sub]
    new_norms = [_norm_for_align(t) for t in new_sub]

    out: list[dict] = []
    p, q = 0, 0
    rem_Start_p: int | None = None
    rem_Start_q: int | None = None

    def _flush_unmatched(end_p: int, end_q: int) -> None:
        nonlocal rem_Start_p, rem_Start_q
        if rem_Start_p is None or rem_Start_q is None:
            return
        u_old = orig_sub[rem_Start_p:end_p]
        u_new = new_sub[rem_Start_q:end_q]
        rem_Start_p, rem_Start_q = None, None
        if not u_new:
            return
        if not u_old:
            return
        if len(u_old) == len(u_new):
            for idx_u, tok_u in enumerate(u_new):
                out.append(
                    {
                        "word": tok_u,
                        "start": float(u_old[idx_u]["start"]),
                        "end": float(u_old[idx_u]["end"]),
                    }
                )
        elif len(u_new) == 1:
            out.append(
                {
                    "word": u_new[0],
                    "start": float(u_old[0]["start"]),
                    "end": float(u_old[-1]["end"]),
                }
            )
        else:
            out.extend(_subdivide_span(float(u_old[0]["start"]), float(u_old[-1]["end"]), u_new))

    while p < n_old and q < n_new:
        # Check 1-to-K concatenation split (e.g. "whattheheck" -> "what", "the", "heck")
        split_k = 0
        if old_norms[p]:
            acc = ""
            for k in range(1, min(6, n_new - q) + 1):
                acc += new_norms[q + k - 1]
                if k >= 2 and acc == old_norms[p]:
                    split_k = k
                    break
                if len(acc) > len(old_norms[p]):
                    break
        if split_k >= 2:
            _flush_unmatched(p, q)
            out.extend(
                _subdivide_span(
                    float(orig_sub[p]["start"]),
                    float(orig_sub[p]["end"]),
                    new_sub[q : q + split_k],
                )
            )
            p += 1
            q += split_k
            continue

        # Check K-to-1 concatenation merge (e.g. "cyber", "punk" -> "Cyberpunk")
        merge_k = 0
        if new_norms[q]:
            acc = ""
            for k in range(1, min(6, n_old - p) + 1):
                acc += old_norms[p + k - 1]
                if k >= 2 and acc == new_norms[q]:
                    merge_k = k
                    break
                if len(acc) > len(new_norms[q]):
                    break
        if merge_k >= 2:
            _flush_unmatched(p, q)
            out.append(
                {
                    "word": new_sub[q],
                    "start": float(orig_sub[p]["start"]),
                    "end": float(orig_sub[p + merge_k - 1]["end"]),
                }
            )
            p += merge_k
            q += 1
            continue

        # If remaining counts match 1-to-1 and no future concat split/merge is pending, map 1-to-1
        if rem_Start_p is None:
            rem_Start_p, rem_Start_q = p, q
        p += 1
        q += 1

    if p < n_old or q < n_new or rem_Start_p is not None:
        start_p = rem_Start_p if rem_Start_p is not None else p
        start_q = rem_Start_q if rem_Start_q is not None else q
        rem_Start_p, rem_Start_q = start_p, start_q
        _flush_unmatched(n_old, n_new)

    return out


def _align_word_slice(
    orig_slice: list[dict],
    new_tokens: list[str],
    clip_start: float,
    clip_end: float,
    prev_word_end: float | None = None,
    next_word_start: float | None = None,
) -> list[dict]:
    """Align edited tokens onto `orig_slice` preserving exact timestamps on 1:1 edits and subdividing splits/merges."""
    if not new_tokens:
        return []
    if not orig_slice:
        lo = max(0.0, clip_start, prev_word_end if prev_word_end is not None else 0.0)
        hi = min(clip_end, next_word_start) if next_word_start is not None else clip_end
        hi = max(hi, lo + 0.02 * len(new_tokens))
        return _subdivide_span(lo, hi, new_tokens)

    # Fast path: identical token count and only 1-to-1 replacements -> preserve every start/end bit-for-bit
    orig_norm = [_norm_for_align(w["word"]) for w in orig_slice]
    new_norm = [_norm_for_align(tok) for tok in new_tokens]
    matcher = difflib.SequenceMatcher(a=orig_norm, b=new_norm, autojunk=False)
    opcodes = matcher.get_opcodes()

    patched: list[dict] = []
    op_idx = 0
    while op_idx < len(opcodes):
        tag, i1, i2, j1, j2 = opcodes[op_idx]
        if tag == "equal":
            for offset in range(i2 - i1):
                src = orig_slice[i1 + offset]
                patched.append(
                    {
                        "word": new_tokens[j1 + offset],
                        "start": float(src["start"]),
                        "end": float(src["end"]),
                    }
                )
        elif tag == "replace":
            patched.extend(_resolve_replace_block(orig_slice[i1:i2], new_tokens[j1:j2]))
        elif tag == "delete":
            pass
        elif tag == "insert":
            ins_tokens = new_tokens[j1:j2]
            left_end = (
                float(patched[-1]["end"])
                if patched
                else (prev_word_end if prev_word_end is not None else max(0.0, clip_start))
            )
            right_start = (
                float(orig_slice[i1]["start"])
                if i1 < len(orig_slice)
                else (next_word_start if next_word_start is not None else clip_end)
            )
            gap = right_start - left_end
            if gap >= 0.04 * len(ins_tokens):
                patched.extend(_subdivide_span(left_end, right_start, ins_tokens))
            elif patched:
                # Borrow the immediately preceding word and subdivide its span cleanly
                prev_w = patched.pop()
                span_e = max(float(prev_w["end"]), right_start if right_start > float(prev_w["start"]) else float(prev_w["end"]))
                if i1 < len(orig_slice):
                    span_e = min(span_e, float(orig_slice[i1]["start"]))
                span_e = max(span_e, float(prev_w["start"]) + 0.001 * (len(ins_tokens) + 1))
                patched.extend(_subdivide_span(float(prev_w["start"]), span_e, [prev_w["word"], *ins_tokens]))
            elif i1 < len(orig_slice):
                # Borrow the first upcoming word in the next equal opcode
                next_tag, ni1, ni2, nj1, nj2 = opcodes[op_idx + 1] if op_idx + 1 < len(opcodes) else ("", 0, 0, 0, 0)
                if next_tag == "equal" and ni2 > ni1:
                    first_orig = orig_slice[ni1]
                    combined = [*ins_tokens, new_tokens[nj1]]
                    patched.extend(_subdivide_span(float(first_orig["start"]), float(first_orig["end"]), combined))
                    if ni1 + 1 < ni2:
                        opcodes[op_idx + 1] = ("equal", ni1 + 1, ni2, nj1 + 1, nj2)
                    else:
                        op_idx += 1
                else:
                    hi_ins = right_start if right_start > left_end else left_end + 0.02 * len(ins_tokens)
                    patched.extend(_subdivide_span(left_end, hi_ins, ins_tokens))
            else:
                patched.extend(_subdivide_span(left_end, max(left_end + 0.02 * len(ins_tokens), clip_end), ins_tokens))
        op_idx += 1

    # Final pass: guarantee strict non-decreasing start < end monotonicity across the entire slice
    patched = _enforce_monotonic_words(patched, next_word_start=next_word_start)
    return patched


def _enforce_monotonic_words(
    words: list[dict], *, next_word_start: float | None = None
) -> list[dict]:
    """Ensure strictly valid start < end and non-decreasing start timestamps without altering valid untouched words."""
    if not words:
        return words

    # Ensure every entry has end > start
    for w in words:
        s = round(max(0.0, float(w["start"])), 3)
        e = round(max(float(w["end"]), s + 0.001), 3)
        w["start"] = s
        w["end"] = e

    # Fast check: already strictly monotonic starts and within next_word_start?
    starts_ok = all(words[k]["start"] >= words[k - 1]["start"] for k in range(1, len(words)))
    tail_ok = next_word_start is None or words[-1]["start"] <= next_word_start
    if starts_ok and tail_ok:
        if next_word_start is not None and words[-1]["end"] > next_word_start and words[-1]["start"] + 0.001 <= next_word_start:
            words[-1]["end"] = round(next_word_start, 3)
        return words

    # Repair any inverted/overflowing runs locally by proportionally redistributing the colliding run
    n = len(words)
    i = 0
    while i < n:
        if i + 1 < n and words[i]["start"] > words[i + 1]["start"]:
            # Find start of the run that overflowed into words[i + 1]
            run_end = i + 1
            while run_end + 1 < n and words[run_end]["start"] > words[run_end + 1]["start"]:
                run_end += 1
            anchor_hi = words[run_end]["end"]
            run_start = i
            while run_start > 0 and words[run_start - 1]["start"] >= words[run_end]["start"]:
                run_start -= 1
            anchor_lo = words[run_start]["start"]
            if anchor_hi <= anchor_lo:
                anchor_hi = anchor_lo + 0.001 * (run_end - run_start + 1)
            rebuilt = _subdivide_span(
                anchor_lo, anchor_hi, [w["word"] for w in words[run_start : run_end + 1]]
            )
            words[run_start : run_end + 1] = rebuilt
            i = run_end
        else:
            i += 1

    # Final forward monotonicity clamp
    for k in range(1, n):
        if words[k]["start"] < words[k - 1]["start"]:
            words[k]["start"] = words[k - 1]["start"]
        if words[k]["end"] <= words[k]["start"]:
            words[k]["end"] = round(words[k]["start"] + 0.001, 3)

    if next_word_start is not None and words[-1]["end"] > next_word_start:
        if next_word_start > words[0]["start"] + 0.001 * n and words[-1]["start"] >= next_word_start:
            rebuilt = _subdivide_span(words[0]["start"], next_word_start, [w["word"] for w in words])
            words[:] = rebuilt
        elif words[-1]["start"] + 0.001 <= next_word_start:
            words[-1]["end"] = round(next_word_start, 3)

    return words


def patch_words_in_memory(
    words: list[dict],
    clip_start: float,
    clip_end: float,
    edited_tokens: list[str] | str,
) -> tuple[list[dict], bool]:
    """Return (new_words_list, changed) after patching the word slice inside [clip_start, clip_end]."""
    tokens = tokenize_transcript_text(edited_tokens)
    sorted_words = sorted((copy.deepcopy(w) for w in words), key=lambda w: float(w["start"]))
    indices = extract_clip_word_indices(sorted_words, clip_start, clip_end)

    if indices:
        first_idx, last_idx = indices[0], indices[-1]
        # Preserve any anomalous skipped word inside [first_idx..last_idx] (e.g. end <= clip_start at boundary)
        matched_set = set(indices)
        preserved_prefix = [sorted_words[k] for k in range(first_idx, last_idx + 1) if k not in matched_set]
        orig_slice = [sorted_words[k] for k in indices]
        if [w["word"] for w in orig_slice] == tokens:
            return sorted_words, False
        prev_end = float(sorted_words[first_idx - 1]["end"]) if first_idx > 0 else None
        next_start = float(sorted_words[last_idx + 1]["start"]) if last_idx + 1 < len(sorted_words) else None
        replacement = _align_word_slice(orig_slice, tokens, clip_start, clip_end, prev_end, next_start)
        middle = sorted(preserved_prefix + replacement, key=lambda w: float(w["start"])) if preserved_prefix else replacement
        updated = sorted_words[:first_idx] + middle + sorted_words[last_idx + 1 :]
        return updated, True

    if not tokens:
        return sorted_words, False

    starts = [float(w["start"]) for w in sorted_words]
    ins_at = bisect.bisect_left(starts, clip_start)
    prev_end = float(sorted_words[ins_at - 1]["end"]) if ins_at > 0 else None
    next_start = float(sorted_words[ins_at]["start"]) if ins_at < len(sorted_words) else None
    replacement = _align_word_slice([], tokens, clip_start, clip_end, prev_end, next_start)
    updated = sorted_words[:ins_at] + replacement + sorted_words[ins_at:]
    return updated, True


def sync_transcript_from_words(transcript_path: Path, old_words: list[dict], new_words: list[dict]) -> int:
    """Sync edited words from words.json into matching '[HH:MM:SS - HH:MM:SS] text' lines of transcript.txt."""
    if not transcript_path.exists() or not new_words:
        return 0
    raw_lines = transcript_path.read_text(encoding="utf-8").splitlines()
    parsed_lines: list[tuple[int, str, str, float, float, str]] = []
    for idx, line in enumerate(raw_lines):
        m = clip_finder.LINE_RE.match(line.strip())
        if m:
            parsed_lines.append((idx, m[1], m[2], clip_finder.parse_hms(m[1]), clip_finder.parse_hms(m[2]), m[3]))
    if not parsed_lines:
        return 0

    # Align old_words tokens to transcript lines so we know each line's exact time boundary
    boundaries: list[float] = []
    word_cursor = 0
    cursor_trusted = True
    n_old = len(old_words)
    for k in range(len(parsed_lines) - 1):
        _, _, _, s_cur, e_cur, txt_cur = parsed_lines[k]
        _, _, _, s_nxt, _, _ = parsed_lines[k + 1]
        fallback_bound = float(s_nxt) if s_nxt > e_cur else float(e_cur) + 0.5
        n_line_toks = len(txt_cur.split())
        if cursor_trusted and n_old > 0 and word_cursor + n_line_toks <= n_old and n_line_toks > 0:
            last_w = old_words[word_cursor + n_line_toks - 1]
            next_w = old_words[word_cursor + n_line_toks] if word_cursor + n_line_toks < n_old else None
            last_end = float(last_w["end"])
            if s_cur - 2.0 <= last_end <= max(e_cur, s_nxt) + 2.0 and next_w is not None:
                word_cursor += n_line_toks
                cand = 0.5 * (last_end + float(next_w["start"]))
                boundaries.append(max(cand, boundaries[-1]) if boundaries else cand)
                continue
            cursor_trusted = False
        boundaries.append(max(fallback_bound, boundaries[-1]) if boundaries else fallback_bound)

    buckets: list[list[str]] = [[] for _ in parsed_lines]
    b_idx = 0
    for w in new_words:
        mid = 0.5 * (float(w["start"]) + float(w["end"]))
        while b_idx < len(boundaries) and mid >= boundaries[b_idx]:
            b_idx += 1
        buckets[b_idx].append(str(w["word"]))

    changed_lines = 0
    for (line_idx, s_stamp, e_stamp, _, _, old_txt), toks in zip(parsed_lines, buckets):
        if not toks:
            continue
        new_txt = " ".join(toks)
        if new_txt != old_txt:
            raw_lines[line_idx] = f"[{s_stamp} - {e_stamp}] {new_txt}"
            changed_lines += 1

    if changed_lines > 0:
        transcript_path.write_text("\n".join(raw_lines) + "\n", encoding="utf-8")
    return changed_lines


def apply_word_edits(
    words_path: Path,
    clip_start: float,
    clip_end: float,
    edited_tokens: list[str] | str,
    *,
    sync_transcript: bool = True,
) -> list[dict]:
    """Update the word slice in `words_path` inside [clip_start, clip_end] while preserving monotonic timestamps."""
    if not words_path.exists():
        raise FileNotFoundError(f"{words_path} not found")
    old_words = sorted(json.loads(words_path.read_text(encoding="utf-8")), key=lambda w: float(w["start"]))
    updated_words, changed = patch_words_in_memory(old_words, clip_start, clip_end, edited_tokens)
    if changed:
        ensure_words_backup(words_path)
        words_path.write_text(json.dumps(updated_words, ensure_ascii=False), encoding="utf-8")
        if sync_transcript:
            transcript_path = words_path.with_name("transcript.txt")
            if transcript_path.exists():
                sync_transcript_from_words(transcript_path, old_words, updated_words)
            _touch_clips_after_transcript(words_path.parent)
    return extract_clip_words(updated_words, clip_start, clip_end)


# ----------------------------------------------------------------------------- global find & replace
def _split_outer_punct(token: str) -> tuple[str, str, str]:
    lead_m = _LEADING_PUNCT_RE.match(token)
    lead = lead_m.group(1) if lead_m else ""
    rest = token[len(lead) :]
    trail_m = _TRAILING_PUNCT_RE.search(rest)
    trail = trail_m.group(1) if trail_m else ""
    core = rest[: len(rest) - len(trail)] if trail else rest
    return lead, core, trail


def _compile_text_pattern(find_text: str, *, match_case: bool, whole_word: bool) -> re.Pattern[str]:
    escaped = re.escape(find_text)
    # Allow flexible whitespace between multi-word tokens
    escaped = re.sub(r"(\\\s)+", r"\\s+", escaped)
    if whole_word:
        escaped = rf"(?<!\w){escaped}(?!\w)"
    flags = 0 if match_case else re.IGNORECASE
    return re.compile(escaped, flags)


def _replace_in_words_list(
    words: list[dict],
    find_text: str,
    replace_text: str,
    *,
    match_case: bool = False,
    whole_word: bool = False,
) -> tuple[list[dict], int]:
    """Apply single-word or multi-word Find & Replace across a words.json list while keeping exact/subdivided timestamps."""
    f_tokens = find_text.strip().split()
    if not f_tokens:
        return copy.deepcopy(words), 0

    r_clean = replace_text.strip()
    out: list[dict] = []
    replacements = 0

    if len(f_tokens) == 1:
        pat = _compile_text_pattern(f_tokens[0], match_case=match_case, whole_word=whole_word)
        for w in words:
            orig_tok = str(w["word"])
            new_tok, n_sub = pat.subn(lambda _m: r_clean, orig_tok)
            if n_sub == 0:
                out.append(copy.deepcopy(w))
                continue
            replacements += n_sub
            split_toks = [t for t in new_tok.split() if t]
            if not split_toks:
                continue
            if len(split_toks) == 1:
                out.append({"word": split_toks[0], "start": float(w["start"]), "end": float(w["end"])})
            else:
                out.extend(_subdivide_span(float(w["start"]), float(w["end"]), split_toks))
        return out, replacements

    # Multi-word phrase match across consecutive words.json entries (e.g. "medical distribs" -> "medical care")
    k_len = len(f_tokens)
    f_cores = [(_split_outer_punct(ft)[1] or ft) for ft in f_tokens]
    f_cores = [fc if match_case else fc.lower() for fc in f_cores]
    i = 0
    n_words = len(words)
    while i < n_words:
        if i + k_len <= n_words:
            window = words[i : i + k_len]
            matched = True
            leads: list[str] = []
            trails: list[str] = []
            first_extra_prefix = ""
            last_extra_suffix = ""
            for pos, w in enumerate(window):
                lead, core, trail = _split_outer_punct(str(w["word"]))
                cmp_core = core if match_case else core.lower()
                target_core = f_cores[pos]
                if not whole_word and pos == 0 and cmp_core != target_core and cmp_core.endswith(target_core):
                    first_extra_prefix = core[: len(core) - len(target_core)]
                elif not whole_word and pos == k_len - 1 and cmp_core != target_core and cmp_core.startswith(target_core):
                    last_extra_suffix = core[len(target_core) :]
                elif cmp_core != target_core:
                    matched = False
                    break
                # Do not match across strong sentence stop inside middle of phrase
                if pos < k_len - 1 and any(ch in trail for ch in ".?!;:"):
                    matched = False
                    break
                leads.append(lead)
                trails.append(trail)

            if matched:
                replacements += 1
                r_toks = [t for t in r_clean.split() if t]
                if r_toks:
                    r_toks[0] = f"{leads[0]}{first_extra_prefix}{r_toks[0]}"
                    r_toks[-1] = f"{r_toks[-1]}{last_extra_suffix}{trails[-1]}"
                    if len(r_toks) == k_len:
                        for offset, rt in enumerate(r_toks):
                            out.append(
                                {
                                    "word": rt,
                                    "start": float(window[offset]["start"]),
                                    "end": float(window[offset]["end"]),
                                }
                            )
                    elif len(r_toks) == 1:
                        out.append(
                            {
                                "word": r_toks[0],
                                "start": float(window[0]["start"]),
                                "end": float(window[-1]["end"]),
                            }
                        )
                    else:
                        out.extend(_subdivide_span(float(window[0]["start"]), float(window[-1]["end"]), r_toks))
                i += k_len
                continue

        out.append(copy.deepcopy(words[i]))
        i += 1

    return out, replacements


def global_find_replace(
    workspace: Path,
    find_text: str,
    replace_text: str,
    *,
    match_case: bool = False,
    whole_word: bool = False,
    clips_in_memory: list[dict] | None = None,
    words_in_memory: list[dict] | None = None,
    persist: bool = True,
) -> tuple[ReplaceSummary, list[dict], list[dict]]:
    """Replace a recurring Whisper typo across words.json, transcript.txt, and clips.json in one pass."""
    needle = find_text.strip()
    if not needle:
        raise ValueError("Find text cannot be empty")

    summary = ReplaceSummary()
    pat = _compile_text_pattern(needle, match_case=match_case, whole_word=whole_word)

    # 1. words.json
    words_path = workspace / "words.json"
    if words_in_memory is not None:
        base_words = words_in_memory
    elif words_path.exists():
        base_words = sorted(json.loads(words_path.read_text(encoding="utf-8")), key=lambda w: float(w["start"]))
    else:
        base_words = []

    updated_words, w_count = _replace_in_words_list(
        base_words, needle, replace_text, match_case=match_case, whole_word=whole_word
    )
    summary.words_replaced = w_count
    if persist and w_count > 0 and words_path.exists():
        ensure_words_backup(words_path)
        words_path.write_text(json.dumps(updated_words, ensure_ascii=False), encoding="utf-8")

    # 2. transcript.txt
    transcript_path = workspace / "transcript.txt"
    if transcript_path.exists():
        t_backup = workspace / TRANSCRIPT_BACKUP_FILENAME
        raw_lines = transcript_path.read_text(encoding="utf-8").splitlines()
        new_lines: list[str] = []
        t_updated = 0
        for line in raw_lines:
            m = clip_finder.LINE_RE.match(line.strip())
            if not m:
                new_lines.append(line)
                continue
            new_body, n_sub = pat.subn(lambda _m: replace_text.strip(), m[3])
            new_body = " ".join(new_body.split())
            if n_sub > 0 and new_body:
                t_updated += 1
                new_lines.append(f"[{m[1]} - {m[2]}] {new_body}")
            else:
                new_lines.append(line)
        summary.transcript_lines_updated = t_updated
        if persist and t_updated > 0:
            if not t_backup.exists():
                shutil.copy2(transcript_path, t_backup)
            transcript_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")

    # 3. clips.json (or in-memory clips)
    clips_path = workspace / "clips.json"
    if clips_in_memory is not None:
        updated_clips = copy.deepcopy(clips_in_memory)
    elif clips_path.exists():
        updated_clips = _parse_raw_clips(clips_path)
    else:
        updated_clips = []

    c_fields = 0
    slug_needle = clip_finder._slug(needle, "")
    slug_repl = clip_finder._slug(replace_text, "")
    compact_needle = re.sub(r"[^a-zA-Z0-9]+", "", needle).lower()
    compact_repl = re.sub(r"[^a-zA-Z0-9]+", "", replace_text)

    for idx, clip in enumerate(updated_clips, 1):
        for field in ("hook", "cover", "post_title", "description"):
            val = clip.get(field)
            if not isinstance(val, str) or not val:
                continue
            was_upper = field == "cover" and val.isupper()
            repl_str = replace_text.strip().upper() if was_upper else replace_text.strip()
            new_val, n_sub = pat.subn(lambda _m: repl_str, val)
            new_val = " ".join(new_val.split()).strip()
            if n_sub > 0 and new_val != val:
                clip[field] = new_val
                c_fields += 1

        if slug_needle and isinstance(clip.get("title"), str):
            slug_pat = (
                re.compile(rf"(?<![a-z0-9]){re.escape(slug_needle)}(?![a-z0-9])")
                if whole_word
                else re.compile(re.escape(slug_needle))
            )
            replaced_slug, n_slug = slug_pat.subn(lambda _m: slug_repl, clip["title"])
            if n_slug > 0:
                new_slug = clip_finder._slug(replaced_slug, f"clip_{idx:02d}")
                if new_slug != clip["title"]:
                    clip["title"] = new_slug
                    c_fields += 1

        tags = clip.get("hashtags")
        if isinstance(tags, list) and tags and compact_needle:
            new_tags: list[str] = []
            tag_changed = False
            for tag in tags:
                t_str = str(tag)
                tag_body = t_str.lstrip("#").lower()
                if whole_word:
                    if tag_body == compact_needle:
                        if compact_repl:
                            new_tags.append(f"#{compact_repl}")
                        tag_changed = True
                    else:
                        new_tags.append(t_str)
                elif compact_needle in t_str.lower():
                    patched_tag = re.sub(re.escape(compact_needle), lambda _m: compact_repl, t_str, flags=re.IGNORECASE)
                    new_tags.append(patched_tag)
                    tag_changed = True
                else:
                    new_tags.append(t_str)
            if tag_changed:
                clip["hashtags"] = clip_finder.normalize_hashtags(new_tags, max_tags=12)
                c_fields += 1

    if updated_clips:
        clip_finder._unique_titles(updated_clips)
    summary.clips_fields_updated = c_fields

    if persist and clips_path.exists() and (c_fields > 0 or summary.transcript_lines_updated > 0):
        if c_fields > 0:
            shutil.copy2(clips_path, workspace / CLIPS_BACKUP_FILENAME)
            clips_path.write_text(json.dumps(updated_clips, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        _touch_clips_after_transcript(workspace)

    return summary, updated_clips, updated_words


# ----------------------------------------------------------------------------- timestamp nudge & social copy refresh
def nudge_timestamp(
    clip: dict,
    field: str,
    delta: float,
    cfg: dict,
    max_duration: float | None = None,
) -> tuple[str, float, float]:
    """Nudge 'start' or 'end' by `delta` seconds using clip_finder.clip_bounds(clip, cfg) as source of truth."""
    if field not in ("start", "end"):
        raise ValueError(f"field must be 'start' or 'end', got {field!r}")
    t0, t1 = clip_finder.clip_bounds(clip, cfg)
    trial = dict(clip)
    if field == "start":
        new_t0 = max(0.0, min(t0 + delta, t1 - 0.5))
        new_stamp = clip_finder.fmt_time(new_t0)
        trial["start"] = new_stamp
    else:
        upper = max_duration if (max_duration is not None and max_duration > t0 + 0.5) else None
        raw_t1 = max(t0 + 0.5, t1 + delta)
        if upper is not None:
            raw_t1 = min(raw_t1, upper)
        # Avoid exact integer seconds on edited 'end' so clip_bounds does not add +0.8s whole-second padding
        cs = int(round(raw_t1 * 100))
        if cs % 100 == 0:
            cs += 1 if delta >= 0 else -1
            cs = max(int(round((t0 + 0.5) * 100)), cs)
        new_stamp = clip_finder.fmt_time(cs / 100.0)
        trial["end"] = new_stamp

    eff_t0, eff_t1 = clip_finder.clip_bounds(trial, cfg)
    return new_stamp, eff_t0, eff_t1


def regenerate_clip_social(
    clip: dict,
    fixed_text: str,
    workspace: Path,
    cfg: dict,
    *,
    sibling_clips: list[dict] | None = None,
    lang: str | None = None,
    variant_seed: int = 1,
    use_ollama: bool = True,
) -> dict:
    """Regenerate hook, cover, post_title, description, and hashtags from edited clip transcript text."""
    lang = lang or cfg.get("whisper", {}).get("language", "en")
    tcfg = cfg.get("tiktok", {})
    acfg = cfg.get("auto", {})
    ocfg = cfg.get("ollama", {})

    clean_text = " ".join(str(fixed_text or "").split()).strip()
    t0, t1 = clip_finder.clip_bounds(clip, cfg)

    transcript_path = workspace / "transcript.txt"
    base_segs: list[tuple[float, float, str]] = []
    if transcript_path.exists():
        try:
            base_segs = clip_finder.load_segments(transcript_path)
        except ValueError:
            base_segs = []

    # Replace segments inside [t0, t1] with the user's fixed text while keeping sibling segments for TF-IDF context
    patched_segs: list[tuple[float, float, str]] = [
        (s, e, txt) for (s, e, txt) in base_segs if e <= t0 or s >= t1
    ]
    if clean_text:
        patched_segs.append((t0, max(t1, t0 + 1.0), clean_text))
        patched_segs.sort(key=lambda item: item[0])

    profile = clip_finder.load_audio_profile(workspace / "audio.wav", acfg)
    tagger = clip_finder.make_tagger(profile, acfg)

    target = copy.deepcopy(clip)
    if clean_text:
        target["hook"] = clip_finder.make_hook(clean_text)
        target["cover"] = clip_finder.make_cover_text(clean_text)
    target.pop("post_title", None)
    target.pop("description", None)
    target.pop("hashtags", None)
    target["_window_text"] = clean_text

    # Run batch enrichment with siblings first so generated copy stays distinct from other clips
    batch: list[dict] = []
    for sib in sibling_clips or []:
        if sib is clip or (sib.get("start") == clip.get("start") and sib.get("title") == clip.get("title")):
            continue
        batch.append(copy.deepcopy(sib))
    batch.append(target)

    if patched_segs:
        clip_finder.enrich_clips_social_batch(
            batch,
            patched_segs,
            tcfg=tcfg,
            lang=lang,
            tagger=tagger,
            overwrite=False,
            diversify_existing=True,
            variant_seed=variant_seed,
        )
    else:
        clip_finder.enrich_clip_social(target, clip_text=clean_text, tcfg=tcfg, lang=lang)

    refreshed = batch[-1]
    if use_ollama and llm_client.should_use_llm_for_social_copy(cfg) and patched_segs:
        single_list = [refreshed]
        clip_finder.refine_with_llm(
            single_list,
            patched_segs,
            tagger,
            cfg,
            workspace=workspace,
            tcfg=tcfg,
            lang=lang,
            social_only=True,
            quiet_unavailable=True,
        )
        refreshed = single_list[0]

    refreshed.pop("_window_text", None)
    return refreshed


# ----------------------------------------------------------------------------- OpenCV frame thumbnails & ffplay preview
def probe_video_duration(source: Path) -> float | None:
    """Fast video duration lookup in seconds via OpenCV or ffprobe."""
    if not source.exists():
        return None
    if cv2 is not None:
        cap = cv2.VideoCapture(str(source))
        try:
            if cap.isOpened():
                fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
                frames = float(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0.0)
                if fps > 0.0 and frames > 0.0:
                    return frames / fps
        finally:
            cap.release()
    if shutil.which("ffprobe"):
        res = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(source),
            ],
            capture_output=True,
            text=True,
        )
        if res.returncode == 0:
            try:
                val = float(res.stdout.strip())
                return val if val > 0 else None
            except ValueError:
                return None
    return None


def _fit_thumbnail(pil_img, size: tuple[int, int]):
    """Letterbox `pil_img` onto a dark `#10131a` canvas of exact `size` without aspect distortion."""
    if Image is None or ImageOps is None:
        return pil_img
    contained = ImageOps.contain(pil_img, size, method=Image.Resampling.BILINEAR)
    if contained.size == size:
        return contained
    canvas = Image.new("RGB", size, (16, 19, 26))
    ox = (size[0] - contained.width) // 2
    oy = (size[1] - contained.height) // 2
    canvas.paste(contained, (ox, oy))
    return canvas


@lru_cache(maxsize=96)
def _cached_frame_grab(
    source_str: str, source_mtime_ns: int, centisec: int, size: tuple[int, int] | None
):
    del source_mtime_ns  # cache invalidation key when source.mp4 is replaced
    if Image is None:
        return None
    sec = max(0.0, centisec / 100.0)

    # Primary fast path: OpenCV VideoCapture seek
    if cv2 is not None:
        cap = cv2.VideoCapture(source_str)
        try:
            if cap.isOpened():
                cap.set(cv2.CAP_PROP_POS_MSEC, sec * 1000.0)
                ok, frame = cap.read()
                if not ok and sec > 0.2:
                    # Near-EOF fallback seek
                    fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
                    frames = float(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0.0)
                    fallback_sec = max(0.0, (frames / fps) - 0.2) if (fps > 0 and frames > 0) else max(0.0, sec - 0.25)
                    cap.set(cv2.CAP_PROP_POS_MSEC, fallback_sec * 1000.0)
                    ok, frame = cap.read()
                if ok and frame is not None:
                    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                    img = Image.fromarray(rgb)
                    return _fit_thumbnail(img, size) if size else img
        finally:
            cap.release()

    # Resilient fallback path: single-frame ffmpeg pipe
    if shutil.which("ffmpeg"):
        vf_args = ["-vf", f"scale={max(160, size[0] * 2)}:-2"] if size else []
        res = subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{sec:.3f}",
                "-i",
                source_str,
                "-frames:v",
                "1",
                *vf_args,
                "-f",
                "image2pipe",
                "-vcodec",
                "png",
                "-",
            ],
            capture_output=True,
        )
        if res.returncode == 0 and res.stdout:
            with Image.open(io.BytesIO(res.stdout)) as decoded:
                img = decoded.convert("RGB")
            return _fit_thumbnail(img, size) if size else img
    return None


def grab_frame_at(
    source: Path, sec: float, size: tuple[int, int] | None = (240, 135)
):
    """Extract a fast RGB PIL thumbnail from `source` at `sec` seconds."""
    if not source.exists() or Image is None:
        return None
    try:
        resolved = source.resolve()
        mtime_ns = resolved.stat().st_mtime_ns
    except OSError:
        return None
    centisec = max(0, int(round(float(sec) * 100)))
    cached = _cached_frame_grab(str(resolved), mtime_ns, centisec, size)
    return cached.copy() if cached is not None else None


def stop_clip_preview(handle: PreviewHandle | None) -> None:
    """Terminate an active ffplay / preview subprocess cleanly."""
    if handle is None:
        return
    proc = handle.proc
    if proc is not None and proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            try:
                proc.terminate()
            except OSError:
                pass
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                try:
                    proc.kill()
                except OSError:
                    pass
    if handle.temp_path is not None and handle.mode == "ffplay":
        handle.temp_path.unlink(missing_ok=True)


def launch_clip_preview(
    source: Path,
    start_sec: float,
    end_sec: float,
    workspace: Path | None = None,
    title: str = "Auto-Clipper Segment Preview",
) -> PreviewHandle:
    """Launch instant audio+video segment preview with ffplay (or fast ultrafast snippet + xdg-open fallback)."""
    if not source.exists():
        raise FileNotFoundError(f"Source video not found: {source}")
    t0 = max(0.0, float(start_sec))
    dur = max(0.2, float(end_sec) - t0)

    if shutil.which("ffplay"):
        cmd = [
            "ffplay",
            "-hide_banner",
            "-loglevel",
            "error",
            "-autoexit",
            "-window_title",
            f"{title}  [{clip_finder.fmt_time(t0)} -> {clip_finder.fmt_time(t0 + dur)}]",
            "-x",
            "960",
            "-y",
            "540",
            "-ss",
            f"{t0:.3f}",
            "-t",
            f"{dur:.3f}",
            str(source),
        ]
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return PreviewHandle(proc=proc, temp_path=None, mode="ffplay")

    if shutil.which("ffmpeg") and shutil.which("xdg-open"):
        target_dir = workspace if (workspace is not None and workspace.is_dir()) else source.parent
        snippet = target_dir / PREVIEW_SNIPPET_FILENAME
        snippet.unlink(missing_ok=True)
        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-ss",
            f"{t0:.3f}",
            "-t",
            f"{dur:.3f}",
            "-i",
            str(source),
            "-vf",
            "scale=-2:720",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "26",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            str(snippet),
        ]
        res = subprocess.run(cmd)
        if res.returncode != 0 or not snippet.exists():
            snippet.unlink(missing_ok=True)
            raise RuntimeError("Failed to encode preview snippet with ffmpeg")
        proc = subprocess.Popen(
            ["xdg-open", str(snippet)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return PreviewHandle(proc=proc, temp_path=snippet, mode="xdg-open")

    raise RuntimeError("Neither 'ffplay' nor 'ffmpeg + xdg-open' is available in PATH")
