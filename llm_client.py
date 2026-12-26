"""Unified local + cloud LLM client for auto-clipper (Ollama, Gemini, Groq, OpenAI-compatible).

Uses only Python stdlib + `requests` (zero extra SDK dependencies).
API keys are loaded from environment variables first, then `workspace/llm_keys.json` (permissions 0600),
and are NEVER stored in `config.json` or printed to logs.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import time
from urllib.parse import urlparse

import requests

KEYS_FILENAME = "llm_keys.json"
PROVIDERS = ("ollama", "gemini", "groq", "openai_compat")
CLOUD_PROVIDERS = ("gemini", "groq", "openai_compat")
PROVIDER_CHOICES = ("auto", "gemini", "groq", "openai_compat", "ollama")

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
GROQ_API_BASE = "https://api.groq.com/openai/v1"
DEFAULT_OPENAI_BASE = "https://api.openai.com/v1"
DEFAULT_OLLAMA_URL = "http://localhost:11434/api/generate"

DEFAULT_LLM_CFG: dict = {
    "provider": "auto",
    "gemini_model": "gemini-2.5-flash",
    "groq_model": "llama-3.3-70b-versatile",
    "openai_base_url": DEFAULT_OPENAI_BASE,
    "openai_model": "gpt-4o-mini",
    "temperature": 0.3,
    "timeout_seconds": 60,
    "max_retries": 2,
    "chunk_minutes": 20,
    "use_for_social_copy": True,
}

_PROVIDER_ENV_MAP: dict[str, tuple[str, ...]] = {
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "groq": ("GROQ_API_KEY",),
    "openai_compat": ("OPENAI_API_KEY",),
}
_GENERIC_ENV_VAR = "LLM_API_KEY"

_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
_EMBED_MODEL_RE = re.compile(r"(?:embed|bge-|nomic-embed|mxbai-embed|minilm|arctic-embed|e5-)", re.IGNORECASE)
_PREFERRED_OLLAMA_PREFIXES = (
    "qwen2.5",
    "qwen3",
    "llama3",
    "gemma3",
    "gemma2",
    "mistral",
    "phi4",
    "phi3",
    "deepseek",
)


@dataclass
class ResolvedLLM:
    provider: str
    model: str
    api_key: str = ""
    base_url: str = ""

    @property
    def label(self) -> str:
        return f"{self.provider}:{self.model}"

    def __repr__(self) -> str:
        key_state = "<set>" if self.api_key else "<none>"
        return (
            f"ResolvedLLM(provider={self.provider!r}, model={self.model!r}, "
            f"base_url={self.base_url!r}, api_key={key_state})"
        )


# ----------------------------------------------------------------------------- key storage (0600, never logged)
def _normalize_provider(provider: str | None) -> str:
    val = str(provider or "").strip().lower()
    if val in ("openai", "openai-compat", "openai_compatible"):
        return "openai_compat"
    return val


def keys_path(workspace: Path) -> Path:
    """Path to workspace/llm_keys.json (resolves root workspace if invoked from a batch slot)."""
    direct = workspace / KEYS_FILENAME
    if direct.exists():
        return direct
    if workspace.parent.name == "batch" and workspace.parent.parent.exists():
        parent_keys = workspace.parent.parent / KEYS_FILENAME
        if parent_keys.exists():
            return parent_keys
    return direct


def _storage_keys_path(workspace: Path) -> Path:
    """Always persist keys in root workspace/llm_keys.json rather than an ephemeral batch subfolder."""
    if workspace.parent.name == "batch" and workspace.parent.parent.exists():
        return workspace.parent.parent / KEYS_FILENAME
    return workspace / KEYS_FILENAME


def _read_keys_file(workspace: Path | None) -> dict[str, str]:
    if workspace is None:
        return {}
    path = keys_path(workspace)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {
                _normalize_provider(k): str(v).strip()
                for k, v in raw.items()
                if isinstance(k, str) and isinstance(v, str) and v.strip()
            }
    except (OSError, ValueError):
        return {}
    return {}


def load_api_key(
    workspace: Path | None,
    provider: str,
    *,
    allow_generic_env: bool = True,
) -> str | None:
    """Load API key for `provider`: checks provider env var, then workspace/llm_keys.json, then LLM_API_KEY."""
    prov = _normalize_provider(provider)
    if prov not in CLOUD_PROVIDERS:
        return None

    for env_name in _PROVIDER_ENV_MAP.get(prov, ()):
        val = os.environ.get(env_name, "").strip()
        if val:
            return val

    stored = _read_keys_file(workspace).get(prov, "").strip()
    if stored:
        return stored

    if allow_generic_env:
        generic = os.environ.get(_GENERIC_ENV_VAR, "").strip()
        if generic:
            return generic
    return None


def key_status(workspace: Path | None, provider: str) -> str:
    """Return key source ('env', 'file', or 'none') for UI/CLI status without exposing the secret."""
    prov = _normalize_provider(provider)
    if prov not in CLOUD_PROVIDERS:
        return "none"
    for env_name in _PROVIDER_ENV_MAP.get(prov, ()):
        if os.environ.get(env_name, "").strip():
            return "env"
    if _read_keys_file(workspace).get(prov, "").strip():
        return "file"
    if prov == "openai_compat" and os.environ.get(_GENERIC_ENV_VAR, "").strip():
        return "env"
    return "none"


def save_api_key(workspace: Path, provider: str, key: str) -> Path:
    """Save or clear `provider` API key in workspace/llm_keys.json with 0600 permissions."""
    prov = _normalize_provider(provider)
    if prov not in CLOUD_PROVIDERS:
        raise ValueError(f"Unsupported cloud LLM provider: {provider!r} (use {', '.join(CLOUD_PROVIDERS)})")

    path = _storage_keys_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = _read_keys_file(path.parent)
    clean_key = str(key or "").strip()
    if clean_key:
        data[prov] = clean_key
    else:
        data.pop(prov, None)

    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
    finally:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return path


def _sanitize_error_text(text: str, secret: str = "") -> str:
    cleaned = str(text or "").strip()
    if secret:
        cleaned = cleaned.replace(secret, "[REDACTED]")
    cleaned = re.sub(r"(?i)(api[_-]?key|authorization|bearer)\s*[:=]\s*\S+", r"\1=[REDACTED]", cleaned)
    return cleaned[:320]


def _is_local_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return host in ("localhost", "127.0.0.1", "::1")


# ----------------------------------------------------------------------------- Ollama discovery & provider resolution
def llm_cfg(cfg: dict) -> dict:
    merged = dict(DEFAULT_LLM_CFG)
    raw = cfg.get("llm")
    if isinstance(raw, dict):
        merged.update(raw)
    return merged


def resolve_ollama_model(ocfg: dict, timeout: float = 1.8, verbose: bool = False) -> str | None:
    """Return an available local Ollama chat/instruct model name (configured model first, or best installed fallback)."""
    url = str(ocfg.get("url") or DEFAULT_OLLAMA_URL)
    base = url.split("/api/")[0]
    try:
        resp = requests.get(f"{base}/api/tags", timeout=timeout)
        if resp.status_code != 200:
            return None
        names = [str(m.get("name", "")).strip() for m in resp.json().get("models", []) if m.get("name")]
    except (requests.RequestException, ValueError):
        return None
    if not names:
        if verbose:
            print("[llm] Ollama is running but no models are installed yet")
        return None

    want = str(ocfg.get("model") or "qwen2.5:7b").strip()
    for n in names:
        if n == want or (":" not in want and n.startswith(want + ":")):
            return n

    chat_models = [n for n in names if not _EMBED_MODEL_RE.search(n)]
    if not chat_models:
        return None

    def _rank(name: str) -> tuple[int, str]:
        low = name.lower()
        for idx, pref in enumerate(_PREFERRED_OLLAMA_PREFIXES):
            if low.startswith(pref):
                return idx, low
        return len(_PREFERRED_OLLAMA_PREFIXES), low

    chosen = sorted(chat_models, key=_rank)[0]
    if verbose:
        print(f"[llm] configured Ollama model '{want}' not found; using installed local model '{chosen}'")
    return chosen


def _build_cloud_resolved(
    prov: str,
    lcfg: dict,
    workspace: Path | None,
    *,
    model_override: str | None = None,
    api_key_override: str | None = None,
    base_url_override: str | None = None,
    allow_generic_env: bool = True,
) -> ResolvedLLM | None:
    if prov == "gemini":
        key = (api_key_override or "").strip() or (
            load_api_key(workspace, "gemini", allow_generic_env=allow_generic_env) or ""
        )
        if not key:
            return None
        model = (model_override or lcfg.get("gemini_model") or DEFAULT_LLM_CFG["gemini_model"]).strip()
        return ResolvedLLM(provider="gemini", model=model, api_key=key, base_url=GEMINI_API_BASE)

    if prov == "groq":
        key = (api_key_override or "").strip() or (
            load_api_key(workspace, "groq", allow_generic_env=allow_generic_env) or ""
        )
        if not key:
            return None
        model = (model_override or lcfg.get("groq_model") or DEFAULT_LLM_CFG["groq_model"]).strip()
        return ResolvedLLM(provider="groq", model=model, api_key=key, base_url=GROQ_API_BASE)

    if prov == "openai_compat":
        base_url = (
            (base_url_override or lcfg.get("openai_base_url") or DEFAULT_OPENAI_BASE).strip().rstrip("/")
        )
        key = (api_key_override or "").strip() or (
            load_api_key(workspace, "openai_compat", allow_generic_env=allow_generic_env) or ""
        )
        # Allow local OpenAI-compatible servers (e.g. LM Studio, vLLM) without a real API key
        if not key and not _is_local_url(base_url):
            return None
        model = (model_override or lcfg.get("openai_model") or DEFAULT_LLM_CFG["openai_model"]).strip()
        return ResolvedLLM(provider="openai_compat", model=model, api_key=key, base_url=base_url)

    return None


def resolve_provider(
    cfg: dict,
    workspace: Path | None = None,
    *,
    provider_override: str | None = None,
    model_override: str | None = None,
    api_key_override: str | None = None,
    base_url_override: str | None = None,
    check_ollama: bool = True,
    ollama_timeout: float = 1.8,
    verbose: bool = False,
) -> ResolvedLLM | None:
    """Resolve the active LLM provider + model according to config.json, overrides, keys, and local Ollama."""
    lcfg = llm_cfg(cfg)
    ocfg = cfg.get("ollama", {})
    want = _normalize_provider(provider_override or lcfg.get("provider") or "auto")

    if want not in PROVIDER_CHOICES:
        raise ValueError(f"Unknown LLM provider {want!r} (expected one of {', '.join(PROVIDER_CHOICES)})")

    if want in CLOUD_PROVIDERS:
        return _build_cloud_resolved(
            want,
            lcfg,
            workspace,
            model_override=model_override,
            api_key_override=api_key_override,
            base_url_override=base_url_override,
            allow_generic_env=True,
        )

    if want == "ollama":
        if check_ollama:
            model = model_override or resolve_ollama_model(ocfg, timeout=ollama_timeout, verbose=verbose)
            if not model:
                return None
        else:
            model = str(model_override or ocfg.get("model") or "qwen2.5:7b").strip()
        url = str(base_url_override or ocfg.get("url") or DEFAULT_OLLAMA_URL).strip()
        return ResolvedLLM(provider="ollama", model=model, api_key="", base_url=url)

    # provider == "auto": prefer configured cloud key (gemini -> groq -> openai_compat), then local Ollama
    for prov in ("gemini", "groq", "openai_compat"):
        resolved = _build_cloud_resolved(
            prov,
            lcfg,
            workspace,
            model_override=model_override,
            allow_generic_env=(prov == "openai_compat"),
        )
        if resolved is not None:
            return resolved

    if check_ollama:
        omodel = model_override or resolve_ollama_model(ocfg, timeout=ollama_timeout, verbose=verbose)
        if omodel:
            return ResolvedLLM(
                provider="ollama",
                model=omodel,
                api_key="",
                base_url=str(ocfg.get("url") or DEFAULT_OLLAMA_URL).strip(),
            )
    return None


def summarize_provider_status(
    cfg: dict, workspace: Path | None = None, *, check_ollama: bool = False
) -> tuple[str, bool]:
    """Return a concise (label, is_configured) tuple for GUI status badges without blocking the UI thread."""
    lcfg = llm_cfg(cfg)
    want = _normalize_provider(lcfg.get("provider") or "auto")
    resolved = resolve_provider(cfg, workspace, check_ollama=check_ollama)
    if resolved is not None:
        if resolved.provider == "ollama" and not check_ollama:
            return f"Ollama ({resolved.model})", True
        pretty = {
            "gemini": "Gemini",
            "groq": "Groq",
            "openai_compat": "OpenAI-Compat",
            "ollama": "Ollama",
        }.get(resolved.provider, resolved.provider)
        return f"{pretty} ({resolved.model})", True
    if want == "auto":
        return "Local / Offline (no API key)", False
    return f"{want}: no API key", False


def should_use_llm_for_social_copy(cfg: dict) -> bool:
    """Whether opportunistic social copy polishing is enabled in config.json."""
    lcfg = cfg.get("llm")
    if isinstance(lcfg, dict) and "use_for_social_copy" in lcfg:
        return bool(lcfg["use_for_social_copy"])
    ocfg = cfg.get("ollama")
    if isinstance(ocfg, dict) and "auto_social_copy" in ocfg:
        return bool(ocfg["auto_social_copy"])
    return True


def effective_chunk_minutes(cfg: dict, resolved: ResolvedLLM | None) -> float:
    lcfg = llm_cfg(cfg)
    ocfg = cfg.get("ollama", {})
    if resolved is not None and resolved.provider in CLOUD_PROVIDERS:
        return max(3.0, float(lcfg.get("chunk_minutes", 20)))
    return max(3.0, float(ocfg.get("chunk_minutes", lcfg.get("chunk_minutes", 15))))


# ----------------------------------------------------------------------------- HTTP transport & retries
def _post_with_retries(
    url: str,
    *,
    headers: dict[str, str],
    payload: dict,
    timeout: float,
    max_retries: int,
    provider: str,
    secret_key: str = "",
) -> requests.Response:
    attempts = max(1, int(max_retries) + 1)
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=timeout)
        except (requests.Timeout, requests.ConnectionError) as exc:
            last_exc = exc
            if attempt < attempts and provider in CLOUD_PROVIDERS:
                delay = min(6.0, 1.5 * attempt)
                print(f"[llm] {provider}: transient network error (attempt {attempt}/{attempts}); retrying in {delay:.1f}s")
                time.sleep(delay)
                continue
            msg = _sanitize_error_text(str(exc), secret_key)
            raise RuntimeError(f"[llm] {provider}: request failed ({msg})") from exc

        if resp.status_code == 200:
            return resp

        if resp.status_code in _RETRYABLE_STATUS and attempt < attempts:
            retry_after = resp.headers.get("Retry-After", "").strip()
            try:
                delay = min(8.0, max(1.0, float(retry_after))) if retry_after else min(6.0, 1.5 * (2 ** (attempt - 1)))
            except ValueError:
                delay = min(6.0, 1.5 * (2 ** (attempt - 1)))
            print(
                f"[llm] {provider}: HTTP {resp.status_code} (attempt {attempt}/{attempts}); retrying in {delay:.1f}s"
            )
            time.sleep(delay)
            continue

        body = _sanitize_error_text(resp.text, secret_key)
        raise RuntimeError(f"[llm] {provider}: HTTP {resp.status_code}: {body}")

    msg = _sanitize_error_text(str(last_exc or "unknown error"), secret_key)
    raise RuntimeError(f"[llm] {provider}: request failed after {attempts} attempts ({msg})")


def _call_ollama(
    resolved: ResolvedLLM,
    ocfg: dict,
    prompt: str,
    *,
    timeout: float,
    temperature: float,
    json_mode: bool,
    max_tokens: int | None,
) -> str:
    options: dict = {
        "temperature": temperature,
        "num_ctx": int(ocfg.get("num_ctx", 10240)),
    }
    if max_tokens:
        options["num_predict"] = int(max_tokens)
    payload: dict = {
        "model": resolved.model,
        "prompt": prompt,
        "stream": False,
        "options": options,
    }
    if json_mode:
        payload["format"] = "json"
    try:
        resp = requests.post(resolved.base_url, json=payload, timeout=timeout)
    except (requests.ConnectionError, requests.Timeout) as exc:
        raise RuntimeError(
            f"[llm] Cannot reach Ollama at {resolved.base_url} - start it with `ollama serve` "
            f"and make sure the model exists: `ollama pull {resolved.model}`"
        ) from exc
    if resp.status_code != 200:
        raise RuntimeError(f"[llm] ollama: HTTP {resp.status_code}: {resp.text[:300]}")
    try:
        return str(resp.json().get("response", ""))
    except ValueError as exc:
        raise RuntimeError("[llm] ollama: returned non-JSON HTTP response") from exc


def _call_gemini(
    resolved: ResolvedLLM,
    prompt: str,
    *,
    timeout: float,
    temperature: float,
    json_mode: bool,
    max_tokens: int | None,
    max_retries: int,
) -> str:
    model_path = resolved.model if resolved.model.startswith("models/") else f"models/{resolved.model}"
    url = f"{resolved.base_url.rstrip('/')}/{model_path}:generateContent"
    gen_cfg: dict = {"temperature": temperature}
    if json_mode:
        gen_cfg["responseMimeType"] = "application/json"
    if max_tokens:
        # Gemini 2.5 thinking models count reasoning tokens inside maxOutputTokens; avoid tight caps truncating JSON
        gen_cfg["maxOutputTokens"] = max(int(max_tokens), 1024)

    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": gen_cfg,
    }
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": resolved.api_key,
    }
    resp = _post_with_retries(
        url,
        headers=headers,
        payload=payload,
        timeout=timeout,
        max_retries=max_retries,
        provider="gemini",
        secret_key=resolved.api_key,
    )
    try:
        data = resp.json()
    except ValueError as exc:
        raise RuntimeError("[llm] gemini: returned non-JSON HTTP response") from exc

    candidates = data.get("candidates") or []
    if not candidates:
        block = data.get("promptFeedback", {}).get("blockReason")
        detail = f" (blockReason={block})" if block else ""
        raise RuntimeError(f"[llm] gemini: response contained no candidates{detail}")

    parts = candidates[0].get("content", {}).get("parts") or []
    # Skip Gemini 2.5 thinking/thought parts so JSON parsing sees only the final answer
    text_parts = [str(p["text"]) for p in parts if isinstance(p, dict) and p.get("text") and not p.get("thought")]
    if not text_parts:
        text_parts = [str(p["text"]) for p in parts if isinstance(p, dict) and p.get("text")]
    return "".join(text_parts).strip()


def _call_openai_compat(
    resolved: ResolvedLLM,
    prompt: str,
    *,
    timeout: float,
    temperature: float,
    json_mode: bool,
    max_tokens: int | None,
    max_retries: int,
) -> str:
    base = resolved.base_url.rstrip("/")
    url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"

    messages: list[dict[str, str]] = []
    if json_mode:
        messages.append(
            {
                "role": "system",
                "content": "You are a precise assistant. Respond with ONLY valid JSON and no markdown fences.",
            }
        )
    messages.append({"role": "user", "content": prompt})

    payload: dict = {
        "model": resolved.model,
        "messages": messages,
        "temperature": temperature,
    }
    if max_tokens:
        payload["max_tokens"] = int(max_tokens)
    if json_mode:
        payload["response_format"] = {"type": "json_object"}

    headers = {"Content-Type": "application/json"}
    if resolved.api_key:
        headers["Authorization"] = f"Bearer {resolved.api_key}"

    try:
        resp = _post_with_retries(
            url,
            headers=headers,
            payload=payload,
            timeout=timeout,
            max_retries=max_retries,
            provider=resolved.provider,
            secret_key=resolved.api_key,
        )
    except RuntimeError as exc:
        # Some third-party OpenAI-compatible servers reject response_format=json_object with HTTP 400
        if json_mode and "HTTP 400" in str(exc) and "response_format" in payload:
            fallback_payload = dict(payload)
            fallback_payload.pop("response_format", None)
            resp = _post_with_retries(
                url,
                headers=headers,
                payload=fallback_payload,
                timeout=timeout,
                max_retries=max_retries,
                provider=resolved.provider,
                secret_key=resolved.api_key,
            )
        else:
            raise

    try:
        data = resp.json()
    except ValueError as exc:
        raise RuntimeError(f"[llm] {resolved.provider}: returned non-JSON HTTP response") from exc

    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError(f"[llm] {resolved.provider}: response contained no choices")
    msg = choices[0].get("message") or {}
    content = msg.get("content")
    if isinstance(content, list):
        return "".join(str(part.get("text", "")) for part in content if isinstance(part, dict)).strip()
    return str(content or "").strip()


# ----------------------------------------------------------------------------- public unified API
def generate_json(
    cfg: dict,
    workspace: Path | None,
    prompt: str,
    *,
    provider: str | None = None,
    model: str | None = None,
    timeout: float | None = None,
    temperature: float | None = None,
    json_mode: bool = True,
    max_tokens: int | None = None,
    max_retries: int | None = None,
    resolved: ResolvedLLM | None = None,
) -> str:
    """Unified structured-JSON generation across Ollama, Gemini, Groq, and OpenAI-compatible endpoints."""
    lcfg = llm_cfg(cfg)
    ocfg = cfg.get("ollama", {})

    active = resolved or resolve_provider(
        cfg,
        workspace,
        provider_override=provider,
        model_override=model,
        check_ollama=True,
    )
    if active is None:
        want = _normalize_provider(provider or lcfg.get("provider") or "auto")
        if want in CLOUD_PROVIDERS:
            raise RuntimeError(
                f"[llm] {want}: no API key configured (set env var or save key in workspace/{KEYS_FILENAME})"
            )
        if want == "ollama":
            raise RuntimeError(
                f"[llm] Cannot reach Ollama at {ocfg.get('url', DEFAULT_OLLAMA_URL)} (start with `ollama serve`)"
            )
        raise RuntimeError(
            f"[llm] No LLM provider available (configure a Gemini/Groq/OpenAI API key in workspace/{KEYS_FILENAME} "
            "or start local Ollama)"
        )

    eff_temp = float(
        temperature
        if temperature is not None
        else (ocfg.get("temperature", 0.35) if active.provider == "ollama" else lcfg.get("temperature", 0.3))
    )
    eff_timeout = float(
        timeout
        if timeout is not None
        else (
            ocfg.get("timeout_seconds", 900)
            if active.provider == "ollama"
            else lcfg.get("timeout_seconds", 60)
        )
    )
    eff_retries = int(max_retries if max_retries is not None else lcfg.get("max_retries", 2))

    if active.provider == "ollama":
        return _call_ollama(
            active,
            ocfg,
            prompt,
            timeout=eff_timeout,
            temperature=eff_temp,
            json_mode=json_mode,
            max_tokens=max_tokens,
        )
    if active.provider == "gemini":
        return _call_gemini(
            active,
            prompt,
            timeout=eff_timeout,
            temperature=eff_temp,
            json_mode=json_mode,
            max_tokens=max_tokens,
            max_retries=eff_retries,
        )
    if active.provider in ("groq", "openai_compat"):
        return _call_openai_compat(
            active,
            prompt,
            timeout=eff_timeout,
            temperature=eff_temp,
            json_mode=json_mode,
            max_tokens=max_tokens,
            max_retries=eff_retries,
        )
    raise RuntimeError(f"[llm] unsupported provider: {active.provider}")


def test_connection(
    cfg: dict,
    workspace: Path | None,
    provider: str | None = None,
    *,
    model: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    timeout: float = 20.0,
) -> tuple[bool, str]:
    """Run a tiny health-check prompt and return (ok, message_with_model_and_latency_ms)."""
    lcfg = llm_cfg(cfg)
    want = _normalize_provider(provider or lcfg.get("provider") or "auto")
    try:
        resolved = resolve_provider(
            cfg,
            workspace,
            provider_override=want,
            model_override=model,
            api_key_override=api_key,
            base_url_override=base_url,
            check_ollama=True,
            ollama_timeout=3.0,
        )
    except ValueError as exc:
        return False, f"[llm] {exc}"

    if resolved is None:
        if want in CLOUD_PROVIDERS:
            return False, f"[llm] {want}: missing API key (set env var or enter key)"
        if want == "ollama":
            return False, "[llm] Ollama is not reachable on localhost (start with `ollama serve`)"
        return False, "[llm] No cloud API key configured and local Ollama is not running"

    t0 = time.perf_counter()
    try:
        raw = generate_json(
            cfg,
            workspace,
            'Return ONLY valid JSON: {"status": "ok"}',
            timeout=timeout,
            temperature=0.0,
            json_mode=True,
            max_tokens=64,
            max_retries=0,
            resolved=resolved,
        )
    except Exception as exc:
        return False, _sanitize_error_text(str(exc), resolved.api_key)

    elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
    if not raw.strip():
        return False, f"[llm] {resolved.provider} ({resolved.model}) returned an empty response ({elapsed_ms} ms)"
    return True, f"Connected: {resolved.provider} ({resolved.model}) — {elapsed_ms} ms"
