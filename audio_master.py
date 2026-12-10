"""Broadcast-grade audio post-processing and frame-accurate internal silence jump-cutting.

Features:
  1. Two-pass EBU R128 loudness normalization (loudnorm) targeting social short-form loudness
     (-14 LUFS, -1.5 dBTP, LRA 11) with optional gentle low-end highpass rumble filtering.
  2. Optional internal dead-silence jump-cutting backed by a single TimelineMap shared between
     FFmpeg video/audio trim+concat and .ass subtitle word remapping, keeping A/V and captions
     frame-accurate with zero drift and zero clicks (per-segment short afade, never acrossfade).
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
import subprocess

FFMPEG_BIN = "ffmpeg"
FFPROBE_BIN = "ffprobe"
TARGET_SAMPLE_RATE = 48000

DEFAULT_AUDIO_CFG: dict = {
    "normalize": True,
    "target_lufs": -14.0,
    "true_peak_db": -1.5,
    "lra": 11.0,
    "two_pass_loudnorm": True,
    "highpass_hz": 75,
    "cut_silences": False,
    "silence_threshold_db": -35.0,
    "min_silence_seconds": 0.65,
    "silence_pad_seconds": 0.12,
    "cut_fade_ms": 12,
}

_SILENCE_START_RE = re.compile(r"silence_start:\s*([-+]?\d+(?:\.\d+)?)")
_SILENCE_END_RE = re.compile(r"silence_end:\s*([-+]?\d+(?:\.\d+)?)")
_LOUDNORM_JSON_RE = re.compile(r"\{[^{}]*\"input_i\"[^{}]*\}", re.DOTALL)


@dataclass(frozen=True)
class KeepSegment:
    """One retained interval in clip-relative seconds mapped onto the output timeline."""

    src_start: float
    src_end: float
    out_start: float
    out_end: float

    @property
    def duration(self) -> float:
        return max(0.0, self.src_end - self.src_start)


@dataclass
class TimelineMap:
    """Single source of truth mapping original clip [clip_start, clip_end] onto the output timeline."""

    clip_start: float
    clip_end: float
    segments: list[KeepSegment]

    @property
    def source_duration(self) -> float:
        return max(0.0, self.clip_end - self.clip_start)

    @property
    def output_duration(self) -> float:
        if not self.segments:
            return 0.0
        return self.segments[-1].out_end

    @property
    def removed_seconds(self) -> float:
        return max(0.0, self.source_duration - self.output_duration)

    @property
    def is_cut(self) -> bool:
        return len(self.segments) > 1 or self.removed_seconds > 1e-3

    @classmethod
    def identity(cls, clip_start: float, clip_end: float) -> TimelineMap:
        dur = max(0.0, float(clip_end) - float(clip_start))
        seg = KeepSegment(src_start=0.0, src_end=dur, out_start=0.0, out_end=dur)
        return cls(clip_start=float(clip_start), clip_end=float(clip_end), segments=[seg])

    @classmethod
    def from_keep_intervals(
        cls, clip_start: float, clip_end: float, intervals: list[tuple[float, float]]
    ) -> TimelineMap:
        dur = max(0.0, float(clip_end) - float(clip_start))
        if not intervals:
            return cls.identity(clip_start, clip_end)
        segs: list[KeepSegment] = []
        cursor = 0.0
        for raw_s, raw_e in intervals:
            s = max(0.0, min(dur, float(raw_s)))
            e = max(s, min(dur, float(raw_e)))
            if e - s <= 1e-4:
                continue
            out_s = cursor
            out_e = cursor + (e - s)
            segs.append(KeepSegment(src_start=s, src_end=e, out_start=out_s, out_end=out_e))
            cursor = out_e
        if not segs:
            return cls.identity(clip_start, clip_end)
        return cls(clip_start=float(clip_start), clip_end=float(clip_end), segments=segs)

    def map_rel_time(self, rel_t: float) -> float:
        """Map a clip-relative timestamp [0, source_duration] onto [0, output_duration]."""
        t = max(0.0, min(self.source_duration, float(rel_t)))
        for seg in self.segments:
            if t <= seg.src_start:
                return seg.out_start
            if t <= seg.src_end:
                return seg.out_start + (t - seg.src_start)
        return self.output_duration

    def map_word_interval(self, abs_start: float, abs_end: float) -> tuple[float, float] | None:
        """Map an absolute word [abs_start, abs_end] into output-relative seconds, or None if cut out."""
        rel_s = max(0.0, float(abs_start) - self.clip_start)
        rel_e = min(self.source_duration, float(abs_end) - self.clip_start)
        if rel_e <= 0.0 or rel_s >= self.source_duration:
            return None
        if rel_e <= rel_s:
            rel_e = min(self.source_duration, rel_s + 0.02)

        if not self.is_cut:
            return rel_s, max(rel_e, rel_s + 0.02)

        mapped_start: float | None = None
        mapped_end: float | None = None
        for seg in self.segments:
            ov_s = max(rel_s, seg.src_start)
            ov_e = min(rel_e, seg.src_end)
            if ov_e > ov_s + 1e-5:
                os_t = seg.out_start + (ov_s - seg.src_start)
                oe_t = seg.out_start + (ov_e - seg.src_start)
                if mapped_start is None:
                    mapped_start = os_t
                mapped_end = oe_t
        if mapped_start is None or mapped_end is None:
            return None
        return mapped_start, max(mapped_end, mapped_start + 0.02)


@dataclass(frozen=True)
class LoudnormStats:
    input_i: float
    input_tp: float
    input_lra: float
    input_thresh: float
    target_offset: float


# ----------------------------------------------------------------------------- config & media probing
def audio_cfg(cfg: dict) -> dict:
    """Return merged audio mastering configuration with safe defaults."""
    merged = dict(DEFAULT_AUDIO_CFG)
    raw = cfg.get("audio")
    if isinstance(raw, dict):
        merged.update(raw)
    return merged


def _parse_rate(rate_str: str) -> float | None:
    text = str(rate_str or "").strip()
    if not text or text == "0/0":
        return None
    try:
        if "/" in text:
            num, den = text.split("/", 1)
            d = float(den)
            return float(num) / d if d > 0 else None
        val = float(text)
        return val if val > 0 else None
    except ValueError:
        return None


def probe_media_audio_fps(source: Path) -> tuple[bool, float]:
    """Return (has_audio_stream, video_fps) for `source` via ffprobe."""
    cmd = [
        FFPROBE_BIN,
        "-v",
        "error",
        "-show_entries",
        "stream=codec_type,r_frame_rate,avg_frame_rate",
        "-of",
        "json",
        str(source),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        return True, 30.0
    try:
        streams = json.loads(res.stdout).get("streams", [])
    except ValueError:
        return True, 30.0

    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    fps = 30.0
    for s in streams:
        if s.get("codec_type") == "video":
            cand = _parse_rate(s.get("avg_frame_rate")) or _parse_rate(s.get("r_frame_rate"))
            if cand and 1.0 <= cand <= 240.0:
                fps = cand
            break
    return has_audio, fps


def probe_has_audio(source: Path) -> bool:
    has_audio, _ = probe_media_audio_fps(source)
    return has_audio


# ----------------------------------------------------------------------------- internal dead-silence detection
def detect_silences(
    source: Path,
    start: float,
    duration: float,
    *,
    threshold_db: float = -35.0,
    min_silence: float = 0.65,
    highpass_hz: float = 75.0,
) -> list[tuple[float, float]]:
    """Detect silent spans (clip-relative seconds) inside source[start:start+duration] via FFmpeg silencedetect."""
    if duration <= 0.0:
        return []
    af_parts: list[str] = ["asetpts=PTS-STARTPTS"]
    if highpass_hz and float(highpass_hz) > 0:
        af_parts.append(f"highpass=f={float(highpass_hz):g}")
    af_parts.append(f"silencedetect=noise={float(threshold_db):g}dB:d={max(0.05, float(min_silence)):.3f}")

    cmd = [
        FFMPEG_BIN,
        "-hide_banner",
        "-nostats",
        "-ss",
        f"{max(0.0, float(start)):.3f}",
        "-t",
        f"{float(duration):.3f}",
        "-i",
        str(source),
        "-vn",
        "-af",
        ",".join(af_parts),
        "-f",
        "null",
        "-",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        return []

    spans: list[tuple[float, float]] = []
    cur_start: float | None = None
    for line in res.stderr.splitlines():
        ms = _SILENCE_START_RE.search(line)
        if ms:
            cur_start = max(0.0, min(duration, float(ms.group(1))))
            continue
        me = _SILENCE_END_RE.search(line)
        if me:
            end_t = max(0.0, min(duration, float(me.group(1))))
            s_t = cur_start if cur_start is not None else 0.0
            if end_t > s_t:
                spans.append((s_t, end_t))
            cur_start = None
    if cur_start is not None and duration > cur_start:
        spans.append((cur_start, duration))
    return spans


def _subtract_intervals(
    base: list[tuple[float, float]], subtract: list[tuple[float, float]]
) -> list[tuple[float, float]]:
    """Subtract sorted/unsorted intervals in `subtract` from `base`."""
    if not base or not subtract:
        return list(base)
    sub_sorted = sorted((s, e) for s, e in subtract if e > s)
    out: list[tuple[float, float]] = []
    for bs, be in base:
        pieces = [(bs, be)]
        for ss, se in sub_sorted:
            next_pieces: list[tuple[float, float]] = []
            for ps, pe in pieces:
                if se <= ps or ss >= pe:
                    next_pieces.append((ps, pe))
                else:
                    if ss > ps:
                        next_pieces.append((ps, ss))
                    if se < pe:
                        next_pieces.append((se, pe))
            pieces = next_pieces
            if not pieces:
                break
        out.extend(pieces)
    return out


def _quantize_frame(t: float, fps: float | None, duration: float) -> float:
    clamped = max(0.0, min(duration, t))
    if not fps or fps <= 0.0:
        return round(clamped, 6)
    return max(0.0, min(duration, round(clamped * fps) / fps))


def compute_keep_intervals(
    duration: float,
    silences: list[tuple[float, float]],
    *,
    min_silence: float = 0.65,
    pad: float = 0.12,
    fps: float | None = None,
    word_spans: list[tuple[float, float]] | None = None,
    min_segment_seconds: float = 0.15,
) -> list[tuple[float, float]]:
    """Compute frame-aligned keep intervals removing only internal dead silences while protecting speech."""
    if duration <= 0.0 or not silences:
        return [(0.0, max(0.0, duration))]

    eff_pad = max(0.0, float(pad))
    min_cut = max(0.15, float(min_silence) - 2.0 * eff_pad)
    edge_guard = 0.05

    # 1. Select strictly internal silences and pad inward so speech attacks/decays stay natural
    raw_cuts: list[tuple[float, float]] = []
    for s_start, s_end in sorted(silences):
        if s_end - s_start < min_silence - 1e-6:
            continue
        # Only remove internal pauses; never trim leading/trailing clip boundaries
        if s_start <= edge_guard or s_end >= duration - edge_guard:
            continue
        cs = s_start + eff_pad
        ce = s_end - eff_pad
        if ce - cs >= min_cut:
            raw_cuts.append((cs, ce))

    if not raw_cuts:
        return [(0.0, duration)]

    # 2. Protect any spoken Whisper word spans from being sliced
    if word_spans:
        protected = [(max(0.0, ws - 0.04), min(duration, we + 0.04)) for ws, we in word_spans if we > ws]
        raw_cuts = _subtract_intervals(raw_cuts, protected)

    # 3. Quantize cut edges to exact video frame boundaries and merge overlapping cuts
    q_cuts: list[tuple[float, float]] = []
    for cs, ce in sorted(raw_cuts):
        qs = _quantize_frame(cs, fps, duration)
        qe = _quantize_frame(ce, fps, duration)
        if qs <= edge_guard or qe >= duration - edge_guard:
            continue
        if qe - qs < min_cut:
            continue
        if q_cuts and qs <= q_cuts[-1][1] + min_segment_seconds:
            q_cuts[-1] = (q_cuts[-1][0], max(q_cuts[-1][1], qe))
        else:
            q_cuts.append((qs, qe))

    if not q_cuts:
        return [(0.0, duration)]

    # 4. Invert cuts into contiguous keep intervals covering [0.0, duration]
    keeps: list[tuple[float, float]] = []
    cursor = 0.0
    for cs, ce in q_cuts:
        if cs - cursor >= min_segment_seconds:
            keeps.append((cursor, cs))
            cursor = ce
        else:
            # Skip cuts that would leave an ultra-short flash segment before them
            continue
    if duration - cursor >= min_segment_seconds:
        keeps.append((cursor, duration))
    elif keeps:
        keeps[-1] = (keeps[-1][0], duration)
    else:
        return [(0.0, duration)]

    # Guard: never collapse an entire clip down to an unusable stub
    total_kept = sum(e - s for s, e in keeps)
    if total_kept < min(1.0, duration * 0.25):
        return [(0.0, duration)]
    return keeps


def plan_clip_timeline(
    source: Path,
    t0: float,
    t1: float,
    cfg: dict,
    *,
    words: list[dict] | None = None,
) -> TimelineMap:
    """Build the clip's TimelineMap (identity when cut_silences=False, or frame-aligned silence jump-cuts)."""
    acfg = audio_cfg(cfg)
    if not bool(acfg.get("cut_silences", False)):
        return TimelineMap.identity(t0, t1)

    has_audio, fps = probe_media_audio_fps(source)
    if not has_audio:
        return TimelineMap.identity(t0, t1)

    dur = max(0.0, float(t1) - float(t0))
    if dur <= 1.0:
        return TimelineMap.identity(t0, t1)

    thresh = float(acfg.get("silence_threshold_db", -35.0))
    min_sil = float(acfg.get("min_silence_seconds", 0.65))
    pad = float(acfg.get("silence_pad_seconds", 0.12))
    hp = float(acfg.get("highpass_hz", 75))

    silences = detect_silences(
        source, t0, dur, threshold_db=thresh, min_silence=min_sil, highpass_hz=hp
    )
    word_spans: list[tuple[float, float]] | None = None
    if words:
        word_spans = [
            (max(0.0, float(w["start"]) - t0), min(dur, float(w["end"]) - t0))
            for w in words
            if float(w["end"]) > t0 and float(w["start"]) < t1
        ]

    keeps = compute_keep_intervals(
        dur, silences, min_silence=min_sil, pad=pad, fps=fps, word_spans=word_spans
    )
    tmap = TimelineMap.from_keep_intervals(t0, t1, keeps)
    if tmap.is_cut:
        print(
            f"[audio] jump-cut: keeping {len(tmap.segments)} segment(s) "
            f"({tmap.source_duration:.2f}s -> {tmap.output_duration:.2f}s, "
            f"removed {tmap.removed_seconds:.2f}s of dead silence @ {fps:.2f} fps)"
        )
    else:
        print(f"[audio] jump-cut: no internal dead silences >= {min_sil:.2f}s found; keeping full {dur:.2f}s clip")
    return tmap


