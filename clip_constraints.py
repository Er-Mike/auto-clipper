"""Custom AI clip instruction helpers: prompt formatting, local keyword extraction, and visual face-duration checks."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

MAX_INSTRUCTION_CHARS = 2000

_FACE_TERMS = r"face\s*cam|facecam|webcam|on\s+camera|in\s+camera|faces?|faccia|volt[oi]|viso|cam"
_DURATION_UNITS = r"seconds?|second[oi]|secs?|s|minutes?|minut[oi]|mins?"
_DURATION_NUM = r"\d+(?:[.,]\d+)?"

_FACE_BEFORE_DUR_RE = re.compile(
    rf"\b(?P<face>{_FACE_TERMS})\b"
    rf"(?P<mid>[^.!?;|\n]{{0,80}}?)"
    rf"(?P<num>{_DURATION_NUM})\s*(?P<unit>{_DURATION_UNITS})\b",
    re.IGNORECASE,
)

_DUR_BEFORE_FACE_RE = re.compile(
    rf"(?P<num>{_DURATION_NUM})\s*(?P<unit>{_DURATION_UNITS})\b"
    rf"(?P<mid>[^.!?;|\n]{{0,45}}?)"
    rf"\b(?P<face>{_FACE_TERMS})\b",
    re.IGNORECASE,
)

_DUR_TO_FACE_CONNECTOR_RE = re.compile(
    r"(?:\b(?:of|with|for|where|showing|featuring|in|on|di|con|in\s+cui|dove|del|della|dello|dell')\b"
    r"|^\s*(?:[:\-–—]\s*)?(?:(?:the|a|an|his|her|their|my|our|your|la|il|lo|l'|un|una|gli|le|su[ao])\s+)?"
    r"(?:[A-Za-zÀ-ÖØ-öø-ÿ]+(?:'s|’s)\s+)?$)",
    re.IGNORECASE,
)

_NEG_BEFORE_FACE_RE = re.compile(
    r"\b(?:no|not|without|never|avoid|exclude|senza|nessun[ao]?|non|evita(?:re)?|esclud\w*)"
    r"(?:\s+(?:a|an|the|any|show(?:ing)?|mostrare|la|il|lo|un|una|alcun[ao]?)){0,2}\s*$",
    re.IGNORECASE,
)

_POSSESSIVE_OWNER_RE = re.compile(
    rf"\b([A-Za-zÀ-ÖØ-öø-ÿ]{{2,}})(?:'s|’s)\s+(?:{_FACE_TERMS})\b",
    re.IGNORECASE,
)

_OF_OWNER_RE = re.compile(
    rf"\b(?:{_FACE_TERMS})\s+(?:of|di)\s+(?:the\s+|il\s+|lo\s+|la\s+)?([A-Za-zÀ-ÖØ-öø-ÿ]{{2,}})\b",
    re.IGNORECASE,
)

_EXPLICIT_IDENTITY_RE = re.compile(
    r"\b(?:specific\s+person|recognize\s+[A-Za-zÀ-ÖØ-öø-ÿ]{2,}|persona\s+specifica|riconosc\w*)\b",
    re.IGNORECASE,
)

_GENERIC_FACE_OWNERS = frozenset({
    "streamer", "creator", "host", "player", "speaker", "person", "someone", "anyone",
    "user", "gamer", "caster", "presenter", "guest", "subject", "author", "youtuber",
    "man", "woman", "guy", "girl", "people", "my", "his", "her", "their", "our", "your",
    "the", "a", "an", "any", "this", "that", "one",
    "la", "il", "lo", "un", "una", "del", "dello", "della", "dei", "degli", "delle",
    "suo", "sua", "mio", "mia", "persona", "giocatore", "ospite", "ragazzo", "ragazza",
    "conduttore", "protagonista", "creatore",
})

_CLAUSE_SPLIT_RE = re.compile(r"(?<!\d)[.!?;|\n]+|(?<!\d),(?!\d)")

_QUOTED_PHRASE_RE = re.compile(r'(?<!\w)["“]([^"”]{2,48})["”](?!\w)')
_WORD_TOKEN_RE = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ0-9]{3,}")

_KEYWORD_STOPWORDS = frozenset({
    # English stopwords + clip-instruction boilerplate
    "the", "and", "for", "with", "that", "this", "from", "have", "has", "had", "are", "was",
    "were", "been", "being", "will", "would", "should", "could", "must", "can", "may", "might",
    "not", "but", "into", "onto", "over", "under", "about", "after", "before", "between",
    "during", "while", "where", "when", "what", "which", "who", "whom", "whose", "why", "how",
    "there", "their", "they", "them", "then", "than", "also", "just", "very", "more", "most",
    "some", "any", "all", "each", "every", "both", "few", "many", "such", "only", "same",
    "clip", "clips", "video", "videos", "moment", "moments", "part", "parts", "scene", "scenes",
    "segment", "segments", "contain", "contains", "containing", "include", "includes", "including",
    "happen", "happens", "happening", "show", "shows", "showing", "shown", "visible", "visibility",
    "present", "presence", "appear", "appears", "appearing", "least", "minimum", "min", "max",
    "second", "seconds", "sec", "secs", "minute", "minutes", "mins", "pick", "select", "find",
    "choose", "keep", "prefer", "focus", "make", "sure", "really", "good", "best", "strong",
    "streamer", "creator", "host", "speaker", "face", "faces", "webcam", "facecam", "camera", "cam",
    "screen", "frame", "audio", "voice", "rule", "rules", "instruction", "instructions",
    # Italian stopwords + clip-instruction boilerplate
    "che", "con", "per", "una", "uno", "gli", "del", "dello", "della", "dei", "degli", "delle",
    "nel", "nello", "nella", "nei", "negli", "nelle", "sul", "sullo", "sulla", "sui", "sugli",
    "sulle", "dal", "dallo", "dalla", "dai", "dagli", "dalle", "tra", "fra", "come", "dove",
    "quando", "quanto", "quale", "quali", "questo", "questa", "questi", "queste", "quello",
    "quella", "quelli", "quelle", "sono", "siano", "essere", "stato", "stata", "stati", "state",
    "deve", "devono", "bisogna", "solo", "soltanto", "oppure", "anche", "molto", "poco", "piu",
    "più", "meno", "tutti", "tutte", "tutto", "tutta", "ogni", "altro", "altra", "altri", "altre",
    "cui", "qui", "non", "senza", "almeno", "minimo", "massimo", "secondo", "secondi", "minuto",
    "minuti", "momento", "momenti", "parte", "parti", "scena", "scene", "contenere", "contiene",
    "contenga", "includere", "include", "includa", "succede", "succeda", "accade", "avviene",
    "mostra", "mostrare", "mostri", "visibile", "visibili", "inquadrato", "inquadrata", "veda",
    "vedere", "vedersi", "faccia", "volto", "volti", "viso", "scegli", "seleziona", "trova", "preferisci", "evita",
})


@dataclass(frozen=True)
class FaceConstraint:
    """Parsed visual requirement for minimum face-visible duration in seconds."""
    min_seconds: float
    identity_requested: bool = False
    matched_text: str = ""


def clean_instructions(text: str | None) -> str:
    """Normalize line endings, drop null bytes, cap length, and strip surrounding whitespace."""
    if not text:
        return ""
    cleaned = str(text).replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "").strip()
    if len(cleaned) > MAX_INSTRUCTION_CHARS:
        cleaned = cleaned[:MAX_INSTRUCTION_CHARS].strip()
    return cleaned


def instructions_hash(text: str | None) -> str:
    """Stable short hash for cache invalidation (returns '' when instructions are empty)."""
    cleaned = clean_instructions(text)
    if not cleaned:
        return ""
    normalized = "\n".join(" ".join(line.split()) for line in cleaned.splitlines() if line.strip())
    if not normalized:
        return ""
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def format_prompt_instructions(ai_instructions: str | None, *, count_mode: str = "auto") -> str:
    """Build the high-priority custom instructions block for LLM clip selection prompts."""
    cleaned = clean_instructions(ai_instructions)
    if not cleaned:
        return ""
    if count_mode == "auto":
        filter_rule = (
            "- If a candidate moment does NOT satisfy an explicit user requirement (for example "
            '"must contain moments where X happens"), score it much lower or omit it completely '
            "(returning 0 clips is better than returning clips that violate the user's rule)."
        )
    else:
        filter_rule = (
            "- Rank moments that satisfy the user's requirements highest. If a candidate does NOT "
            "satisfy an explicit user requirement, score it much lower (e.g. 1-3) and only include "
            "it as a last-resort fallback if fewer matching moments exist to fill the fixed target count."
        )
    return (
        "\nUSER CUSTOM INSTRUCTIONS (HIGHEST PRIORITY)\n"
        "The user provided explicit rules for selecting clips. Note that these instructions may be written "
        "in Italian or English (even if the transcript is in another language) — understand and follow them "
        "strictly with higher priority than the general viral heuristics below (while still obeying duration, "
        "non-overlap, and exact timestamp rules):\n"
        f'"""\n{cleaned}\n"""\n'
        "- Strictly prioritize moments that satisfy the user's instructions (specific events, topics, "
        "reactions, exclusions, or pacing).\n"
        f"{filter_rule}\n"
        "- If the user's instructions include frame-level visual checks you cannot observe from transcript text "
        "alone (such as face/webcam visibility duration), judge only the content/dialogue rules here and let "
        "the downstream local visual verifier enforce frame checks.\n"
    )


def format_hybrid_instructions(ai_instructions: str | None, *, count_mode: str = "auto") -> str:
    """Build the high-priority custom instructions block for hybrid LLM refinement & re-scoring."""
    cleaned = clean_instructions(ai_instructions)
    if not cleaned:
        return ""
    mode_note = (
        "In auto count mode, moments that violate an explicit content/event requirement should be scored low "
        "(1-3) so they are filtered out."
        if count_mode == "auto"
        else "In fixed count mode, score moments that satisfy the user's instructions high and score "
             "non-matching moments much lower (1-3) so matching clips rank first."
    )
    return (
        "\nUSER CUSTOM INSTRUCTIONS (HIGHEST PRIORITY)\n"
        "The user provided explicit rules for clip selection (which may be written in Italian or English, "
        "even if the transcript is in another language — understand and follow them strictly):\n"
        f'"""\n{cleaned}\n"""\n'
        "- Tailor title, hook, cover, post_title, description, and hashtags to spotlight how this clip fits "
        "the user's instructions when relevant.\n"
        f"- Set \"score\" (integer 1-10) reflecting BOTH viral appeal AND adherence to the user's instructions. "
        f"{mode_note}\n"
        "- Do NOT penalize a clip for frame-level visual rules you cannot see in text (such as face/webcam "
        "visibility duration); those are checked locally on video frames.\n"
    )


def _to_seconds(num_str: str, unit: str) -> float:
    val = float(num_str.replace(",", "."))
    u = unit.strip().lower()
    if u.startswith("min"):
        return val * 60.0
    return val


def _has_identity_request(clause: str) -> bool:
    for m in _POSSESSIVE_OWNER_RE.finditer(clause):
        owner = m.group(1).strip().lower()
        if owner not in _GENERIC_FACE_OWNERS:
            return True
    for m in _OF_OWNER_RE.finditer(clause):
        owner = m.group(1).strip().lower()
        if owner not in _GENERIC_FACE_OWNERS:
            return True
    return bool(_EXPLICIT_IDENTITY_RE.search(clause))


def parse_face_duration_constraint(ai_instructions: str | None) -> FaceConstraint | None:
    """Extract a minimum face-visible duration requirement from EN/IT natural language instructions."""
    cleaned = clean_instructions(ai_instructions)
    if not cleaned:
        return None
    cleaned = re.sub(r"\.{2,3}|…", " ", cleaned)

    best: FaceConstraint | None = None
    for clause in _CLAUSE_SPLIT_RE.split(cleaned):
        clause = clause.strip()
        if not clause:
            continue

        matches: list[tuple[re.Match[str], bool]] = []
        for m in _FACE_BEFORE_DUR_RE.finditer(clause):
            matches.append((m, False))
        for m in _DUR_BEFORE_FACE_RE.finditer(clause):
            if _DUR_TO_FACE_CONNECTOR_RE.search(m.group("mid")):
                matches.append((m, True))

        for m, _dur_first in matches:
            face_start = m.start("face")
            prefix = clause[max(0, face_start - 32):face_start]
            if _NEG_BEFORE_FACE_RE.search(prefix):
                continue
            try:
                secs = _to_seconds(m.group("num"), m.group("unit"))
            except ValueError:
                continue
            if secs <= 0.0:
                continue
            candidate = FaceConstraint(
                min_seconds=round(secs, 2),
                identity_requested=_has_identity_request(clause),
                matched_text=m.group(0),
            )
            if best is None or candidate.min_seconds > best.min_seconds:
                best = candidate
            elif candidate.min_seconds == best.min_seconds and candidate.identity_requested and not best.identity_requested:
                best = candidate

    return best


def parse_min_face_seconds(text: str | None) -> float:
    """Parse minimum face-visible seconds from EN/IT instructions (returns 0.0 if none found)."""
    parsed = parse_face_duration_constraint(text)
    return float(parsed.min_seconds) if parsed is not None else 0.0


def effective_min_face_seconds(
    explicit_min_face_seconds: float | int | None,
    ai_instructions: str | None = "",
) -> float:
    """Return max(explicit_min_face_seconds, parse_min_face_seconds(ai_instructions))."""
    try:
        explicit = max(0.0, float(explicit_min_face_seconds or 0.0))
    except (TypeError, ValueError):
        explicit = 0.0
    parsed = parse_min_face_seconds(ai_instructions)
    return round(max(explicit, parsed), 2)


def extract_instruction_keywords(ai_instructions: str | None, *, limit: int = 12) -> list[str]:
    """Extract lightweight content keywords/phrases for local auto-mode boosting (ignores visual face clauses)."""
    cleaned = clean_instructions(ai_instructions)
    if not cleaned:
        return []

    residual = re.sub(r"\.{2,3}|…", " ", cleaned)
    residual = _FACE_BEFORE_DUR_RE.sub(" ", residual)
    residual = _DUR_BEFORE_FACE_RE.sub(" ", residual)

    keywords: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        norm = " ".join(tok.strip().lower().split())
        if not norm or norm in seen or norm in _KEYWORD_STOPWORDS:
            return
        if len(norm) < 3 or norm.isdigit():
            return
        seen.add(norm)
        keywords.append(norm)

    for m in _QUOTED_PHRASE_RE.finditer(residual):
        phrase = " ".join(m.group(1).strip().lower().split())
        words = [w for w in _WORD_TOKEN_RE.findall(phrase) if w not in _KEYWORD_STOPWORDS]
        if words and len(phrase) >= 3:
            _add(phrase)

    for tok in _WORD_TOKEN_RE.findall(residual):
        _add(tok)
        if len(keywords) >= limit:
            break

    return keywords[:limit]


def _safe_split_cfg(cfg: dict) -> tuple[dict, str | None]:
    import reframer

    reframe_cfg = cfg.get("reframe", {}) if isinstance(cfg, dict) else {}
    smart_face = reframe_cfg.get("smart_face", {}) if isinstance(reframe_cfg, dict) else {}
    smart_split = reframe_cfg.get("smart_split", {}) if isinstance(reframe_cfg, dict) else {}
    scfg = {
        "detect_width": 640,
        "min_confidence": 0.45,
        "model_selection": 1,
        "fullscreen_face_height": 0.22,
        "center_zone": [0.38, 0.62],
        "center_min_face_height": 0.08,
        "corner_region": {"w": 0.38, "h": 0.62},
        "auto_corner_scan": True,
        **smart_face,
        **smart_split,
    }
    hint: str | None = None
    try:
        if isinstance(reframe_cfg.get("split"), dict) and "presets" in reframe_cfg["split"]:
            hint = reframer.hint_corner(cfg, None)
    except Exception:
        hint = None
    return scfg, hint


def measure_face_visible_seconds(
    source_path: Path,
    intervals: list[tuple[float, float]],
    cfg: dict,
    *,
    sample_fps: float = 2.0,
    min_target_seconds: float | None = None,
    early_exit_on_pass: bool = True,
    early_exit_on_impossible: bool = False,
) -> list[float]:
    """Estimate visible face seconds inside each [t0, t1] interval of source_path via OpenCV + MediaPipe."""
    try:
        import cv2
    except ImportError as exc:
        raise RuntimeError("OpenCV is required for visual face-duration checks") from exc

    import reframer

    scfg, hint = _safe_split_cfg(cfg)
    cap = cv2.VideoCapture(str(source_path))
    if not cap.isOpened():
        raise RuntimeError(f"could not open video {source_path} for visual constraint verification")

    results: list[float] = []
    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        if fps <= 0.0 or fps > 240.0:
            fps = 30.0
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        step = max(1, int(round(fps / max(0.5, float(sample_fps)))))
        sample_dt = step / fps

        with reframer._make_detector(scfg) as detector:
            for t0, t1 in intervals:
                dur = max(0.0, float(t1) - float(t0))
                if dur <= 0.0:
                    results.append(0.0)
                    continue
                start_frame = max(0, int(round(float(t0) * fps)))
                end_frame = max(start_frame + 1, int(round(float(t1) * fps)))
                if total_frames > 0:
                    end_frame = min(end_frame, total_frames)

                cap.set(cv2.CAP_PROP_POS_FRAMES, start_frame)
                face_seconds = 0.0
                cur = start_frame
                while cur < end_frame:
                    if (cur - start_frame) % step == 0:
                        ok, frame = cap.read()
                        if not ok or frame is None:
                            break
                        faces = reframer.detect_faces(detector, frame, hint, scfg)
                        if any(f.w >= 0.015 and f.h >= 0.02 for f in faces):
                            face_seconds += sample_dt
                            if (
                                early_exit_on_pass
                                and min_target_seconds is not None
                                and face_seconds >= min_target_seconds
                            ):
                                break
                        if early_exit_on_impossible and min_target_seconds is not None:
                            rem_frames = max(0, end_frame - (cur + 1))
                            rem_samples = rem_frames // step
                            if face_seconds + rem_samples * sample_dt < min_target_seconds:
                                break
                    else:
                        if not cap.grab():
                            break
                    cur += 1

                results.append(min(dur, round(face_seconds, 2)))
    finally:
        cap.release()

    return results


def _enforce_face_duration(
    clips: list[dict],
    source_mp4: Path,
    min_face_seconds: float,
    cfg: dict,
    count_mode: str = "auto",
    *,
    target_refs: list | None = None,
    workspace: Path | None = None,
    max_clips: int | None = None,
    bounds_fn: Callable[[dict, dict], tuple[float, float]] | None = None,
    details: list[str] | None = None,
    sample_fps: float = 2.0,
) -> tuple[list[dict], list[str] | None]:
    threshold = round(max(0.0, float(min_face_seconds or 0.0)), 2)
    if threshold <= 0.0 or not clips:
        return clips, details

    refs_list = list(target_refs) if target_refs else []
    target_names = ", ".join(dict.fromkeys(r.name for r in refs_list)) if refs_list else ""
    label = f"face='{target_names}' >= {threshold:.1f}s" if target_names else f"face >= {threshold:.1f}s"

    source = Path(source_mp4)
    if not source.exists():
        print(f"[find] visual constraint ({label}): skipped because {source.name} was not found")
        return clips, details

    if bounds_fn is None:
        import clip_finder
        bounds_fn = clip_finder.clip_bounds

    intervals = [bounds_fn(c, cfg) for c in clips]
    durations: list[float] | None = None

    if refs_list:
        import face_identity
        try:
            durations = face_identity.measure_target_face_seconds(
                source,
                intervals,
                refs_list,
                workspace if workspace is not None else source.parent,
                cfg,
                sample_fps=sample_fps,
                min_target_seconds=threshold,
                early_exit_on_pass=True,
                early_exit_on_impossible=(count_mode == "auto"),
            )
        except (ImportError, RuntimeError, OSError) as exc:
            print(
                f"[face-id] warning: identity verification failed ({exc}); "
                "falling back to generic face detection"
            )
            label = f"face >= {threshold:.1f}s"
            durations = None

    if durations is None:
        try:
            durations = measure_face_visible_seconds(
                source,
                intervals,
                cfg,
                sample_fps=sample_fps,
                min_target_seconds=threshold,
                early_exit_on_pass=True,
                early_exit_on_impossible=(count_mode == "auto"),
            )
        except (ImportError, RuntimeError, OSError) as exc:
            print(f"[find] warning: visual constraint ({label}) skipped ({exc})")
            return clips, details

    passed_idx: list[int] = []
    failed_idx: list[int] = []
    for idx, secs in enumerate(durations):
        if secs >= threshold - 1e-6:
            passed_idx.append(idx)
        else:
            failed_idx.append(idx)

    total = len(clips)
    kept_count = len(passed_idx)

    if count_mode != "fixed" or (max_clips is not None and kept_count >= max_clips):
        print(f"[find] visual constraint ({label}): kept {kept_count}/{total} clip(s)")
        out_clips = [clips[i] for i in passed_idx]
        out_details = [details[i] for i in passed_idx] if details and len(details) == total else None
        return out_clips, out_details

    # count_mode == "fixed" and fewer than max_clips passed: keep all passing clips first,
    # and heavily penalize failing clips so they only backfill when strictly necessary.
    min_passed_score = min(
        (float(clips[i]["score"]) for i in passed_idx if clips[i].get("score") is not None),
        default=6.0,
    )
    penalized_cap = max(1.0, round(min_passed_score - 0.5, 1))
    out_clips = [clips[i] for i in passed_idx]
    out_details = [details[i] for i in passed_idx] if details and len(details) == total else None

    failed_ordered = sorted(
        failed_idx,
        key=lambda i: (-durations[i], -(float(clips[i].get("score") or 0.0))),
    )
    need = (max_clips - kept_count) if max_clips is not None else len(failed_ordered)
    backfill_idx = failed_ordered[: max(0, need)]
    for i in backfill_idx:
        copy_clip = dict(clips[i])
        base_score = float(copy_clip.get("score") or 5.0)
        copy_clip["score"] = max(1.0, min(penalized_cap, round(base_score * 0.35, 1)))
        out_clips.append(copy_clip)
        if out_details is not None:
            out_details.append(details[i])

    suffix = (
        f" (penalized {len(backfill_idx)} non-matching clip(s) for count_mode=fixed)"
        if backfill_idx
        else ""
    )
    print(f"[find] visual constraint ({label}): kept {kept_count}/{total} clip(s){suffix}")
    return out_clips, out_details


def filter_clips_by_face_duration(
    clips: list[dict],
    source_mp4: Path,
    min_face_seconds: float,
    cfg: dict,
    count_mode: str = "auto",
    *,
    target_refs: list | None = None,
    workspace: Path | None = None,
    max_clips: int | None = None,
    bounds_fn: Callable[[dict, dict], tuple[float, float]] | None = None,
    sample_fps: float = 2.0,
) -> list[dict]:
    """Filter (or heavily penalize in fixed mode) candidate clips failing min_face_seconds."""
    out_clips, _ = _enforce_face_duration(
        clips,
        source_mp4,
        min_face_seconds,
        cfg,
        count_mode=count_mode,
        target_refs=target_refs,
        workspace=workspace,
        max_clips=max_clips,
        bounds_fn=bounds_fn,
        sample_fps=sample_fps,
    )
    return out_clips


def apply_visual_constraints(
    clips: list[dict],
    workspace: Path,
    cfg: dict,
    ai_instructions: str | None,
    *,
    min_face_seconds: float = 0.0,
    target_refs: list | None = None,
    count_mode: str = "auto",
    max_clips: int | None = None,
    bounds_fn: Callable[[dict, dict], tuple[float, float]] | None = None,
    details: list[str] | None = None,
    sample_fps: float = 2.0,
) -> tuple[list[dict], list[str] | None]:
    """Enforce visual face-duration constraints from explicit min_face_seconds, target_refs, and/or ai_instructions."""
    constraint = parse_face_duration_constraint(ai_instructions)
    threshold = effective_min_face_seconds(min_face_seconds, ai_instructions)
    if threshold <= 0.0 or not clips:
        return clips, details

    if not target_refs and constraint is not None and constraint.identity_requested:
        print(
            "[find] note: no saved reference photo matched for the named person; "
            f"verifying generic face presence (>= {threshold:.1f}s) instead "
            "(add a Reference Photo in Advanced & Audio or pass --face-ref)"
        )

    return _enforce_face_duration(
        clips,
        workspace / "source.mp4",
        threshold,
        cfg,
        count_mode=count_mode,
        target_refs=target_refs,
        workspace=workspace,
        max_clips=max_clips,
        bounds_fn=bounds_fn,
        details=details,
        sample_fps=sample_fps,
    )
