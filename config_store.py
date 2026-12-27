"""Local configuration overlay helper backed by root workspace/config.local.json.

Keeps tracked config.json as a read-only factory template while persisting user
setting overrides as a minimal nested diff in workspace/config.local.json.
"""
from __future__ import annotations

import copy
import json
import os
import sys
import threading
from pathlib import Path
from typing import Any

LOCAL_CONFIG_FILENAME = "config.local.json"

_LOCK = threading.RLock()

# Defense-in-depth: never allow OAuth secrets or API keys into config.local.json.
_FORBIDDEN_SECRET_KEYS: dict[str, frozenset[str]] = {
    "tiktok": frozenset({"client_key", "client_secret"}),
    "youtube": frozenset({"client_id", "client_secret"}),
    "instagram": frozenset({"access_token", "app_secret", "s3_access_key_id", "s3_secret_access_key"}),
    "buffer": frozenset({"api_key"}),
    "llm": frozenset({"api_key", "keys", "gemini_api_key", "groq_api_key", "openai_api_key"}),
}


def resolve_root_workspace(base_cfg: dict[str, Any], root_dir: Path) -> Path:
    """Resolve paths.workspace relative to root_dir, stepping out of workspace/batch/<id>."""
    paths_cfg = base_cfg.get("paths") if isinstance(base_cfg, dict) else None
    raw_ws = paths_cfg.get("workspace") if isinstance(paths_cfg, dict) else None
    ws_str = str(raw_ws).strip() if raw_ws else "workspace"
    ws_path = Path(ws_str).expanduser()
    base_root = Path(root_dir).expanduser().resolve()
    if not ws_path.is_absolute():
        ws_path = base_root / ws_path
    ws_path = ws_path.resolve()
    if ws_path.parent.name == "batch" and ws_path.parent.parent != ws_path.parent:
        ws_path = ws_path.parent.parent
    return ws_path


def local_config_path(config_path: Path, base_cfg: dict[str, Any] | None = None) -> Path:
    """Return the root workspace/config.local.json path associated with config_path."""
    cfg_resolved = Path(config_path).expanduser().resolve()
    cfg_data = base_cfg if isinstance(base_cfg, dict) else _read_base_config(cfg_resolved)
    return resolve_root_workspace(cfg_data, cfg_resolved.parent) / LOCAL_CONFIG_FILENAME


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Return a new deep-copied dict recursively merging nested dicts from override onto base."""
    result: dict[str, Any] = copy.deepcopy(base) if isinstance(base, dict) else {}
    if not isinstance(override, dict):
        return result
    for key, val in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(val, dict):
            result[key] = deep_merge(result[key], val)
        else:
            result[key] = copy.deepcopy(val)
    return result


def _values_equal(a: Any, b: Any) -> bool:
    """JSON-aware equality that distinguishes bool from int while matching int/float numbers."""
    if isinstance(a, bool) != isinstance(b, bool):
        return False
    if type(a) is not type(b):
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            return a == b
        return False
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_values_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_values_equal(a[k], b[k]) for k in a)
    return a == b


def compute_overrides(base: dict[str, Any], updated: dict[str, Any]) -> dict[str, Any]:
    """Compute the minimal nested diff of keys in updated that differ from base."""
    if not isinstance(updated, dict):
        return {}
    base_dict = base if isinstance(base, dict) else {}
    diff: dict[str, Any] = {}
    for key, val in updated.items():
        if key not in base_dict:
            diff[key] = copy.deepcopy(val)
            continue
        base_val = base_dict[key]
        if isinstance(base_val, dict) and isinstance(val, dict):
            sub = compute_overrides(base_val, val)
            if sub:
                diff[key] = sub
        elif not _values_equal(base_val, val):
            diff[key] = copy.deepcopy(val)
    return diff


def _strip_secret_overrides(overrides: dict[str, Any]) -> dict[str, Any]:
    """Remove any secret fields from an override dict before writing to disk."""
    cleaned: dict[str, Any] = copy.deepcopy(overrides)
    for section, forbidden in _FORBIDDEN_SECRET_KEYS.items():
        sec_val = cleaned.get(section)
        if isinstance(sec_val, dict):
            for key in forbidden:
                sec_val.pop(key, None)
            if not sec_val:
                cleaned.pop(section, None)
    return cleaned


def _read_base_config(config_path: Path) -> dict[str, Any]:
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Base config must be a JSON object: {config_path}")
    return raw


def _read_local_overrides(local_path: Path) -> dict[str, Any]:
    if not local_path.exists():
        return {}
    try:
        raw = json.loads(local_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(
            f"[config] warning: ignoring malformed {local_path.name} ({exc}); using config.json defaults",
            file=sys.stderr,
        )
        return {}
    if not isinstance(raw, dict):
        print(
            f"[config] warning: ignoring non-object {local_path.name}; using config.json defaults",
            file=sys.stderr,
        )
        return {}
    return raw


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    data = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    try:
        tmp_path.write_text(data, encoding="utf-8")
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def load_effective_config(config_path: Path) -> dict[str, Any]:
    """Read config.json and deep-merge workspace/config.local.json if present and valid."""
    cfg_resolved = Path(config_path).expanduser().resolve()
    with _LOCK:
        base_cfg = _read_base_config(cfg_resolved)
        local_path = resolve_root_workspace(base_cfg, cfg_resolved.parent) / LOCAL_CONFIG_FILENAME
        overrides = _strip_secret_overrides(_read_local_overrides(local_path))
        if not overrides:
            return base_cfg
        return deep_merge(base_cfg, overrides)


def save_local_config_patch(config_path: Path, patch: dict[str, Any]) -> dict[str, Any]:
    """Merge patch into local overrides, atomically write minimal diff, and never mutate config.json."""
    cfg_resolved = Path(config_path).expanduser().resolve()
    with _LOCK:
        base_cfg = _read_base_config(cfg_resolved)
        local_path = resolve_root_workspace(base_cfg, cfg_resolved.parent) / LOCAL_CONFIG_FILENAME
        existing = _strip_secret_overrides(_read_local_overrides(local_path))
        current = deep_merge(base_cfg, existing)
        updated = deep_merge(current, patch if isinstance(patch, dict) else {})
        overrides = _strip_secret_overrides(compute_overrides(base_cfg, updated))
        if not overrides:
            local_path.unlink(missing_ok=True)
            return base_cfg
        _atomic_write_json(local_path, overrides)
        return deep_merge(base_cfg, overrides)


def reset_local_config(config_path: Path) -> dict[str, Any]:
    """Delete workspace/config.local.json if present and return factory base config.json."""
    cfg_resolved = Path(config_path).expanduser().resolve()
    with _LOCK:
        base_cfg = _read_base_config(cfg_resolved)
        local_path = resolve_root_workspace(base_cfg, cfg_resolved.parent) / LOCAL_CONFIG_FILENAME
        local_path.unlink(missing_ok=True)
        return base_cfg