# ----------------------------------------------------------------------------- jump-cut FFmpeg filtergraphs
def _segment_audio_chain(seg: KeepSegment, idx: int, total: int, fade_ms: float) -> str:
    """Exact atrim + asetpts + short click-free afade (in/out) ONLY at internal cut boundaries."""
    parts = [f"atrim=start={seg.src_start:.6f}:end={seg.src_end:.6f}", "asetpts=PTS-STARTPTS"]
    dur = seg.duration
    fade_s = min(max(0.0, float(fade_ms)) / 1000.0, dur * 0.25)
    if fade_s >= 0.001:
        if idx > 0:
            parts.append(f"afade=t=in:st=0:d={fade_s:.4f}")
        if idx < total - 1:
            fade_out_st = max(0.0, dur - fade_s)
            parts.append(f"afade=t=out:st={fade_out_st:.4f}:d={fade_s:.4f}")
    return ",".join(parts)


def build_jumpcut_av_filtergraph(
    timeline: TimelineMap,
    *,
    cut_fade_ms: float = 12.0,
    v_in: str = "0:v",
    a_in: str = "0:a",
    v_out: str = "vcut",
    a_out: str = "acut",
) -> str:
    """Build exact synchronized video+audio trim/atrim/afade/concat filtergraph (zero acrossfade drift)."""
    segs = timeline.segments
    k_len = len(segs)
    if k_len <= 1:
        s0 = segs[0] if segs else KeepSegment(0.0, timeline.source_duration, 0.0, timeline.source_duration)
        return (
            f"[{v_in}]setpts=PTS-STARTPTS,trim=start={s0.src_start:.6f}:end={s0.src_end:.6f},setpts=PTS-STARTPTS[{v_out}];"
            f"[{a_in}]asetpts=PTS-STARTPTS,atrim=start={s0.src_start:.6f}:end={s0.src_end:.6f},asetpts=PTS-STARTPTS[{a_out}]"
        )

    v_splits = "".join(f"[vs{i}]" for i in range(k_len))
    a_splits = "".join(f"[as{i}]" for i in range(k_len))
    clauses = [
        f"[{v_in}]setpts=PTS-STARTPTS,split={k_len}{v_splits}",
        f"[{a_in}]asetpts=PTS-STARTPTS,asplit={k_len}{a_splits}",
    ]
    concat_inputs: list[str] = []
    for i, seg in enumerate(segs):
        clauses.append(
            f"[vs{i}]trim=start={seg.src_start:.6f}:end={seg.src_end:.6f},setpts=PTS-STARTPTS[vseg{i}]"
        )
        a_chain = _segment_audio_chain(seg, i, k_len, cut_fade_ms)
        clauses.append(f"[as{i}]{a_chain}[aseg{i}]")
        concat_inputs.append(f"[vseg{i}][aseg{i}]")
    clauses.append(f"{''.join(concat_inputs)}concat=n={k_len}:v=1:a=1[{v_out}][{a_out}]")
    return ";".join(clauses)


