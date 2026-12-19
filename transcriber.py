"""Step 2: local English transcription with faster-whisper (word-level timestamps).

Model notes (set in config.json -> whisper.model):
  - "large-v3-turbo": default; best accuracy/speed trade-off, fits easily in 6 GB VRAM with int8_float16.
  - "medium.en":      fast English-only alternative (~2x faster, slightly less accurate).
"""
import ctypes
import glob
import importlib.util
import json
import os
from pathlib import Path


def hms(seconds: float) -> str:
    s = int(max(0, seconds))
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def _cuda_available() -> bool:
    try:
        import ctranslate2
        return ctranslate2.get_cuda_device_count() > 0
    except Exception:
        return False


def _preload_cuda_libs() -> None:
    """Load the pip-installed cuBLAS/cuDNN libraries so CTranslate2 finds them without LD_LIBRARY_PATH."""
    for package, pattern in (("nvidia.cublas", "libcublas*.so.*"), ("nvidia.cudnn", "libcudnn*.so.*")):
        try:
            spec = importlib.util.find_spec(package)
        except ModuleNotFoundError:
            continue
        if spec is None or not spec.submodule_search_locations:
            continue
        for base in spec.submodule_search_locations:
            for lib in sorted(glob.glob(os.path.join(base, "lib", pattern))):
                try:
                    ctypes.CDLL(lib, mode=ctypes.RTLD_GLOBAL)
                except OSError:
                    pass


def resolve_whisper_model(model_name: str, lang: str) -> tuple[str, bool]:
    """Strip the English-only '.en' suffix when transcribing non-English languages."""
    model = (model_name or "").strip()
    norm_lang = (lang or "en").strip().lower()
    if norm_lang not in ("en", "english") and model.endswith(".en") and len(model) > 3:
        return model[:-3], True
    return model, False


def _run(audio: Path, cfg: dict, lang: str, device: str, compute_type: str):
    from faster_whisper import WhisperModel

    raw_model = str(cfg["model"])
    model_name, switched = resolve_whisper_model(raw_model, lang)
    if switched:
        print(
            f"[transcribe] model '{raw_model}' is English-only; "
            f"automatically switching to multilingual '{model_name}' for lang='{lang}'"
        )

    print(f"[transcribe] loading {model_name} on {device} ({compute_type})")
    model = WhisperModel(model_name, device=device, compute_type=compute_type)
    segments, info = model.transcribe(
        str(audio),
        language=lang,  # fixed language: no auto-detection pass
        beam_size=cfg.get("beam_size", 5),
        word_timestamps=True,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": cfg.get("vad_min_silence_ms", 500)},
        condition_on_previous_text=False,  # prevents repetition loops on multi-hour VODs
    )

    total = max(info.duration, 1.0)
    words, lines = [], []
    for seg in segments:  # lazy generator: GPU errors surface here, not at load time
        text = seg.text.strip()
        if not text:
            continue
        lines.append(f"[{hms(seg.start)} - {hms(seg.end)}] {text}")
        for w in seg.words or []:
            token = w.word.strip()
            if token:
                words.append({"word": token, "start": round(w.start, 3), "end": round(w.end, 3)})
        pct = min(100.0, seg.end / total * 100)
        print(f"\r[transcribe] {pct:5.1f}%  ({hms(seg.end)} / {hms(total)})", end="", flush=True)
    print()
    return words, lines


def transcribe(workspace: Path, cfg: dict, lang: str | None = None, force: bool = False) -> tuple[Path, Path]:
    words_path = workspace / "words.json"
    transcript_path = workspace / "transcript.txt"
    if words_path.exists() and transcript_path.exists() and not force:
        print("[transcribe] words.json and transcript.txt already exist, skipping (use --force to redo)")
        return words_path, transcript_path

    audio = workspace / "audio.wav"
    if not audio.exists():
        raise FileNotFoundError(f"{audio} not found - run the download step first")

    lang = lang or cfg.get("language", "en")
    attempts = []
    if _cuda_available():
        _preload_cuda_libs()
        attempts.append(("cuda", "int8_float16"))
    attempts.append(("cpu", "int8"))

    words, lines = [], []
    for device, compute_type in attempts:
        try:
            words, lines = _run(audio, cfg, lang, device, compute_type)
            break
        except Exception as exc:
            if (device, compute_type) == attempts[-1]:
                raise
            print(f"\n[transcribe] {device} failed ({exc}); falling back to CPU")

    if not words:
        raise RuntimeError("No speech detected in audio.wav")

    words_path.write_text(json.dumps(words, ensure_ascii=False), encoding="utf-8")
    transcript_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"[transcribe] {len(words)} words, {len(lines)} lines -> {words_path.name}, {transcript_path.name}")
    return words_path, transcript_path