def build_jumpcut_audio_filtergraph(
    timeline: TimelineMap,
    *,
    cut_fade_ms: float = 12.0,
    a_in: str = "0:a",
    a_out: str = "acut",
) -> str:
    """Audio-only trim/afade/concat filtergraph used for Pass 1 loudnorm measurement on post-cut audio."""
    segs = timeline.segments
    k_len = len(segs)
    if k_len <= 1:
        s0 = segs[0] if segs else KeepSegment(0.0, timeline.source_duration, 0.0, timeline.source_duration)
        return f"[{a_in}]asetpts=PTS-STARTPTS,atrim=start={s0.src_start:.6f}:end={s0.src_end:.6f},asetpts=PTS-STARTPTS[{a_out}]"

    a_splits = "".join(f"[as{i}]" for i in range(k_len))
    clauses = [f"[{a_in}]asetpts=PTS-STARTPTS,asplit={k_len}{a_splits}"]
    concat_inputs: list[str] = []
    for i, seg in enumerate(segs):
        a_chain = _segment_audio_chain(seg, i, k_len, cut_fade_ms)
        clauses.append(f"[as{i}]{a_chain}[aseg{i}]")
        concat_inputs.append(f"[aseg{i}]")
    clauses.append(f"{''.join(concat_inputs)}concat=n={k_len}:v=0:a=1[{a_out}]")
    return ";".join(clauses)


# ----------------------------------------------------------------------------- two-pass EBU R128 loudnorm
def parse_loudnorm_stats(stderr_text: str) -> LoudnormStats | None:
    """Extract validated finite EBU R128 measurements from FFmpeg loudnorm JSON output."""
    matches = _LOUDNORM_JSON_RE.findall(stderr_text or "")
    if not matches:
        return None
    try:
        data = json.loads(matches[-1])
        stats = LoudnormStats(
            input_i=float(data["input_i"]),
            input_tp=float(data["input_tp"]),
            input_lra=float(data["input_lra"]),
            input_thresh=float(data["input_thresh"]),
            target_offset=float(data["target_offset"]),
        )
    except (ValueError, KeyError, TypeError):
        return None

    vals = (stats.input_i, stats.input_tp, stats.input_lra, stats.input_thresh, stats.target_offset)
    if not all(math.isfinite(v) for v in vals):
        return None
    # Guard against pure digital silence (< -70 LUFS) where linear normalization would amplify noise floor
    if stats.input_i <= -70.0:
        return None
    return stats


def measure_loudnorm(
    source: Path,
    cfg: dict,
    *,
    start: float | None = None,
    duration: float | None = None,
    timeline: TimelineMap | None = None,
) -> LoudnormStats | None:
    """Run Pass 1 EBU R128 loudness analysis (audio-only) on the exact post-cut clip audio."""
    acfg = audio_cfg(cfg)
    target_i = float(acfg.get("target_lufs", -14.0))
    target_tp = float(acfg.get("true_peak_db", -1.5))
    target_lra = float(acfg.get("lra", 11.0))
    hp = float(acfg.get("highpass_hz", 75))
    fade_ms = float(acfg.get("cut_fade_ms", 12))

    measure_chain: list[str] = []
    if hp > 0:
        measure_chain.append(f"highpass=f={hp:g}")
    measure_chain.append(f"loudnorm=I={target_i:g}:TP={target_tp:g}:LRA={target_lra:g}:print_format=json")
    measure_str = ",".join(measure_chain)

    cmd = [FFMPEG_BIN, "-hide_banner", "-nostats"]
    if start is not None:
        cmd.extend(["-ss", f"{max(0.0, float(start)):.3f}"])
    if duration is not None:
        cmd.extend(["-t", f"{max(0.05, float(duration)):.3f}"])
    cmd.extend(["-i", str(source), "-vn"])

    if timeline is not None and timeline.is_cut:
        jc_graph = build_jumpcut_audio_filtergraph(timeline, cut_fade_ms=fade_ms, a_in="0:a:0", a_out="acut")
        cmd.extend(["-filter_complex", f"{jc_graph};[acut]{measure_str}[anull]", "-map", "[anull]"])
    else:
        cmd.extend(["-af", measure_str])

    cmd.extend(["-f", "null", "-"])
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        return None
    return parse_loudnorm_stats(res.stderr)


def build_audio_master_filter(
    source: Path,
    cfg: dict,
    *,
    start: float | None = None,
    duration: float | None = None,
    timeline: TimelineMap | None = None,
    already_cut: bool = False,
) -> str | None:
    """Build the final FFmpeg audio mastering filter chain (highpass + two-pass/one-pass loudnorm + aresample).

    Returns None when normalization and highpass filtering are both disabled or the source has no audio.
    """
    acfg = audio_cfg(cfg)
    want_norm = bool(acfg.get("normalize", True))
    hp = float(acfg.get("highpass_hz", 75))
    if not want_norm and hp <= 0:
        return None
    if not probe_has_audio(source):
        return None

    parts: list[str] = []
    if hp > 0:
        parts.append(f"highpass=f={hp:g}")

    if want_norm:
        target_i = float(acfg.get("target_lufs", -14.0))
        target_tp = float(acfg.get("true_peak_db", -1.5))
        target_lra = float(acfg.get("lra", 11.0))
        two_pass = bool(acfg.get("two_pass_loudnorm", True))

        if two_pass:
            stats = measure_loudnorm(
                source,
                cfg,
                start=start,
                duration=duration,
                timeline=None if already_cut else timeline,
            )
            if stats is not None:
                print(
                    f"[audio] loudnorm pass 1: I={stats.input_i:.1f} LUFS, TP={stats.input_tp:.1f} dBTP, "
                    f"LRA={stats.input_lra:.1f} LU -> targeting {target_i:.1f} LUFS ({target_tp:.1f} dBTP, linear)"
                )
                parts.append(
                    f"loudnorm=I={target_i:g}:TP={target_tp:g}:LRA={target_lra:g}:"
                    f"measured_I={stats.input_i:.2f}:measured_TP={stats.input_tp:.2f}:"
                    f"measured_LRA={stats.input_lra:.2f}:measured_thresh={stats.input_thresh:.2f}:"
                    f"offset={stats.target_offset:.2f}:linear=true:print_format=summary"
                )
                parts.append(f"aresample={TARGET_SAMPLE_RATE}")
            else:
                print("[audio] loudnorm skipped (silent or unmeasurable audio below -70 LUFS)")
        else:
            print(f"[audio] loudnorm single-pass -> targeting {target_i:.1f} LUFS ({target_tp:.1f} dBTP)")
            parts.append(f"loudnorm=I={target_i:g}:TP={target_tp:g}:LRA={target_lra:g}")
            parts.append(f"aresample={TARGET_SAMPLE_RATE}")

    return ",".join(parts) if parts else None
